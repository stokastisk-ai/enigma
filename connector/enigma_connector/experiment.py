"""Experiment bookkeeping of Notebook 04: deterministic-failure memory, root causes, release/shutdown classification, the live-mode gate.

No torch, no CUDA. Nothing here can turn a failure or an unexecuted stage into a PASS: the cache stores FAILURES only, and the live gate
reads only results recorded in the current kernel session."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any

# Failures that repeat for an identical artifact, model, configuration and hardware. Anything else (timeouts, OOM kills, network) may be retried.
_DETERMINISTIC = (
    ("KERNEL_SHARED_MEMORY", re.compile(r"OutOfResources: out of resource: shared memory, Required: \d+, Hardware limit: \d+")),
    ("KERNEL_SHARED_MEMORY", re.compile(r"out of resource: shared memory, Required: \d+, Hardware limit: \d+")),
    ("MODEL_CONFIG_REFUSED", re.compile(r"does not support float16[^\n\[]*")),
)


def root_cause(*texts: str) -> dict[str, str] | None:
    """The engine's own first deterministic error in the given report/log texts, so a later generic "Engine core initialization failed" (or a
    shutdown message) can never replace it. None = nothing recognised."""
    for text in texts:
        for category, pattern in _DETERMINISTIC:
            m = pattern.search(text or "")
            if m:
                return {"category": category, "message": m.group(0).strip()[:300]}
    return None


KEY_FIELDS = ("sdk_sha256", "connector_rev", "model_revision", "dtype", "attention_backend", "tp", "pp", "engine_settings", "gpu_uuids", "patch_sha256")


def attempt_key(**fields: Any) -> str:
    """Identity of one experiment. Every field is required: an unnamed difference must never reuse another configuration's failure."""
    if set(fields) != set(KEY_FIELDS):
        raise ValueError(f"attempt key needs exactly {KEY_FIELDS}")
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()


class FailureCache:
    """Deterministic failures of this Kaggle VM, kept across notebook restarts. A PASS is never stored, so nothing stale can authorise a run."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self._read().get(key)

    def remember(self, key: str, cause: dict[str, str], attempt: str, label: str) -> None:
        data = self._read()
        data[key] = {**cause, "attempt": attempt, "label": label}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)

    def forget(self, key: str) -> None:
        data = self._read()
        if data.pop(key, None) is not None:
            self.path.write_text(json.dumps(data, indent=1))


def release_verdict(stop_report: dict[str, Any], held: list[str]) -> dict[str, Any]:
    """Classify a server shutdown from what was actually observed. A crashed engine whose group, port and GPU memory are verifiably free is a
    clean RELEASE (its inference failure is recorded elsewhere); anything still held, or an unverifiable orphan, is not."""
    action = stop_report.get("action")
    orphans = stop_report.get("orphans") or {}
    group_held = [h for h in held if h.startswith("process group")]
    port_held = [h for h in held if h.startswith("port")]
    gpu_held = [h for h in held if h.startswith("GPU")]
    exit_code = stop_report.get("exit_code")
    problems = list(held)
    if action == "package_stop":
        if not (stop_report.get("report") or {}).get("group_gone"):
            problems.append("the package stop did not confirm that the process group is gone")
    elif action == "leader_already_exited":
        if stop_report.get("remaining") != 0:
            problems.append(f"{stop_report.get('remaining')} process(es) of the server's group remain")
        if orphans.get("refused"):
            problems.append(f"{orphans['refused']} orphan(s) could not be verified and signalled")
    elif action != "none":
        problems.append(f"unknown shutdown action {action!r}")
    return {"engine_exit_code": exit_code,
            "engine_exit_status": "NOT_STARTED" if action == "none" else "EXITED_BEFORE_STOP" if action == "leader_already_exited" else "STOPPED",
            "process_group_released": not group_held and (action != "leader_already_exited" or stop_report.get("remaining") == 0),
            "port_released": not port_held, "gpu_memory_released": not gpu_held,
            "status": "PASS" if not problems else "FAIL",
            "reason": f"{action}, engine exit code {exit_code}; " + ("group, port and GPU memory released" if not problems else "; ".join(problems))}


def fetch_pinned(url: str, sha256: str, dest: str | Path, *, max_bytes: int = 200_000) -> str:
    """Download one reviewed source file over HTTPS and keep it only if its SHA-256 is the pinned one. Nothing unverified is ever left to run."""
    if not url.startswith("https://"):
        raise ValueError("https only")
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read(max_bytes + 1)
    got = hashlib.sha256(data).hexdigest()
    if len(data) > max_bytes or got != sha256:
        raise ValueError(f"{url.rsplit('/', 1)[-1]}: not the pinned file ({len(data)} bytes, sha256 {got})")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    Path(dest).write_bytes(data)
    return str(dest)


def unique_path(directory: str | Path, stem: str, suffix: str) -> str:
    """A path that does not exist yet, so that a repeated execution never overwrites the evidence of an earlier one."""
    n, p = 1, Path(directory) / f"{stem}{suffix}"
    while p.exists():
        n += 1
        p = Path(directory) / f"{stem}-{n}{suffix}"
    return str(p)


def kernel_check_problems(report: dict[str, Any]) -> list[str]:
    """Problems in a ``--mode gpu`` attention report: every case must match the reference AND compile within this device's shared memory."""
    cases = report.get("cases") or []
    if report.get("mode") != "gpu" or not cases:
        return [f"no GPU attention report: {report.get('error') or 'empty'}"]
    limit = (report.get("device") or {}).get("shared_memory_limit") or 0
    bad = [f"{c['case']}: {c['status']} {c.get('error') or c.get('max_abs_error')}" for c in cases if c.get("status") != "PASS"]
    for c in cases:
        used = [k.get("shared_bytes") for k in c.get("kernels") or []]
        if c.get("status") == "PASS" and (not used or any(u is None or u > limit for u in used)):
            bad.append(f"{c['case']}: compiled shared memory {used} not shown to fit {limit}")
    return bad


LIVE_LAYERS = ("offline_distributed", "serving", "shutdown")


def live_gate(mode: str, results: dict[str, Any], attempt: str, *, model_verified: bool) -> list[str]:
    """Why ``mode`` may NOT be served to production in this session. Empty list = allowed. Only results of the current attempt count."""
    missing = [] if model_verified else ["model provenance is not verified"]
    for layer in LIVE_LAYERS:
        r = results.get(f"{mode}.{layer}") or {}
        if r.get("status") != "PASS" or r.get("attempt", attempt) != attempt:
            missing.append(f"{mode}.{layer} is {r.get('status', 'NOT_TESTED')}")
    return missing
