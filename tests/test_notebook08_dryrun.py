"""Runs notebook 08's own cells on CPU with stand-ins for the GPU server, the live connector and Firestore.

This proves names, flow, matching, cleanup and export. It is NOT evidence about any GPU, Kaggle session or latency."""
from __future__ import annotations

import ast
import builtins
import csv
import json
import os
import pathlib
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from enigma_connector import latencyrun as lr

ROOT = pathlib.Path(__file__).resolve().parents[1]
NB = json.loads((ROOT / "docs" / "kaggle" / "diagnostics" / "08_enigma_stokastisk_low_latency.ipynb").read_text())
CODE = ["".join(c["source"]) for c in NB["cells"] if c["cell_type"] == "code"]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def cell(prefix: str) -> str:
    return next(c for c in CODE if c.startswith(prefix))


class World:
    """Fakes plus the notebook's globals. ``jobs_per_profile`` is how many prompts the 'user' sends."""

    def __init__(self, tmp_path, monkeypatch, jobs_per_profile=5, fail_start=False):
        self.events, self.docs, self.results, self.tmp = [], {}, {}, tmp_path
        world = self

        class Server:
            base_url, _proc = "http://127.0.0.1:8000", None

            def __init__(self, model, config=None, **kw):
                self.log_path = kw["log_path"]

            def start_and_wait(self, timeout):
                if fail_start:
                    raise RuntimeError("engine did not start")
                self._proc = object()
                world.events.append("server_start")

            def log_tail(self, n):
                return "log"

        class Live:
            def __init__(self, workdir, **kw):
                assert kw["token_getter"]() == "t" and "evidence" not in str(workdir)
                self.running = False

            def start_verified(self, session_s, expected, heartbeats):
                self.profile, self.running = os.environ["ENIGMA_PROFILE"], True
                world.events.append(f"connector_start:{self.profile}")
                self.ids = []
                for i in range(jobs_per_profile):
                    job = f"{self.profile}-job-{i}"
                    world.docs[job] = world.document(self.profile, lr.PROMPTS[i])
                    self.ids.append(job)

            def job_evidence(self):
                return [{"job_id": j, "claimed": True, "completion_committed": True} for j in self.ids]

            def stop(self):
                if self.running:
                    world.events.append(f"connector_stop:{self.profile}")
                self.running = False
                return {"returncode": 0, "run_closed": True}

        def safe_stop(server):
            if server._proc is None:
                return {"action": "none", "reason": "not started"}
            server._proc = None
            world.events.append("server_stop")
            return {"action": "package_stop", "report": {"group_gone": True}}

        serving = types.SimpleNamespace(stream_chat=lambda *a, **k: iter(["a", "b", "c"]))
        for name, module in {"stokastisk": types.SimpleNamespace(StokastiskConfig=lambda **k: k, serving=serving),
                             "stokastisk.config": types.SimpleNamespace(NCCL_ENV_NO_P2P={}),
                             "stokastisk.serving": types.SimpleNamespace(ServerProcess=Server)}.items():
            monkeypatch.setitem(sys.modules, name, module)
        import enigma_connector.live
        import enigma_connector.serverctl
        monkeypatch.setattr(enigma_connector.live, "LiveConnector", Live)
        monkeypatch.setattr(enigma_connector.serverctl, "safe_stop", safe_stop)
        monkeypatch.setattr(enigma_connector.serverctl, "prepare_loopback_env", lambda: {})
        clock = [0.0]

        def monotonic():
            clock[0] += 1.0                       # every look at the clock takes a second: waits time out without sleeping
            return clock[0]

        def record(step, status, reason, **kw):
            self.results[step] = status

        def verdict(step, status, reason, **kw):
            record(step, status, reason)
            assert status == "PASS", f"{step}: {reason}"

        self.g = {"os": os, "json": json, "pathlib": pathlib, "re": __import__("re"), "time": types.SimpleNamespace(monotonic=monotonic, sleep=lambda s: None),
                  "ATTEMPT": "a1", "ATTEMPT_DIR": str(tmp_path), "CONNECTOR_REV": "0" * 40, "WHEEL_SHA256": "x" * 64,
                  "SCOPE": {"workspace_id": "ws-secret", "project_id": "pj-secret", "runtime_id": "rt-secret"}, "require": lambda *a: None,
                  "mark": lambda name, **k: self.events.append(name), "gpu_query": lambda: {}, "verdict": verdict, "record": record,
                  "redact": lambda s: s, "RESULTS": {}, "export_evidence": lambda: self.events.append("export") or "zip", "get_runtime_token": lambda: ("t", {}),
                  "api": types.SimpleNamespace(base="workspaces/w", s=types.SimpleNamespace(
                      get=lambda path: self.docs[path.split("/")[-1]], now=lambda: T0))}
        (tmp_path / "markers.jsonl").write_text('{"workspace": "ws-secret", "runtime": "rt-secret"}\n')
        for key in ("ENIGMA_PROFILE", "ENIGMA_TIMING", "ENIGMA_INTERACTIVE_MINUTES"):
            monkeypatch.delenv(key, raising=False)

    @staticmethod
    def document(profile, prompt):
        return {"status": "succeeded", "attempt": 1, "createdAt": T0 + timedelta(seconds=5), "claimedAt": T0 + timedelta(seconds=5.3),
                "firstTokenAt": T0 + timedelta(seconds=5.6), "finishedAt": T0 + timedelta(seconds=7),
                "request": {"messages": [{"role": "user", "content": prompt}], "maxTokens": 256, "temperature": 0.2},
                "result": {"ttft_ms": 50, "timing": {"profile": profile, "flush_interval_ms": lr.EXPECTED_FLUSH_MS[profile], "connector_version": "0.1.0"}}}

    def run(self, *prefixes):
        for p in prefixes:
            exec(compile(cell(p), p, "exec"), self.g)

    def start(self, **config):
        self.run("# 08-0.")
        self.g.update(MODE="quick", PROMPTS_PER_PROFILE=5, WAIT_MINUTES=1, **config)
        self.run("# 08-3b.")


ALL = ("# 08-4.", "# 08-5.", "# 08-5a.", "# 08-5b.", "# 08-6.", "# 08-7.", "# 08-8.", "# 08-9.")


def test_defaults_require_an_explicit_downgrade_acknowledgement_and_one_model():
    config = {}
    exec(cell("# 08-0."), config)
    assert config["ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE"] is False and config["PRESET"] == "qwen2.5-0.5b" and config["PROMPTS_PER_PROFILE"] == 20
    install = cell("require(\"environment\")")
    assert not any(x.startswith("ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE =") for x in install.splitlines()) and "not ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE" in install


def test_full_flow_pairs_both_profiles_with_one_server_and_exports_without_text_or_ids(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    w.run(*ALL)
    assert w.results == {"direct_baseline": "PASS", "paired_run": "PASS", "server_shutdown": "PASS", "browser_evidence": "NOT_VERIFIED"}
    assert [e for e in w.events if e.split(":")[0] in ("server_start", "server_stop", "connector_start", "connector_stop")] == ["server_start", "connector_start:conservative", "connector_stop:conservative",
                                                                    "connector_start:interactive", "connector_stop:interactive", "server_stop"]
    assert "ENIGMA_PROFILE" not in os.environ
    rows = list(csv.DictReader(open(tmp_path / "latency-jobs.csv")))
    assert len(rows) == 10 and all(r["direct_ttft_ms"] for r in rows)
    everything = "".join(p.read_text() for p in tmp_path.iterdir())
    assert lr.PROMPTS[0] not in everything and "ws-secret" not in everything and "interactive-job-0" not in everything

    export = {"schema": "enigma-latency-export", "schema_version": 1, "samples": [
        {"job": lr.pseudonym(f"{p}-job-{i}"), "status": "succeeded", "values": {"ttft": 700}, "update_gaps_ms": [250]}
        for p in ("conservative", "interactive") for i in range(5)]}
    w.g["BROWSER_EXPORT_JSON"] = json.dumps(export)
    w.run("# 08-8.")
    assert w.results["browser_evidence"] == "PASS"
    assert json.loads((tmp_path / "latency-browser.json").read_text())["interactive"]["browser_ttft_ms"]["p50"] == 700


def test_too_few_prompts_time_out_as_inconclusive_and_still_close_the_runs(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, jobs_per_profile=2)
    w.start()
    w.run(*ALL)
    assert w.results["paired_run"] == "INCONCLUSIVE" and w.results["server_shutdown"] == "PASS"
    assert w.g["SESSIONS"]["interactive"] == {"run_closed": True, "returncode": 0, "counted": 2}


def test_a_server_that_fails_to_start_exports_partial_evidence_and_keeps_the_original_error(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, fail_start=True)
    w.start()
    with pytest.raises(RuntimeError, match="engine did not start"):
        w.run("# 08-4.")
    assert "stage_failed" in w.events and "export" in w.events and "server_stop" not in w.events
    w.run("# 08-7.")                                                              # running shutdown afterwards is harmless
    assert w.results["server_shutdown"] == "PASS"


def test_an_interrupt_while_waiting_stops_the_connector_and_the_server(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    w.run("# 08-4.", "# 08-5.")

    def interrupted(path):
        raise KeyboardInterrupt

    w.g["api"].s.get = interrupted
    with pytest.raises(KeyboardInterrupt):
        w.run("# 08-5a.")
    assert "connector_stop:conservative" in w.events and "server_stop" in w.events and "export" in w.events
    assert "ENIGMA_PROFILE" not in os.environ


def test_every_name_a_cell_reads_is_defined_somewhere_in_the_notebook():
    defined, loads = set(dir(builtins)) | {"__file__", "__name__", "get_ipython"}, set()
    for src in CODE:
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Name):
                (loads if isinstance(n.ctx, ast.Load) else defined).add(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                defined.add(n.name)
            elif isinstance(n, ast.arg):
                defined.add(n.arg)
            elif isinstance(n, ast.alias):
                defined.add((n.asname or n.name).split(".")[0])
            elif isinstance(n, ast.ExceptHandler) and n.name:
                defined.add(n.name)
    assert loads - defined == set()
