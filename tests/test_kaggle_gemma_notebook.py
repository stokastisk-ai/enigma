"""Notebook 04: structure and a CPU DRY RUN of its orchestration cells against fakes (no GPU, no vLLM, no network, no Kaggle).

The dry run proves control flow only - gating, per-mode isolation, shutdown ordering, verdict separation and evidence export. It is not
evidence that Gemma runs anywhere."""
from __future__ import annotations

import ast
import inspect
import json
import re
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

from enigma_connector import bench, evidencepack, experiment, gemma, parallel

ROOT = Path(__file__).resolve().parents[1]
NB = ROOT / "docs" / "kaggle" / "diagnostics" / "04_enigma_stokastisk_build7_gemma3_1b_parallel_firebase.ipynb"


def code_cells():
    nb = json.loads(NB.read_text())
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def cell(prefix):
    hits = [c for c in code_cells() if c.startswith(prefix)]
    assert len(hits) == 1, prefix
    return hits[0]


def test_notebook_is_clean_pinned_and_never_quantized_or_secret_bearing():
    nb = json.loads(NB.read_text())
    assert all(c["outputs"] == [] and c["execution_count"] is None for c in nb["cells"] if c["cell_type"] == "code")
    text = "\n".join(code_cells())
    for src in code_cells():
        ast.parse(src)
    assert re.search(r'CONNECTOR_REV = "[0-9a-f]{40}"', text) and "__REV__" not in text and "__CONNECTOR_FETCH__" not in text
    assert "2c3b0af1c2e8d726f91cde9d2684b6732772bb20a23b938e3e259b0e3f1964f4" in text and 'MODEL_DTYPE = "float32"' in text
    assert "REQUIRED_DISTINCT_JOBS = 2" in text
    config = cell("# 04-0.")
    for line in ('SELECTED_MODES = "ALL_SEQUENTIAL"', 'LIVE_MODE = "NONE"', "RETRY_FAILED = False", "DIAGNOSTIC_SERVER_REPRODUCTION = False",
                 "REPRODUCE_FP16_REFUSAL = False", "ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = True"):
        assert line in config, line
    sdk = cell("# 04-3b.")
    assert re.search(r'STOKASTISK_REV = "[0-9a-f]{40}"', sdk) and len(re.findall(r'"[0-9a-f]{64}"', sdk)) == 2
    assert "PATCHED_MEMBER_SHA256" in sdk and "fetch_pinned" in sdk and '"pip", "install"' not in sdk      # build 7 is installed once, by 04-3
    assert not re.search(r"hf_[A-Za-z0-9]{20,}|efb1\.[A-Za-z0-9_-]{16,}", text)
    low = text.lower()
    for bad in ("quantization=", "--quantization", "gptq", "awq", "bitsandbytes", "venv", "conda ", "uv pip", "flashattention", "pip install vllm", "nvidia-smi -pl"):
        assert bad not in low, bad
    assert not re.search(r"^\s*(import|from) (torch|vllm)\b", text, re.M), "the kernel never initialises CUDA"


def test_notebook_cells_are_in_the_required_order():
    text = "\n".join(code_cells())
    order = ["# 04-0.", "# 04-1.", "# 04-2b.", "WHEEL_SHA256 =", "# 04-3b.", "# 04-4.", "# 04-5.", "# 04-5b.", "# 04-6.", "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.", "# 04-10.",
             "# 04-11.", "# 04-12.", "# 04-13.", "# 04-14.", "# 04-15.", "# 04-16."]
    at = [text.index(s) for s in order]
    assert at == sorted(at)
    gate = cell("# 04-10.")
    assert "UnsupportedParallelismError" in gate and "ServerProcess" not in gate and "child(" not in gate


def test_connector_pin_contains_the_modules_the_notebook_imports():
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True)      # noqa: E731
    if git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        pytest.skip("needs a full git checkout (CI: fetch-depth 0)")
    rev = re.search(r'CONNECTOR_REV = "([0-9a-f]{40})"', "\n".join(code_cells())).group(1)
    assert git("merge-base", "--is-ancestor", rev, "HEAD").returncode == 0, f"pinned connector {rev[:12]} is not in this branch's history"
    for name in ("sse", "gemma", "parallel", "rankprobe", "ncclcheck", "bench", "evidencepack", "experiment", "live", "jobs"):
        pinned = git("show", f"{rev}:connector/enigma_connector/{name}.py")
        assert pinned.returncode == 0, f"pin lacks {name}.py"
        assert pinned.stdout == (ROOT / "connector" / "enigma_connector" / f"{name}.py").read_text(), f"{name}.py differs from the pinned revision: re-pin"


# ------------------------------------------------------------------------------------------------------ dry run
class Stop(Exception):
    pass


def fake_rank(pp, tp, m, uuid):
    full = {"model.layers.0.q": 100, "model.layers.1.q": 100}
    if m.pp > 1:
        params, layers = {f"model.layers.{pp}.q": 100}, [pp]
    else:
        params, layers = ({k: v // m.tp for k, v in full.items()}, [0, 1])
    return {"pp_rank": pp, "tp_rank": tp, "tp_world": m.tp, "pp_world": m.pp, "world_size": m.world_size, "gpu_uuid": uuid, "layers": layers,
            "layer_calls": {str(x): 3 for x in layers}, "params": params, "param_dtypes": {"float32": 200}, "param_bytes": 800}


def vllm_log(m):
    """The shape vLLM 0.25.1 really logs: an assignment line for rank 0 only; other ranks appear as init line plus process name."""
    kind = "PP" if m.pp > 1 else "TP"
    lines = [f"(Worker pid={1000 + r}) INFO x [parallel_state.py:1607] world_size={m.world_size} rank={r} local_rank={r} distributed_init_method=tcp://127.0.0.1:1 backend=nccl"
             for r in range(m.world_size)]
    lines.append(f"(Worker pid=1000) INFO x rank 0 in world size {m.world_size} is assigned as DP rank 0, PP rank 0, PCP rank 0, TP rank 0, EP rank N/A")
    if m.world_size > 1:
        lines += [f"(Worker_{kind}{r} pid={1000 + r}) INFO x Loading model from scratch..." for r in range(m.world_size)]
    return lines


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    events: list[str] = []
    broken: set[str] = set()
    shmem: set[str] = set()

    class Server:
        def __init__(self, model, cfg, *, log_path, cuda_visible_devices, **kw):
            self.cfg, self.log_path, self.base_url = cfg, log_path, "http://127.0.0.1:8000"
            self.key = Path(log_path).parent.name
            self.shutdown_report, self._proc, self._pgid = {}, None, None

        def start(self):
            events.append(f"start {self.key}")
            m = parallel.MODES[self.key.removeprefix("live-")]
            lines = vllm_log(m)
            if self.key in broken:
                lines.append("triton.runtime.errors.OutOfResources: out of resource: shared memory, Required: 81920, Hardware limit: 65536")
                lines.append("RuntimeError: Engine core initialization failed.")
            Path(self.log_path).write_text("\n".join(lines))
            self._proc, self._pgid = types.SimpleNamespace(poll=lambda: None, pid=4242), 4242

        def wait_ready(self, timeout):
            if self.key in broken:
                raise RuntimeError("server process exited before it was ready")

        def stop(self, grace=30.0):
            events.append(f"stop {self.key}")
            self._proc, self.shutdown_report = None, {"group_gone": True}
            return 0

        @property
        def running(self):
            return self._proc is not None

        def log_tail(self, n):
            return ""

        def health(self):
            return True

    class Unsupported(Exception):
        pass

    def config(tensor_parallel_size=1, pipeline_parallel_size=1, **kw):
        if tensor_parallel_size * pipeline_parallel_size > 2:
            raise Unsupported("TP=2 x PP=2 needs 4 GPUs; the target has 2")
        return types.SimpleNamespace(tp=tensor_parallel_size, pp=pipeline_parallel_size)

    metrics = iter(range(0, 10_000, 7))
    serving = types.SimpleNamespace(fetch_metrics=lambda url: {"vllm:generation_tokens_total{}": float(next(metrics))})
    stok = types.ModuleType("stokastisk")
    stok.StokastiskConfig, stok.serving = config, serving
    for name, mod in {"stokastisk": stok, "stokastisk.serving": types.SimpleNamespace(ServerProcess=Server),
                      "stokastisk.errors": types.SimpleNamespace(UnsupportedParallelismError=Unsupported)}.items():
        monkeypatch.setitem(sys.modules, name, mod)

    signature = inspect.signature(parallel.run_isolated)

    def run_isolated(*args, **kwargs):
        bound = signature.bind(*args, **kwargs).arguments
        cmd, env, log = bound["cmd"], bound["env"], bound["log_path"]
        out = cmd[cmd.index("--out") + 1]
        tp, pp = int(cmd[cmd.index("--tp") + 1]), int(cmd[cmd.index("--pp") + 1])
        m = next(x for x in parallel.MODES.values() if (x.tp, x.pp) == (tp, pp))
        events.append(f"probe {m.key} on {env['CUDA_VISIBLE_DEVICES']}")
        assert "HF_TOKEN" not in env and "ENIGMA_RUNTIME_TOKEN" not in env
        if m.key in shmem:
            Path(out).write_text(json.dumps({"ok": False, "error_type": "OutOfResources",
                                             "error": "out of resource: shared memory, Required: 81920, Hardware limit: 65536"}))
            Path(log).write_text("Engine core initialization failed\n")
            return {"returncode": 1, "signal": None, "timed_out": False, "pgid": 1, "log": log}
        ranks = [fake_rank(p, t, m, f"GPU-{p * m.tp + t}") for p in range(m.pp) for t in range(m.tp)]
        Path(out).write_text(json.dumps({"ok": True, "effective": {"tp": tp, "pp": pp, "world_size": m.world_size, "dtype": "float32", "quantization": None,
                                                                   "attention_backend": "TRITON_ATTN"}, "generation": {"text": "ok", "output_tokens": 9}, "ranks": ranks}))
        Path(log).write_text("NCCL INFO Channel 00 via SHM/direct/direct\n")
        return {"returncode": 0, "signal": None, "timed_out": False, "pgid": 1, "log": log}

    held: list[str] = []
    monkeypatch.setattr(parallel, "gpu_processes", lambda *a, **k: [(1000, "GPU-0"), (1001, "GPU-1")])
    monkeypatch.setattr(parallel, "run_isolated", run_isolated)
    monkeypatch.setattr(bench, "wait_released", lambda *a, **k: list(held))
    monkeypatch.setattr(bench, "timed_request", lambda *a, **k: {"text_chars": 12, "completion_tokens": 5})
    monkeypatch.setattr(bench, "run_benchmark", lambda *a, **k: {"sequential": {n: {"n": 8, "p50": 0.1} for n in ("ttft_s", "e2e_s", "output_tokens_per_s")},
                                                                  "concurrent": {"aggregate_output_tokens_per_s": 40.0}})
    monkeypatch.setattr(bench, "GpuSampler", lambda *a, **k: types.SimpleNamespace(start=lambda: types.SimpleNamespace(stop=lambda: {})))
    monkeypatch.setattr("time.sleep", lambda s: None)

    attempt = tmp_path / "attempt"
    attempt.mkdir()
    ns: dict = {"__name__": "nb04", "ATTEMPT": "a", "ATTEMPT_DIR": str(attempt), "NOTEBOOK": "04", "RESULTS": {}, "DiagnosticStop": Stop,
                "json": json, "os": __import__("os"), "sys": sys, "time": __import__("time"), "re": re, "subprocess": subprocess,
                "pathlib": __import__("pathlib"), "parallel": parallel, "experiment": experiment,
                "SDK": {"artifact": "build7", "sha256": "s" * 64, "patch_sha256": "p" * 64}, "CONNECTOR_REV": "c" * 40, "RETRY_FAILED": False,
                "DIAGNOSTIC_SERVER_REPRODUCTION": False, "bench": bench, "gemma": gemma,
                "redact": evidencepack.redact, "oom_kill_count": lambda: 0, "gpu_query": lambda: {},
                "GPUS": [["0", "GPU-0"], ["1", "GPU-1"]], "BASELINE_MIB": {0: 0.0, 1: 0.0}, "SDK_MAX_WORLD": 2, "NUM_LAYERS": 2,
                "MODEL_DIR": str(tmp_path), "MODEL_ID": gemma.REPO_ID, "MODEL_DTYPE": "float32", "MAX_MODEL_LEN": 2048, "GPU_MEMORY_UTILIZATION": 0.65,
                "MAX_NUM_SEQS": 8, "PORT": 8000, "BENCH_MAX_TOKENS": 8, "BENCH_ROUNDS": 1, "BENCH_CONCURRENCY": 2, "SELECTED_MODES": "ALL_SEQUENTIAL",
                "LIVE_MODE": "NONE", "NCCL_ENV": {}, "export_evidence": lambda: "basic"}

    def mark(name, **fields):
        pass

    def record(step, status, reason, **evidence):
        ns["RESULTS"][step] = {"status": status, "reason": reason, "attempt": "a", **evidence}
        mark("record", step=step, status=status, reason=reason, **evidence)

    def verdict(step, status, reason, **evidence):
        record(step, status, reason, **evidence)
        if status != "PASS":
            raise Stop(f"{step} {status}: {reason}")

    ns.update(mark=mark, record=record, verdict=verdict, require=lambda *s: None)
    record("kernel_gpu", "PASS", "fake")
    # the child helpers live in the 04-5 cell, after its static checks
    compat = cell("# 04-5.")
    helpers = compat[compat.index("CHILD_ENV = {"):compat.index("# --- end of helpers ---")]
    monkeypatch.setenv("HF_TOKEN", "hf_" + "z" * 34)
    ns["sys"].modules.setdefault("enigma_connector", sys.modules["enigma_connector"])
    exec(helpers, ns)
    ns.update(events=events, broken=broken, shmem=shmem, held=held, tmp=tmp_path)
    return ns


def run(ns, *prefixes):
    for p in prefixes:
        exec(cell(p), ns)


def test_all_sequential_isolates_modes_and_blocks_the_combined_one(kernel):
    ns = kernel
    run(ns, "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.", "# 04-10.", "# 04-11.")
    r = ns["RESULTS"]
    assert [r[k]["status"] for k in ("TP1", "TP2", "PP2")] == ["PASS"] * 3, r
    assert r["TP2_PP2"]["status"] == "BLOCKED_INSUFFICIENT_GPUS" and "UnsupportedParallelismError" in r["TP2_PP2"]["reason"]
    assert ns["events"] == ["probe TP1 on 0", "start TP1", "stop TP1", "probe TP2 on 0,1", "start TP2", "stop TP2", "probe PP2 on 0,1", "start PP2", "stop PP2"]
    assert "TP2 |" in (Path(ns["ATTEMPT_DIR"]) / "benchmark-table.txt").read_text()


def test_one_failed_mode_does_not_fail_or_pass_the_others_and_evidence_still_exports(kernel, monkeypatch, capsys):
    ns = kernel
    ns["broken"].add("TP2")
    run(ns, "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.")
    r = ns["RESULTS"]
    assert (r["TP1"]["status"], r["TP2"]["status"], r["PP2"]["status"]) == ("PASS", "FAIL", "PASS")
    assert ns["events"].index("stop TP2") < ns["events"].index("probe PP2 on 0,1")
    real = evidencepack.build
    monkeypatch.setattr(evidencepack, "build", lambda d, z, s: real(d, ns["tmp"] / "e.zip", s))
    run(ns, "# 04-15.")
    with zipfile.ZipFile(ns["tmp"] / "e.zip") as z:
        m = json.loads(z.read("summary.json"))["matrix"]
    assert m["TP2"]["overall"] == "FAIL" and m["TP2"]["benchmark"] == "NOT_TESTED" and m["PP2"]["overall"] == "PASS"
    assert m["live"]["playground"] == "PLAYGROUND_NOT_TESTED" and evidencepack.verify(ns["tmp"] / "e.zip") == []


def test_tp2_alone_probes_the_tp1_reference_first(kernel):
    ns = kernel
    ns["SELECTED_MODES"] = "TP2"
    run(ns, "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.")
    assert ns["events"][:2] == ["probe TP1 on 0", "probe TP2 on 0,1"] and ns["RESULTS"]["TP2"]["status"] == "PASS"
    assert ns["RESULTS"]["TP1"]["status"] == ns["RESULTS"]["PP2"]["status"] == "NOT_TESTED"


def test_serving_fails_when_a_worker_is_not_on_its_assigned_gpu(kernel, monkeypatch):
    monkeypatch.setattr(parallel, "gpu_processes", lambda *a, **k: [(1000, "GPU-0"), (1001, "GPU-0")])
    run(kernel, "# 04-7a.", "# 04-9.")
    r = kernel["RESULTS"]
    assert r["PP2.serving"]["status"] == "FAIL" and "assigned GPU" in r["PP2.serving"]["reason"] and r["PP2.shutdown"]["status"] == "PASS"


def test_unreleased_resources_stop_the_whole_run(kernel):
    ns = kernel
    ns["held"].append("GPU 0 memory 5000 MiB")
    run(ns, "# 04-7a.")
    with pytest.raises(Stop, match="not released"):
        run(ns, "# 04-7.")
    assert not any(e.startswith("start") for e in ns["events"])


def test_one_gpu_blocks_multi_gpu_modes_without_starting_anything(kernel):
    ns = kernel
    ns["GPUS"] = [["0", "GPU-0"]]
    run(ns, "# 04-7a.", "# 04-8.", "# 04-9.")
    assert ns["RESULTS"]["TP2"]["status"] == ns["RESULTS"]["PP2"]["status"] == "BLOCKED_INSUFFICIENT_GPUS" and ns["events"] == []


def test_a_failed_server_start_keeps_the_engine_cause_and_a_released_crash_is_not_a_cleanup_failure(kernel):
    ns = kernel
    ns["broken"].add("TP1")
    run(ns, "# 04-7a.", "# 04-7.")
    r = ns["RESULTS"]
    assert r["TP1.serving"]["status"] == "FAIL" and r["TP1.serving"]["reason"].startswith("KERNEL_SHARED_MEMORY: ") and "Required: 81920" in r["TP1.serving"]["reason"]
    assert r["TP1.shutdown"]["status"] == "PASS" and r["TP1"]["status"] == "FAIL"


def test_a_deterministic_failure_is_not_repeated_blocks_tp2_and_leaves_pp2_independent(kernel):
    ns = kernel
    ns["shmem"].add("TP1")
    run(ns, "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.")
    r = ns["RESULTS"]
    assert r["TP1"]["status"] == "FAIL" and "81920" in r["TP1.offline_distributed"]["reason"]
    assert r["TP1.serving"]["status"] == "BLOCKED_BY_PREREQUISITE" and r["TP2"]["status"] == "BLOCKED_BY_PREREQUISITE" and r["PP2"]["status"] == "PASS"
    assert ns["events"] == ["probe TP1 on 0", "probe PP2 on 0,1", "start PP2", "stop PP2"]
    ns["events"].clear()
    run(ns, "# 04-7.")                                                                   # identical configuration: remembered, not re-run
    assert ns["events"] == [] and ns["RESULTS"]["TP1.offline_distributed"]["status"] == "BLOCKED_BY_PREREQUISITE"
    ns["RETRY_FAILED"] = True
    ns["shmem"].clear()
    run(ns, "# 04-7.")
    assert ns["events"][0] == "probe TP1 on 0" and ns["RESULTS"]["TP1"]["status"] == "PASS"
    logs = sorted(p.name for p in Path(ns["ATTEMPT_DIR"]).glob("TP1-offline*.log"))
    assert logs == ["TP1-offline-2.log", "TP1-offline.log"], logs                        # repeated executions keep separate evidence


def test_a_different_artifact_does_not_inherit_a_remembered_failure(kernel):
    ns = kernel
    ns["shmem"].add("TP1")
    run(ns, "# 04-7a.", "# 04-7.")
    ns["events"].clear()
    ns["shmem"].clear()
    ns["SDK"] = {"artifact": "build7", "sha256": "t" * 64, "patch_sha256": None}
    run(ns, "# 04-7.")
    assert ns["events"][0] == "probe TP1 on 0" and ns["RESULTS"]["TP1"]["status"] == "PASS"


def test_without_a_passing_kernel_check_no_mode_starts(kernel):
    ns = kernel
    ns["record"]("kernel_gpu", "FAIL", "global prefill")
    run(ns, "# 04-7a.", "# 04-7.", "# 04-9.")
    assert ns["events"] == [] and ns["RESULTS"]["TP1"]["status"] == ns["RESULTS"]["PP2"]["status"] == "BLOCKED_BY_PREREQUISITE"


def test_the_live_gate_needs_this_sessions_offline_serving_and_shutdown_proof(kernel):
    ok = {f"TP2.{x}": {"status": "PASS", "attempt": "a"} for x in experiment.LIVE_LAYERS}
    assert experiment.live_gate("TP2", ok, "a", model_verified=True) == []
    assert experiment.live_gate("TP2", ok, "other", model_verified=True)                  # an earlier attempt's PASS authorises nothing
    assert experiment.live_gate("TP2", ok, "a", model_verified=False) == ["model provenance is not verified"]
    assert experiment.live_gate("PP2", ok, "a", model_verified=True) == [f"PP2.{x} is NOT_TESTED" for x in experiment.LIVE_LAYERS]
    live = cell("# 04-12.")
    assert live.index("experiment.live_gate(") < live.index("start_server(M_LIVE")


@pytest.mark.parametrize("report, held, status", [
    ({"action": "none"}, [], "PASS"),
    ({"action": "package_stop", "exit_code": 0, "report": {"group_gone": True}}, [], "PASS"),
    ({"action": "package_stop", "exit_code": -9, "report": {"group_gone": True, "forced": True}}, [], "PASS"),
    ({"action": "package_stop", "exit_code": 0, "report": {"group_gone": False}}, [], "FAIL"),
    ({"action": "leader_already_exited", "exit_code": 1, "orphans": {"signalled": 0, "refused": 0}, "remaining": 0}, [], "PASS"),
    ({"action": "leader_already_exited", "exit_code": 1, "orphans": {"signalled": 2, "refused": 0}, "remaining": 0}, [], "PASS"),
    ({"action": "leader_already_exited", "exit_code": 1, "orphans": {"signalled": 0, "refused": 1}, "remaining": 1}, [], "FAIL"),
    ({"action": "leader_already_exited", "exit_code": 1, "orphans": {"refused": 0}, "remaining": 0}, ["GPU 0 memory 5000 MiB, baseline 0 MiB"], "FAIL"),
    ({"action": "leader_already_exited", "exit_code": 1, "orphans": {"refused": 0}, "remaining": 0}, ["port 8000 is still bound"], "FAIL"),
])
def test_release_verdict(report, held, status):
    v = experiment.release_verdict(report, held)
    assert v["status"] == status and v["gpu_memory_released"] == (not any(h.startswith("GPU") for h in held))
    assert v["port_released"] == (not any(h.startswith("port") for h in held)) and v["engine_exit_code"] == report.get("exit_code")


def test_the_child_runner_times_out_kills_only_its_group_and_appends_its_log(tmp_path):
    import os
    rep = parallel.run_isolated(cmd=[sys.executable, "-c", "import time; time.sleep(60)"], env=dict(os.environ), log_path=str(tmp_path / "l.log"), timeout_s=0.5)
    assert rep["timed_out"] and rep["signal"] == "SIGKILL"
    with pytest.raises(ProcessLookupError):
        os.killpg(rep["pgid"], 0)


def test_root_cause_attempt_key_kernel_report_and_pinned_fetch(tmp_path, monkeypatch):
    c = experiment.root_cause("x\nRuntimeError: Engine core initialization failed", "triton...OutOfResources: out of resource: shared memory, Required: 81920, Hardware limit: 65536\n")
    assert c["category"] == "KERNEL_SHARED_MEMORY" and "81920" in c["message"]
    assert experiment.root_cause("TimeoutError", "CUDA out of memory") is None            # not remembered: may be retried
    with pytest.raises(ValueError):
        experiment.attempt_key(sdk_sha256="a")
    good = {"mode": "gpu", "device": {"shared_memory_limit": 65536}, "cases": [{"case": "c", "status": "PASS", "kernels": [{"shared_bytes": 49152}]}]}
    assert experiment.kernel_check_problems(good) == []
    for bad in ({}, {"mode": "interpret", "cases": good["cases"]}, {**good, "cases": [{"case": "c", "status": "ERROR", "error": "OutOfResources"}]},
                {**good, "cases": [{"case": "c", "status": "PASS", "kernels": [{"shared_bytes": None}]}]}):
        assert experiment.kernel_check_problems(bad), bad
    import hashlib
    import io
    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout: io.BytesIO(b"print(1)\n"))
    with pytest.raises(ValueError, match="not the pinned file"):
        experiment.fetch_pinned("https://example.invalid/x.py", "0" * 64, tmp_path / "x.py")
    assert not (tmp_path / "x.py").exists()
    experiment.fetch_pinned("https://example.invalid/x.py", hashlib.sha256(b"print(1)\n").hexdigest(), tmp_path / "x.py")
    with pytest.raises(ValueError, match="https only"):
        experiment.fetch_pinned("file:///etc/hostname", "0" * 64, tmp_path / "y")


def test_nccl_preflight_must_cover_exactly_the_topology_gpus():
    from enigma_connector import ncclcheck
    ranks = [{"rank": i, "gpu_uuid": u, "backend": "nccl"} for i, u in enumerate(("aaa", "bbb"))]
    good = {"ok": True, "world_size": 2, "ranks": ranks}
    assert ncclcheck.problems(good, ["GPU-aaa", "GPU-bbb"], returncode=0, timed_out=False) == []
    assert ncclcheck.problems(good, ["GPU-aaa", "GPU-ccc"], returncode=0, timed_out=False)
    assert ncclcheck.problems(good, ["GPU-aaa", "GPU-bbb"], returncode=0, timed_out=True)
    assert ncclcheck.problems({**good, "ranks": [{**r, "backend": "gloo"} for r in ranks]}, ["GPU-aaa", "GPU-bbb"], returncode=0, timed_out=False)


def test_the_emergency_export_runs_alone_and_scrubs(tmp_path, capsys):
    root = tmp_path / "enigma-diag-attempts"
    d = root / "04_x" / "att"
    d.mkdir(parents=True)
    (d / "markers.jsonl").write_text("token hf_" + "a" * 34 + " end\n")
    (d / "big.whl").write_bytes(b"x" * 10)
    src = cell("# 04-16.")
    assert "enigma_connector" not in src and "os.environ" not in src
    exec(src.replace("/kaggle/working/enigma-diag-attempts", str(root)), {})
    z = next(root.glob("att-emergency-*.zip"))
    with zipfile.ZipFile(z) as f:
        assert sorted(f.namelist()) == ["MANIFEST.sha256.json", "markers.jsonl"] and b"hf_a" not in f.read("markers.jsonl")


def test_no_generated_notebook_passes_a_keyword_that_collides_with_a_helper_argument():
    """mark(name=...) and mark(gpus=..., **gpu_query()) are TypeErrors on Kaggle that fakes with *args never showed."""
    for path in sorted((ROOT / "docs" / "kaggle" / "diagnostics").glob("*.ipynb")):
        trees = [ast.parse("".join(c["source"])) for c in json.loads(path.read_text())["cells"] if c["cell_type"] == "code"]
        nodes = [n for t in trees for n in ast.walk(t)]
        signatures = {n.name: [a.arg for a in n.args.args] for n in nodes if isinstance(n, ast.FunctionDef) and n.name in ("mark", "verdict", "record", "rmark", "rcheck")}
        for n in nodes:
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) in signatures:
                names = {k.arg for k in n.keywords}
                assert not names & set(signatures[n.func.id][:len(n.args)]), (path.name, ast.unparse(n))
                spread = any(k.arg is None and ast.unparse(k.value) in ("g", "gpu_query()") for k in n.keywords)
                assert not (spread and "gpus" in names), (path.name, ast.unparse(n))
