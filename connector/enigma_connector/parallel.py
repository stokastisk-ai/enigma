"""Parallel modes of Notebook 04: which GPUs each uses, whether it may run at all, and what counts as proof that it really ran that way.

No torch, no CUDA in this module. "RUNNABLE" is a gate result, never a verdict: PASS needs the per-rank evidence checked by
:func:`verify_ranks`. A mode is never silently reduced, ranks are never duplicated onto one GPU."""
from __future__ import annotations

import os
import re
import signal
import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ParallelMode:
    key: str
    tp: int
    pp: int

    @property
    def world_size(self) -> int:
        return self.tp * self.pp

    @property
    def gpus(self) -> tuple[int, ...]:
        return tuple(range(self.world_size))

    @property
    def cuda_visible_devices(self) -> str:
        return ",".join(str(g) for g in self.gpus)


MODES = {m.key: m for m in (ParallelMode("TP1", 1, 1), ParallelMode("TP2", 2, 1), ParallelMode("PP2", 1, 2), ParallelMode("TP2_PP2", 2, 2))}
SEQUENCE = ("TP1", "TP2", "PP2")                                    # ALL_SEQUENTIAL; the combined mode is only ever gated
SELECTIONS = ("TP1", "TP2", "PP2", "ALL_SEQUENTIAL", "TP2_PP2_CAPABILITY_CHECK", "KERNEL_CHECK_ONLY")


def selected_modes(selection: str) -> tuple[str, ...]:
    if selection not in SELECTIONS:
        raise ValueError(f"unknown selection {selection!r}; choose one of {SELECTIONS}")
    return SEQUENCE if selection == "ALL_SEQUENTIAL" else () if selection in ("TP2_PP2_CAPABILITY_CHECK", "KERNEL_CHECK_ONLY") else (selection,)


def gate(mode: ParallelMode, gpu_count: int, sdk_max_world: int) -> tuple[str, str]:
    """Decide before any CUDA allocation. Hardware is checked first; the SDK limit is always reported with it."""
    sdk = f"the Stokastisk SDK accepts TP x PP <= {sdk_max_world}"
    if gpu_count < mode.world_size:
        also = f"; independently, {sdk}, so it would also be refused with {mode.world_size} GPUs" if mode.world_size > sdk_max_world else ""
        return "BLOCKED_INSUFFICIENT_GPUS", f"TP={mode.tp} x PP={mode.pp} needs {mode.world_size} GPUs, {gpu_count} present{also}"
    if mode.world_size > sdk_max_world:
        return "BLOCKED_SDK_UNSUPPORTED", f"TP={mode.tp} x PP={mode.pp} needs a world size of {mode.world_size}; {sdk}"
    return "RUNNABLE", f"TP={mode.tp} x PP={mode.pp} on GPU(s) {mode.cuda_visible_devices}"


def _layers(report: dict) -> set[int]:
    return set(report.get("layers") or [])


def verify_ranks(mode: ParallelMode, reports: list[dict], num_layers: int, *, reference: dict | None = None) -> list[str]:
    """Problems found in the per-worker reports of :mod:`enigma_connector.rankprobe`. Empty list = the layout is proven.

    Every mode: one report per rank, distinct physical GPUs, one float dtype, and every layer a worker holds was executed during generation.
    TP: every worker holds every layer, with at least one parameter smaller than in the TP=1 ``reference`` worker (its shard).
    PP: the workers' layer sets are disjoint and cover the model exactly."""
    bad: list[str] = []
    if len(reports) != mode.world_size:
        return [f"{len(reports)} worker report(s), expected {mode.world_size}"]
    got = sorted((r.get("pp_rank"), r.get("tp_rank")) for r in reports)
    want = sorted((p, t) for p in range(mode.pp) for t in range(mode.tp))
    if got != want:
        bad.append(f"(pp_rank, tp_rank) pairs {got} != {want}")
    if any(r.get("world_size") != mode.world_size or r.get("tp_world") != mode.tp or r.get("pp_world") != mode.pp for r in reports):
        bad.append("a worker reports a different world, TP or PP size")
    uuids = [r.get("gpu_uuid") for r in reports]
    if not all(uuids) or len(set(uuids)) != len(uuids):
        bad.append(f"workers are not on {mode.world_size} distinct identified GPUs: {uuids}")
    dtypes = {d for r in reports for d in (r.get("param_dtypes") or {})}
    if len(dtypes) != 1 or not next(iter(dtypes), "").startswith("float"):
        bad.append(f"parameter dtypes are not one unquantized float type: {sorted(dtypes)}")
    everything = set(range(num_layers))
    for r in reports:
        who = f"rank pp{r.get('pp_rank')}/tp{r.get('tp_rank')}"
        own, ran = _layers(r), {int(k) for k, v in (r.get("layer_calls") or {}).items() if v > 0}
        if not own:
            bad.append(f"{who} holds no layer")
        elif not own <= ran:
            bad.append(f"{who}: layers {sorted(own - ran)[:5]} were never executed during generation")
        if mode.pp == 1 and own != everything:
            bad.append(f"{who} holds {len(own)}/{num_layers} layers; without pipeline parallelism it must hold all")
    if mode.pp > 1:
        stages = {p: set().union(*(_layers(r) for r in reports if r.get("pp_rank") == p)) for p in range(mode.pp)}
        flat = [x for s in stages.values() for x in s]
        if len(flat) != len(set(flat)):
            bad.append("pipeline stages hold overlapping layers")
        if set(flat) != everything:
            bad.append(f"pipeline stages cover {len(set(flat))}/{num_layers} layers")
    if mode.tp > 1:
        if not reference:
            bad.append("no TP=1 reference worker: the tensor shards cannot be proven")
        else:
            full = reference.get("params") or {}
            for r in reports:
                mine = r.get("params") or {}
                sharded = [n for n, c in mine.items() if n in full and c < full[n]]
                if not sharded:
                    bad.append(f"rank tp{r.get('tp_rank')} has no parameter smaller than the TP=1 worker: weights are not sharded")
    return bad


_NCCL_PATH = re.compile(r"via (P2P(?:/[A-Za-z ]+)?|SHM(?:/[A-Za-z/]+)?|NET/[A-Za-z]+(?:/[0-9])?)")


def parse_nccl_log(text: str) -> dict[str, Any]:
    """Transports NCCL itself says it opened between ranks (NCCL_DEBUG=INFO). Nothing is inferred from PCIe counters."""
    paths: dict[str, int] = {}
    for m in _NCCL_PATH.finditer(text):
        paths[m.group(1)] = paths.get(m.group(1), 0) + 1
    return {"transports": paths, "init_complete": text.count("Init COMPLETE"), "warnings": [l.strip()[-200:] for l in text.splitlines() if "NCCL WARN" in l][:10]}


_RANK = re.compile(r"rank (\d+) in world size (\d+) is assigned as DP rank (\d+), PP rank (\d+), PCP rank (\d+), TP rank (\d+)")
_LOAD = re.compile(r"Model loading took ([\d.]+) GiB memory and ([\d.]+) seconds")


# vLLM 0.25.1 logs the "is assigned as" line for global rank 0 only. Every other rank is shown by two lines of its own process: the
# distributed-init line (world size, rank, PID) and the process name vLLM gives the worker once it knows its TP / PP rank.
_INIT = re.compile(r"(?m)^\(Worker[A-Za-z0-9_]* pid=(\d+)\)[^\n]*\bworld_size=(\d+) rank=(\d+) local_rank=(\d+) distributed_init_method=\S+ backend=nccl")
_ROLE = re.compile(r"(?m)^\(Worker_(TP|PP)(\d+) pid=(\d+)\)")


def parse_server_log(text: str) -> dict[str, Any]:
    """What the vLLM serving workers themselves logged about their ranks and model load. A rank without an explicit assignment line is
    accepted only from its own init line plus the single TP or PP role in its own process prefix. Contradictions are listed, never resolved."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    conflicts: list[str] = []
    ranks: dict[int, dict[str, Any]] = {}
    for m in _RANK.finditer(text):
        r, found = int(m.group(1)), {"world_size": int(m.group(2)), "pp_rank": int(m.group(4)), "tp_rank": int(m.group(6))}
        if ranks.setdefault(r, found) != found:
            conflicts.append(f"two different assignment lines for rank {r}")
    workers: dict[int, dict[str, int]] = {}
    for m in _INIT.finditer(text):
        pid, world, r, local = (int(x) for x in m.groups())
        found = {"pid": pid, "world_size": world, "local_rank": local}
        if workers.setdefault(r, found) != found:
            conflicts.append(f"two different init lines for rank {r}")
    if len({w["pid"] for w in workers.values()}) != len(workers):
        conflicts.append("two ranks report the same worker process")
    roles: dict[int, set[tuple[str, int]]] = {}
    for m in _ROLE.finditer(text):
        roles.setdefault(int(m.group(3)), set()).add((m.group(1), int(m.group(2))))
    for r, w in sorted(workers.items()):
        named = roles.get(w["pid"], set())
        if not named:
            continue
        if len(named) != 1:
            conflicts.append(f"rank {r}: process {w['pid']} logged more than one role {sorted(named)}")
            continue
        kind, k = next(iter(named))
        found = {"world_size": w["world_size"], "pp_rank": k if kind == "PP" else 0, "tp_rank": k if kind == "TP" else 0}
        if ranks.setdefault(r, found) != found:
            conflicts.append(f"rank {r}: the assignment line and the process name of {w['pid']} disagree")
    loads = [{"gib": float(m.group(1)), "seconds": float(m.group(2))} for m in _LOAD.finditer(text)]
    return {"ranks": ranks, "workers": workers, "conflicts": conflicts, "model_load": loads}


def verify_server_ranks(mode: ParallelMode, log: dict[str, Any]) -> list[str]:
    """The serving workers' own log lines must show exactly the requested layout (the offline probe cannot speak for the server process)."""
    ranks = log.get("ranks") or {}
    conflicts = [f"server log: {c}" for c in log.get("conflicts") or []]
    if sorted(ranks) != list(range(mode.world_size)):
        return [f"server log shows ranks {sorted(ranks)}, expected {mode.world_size}", *conflicts]
    bad = [] if all(r["world_size"] == mode.world_size for r in ranks.values()) else ["server log: wrong world size"]
    if any((ranks[i]["pp_rank"], ranks[i]["tp_rank"]) != divmod(i, mode.tp) for i in ranks):
        bad.append("server log: (PP rank, TP rank) pairs differ from the requested layout")
    return bad + conflicts


def gpu_processes(timeout_s: float = 30.0) -> list[tuple[int, str]] | None:
    """(PID, GPU UUID) of every compute process, from nvidia-smi in its own process. None = the query itself failed."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,gpu_uuid", "--format=csv,noheader"], capture_output=True, text=True,
                             timeout=timeout_s, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = (line.split(",") for line in out.splitlines())
    return [(int(r[0]), r[1].strip()) for r in rows if len(r) == 2 and r[0].strip().isdigit()]


def verify_server_gpus(mode: ParallelMode, log: dict[str, Any], processes: list[tuple[int, str]] | None, uuids: list[str]) -> list[str]:
    """While serving with more than one worker: the PID each rank logged must hold memory on that rank's own assigned physical GPU."""
    if mode.world_size == 1:
        return []
    if processes is None:
        return ["the nvidia-smi compute-process query failed"]
    if len(uuids) != mode.world_size or len(set(uuids)) != len(uuids):
        return [f"{mode.world_size} distinct GPUs are required, got {uuids}"]
    bad, workers = [], log.get("workers") or {}
    for r in range(mode.world_size):
        w = workers.get(r)
        if w is None:
            bad.append(f"rank {r} logged no worker process")
        elif (w["pid"], uuids[r]) not in processes:
            bad.append(f"rank {r} (PID {w['pid']}) holds no memory on its assigned GPU {uuids[r][:12]}")
    return bad


def run_isolated(cmd: list[str], env: dict[str, str], log_path: str, timeout_s: float) -> dict[str, Any]:
    """Run one GPU child in its own process group, bounded; on timeout or interruption only that group is killed. The result keeps the group
    id so that the caller can verify it is gone and its GPU memory released."""
    timed_out = False
    with open(log_path, "ab") as log:
        p = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            p.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if p.poll() is None:                       # the leader is unreaped, so its group id is still ours
                os.killpg(p.pid, signal.SIGKILL)
                p.wait(timeout=30)
    rc = p.returncode
    return {"returncode": rc, "signal": signal.Signals(-rc).name if rc < 0 else None, "timed_out": timed_out, "pgid": p.pid, "log": log_path}
