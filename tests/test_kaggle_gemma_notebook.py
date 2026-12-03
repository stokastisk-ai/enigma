"""Notebook 04: structure and a CPU DRY RUN of its orchestration cells against fakes (no GPU, no vLLM, no network, no Kaggle).

The dry run proves control flow only - gating, per-mode isolation, shutdown ordering, verdict separation and evidence export. It is not
evidence that Gemma runs anywhere."""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

from enigma_connector import bench, evidencepack, gemma, parallel

ROOT = Path(__file__).resolve().parents[1]
NB = ROOT / "docs" / "kaggle" / "diagnostics" / "04_enigma_stokastisk_build5_gemma3_1b_parallel_firebase.ipynb"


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
    assert "fe80d7c36fa78cf8a26feb1e00bb5f1f006ca45a027450353603976320ae0b3e" in text and 'MODEL_DTYPE = "float32"' in text
    assert "REQUIRED_DISTINCT_JOBS = 2" in text and 'SELECTED_MODES = "ALL_SEQUENTIAL"' in text
    assert not re.search(r"hf_[A-Za-z0-9]{20,}|efb1\.[A-Za-z0-9_-]{16,}", text)
    low = text.lower()
    for bad in ("quantization=", "--quantization", "gptq", "awq", "bitsandbytes", "venv", "conda ", "uv pip", "flashattention", "pip install vllm", "nvidia-smi -pl"):
        assert bad not in low, bad
    assert not re.search(r"^\s*(import|from) (torch|vllm)\b", text, re.M), "the kernel never initialises CUDA"


def test_notebook_cells_are_in_the_required_order():
    text = "\n".join(code_cells())
    order = ["# 04-0.", "# 04-1.", "# 04-2b.", "WHEEL_SHA256 =", "# 04-4.", "# 04-5.", "# 04-6.", "# 04-7a.", "# 04-7.", "# 04-8.", "# 04-9.", "# 04-10.",
             "# 04-11.", "# 04-12.", "# 04-13.", "# 04-14.", "# 04-15."]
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
    for name in ("sse", "gemma", "parallel", "rankprobe", "ncclcheck", "bench", "evidencepack", "live", "jobs"):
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


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    events: list[str] = []
    broken: set[str] = set()

    class Server:
        def __init__(self, model, cfg, *, log_path, cuda_visible_devices, **kw):
            self.cfg, self.log_path, self.base_url = cfg, log_path, "http://127.0.0.1:8000"
            self.key = Path(log_path).parent.name
            self.shutdown_report, self._proc, self._pgid = {}, None, None

        def start(self):
            events.append(f"start {self.key}")
            m = parallel.MODES[self.key]
            lines = [f"rank {r} in world size {m.world_size} is assigned as DP rank 0, PP rank {r if m.pp > 1 else 0}, PCP rank 0, TP rank {r if m.tp > 1 else 0}"
                     for r in range(m.world_size)]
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

    def run_isolated(cmd, env, log, timeout):
        out = cmd[cmd.index("--out") + 1]
        tp, pp = int(cmd[cmd.index("--tp") + 1]), int(cmd[cmd.index("--pp") + 1])
        m = next(x for x in parallel.MODES.values() if (x.tp, x.pp) == (tp, pp))
        events.append(f"probe {m.key} on {env['CUDA_VISIBLE_DEVICES']}")
        assert "HF_TOKEN" not in env and "ENIGMA_RUNTIME_TOKEN" not in env
        ranks = [fake_rank(p, t, m, f"GPU-{p * m.tp + t}") for p in range(m.pp) for t in range(m.tp)]
        Path(out).write_text(json.dumps({"ok": True, "effective": {"tp": tp, "pp": pp, "world_size": m.world_size, "dtype": "float32", "quantization": None,
                                                                   "attention_backend": "TRITON_ATTN"}, "generation": {"text": "ok", "output_tokens": 9}, "ranks": ranks}))
        Path(log).write_text("NCCL INFO Channel 00 via SHM/direct/direct\n")
        return {"returncode": 0, "signal": None, "timed_out": False, "pgid": 1, "log": log}

    held: list[str] = []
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
                "pathlib": __import__("pathlib"), "parallel": parallel, "bench": bench, "gemma": gemma,
                "mark": lambda *a, **k: None, "redact": evidencepack.redact, "oom_kill_count": lambda: 0, "gpu_query": lambda: {},
                "GPUS": [["0", "GPU-0"], ["1", "GPU-1"]], "BASELINE_MIB": {0: 0.0, 1: 0.0}, "SDK_MAX_WORLD": 2, "NUM_LAYERS": 2,
                "MODEL_DIR": str(tmp_path), "MODEL_ID": gemma.REPO_ID, "MODEL_DTYPE": "float32", "MAX_MODEL_LEN": 2048, "GPU_MEMORY_UTILIZATION": 0.65,
                "MAX_NUM_SEQS": 8, "PORT": 8000, "BENCH_MAX_TOKENS": 8, "BENCH_ROUNDS": 1, "BENCH_CONCURRENCY": 2, "SELECTED_MODES": "ALL_SEQUENTIAL",
                "LIVE_MODE": "NONE", "NCCL_ENV": {}, "export_evidence": lambda: "basic"}

    def record(step, status, reason, **e):
        ns["RESULTS"][step] = {"status": status, "reason": reason}

    def verdict(step, status, reason, **e):
        record(step, status, reason)
        if status != "PASS":
            raise Stop(f"{step} {status}: {reason}")

    ns.update(record=record, verdict=verdict, require=lambda *s: None)
    # the child helpers live in the 04-5 cell, after its static checks
    compat = cell("# 04-5.")
    helpers = compat[compat.index("CHILD_ENV = {"):compat.index("_rep = child(")]
    monkeypatch.setenv("HF_TOKEN", "hf_" + "z" * 34)
    ns["sys"].modules.setdefault("enigma_connector", sys.modules["enigma_connector"])
    exec(helpers, ns)
    ns.update(events=events, broken=broken, held=held, tmp=tmp_path)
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
