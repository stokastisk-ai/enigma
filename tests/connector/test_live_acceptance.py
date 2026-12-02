"""LiveConnector acceptance, state and startup-cleanup rules. The verdict tests feed SYNTHETIC diagnostic events to the real code; the startup
and orphan tests run the real connector CLI as a child process against a closed local port (no network, no GPU, no inference is claimed).
Durable-completion behaviour against the production Security Rules is in tests/firebase_emulator/test_connector_firebase.py."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from enigma_connector import live as L
from enigma_connector.firebase import make_runtime_token

ROOT = Path(__file__).resolve().parents[2]


class _Proc:
    def __init__(self, running=True, returncode=None, signal=None):
        self.running, self.rc, self.sig, self.stops = running, returncode, signal, 0
        self.diag_path = Path("/nonexistent")

    def status(self):
        return {"pid": 4242, "running": self.running, "returncode": self.rc, "killed_by_signal": self.sig}

    def stop(self, grace_s=20, kill_after_s=5):
        self.stops += 1
        if self.running:
            self.running, self.rc = False, 0
        return {"returncode": self.rc, "killed_by_signal": self.sig, "escalated_to_sigkill": False, "signals_sent": ["SIGTERM"], "signals_refused": []}

    def tail(self, which="diag", lines=10):
        return []


def ev(name, **f):
    return {"event": name, **f}


BASE = [ev("registration_verified"), ev("register_ok"), ev("heartbeat_ok"), ev("heartbeat_ok"), ev("upload_ok"), ev("claim_ok")]
STATUS = {"run_id": "run1", "runtime_id": "rt1", "workspace_id": "w", "project_id": "p"}


def job(jid, *, verified=True, delta=33.0, run="run1", runtime="rt1", completed=True, events=True, outcome="succeeded", finished=True):
    out = [ev("job_claimed", job_id=jid), ev("local_inference_started", job_id=jid)]
    if events:
        out.append(ev("job_events_committed", job_id=jid))
    if completed:
        out.append(ev("job_completed", job_id=jid))
    if verified:
        out.append(ev("job_verified", job_id=jid, run_id=run, runtime_id=runtime, generation_delta=delta))
    elif finished and outcome != "cancelled":
        out.append(ev("job_unverified", job_id=jid, run_id=run, runtime_id=runtime, failed=["status is succeeded"]))
    if finished:
        out.append(ev("local_inference_completed", job_id=jid, outcome=outcome if verified or outcome == "cancelled" else "unverified"))
    return out


def live(tmp_path, events, proc=None, status=None, stop_requested=False, mode="stokastisk", uptime=100.0):
    lc = L.LiveConnector(tmp_path, token_getter=lambda: "x", vllm_url="http://127.0.0.1:8000", model="m", mode=mode)
    lc.proc, lc.started_at, lc.session_s, lc.stop_requested = proc or _Proc(), time.monotonic() - uptime, 3600.0, stop_requested
    lc.events = lambda: events
    lc.reported = lambda: {**STATUS, "last_heartbeat_ok": time.time(), **(status or {})}
    return lc


# ---------------------------------------------------------------- verdicts
def test_local_success_alone_is_never_end_to_end_evidence(tmp_path):
    local_only = BASE + [ev("local_inference_started", job_id="j1"), ev("local_inference_completed", job_id="j1", outcome="succeeded")]
    v, why = live(tmp_path, local_only).playground_verdict()
    assert v == L.FAIL and "claimed" in why


def test_two_distinct_verified_jobs_pass_and_duplicates_count_once(tmp_path):
    one = BASE + job("j1")
    dup = one + [ev("job_completed", job_id="j1", idempotent=True), ev("job_verified", job_id="j1", run_id="run1", runtime_id="rt1", generation_delta=5)]
    assert live(tmp_path, one).playground_verdict(2)[0] == L.PARTIAL
    assert live(tmp_path, dup).playground_verdict(2)[0] == L.PARTIAL                       # the same job twice is one job
    assert live(tmp_path, one + job("j2")).playground_verdict(2)[0] == L.PASS
    assert len(live(tmp_path, one + job("j2")).job_evidence()) == 2


@pytest.mark.parametrize("kw", [dict(verified=False), dict(delta=0.0), dict(delta=None), dict(events=False), dict(completed=False)])
def test_any_missing_piece_of_evidence_fails(tmp_path, kw):
    assert live(tmp_path, BASE + job("j1", **kw)).playground_verdict()[0] == L.FAIL


def test_evidence_from_another_run_or_runtime_is_rejected(tmp_path):
    for kw in (dict(run="other-run"), dict(runtime="other-rt")):
        v, why = live(tmp_path, BASE + job("j1", **kw)).playground_verdict()
        assert v == L.FAIL and "another run or runtime" in why


def test_a_cancelled_job_is_neither_success_nor_failure(tmp_path):
    assert live(tmp_path, BASE + job("j1", verified=False, completed=False, outcome="cancelled")).playground_verdict()[0] == L.NOT_TESTED


def test_no_prompt_is_not_tested_only_for_a_healthy_or_cleanly_stopped_connector(tmp_path):
    assert live(tmp_path, BASE).playground_verdict()[0] == L.NOT_TESTED
    assert live(tmp_path, BASE).connector_state()[0] == L.HEALTHY
    stopped = BASE + [ev("session_ending", reason="stop_signal")]
    lc = live(tmp_path, stopped, _Proc(False, 0), stop_requested=True)
    assert lc.connector_state()[0] == L.STOPPED and lc.playground_verdict()[0] == L.NOT_TESTED
    expired = live(tmp_path, BASE + [ev("session_ending", reason="duration_elapsed")], _Proc(False, 0))
    assert expired.connector_state() == (L.STOPPED, "session limit reached")


@pytest.mark.parametrize("proc,events,requested", [
    (_Proc(False, -9, "SIGKILL"), BASE, False),                                                   # killed
    (_Proc(False, 1), BASE, False),                                                               # crashed
    (_Proc(False, 0), BASE + [ev("session_ending", reason="stop_signal")], False),                # somebody else's SIGTERM
    (_Proc(False, 0), BASE + [ev("session_ending", reason="parent_exited")], False),
    (_Proc(False, 0), BASE, False),                                                               # exit 0 without saying why
    (_Proc(True), BASE + [ev("claim_missing_index")], False),
    (_Proc(True), BASE + [ev("thread_crashed")], False),
    (_Proc(True), BASE + [ev("upload_rejected")], False),
])
def test_a_dead_or_broken_connector_is_failed_never_not_tested(tmp_path, proc, events, requested):
    lc = live(tmp_path, events, proc, stop_requested=requested)
    assert lc.connector_state()[0] == L.FAILED
    assert lc.playground_verdict()[0] == L.FAILED


def test_stale_heartbeat_fails_but_a_recovered_transient_failure_does_not(tmp_path):
    assert live(tmp_path, BASE, status={"last_heartbeat_ok": time.time() - 600}).connector_state()[0] == L.FAILED
    state, why = live(tmp_path, BASE + [ev("heartbeat_failed"), ev("heartbeat_ok")]).connector_state()
    assert state == L.HEALTHY and "recovered" in why


def test_starting_then_startup_timeout(tmp_path):
    assert live(tmp_path, [], uptime=10).connector_state()[0] == L.STARTING
    assert live(tmp_path, [], uptime=10).playground_verdict()[0] == L.STARTING
    assert live(tmp_path, [], uptime=1000).connector_state()[0] == L.FAILED


def test_in_flight_work_is_in_progress_while_running_and_interrupted_after_stop(tmp_path):
    pending = BASE + job("j1", verified=False, completed=False, finished=False)
    assert live(tmp_path, pending).playground_verdict()[0] == L.IN_PROGRESS
    lc = live(tmp_path, pending + [ev("session_ending", reason="stop_signal")], _Proc(False, 0), stop_requested=True)
    v, why = lc.playground_verdict()
    assert v == L.FAIL and "interrupted" in why


def test_stop_is_idempotent(tmp_path):
    proc = _Proc()
    lc = live(tmp_path, BASE + [ev("session_ending", reason="stop_signal"), ev("run_ended")], proc)
    a, b = lc.stop(), lc.stop()
    assert proc.stops == 1 and a["state"] == b["state"] == L.STOPPED and a["run_closed"] is True


def test_scope_and_bounds(tmp_path):
    lc = live(tmp_path, BASE)
    assert lc.verify_scope({"workspace_id": "w", "project_id": "p", "runtime_id": "rt1"}) == []
    assert lc.verify_scope({"project_id": "other"}) != []
    fresh = L.LiveConnector(tmp_path, token_getter=lambda: "x", vllm_url="http://127.0.0.1:8000", model="m")
    with pytest.raises(L.LiveConnectorError):
        fresh.start(session_s=5)
    assert fresh.stop()["stopped"] is False and fresh.connector_state()[0] == L.STOPPED


# ---------------------------------------------------------------- real child processes: failed startup, retry, orphan protection
def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            return fh.read().rsplit(b")", 1)[1].split()[0] not in (b"Z", b"X")
    except OSError:
        return False


TOKEN = make_runtime_token("fake-key", "demo-enigma", "rt@example.test", "synthetic-password", "w", "p", "r")


def _unreachable(monkeypatch):
    port = _closed_port()
    monkeypatch.setenv("FIREBASE_AUTH_EMULATOR_HOST", f"127.0.0.1:{port}")
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", f"127.0.0.1:{port}")
    monkeypatch.setenv("ENIGMA_FORBID_LOCAL_GPU", "0")


@pytest.mark.parametrize("token,expect_rc", [("not-a-runtime-token", 2), (TOKEN, 0)])
def test_failed_startup_stops_the_owned_child_and_a_retry_is_possible(tmp_path, monkeypatch, token, expect_rc):
    """Bad key: the child exits by itself (config error). Unreachable Firebase: the child is still retrying registration and must be stopped."""
    _unreachable(monkeypatch)
    lc = L.LiveConnector(tmp_path, token_getter=lambda: token, vllm_url="http://127.0.0.1:9", model="m", mode="mock")
    for _ in range(2):                                                          # the second iteration is the retry
        with pytest.raises(L.LiveStartupError) as e:
            lc.start_verified(60, {}, registration_timeout_s=3)
        assert e.value.stage == "registration" and not lc.running
        pid = lc.proc.status()["pid"]
        assert not _alive(pid), "an orphaned live worker was left behind"
        st = lc.status()
        assert st["returncode"] == expect_rc and not (lc.stop_report or {}).get("escalated_to_sigkill"), st
        assert lc.connector_state()[0] == L.FAILED and lc.playground_verdict()[0] == L.FAILED
        assert "synthetic-password" not in str(e.value.diagnostics) and token[5:40] not in str(e.value.diagnostics)


def test_keyboard_interrupt_during_startup_also_stops_the_child(tmp_path, monkeypatch):
    _unreachable(monkeypatch)
    lc = L.LiveConnector(tmp_path, token_getter=lambda: TOKEN, vllm_url="http://127.0.0.1:9", model="m", mode="mock")

    def interrupted(*a, **k):
        raise KeyboardInterrupt
    lc.wait_until_registered = interrupted
    with pytest.raises(KeyboardInterrupt):
        lc.start_verified(60, {})
    assert not lc.running and not _alive(lc.proc.status()["pid"])


def test_the_connector_exits_when_the_notebook_kernel_that_started_it_dies(tmp_path, monkeypatch):
    _unreachable(monkeypatch)
    parent = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT / "connector")!r})
        from enigma_connector.live import LiveConnector
        lc = LiveConnector({str(tmp_path)!r}, token_getter=lambda: {TOKEN!r}, vllm_url="http://127.0.0.1:9", model="m", mode="mock")
        print(lc.start(120), flush=True)
        time.sleep(3)                       # the "kernel" now exits without calling stop()
        import os; os._exit(0)
    """)
    out = subprocess.run([sys.executable, "-c", parent], capture_output=True, text=True, timeout=60, env=os.environ.copy())
    pid = int(out.stdout.split()[0])
    deadline = time.monotonic() + 20
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.25)
    try:
        assert not _alive(pid), "connector outlived its notebook kernel"
        logs = "".join(p.read_text() for p in tmp_path.rglob("connector.diag.jsonl"))
        assert '"parent_exited"' in logs
    finally:
        if _alive(pid):
            os.kill(pid, 9)
