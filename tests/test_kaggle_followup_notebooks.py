"""Notebooks 05-07: structure and a CPU dry run of their step cells against fakes (no GPU, no network). Nothing here is evidence that they pass on Kaggle."""
import ast
import json
import re
import types
from pathlib import Path

import pytest

from enigma_connector import bench, healthcheck, live as live_module, parallel
from test_kaggle_gemma_notebook import kernel as kernel, run as run  # noqa: F401 - the same fake Kaggle kernel as notebook 04

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "docs" / "kaggle" / "diagnostics"
N5, N6, N7 = ("05_stokastisk_candidate_qwen25_regression_t4", "06_enigma_stokastisk_candidate_tp1_live_health", "07_enigma_stokastisk_interactive_playground")


def cells(name):
    nb = json.loads((DIR / f"{name}.ipynb").read_text())
    assert all(c["outputs"] == [] and c["execution_count"] is None for c in nb["cells"] if c["cell_type"] == "code")
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def one(name, prefix):
    hits = [c for c in cells(name) if c.startswith(prefix)]
    assert len(hits) == 1, (name, prefix, len(hits))
    return hits[0]


@pytest.mark.parametrize("name", [N5, N6, N7])
def test_clean_pinned_and_free_of_secrets_and_mock_mode(name):
    text = "\n".join(cells(name))
    for src in cells(name):
        ast.parse(src)
    assert re.search(r'CONNECTOR_REV = "[0-9a-f]{40}"', text) and "__REV__" not in text and "__CONNECTOR_FETCH__" not in text
    assert "fe80d7c36fa78cf8a26feb1e00bb5f1f006ca45a027450353603976320ae0b3e" in text
    assert not re.search(r"hf_[A-Za-z0-9]{20,}|efb1\.[A-Za-z0-9_-]{16,}", text)
    assert 'mode="mock"' not in text and "ENIGMA_MODE\": \"mock" not in text
    assert not re.search(r"^\s*(import|from) (torch|vllm)\b", text, re.M)


def test_05_is_standalone_unattended_with_one_cell_per_layout():
    text = "\n".join(cells(N5))
    config = one(N5, "# 05-0.")
    assert len(re.findall(r'"[0-9a-f]{40}"', config)) == 3
    assert 'VALIDATION_MODE = "standalone"' in text and "LiveConnector" not in text and 'get_secret("HF_TOKEN")' not in text
    assert "revision=revision" in text and "token=False" in text
    order = ["# 05-5.", "# Step 1.", "# Step 2.", "# Step 3.", "# Step 4.", "# 05-6."]
    assert [text.index(x) for x in order] == sorted(text.index(x) for x in order)
    for n, mode in ((1, "TP1"), (2, "TP2"), (3, "PP2")):
        assert f'run_step("{mode}")' in one(N5, f"# Step {n}.")
    assert "NOT_TESTED" in one(N5, "# 05-6.")


@pytest.mark.parametrize("name", [N6, N7])
def test_each_layout_has_its_own_validate_and_serve_cell_and_nothing_to_edit(name):
    for n, mode in ((1, "TP1"), (2, "TP2"), (3, "PP2")):
        assert f'run_mode("{mode}")' in one(name, f"# Step {n}A.") and f'live_session("{mode}")' in one(name, f"# Step {n}B.")
    text = "\n".join(cells(name))
    assert "STOP_CONNECTOR_NOW" not in text and 'SELECTED_MODES = "ALL_SEQUENTIAL"' in one(name, "# 04-0.")
    assert f'NOTEBOOK = "{name}"' in cells(name)[0] and f'_root.glob("{name[:3]}*/*")' in one(name, "# 04-16.")
    assert text.index("healthcheck.watch(") < text.index("playground_window(key)\n    except")
    expected = "ACCEPT_MINUTES, REQUIRED_DISTINCT_JOBS, SERVE_MINUTES = " + ("15, 2, 0" if name == N6 else "0, 1, 30")
    assert expected in one(name, "# 04-0.")


class FakeLive:
    """Stands in for the supervised connector; records only what the notebook asked of it."""

    def __init__(self, workdir, *, tp, pp, assigned_gpus, **kw):
        self.key, self.proc, self.verdict = f"tp{tp}pp{pp}", None, FakeLive.next_verdict
        FakeLive.events.append(f"connector {self.key}")

    def start_verified(self, session_s, expected, on_step):
        for step in FakeLive.steps:
            on_step(step, "ok")
        if len(FakeLive.steps) < 4:
            raise live_module.LiveStartupError("telemetry", "no telemetry batch acknowledged", {})
        self.proc = object()
        return {"run_id": "run-" + self.key}

    def status(self):
        return {"jobs_claimed": 2, "jobs_accepted": 2, "jobs_failed": 0}

    def connector_state(self):
        return ("CONNECTOR_STOPPED" if self.proc is None else "CONNECTOR_HEALTHY"), "fake"

    def playground_verdict(self, n):
        if self.verdict == "interrupt":
            self.verdict = "PLAYGROUND_NOT_TESTED"
            raise KeyboardInterrupt
        return self.verdict, "fake"

    def stop(self, grace_s=20):
        FakeLive.events.append(f"connector stop {self.key}")
        self.proc = None
        return {"run_closed": True, "final": {"run_id": "r", "runtime_id": "t"}}

    def job_evidence(self):
        return []


@pytest.fixture
def stepped(kernel, monkeypatch):
    ns = kernel
    monkeypatch.setattr(live_module, "LiveConnector", FakeLive)
    monkeypatch.setattr(healthcheck, "watch", lambda *a, **k: {"problems": [], "watched_s": 30})
    FakeLive.events, FakeLive.next_verdict, FakeLive.steps = ns["events"], "PLAYGROUND_PASS", ("registration", "scope", "heartbeat", "telemetry")
    ns.update(api=types.SimpleNamespace(ws="w", project="p" * 36, rt="r" * 36), get_runtime_token=lambda: ("t", {}), ACCEPT_MINUTES=15,
              REQUIRED_DISTINCT_JOBS=2, SERVE_MINUTES=0)
    ns["record"]("model_access", "PASS", "fake")
    for prefix in ("# 04-7a.", "# 04-12."):
        exec(one(N6, prefix), ns)
    return ns


def step(ns, label):
    exec(one(N6, f"# Step {label}."), ns)


def test_all_three_layouts_validate_and_serve_in_one_session(stepped):
    ns = stepped
    for label in ("1A", "1B", "2A", "2B", "3A", "3B"):
        step(ns, label)
    assert [ns["LIVE_BY_MODE"][k]["overall"] for k in ("TP1", "TP2", "PP2")] == ["PASS"] * 3, ns["LIVE_BY_MODE"]
    e = ns["events"]
    assert e.index("start live-TP2") < e.index("connector tp2pp1") < e.index("connector stop tp2pp1") < e.index("stop live-TP2") < e.index("probe PP2 on 0,1")
    exec(one(N6, "# 04-14."), ns)
    assert e.count("stop live-PP2") == 1


def test_a_layout_that_was_not_validated_is_not_served(stepped):
    step(stepped, "3B")
    assert stepped["LIVE_BY_MODE"]["PP2"]["overall"] == "BLOCKED_BY_PREREQUISITE" and not stepped["events"]


@pytest.mark.parametrize("verdict, overall", [("PLAYGROUND_FAIL", "FAIL"), ("interrupt", "PLAYGROUND_NOT_TESTED")])
def test_a_failed_or_interrupted_window_still_shuts_down_and_never_passes(stepped, verdict, overall):
    step(stepped, "1A")
    FakeLive.next_verdict = verdict
    step(stepped, "1B")
    assert stepped["LIVE_BY_MODE"]["TP1"]["overall"] == overall and stepped["events"][-2:] == ["connector stop tp1pp1", "stop live-TP1"]


def test_a_connector_that_fails_to_start_fails_its_layout_only_and_releases_the_server(stepped):
    step(stepped, "1A")
    FakeLive.steps = ("registration",)
    step(stepped, "1B")
    assert stepped["LIVE_BY_MODE"]["TP1"]["overall"] == "FAIL" and stepped["events"][-1] == "stop live-TP1"
    FakeLive.steps = ("registration", "scope", "heartbeat", "telemetry")
    step(stepped, "3A")
    step(stepped, "3B")
    assert stepped["LIVE_BY_MODE"]["PP2"]["overall"] == "PASS"                            # nothing inherited from the failed TP1 start


def test_05_steps_judge_every_case_and_never_start_the_oversized_one(kernel, monkeypatch, tmp_path):
    ns = kernel
    import shutil
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda *a, **k: None
    monkeypatch.setitem(__import__("sys").modules, "huggingface_hub", hub)
    exec(one(N5, "# 05-0."), ns)
    started = []
    ns.update(shutil=shutil, require=lambda *s: None, run_case=lambda label, model_id, path, mode: (started.append(f"{label}.{mode}"), ns["record"](f"{label}.{mode}", "PASS", "fake")),
              NOTEBOOK=N5)
    for prefix in ("# 05-5.", "# Step 1.", "# Step 2.", "# Step 3.", "# Step 4."):
        exec(one(N5, prefix), ns)
    assert len(started) == 8 and "qwen25-coder-7b.TP1" not in started
    assert ns["RESULTS"]["qwen25-coder-7b.TP1"]["status"] == "BLOCKED_INSUFFICIENT_MEMORY"
    assert ns["RESULTS"]["TP2_PP2"]["status"] == "BLOCKED_INSUFFICIENT_GPUS"


@pytest.mark.parametrize("name", [N5, N6, N7])
def test_pin_contains_what_the_notebook_imports(name):
    import subprocess
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True)  # noqa: E731
    if git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        pytest.skip("needs a full git checkout")
    rev = re.search(r'CONNECTOR_REV = "([0-9a-f]{40})"', "\n".join(cells(name))).group(1)
    assert git("merge-base", "--is-ancestor", rev, "HEAD").returncode == 0
    for module in ("bench", "parallel", "serverctl", "experiment", "ncclcheck", "evidencepack", "healthcheck", "live", "gemma", "rankprobe", "firebase"):
        pinned = git("show", f"{rev}:connector/enigma_connector/{module}.py")
        assert pinned.returncode == 0 and pinned.stdout == (ROOT / f"connector/enigma_connector/{module}.py").read_text(), module
