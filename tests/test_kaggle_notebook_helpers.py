"""Executable tests of the code that is inlined into the Kaggle notebooks: connector checkout / import provenance, the evidence archive, and the
generated live-connector cells (run with stubs: no Kaggle, no GPU, no network; nothing here is inference evidence)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CELLS = ROOT / "scripts" / "kaggle_cells"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"cell_{name}", CELLS / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


F = _load("connector_fetch")


@pytest.fixture()
def clean_imports():
    saved_mods = {n: m for n, m in sys.modules.items() if n.split(".")[0] == "enigma_connector"}
    saved_path = list(sys.path)
    for n in saved_mods:
        del sys.modules[n]
    yield
    for n in [n for n in sys.modules if n.split(".")[0] == "enigma_connector"]:
        del sys.modules[n]
    sys.modules.update(saved_mods)
    sys.path[:] = saved_path


def _git(d, *a):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@example.test", *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def remote(tmp_path):
    d = tmp_path / "remote"
    pkg = d / "connector" / "enigma_connector"
    pkg.mkdir(parents=True)
    _git(d, "init", "-q")
    _git(d, "config", "uploadpack.allowAnySHA1InWant", "true")
    revs = []
    for version in ("1", "2"):
        (pkg / "__init__.py").write_text(f"__version__ = '{version}'\n")
        (pkg / "thing.py").write_text("class Thing:\n    pass\n")
        _git(d, "add", "-A")
        _git(d, "commit", "-q", "-m", version)
        revs.append(_git(d, "rev-parse", "HEAD"))
    return str(d), revs


def test_checkout_requires_a_full_sha_and_verifies_it(tmp_path, remote):
    url, (r1, _) = remote
    for bad in ("main", r1[:12], "", None):
        with pytest.raises(F.ConnectorFetchError):
            F.checkout_connector(bad, str(tmp_path / "c"), url)
    repo = F.checkout_connector(r1, str(tmp_path / "c"), url)
    assert repo.endswith(r1) and F.checkout_problem(repo, r1) is None
    assert F.checkout_connector(r1, str(tmp_path / "c"), "/nonexistent") == repo            # reused without a fetch
    with pytest.raises(F.ConnectorFetchError, match="git fetch failed"):
        F.checkout_connector("0" * 40, str(tmp_path / "c"), url)
    assert not list((tmp_path / "c").glob("*.partial-*")) and not (tmp_path / "c" / ("0" * 40)).exists()


@pytest.mark.parametrize("damage", ["interrupted", "missing_package", "modified", "extra_source"])
def test_interrupted_incomplete_or_modified_checkouts_are_rebuilt(tmp_path, remote, damage):
    url, (r1, _) = remote
    root = str(tmp_path / "c")
    repo = Path(F.checkout_connector(r1, root, url))
    pkg = repo / "connector" / "enigma_connector"
    if damage == "interrupted":
        subprocess.run(["rm", "-rf", str(repo)], check=True)
        (repo / ".git").mkdir(parents=True)                                                  # git init ran, fetch never did
    elif damage == "missing_package":
        (pkg / "__init__.py").unlink()
    elif damage == "modified":
        (pkg / "__init__.py").write_text("__version__ = 'tampered'\n")
    else:
        (pkg / "injected.py").write_text("x = 1\n")
    assert F.checkout_problem(str(repo), r1) is not None
    F.checkout_connector(r1, root, url)
    assert F.checkout_problem(str(repo), r1) is None and (pkg / "__init__.py").read_text() == "__version__ = '1'\n" and not (pkg / "injected.py").exists()


def test_the_previous_import_path_failure_is_reproduced_and_repaired(tmp_path, remote, clean_imports):
    """A kernel that had imported the connector from an earlier checkout kept it in sys.modules, so the new path check failed."""
    url, (r1, r2) = remote
    root = str(tmp_path / "c")
    old = F.checkout_connector(r1, root, url)
    new = F.checkout_connector(r2, root, url)
    assert F.import_connector(old, {})["replaced_stale_modules"] == 0
    import enigma_connector                                                                  # the stale import
    assert enigma_connector.__version__ == "1"
    sys.path.insert(0, str(Path(new) / "connector"))
    assert sys.modules["enigma_connector"].__file__.startswith(old)                          # what a plain `import` would keep returning
    record = F.import_connector(new, {})
    assert record["replaced_stale_modules"] >= 1 and record["actual_module_path"] == record["expected_module_path"]
    assert sys.modules["enigma_connector"].__version__ == "2" and str(Path(old) / "connector") not in sys.path


@pytest.mark.parametrize("hold", ["instance", "class", "module", "thread"])
def test_stale_modules_still_in_use_require_a_restart_instead_of_mixing_revisions(tmp_path, remote, clean_imports, hold):
    url, (r1, r2) = remote
    root = str(tmp_path / "c")
    F.import_connector(F.checkout_connector(r1, root, url), {})
    import enigma_connector.thing as t
    release = threading.Event()
    worker = threading.Thread(target=release.wait, name="enigma-heartbeat", daemon=True)
    ns = {"instance": {"api": t.Thing()}, "class": {"Thing": t.Thing}, "module": {"thing": t}, "thread": {}}[hold]
    if hold == "thread":
        worker.start()
    try:
        with pytest.raises(F.ConnectorFetchError, match="restart the kernel"):
            F.import_connector(F.checkout_connector(r2, root, url), ns)
        assert sys.modules["enigma_connector"].__version__ == "1"                            # nothing was half-replaced
    finally:
        release.set()


# ---------------------------------------------------------------- evidence archive
def test_archive_holds_evidence_only_redacts_secrets_and_has_a_manifest(tmp_path):
    E = _load("evidence")
    src = tmp_path / "attempt"
    key = "efb1." + "eyJrIjoiZmFrZSJ9" + "x" * 30
    refresh = "AMf" + "-v" + "r" * 40
    pem = "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
    files = {
        "markers.jsonl": f'{{"marker":"x","leak":"{key}","auth":"Bearer abcdefgh12345678"}}\n', "stages/full/connector.diag.jsonl": f"refresh {refresh}\n",
        "job-evidence.json": '{"jobs":[]}', "runtime-scope.json": '{"runtime_id":"r"}', "verdicts.json": "{}", "key.txt": pem,
        "stokastisk-0.1.0-5.whl": "wheel", "enigma-src/connector/a.py": "x", "enigma-connector/abc/connector/b.py": "x", "x/.git/config": "x",
        "hub/models/model.safetensors": "x", "old.zip": "x", "__pycache__/m.pyc": "x",
    }
    for rel, text in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (src / "blob.dat").write_bytes(b"\xff\xfe\x00binary")
    (src / "link").symlink_to("/etc/hostname")
    n, hits = E.write_redacted_archive(src, tmp_path / "out.zip")
    with zipfile.ZipFile(tmp_path / "out.zip") as z:
        names = set(z.namelist())
        blob = b"".join(z.read(x) for x in names).decode()
        manifest = json.loads(z.read("MANIFEST.json"))
        for name, meta in manifest["files"].items():
            assert hashlib.sha256(z.read(name)).hexdigest() == meta["sha256"]
    assert names == {"markers.jsonl", "stages/full/connector.diag.jsonl", "job-evidence.json", "runtime-scope.json", "verdicts.json", "key.txt", "MANIFEST.json"}
    assert n == 6 and hits >= 4 and manifest["excluded"]["binary file"] == 1
    for secret in (key, refresh, "abcdefgh12345678", "BEGIN PRIVATE KEY"):
        assert secret not in blob


def test_archive_of_an_interrupted_or_failed_attempt_keeps_what_exists_and_follows_no_symlink(tmp_path):
    E = _load("evidence")
    src, outside = tmp_path / "attempt", tmp_path / "outside"
    (src / "stages" / "smoke").mkdir(parents=True)
    outside.mkdir()
    (outside / "private.txt").write_text("NOT-EVIDENCE")
    (src / "linked-dir").symlink_to(outside, target_is_directory=True)
    (src / "markers.jsonl").write_text('{"marker":"before_stage_smoke"}\n{"marker":"trunc')      # killed mid-write: no final marker
    (src / "stages" / "smoke" / "connector.stderr.log").write_text("Traceback: boom\n")
    n, _ = E.write_redacted_archive(src, tmp_path / "o.zip")
    with zipfile.ZipFile(tmp_path / "o.zip") as z:
        assert set(z.namelist()) == {"markers.jsonl", "stages/smoke/connector.stderr.log", "MANIFEST.json"} and n == 2
        assert z.read("markers.jsonl").endswith(b'"trunc')
        assert all(not name.startswith("/") and ".." not in name.split("/") for name in z.namelist())


def test_large_logs_keep_their_tail(tmp_path):
    E = _load("evidence")
    src = tmp_path / "a"
    src.mkdir()
    (src / "big.log").write_text("x" * (9 * 1024 * 1024) + "THE-END\n")
    E.write_redacted_archive(src, tmp_path / "o.zip")
    with zipfile.ZipFile(tmp_path / "o.zip") as z:
        body = z.read("big.log")
    assert len(body) <= 8 * 1024 * 1024 and body.endswith(b"THE-END\n")


# ---------------------------------------------------------------- the generated live-connector cells, executed with stubs
NB3 = _load("nb03_firebase")


class _Stop(Exception):
    pass


def _namespace(tmp_path, live=None):
    results = {}

    def verdict(step, status, reason, **e):
        results[step] = {"status": status, "reason": reason}
        if status != "PASS":
            raise _Stop(f"{step} {status}")

    def record(step, status, reason, **e):
        results[step] = {"status": status, "reason": reason}

    class Server:
        base_url = "http://127.0.0.1:8000"
        stopped = False

        def health(self):
            return True

    class Serverctl:
        calls = []

        def safe_stop(self, server):
            self.calls.append("server")
            return {"action": "package_stop", "report": {"group_gone": True}}

    ns = {"RESULTS": results, "verdict": verdict, "record": record, "require": lambda *a: None, "mark": lambda *a, **k: None, "rmark": lambda *a, **k: True,
          "redact": lambda s: s, "gpu_query": dict, "json": json, "time": __import__("time"), "pathlib": pathlib, "ATTEMPT_DIR": str(tmp_path),
          "server": Server(), "serverctl": Serverctl(), "DiagnosticStop": _Stop, "token_getter": lambda: "x", "MODEL": "m", "INTERVAL_ARGS": (),
          "CONNECTOR_REV": "0" * 40, "SCOPE": {"firebase_project": "engima-60fb0", "database": "(default)", "runtime_name": "n"},
          "api": type("A", (), {"ws": "w" * 36, "project": "p" * 36, "rt": "r" * 36})()}
    if live:
        ns["live"] = live
    return ns


class _Live:
    """Stub of LiveConnector for cell tests."""
    def __init__(self, verdict=("PLAYGROUND_PASS", "ok"), state=("CONNECTOR_STOPPED", "stopped on request"), run_closed=True, order=None):
        self.v, self.state_, self.run_closed, self.proc, self.order = verdict, state, run_closed, object(), order if order is not None else []
        self.running = False

    def stop(self, grace_s=20):
        self.order.append("connector")
        return {"state": self.state_[0], "run_closed": self.run_closed, "final": {"run_id": "run"}}

    def connector_state(self):
        return self.state_

    def playground_verdict(self, n=1):
        return self.v

    def job_evidence(self):
        return []


@pytest.mark.parametrize("stage", ["registration", "scope", "heartbeat", "telemetry"])
def test_cell_03_7_reports_a_failed_startup_and_can_be_run_again(tmp_path, monkeypatch, stage):
    from enigma_connector import live as L

    class Failing:
        running = False

        def __init__(self, *a, **k):
            pass

        def start_verified(self, *a, **k):
            raise L.LiveStartupError(stage, "synthetic failure", {"stderr_tail": ["x"]})
    monkeypatch.setattr(L, "LiveConnector", Failing)
    ns = _namespace(tmp_path)
    for _ in range(2):
        with pytest.raises(_Stop):
            exec(NB3.LIVE, ns)
    assert ns["RESULTS"][f"live_{stage}"]["status"] == "FAIL" and ns["RESULTS"]["connector_health"]["status"] == "CONNECTOR_FAILED"
    assert (tmp_path / "live-startup-failure.json").exists()


def test_cell_03_8_stops_the_connector_before_the_server_and_rechecks_the_verdict(tmp_path):
    order: list[str] = []
    ns = _namespace(tmp_path, _Live(verdict=("PLAYGROUND_FAIL", "interrupted"), order=order))
    ns["serverctl"].calls = order
    exec(NB3.SHUTDOWN.replace("from enigma_connector", "#"), ns)
    assert order == ["connector", "server"] and ns["RESULTS"]["playground"]["status"] == "PLAYGROUND_FAIL"
    assert ns["RESULTS"]["connector_shutdown"]["status"] == "PASS" and (tmp_path / "job-evidence.json").exists()
    exec(NB3.SHUTDOWN, ns)                                                                    # repeated shutdown
    assert order.count("server") == 1


def test_cell_03_8_an_unclosed_run_or_dead_connector_fails_shutdown(tmp_path):
    for live in (_Live(run_closed=False), _Live(state=("CONNECTOR_FAILED", "killed"))):
        ns = _namespace(tmp_path, live)
        exec(NB3.SHUTDOWN, ns)
        assert ns["RESULTS"]["connector_shutdown"]["status"] == "FAIL"


# ---------------------------------------------------------------- the 2026-12-02 early-shutdown defect: acceptance window and shutdown hold
class _Clock:
    """Fake ``time`` for the acceptance window: sleeping advances the clock, nothing really waits."""
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def strftime(self, *_):
        return "00:00:00"


class _Window(_Live):
    """Running stub whose Playground verdict follows a script of (from_second, verdict)."""
    def __init__(self, clock, script, **kw):
        super().__init__(**kw)
        self.clock, self.script, self.running = clock, script, True

    def status(self):
        return {k: 0 for k in ("run_id", "heartbeats_ok", "last_heartbeat_age_s", "telemetry_uploads", "claim_polls", "jobs_claimed",
                               "jobs_accepted", "jobs_failed", "jobs_in_flight")}

    def connector_state(self):
        return ("CONNECTOR_HEALTHY", "ok") if self.running else self.state_

    def playground_verdict(self, n=1):
        return [v for at, v in self.script if self.clock.t >= at][-1], "scripted"

    def stop(self, grace_s=20):
        self.running = False
        return super().stop(grace_s)


def _window(tmp_path, script, mode="FINITE_ACCEPTANCE", no_prompt=False):
    clock, order = _Clock(), []
    ns = _namespace(tmp_path, _Window(clock, script, order=order))
    ns.update(SESSION_MODE=mode, NO_PROMPT_TEST=no_prompt)
    ns["serverctl"].calls = order
    assert NB3.LIVE_STATUS.count("require(\"live_registration\")\n") == 1
    ns["_fake"] = clock
    exec(NB3.LIVE_STATUS.replace('require("live_registration")\n', "time = _fake\n"), ns)
    return ns, clock, order


@pytest.mark.parametrize("script,expected,min_s,max_s", [
    ([(0, "PLAYGROUND_NOT_TESTED"), (100, "PLAYGROUND_PARTIAL"), (200, "PLAYGROUND_PASS")], "PLAYGROUND_PASS", 200, 210),
    ([(0, "PLAYGROUND_NOT_TESTED")], "PLAYGROUND_NOT_TESTED", 1200, 1210),                      # bounded: never waits forever
    ([(0, "PLAYGROUND_NOT_TESTED"), (60, "PLAYGROUND_PARTIAL")], "PLAYGROUND_PARTIAL", 1200, 1210),
    ([(0, "PLAYGROUND_NOT_TESTED"), (60, "PLAYGROUND_FAIL")], "PLAYGROUND_FAIL", 60, 70),
    ([(0, "PLAYGROUND_IN_PROGRESS")], "PLAYGROUND_IN_PROGRESS", 1380, 1390),                    # in-flight grace, also bounded
])
def test_cell_03_7b_finite_acceptance_waits_for_prompts_within_bounds(tmp_path, script, expected, min_s, max_s):
    ns, clock, _ = _window(tmp_path, script)
    assert ns["RESULTS"]["playground"]["status"] == expected and min_s <= clock.t <= max_s
    assert ns["live"].running, "the status cell itself never stops the connector in finite mode"


@pytest.mark.parametrize("mode,no_prompt", [("INTERACTIVE_PLAYGROUND", False), ("FINITE_ACCEPTANCE", True)])
def test_cell_03_7b_does_not_wait_in_interactive_or_no_prompt_mode(tmp_path, mode, no_prompt):
    ns, clock, _ = _window(tmp_path, [(0, "PLAYGROUND_NOT_TESTED")], mode, no_prompt)
    assert clock.t == 0 and ns["RESULTS"]["playground"]["status"] == "PLAYGROUND_NOT_TESTED" and ns["live"].running


def test_cell_03_8_holds_an_interactive_session_until_told_to_stop(tmp_path):
    ns, _, order = _window(tmp_path, [(0, "PLAYGROUND_NOT_TESTED")], "INTERACTIVE_PLAYGROUND")
    with pytest.raises(_Stop, match="SHUTDOWN_HELD"):
        exec(NB3.SHUTDOWN, ns)
    assert order == [] and ns["live"].running and "server_shutdown" not in ns["RESULTS"]
    exec(NB3.SHUTDOWN.replace("STOP_CONNECTOR_NOW = False", "STOP_CONNECTOR_NOW = True"), ns)
    assert order == ["connector", "server"]


@pytest.mark.parametrize("mode,no_prompt,verdict", [
    ("FINITE_ACCEPTANCE", False, "PLAYGROUND_NOT_TESTED"), ("INTERACTIVE_PLAYGROUND", True, "PLAYGROUND_NOT_TESTED"),
    ("INTERACTIVE_PLAYGROUND", False, "PLAYGROUND_PASS")])
def test_cell_03_8_stops_after_the_window_a_no_prompt_test_or_a_pass(tmp_path, mode, no_prompt, verdict):
    ns, _, order = _window(tmp_path, [(0, verdict)], mode, no_prompt)
    exec(NB3.SHUTDOWN, ns)
    assert order == ["connector", "server"]


PASSED = ["environment", "wheel_verified", "install", "server_start", "local_inference", "runtime_identity", "runtime_scope", "runtime_query",
          "live_registration", "live_heartbeat", "live_telemetry", "connector_shutdown", "server_shutdown"]


@pytest.mark.parametrize("playground,broken,expected", [
    ("PLAYGROUND_PASS", None, "END_TO_END_PASS"),
    (None, None, "CONNECTOR_HEALTHY_PLAYGROUND_NOT_TESTED"),
    ("PLAYGROUND_NOT_TESTED", None, "CONNECTOR_HEALTHY_PLAYGROUND_NOT_TESTED"),
    ("PLAYGROUND_PARTIAL", None, "INCONCLUSIVE"),
    ("PLAYGROUND_FAIL", None, "FAIL"),
    ("CONNECTOR_FAILED", None, "FAIL"),
    ("PLAYGROUND_PASS", "connector_shutdown", "FAIL"),
    ("PLAYGROUND_PASS", "live_heartbeat", "FAIL"),
])
def test_cell_03_9_acceptance_is_honest(tmp_path, playground, broken, expected):
    ns = _namespace(tmp_path)
    for k in PASSED:
        ns["RESULTS"][k] = {"status": "FAIL" if k == broken else "PASS"}
    if playground:
        ns["RESULTS"]["playground"] = {"status": playground}
    exec(NB3.OVERALL, ns)
    assert ns["RESULTS"]["overall"]["status"] == expected
