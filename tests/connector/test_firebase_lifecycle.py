"""Offline tests (no emulator, no network) for the 2026-12-01 connector changes: missing-index classification, Firebase-cadence stage
thresholds, event-driven QUICK_SMOKE evidence, efb1 redaction, status file, and the live-connector verdict. Every input is synthetic and
exists only inside this test; none of it is evidence of inference or telemetry."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from enigma_connector import cli, stage_runner
from enigma_connector.diag import redact
from enigma_connector.firebase import FirebaseSession, _precondition, make_runtime_token, parse_runtime_token
from enigma_connector.http import ApiError
from enigma_connector.live import LiveConnector, LiveConnectorError


def _http_error(status, body):
    return urllib.error.HTTPError("https://firestore.googleapis.com/x", status, "err", {}, io.BytesIO(json.dumps(body).encode()))


def _session_raising(err):
    tok = make_runtime_token("k", "engima-60fb0", "e@x", "pw", "w", "j", "r")

    def opener(req, timeout):
        raise err
    s = FirebaseSession(parse_runtime_token(tok), opener=opener)
    s.token = lambda: "t"                                                      # type: ignore[method-assign]
    return s


def test_missing_index_is_not_a_concurrency_conflict():
    msg = "The query requires an index. You can create it here: https://console.firebase.google.com/v1/r/project/engima-60fb0/firestore/indexes?create_composite=AAA"
    s = _session_raising(_http_error(400, {"error": {"status": "FAILED_PRECONDITION", "message": msg}}))
    with pytest.raises(ApiError) as e:
        s.query("workspaces/w", "jobs", [("runtimeId", "EQUAL", "r")])
    assert e.value.code == "missing_index" and "https://" not in e.value.message
    assert _precondition(e.value) is False


def test_stale_update_time_is_still_a_precondition():
    s = _session_raising(_http_error(400, {"error": {"status": "FAILED_PRECONDITION", "message": "the stored version does not match the required base version"}}))
    with pytest.raises(ApiError) as e:
        s.commit([])
    assert e.value.code == "FAILED_PRECONDITION" and _precondition(e.value) is True


def test_connector_redaction_covers_firebase_runtime_keys():
    tok = make_runtime_token("AIzaFAKE", "engima-60fb0", "rt@x", "super-secret-password", "w", "j", "r")
    out = redact(f"token={tok} and bare {tok} refresh AMf-vBxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    assert "super-secret" not in out and tok not in out and "AMf-vBxxxxxxxx" not in out


def _ev(**counts):
    out = []
    for name, n in counts.items():
        for _ in range(n):
            out.append({"event": name, **({"got": True} if name == "vllm_sample" else {}), **({"name": "x"} if name == "thread_started" else {})})
    return out


def test_firebase_cadence_thresholds_are_maintained_code_not_a_notebook_patch():
    ev = _ev(register_ok=1, registration_verified=1, heartbeat_ok=7, claim_ok=28, upload_ok=14, gpu_sample=400)
    ev += [{"event": "thread_started", "name": n} for n in ("heartbeat", "telemetry", "jobs")] + [{"event": "process_exit", "code": 0}]
    summary = {"exit_code": 0, "mock": False}
    fire = dict((c[0], c[1]) for c in stage_runner.evaluate("full", ev, summary, {"returncode": 0}, 420, cadence="firebase"))
    http = dict((c[0], c[1]) for c in stage_runner.evaluate("full", ev, summary, {"returncode": 0}, 420, cadence="http"))
    assert all(fire.values()), fire                                            # the 2026-11-30 numbers pass at Firebase cadence
    assert not all(http.values())                                              # and would (correctly) fail at the 10 s HTTP cadence
    missing_verify = [c for c in stage_runner.evaluate("full", [e for e in ev if e["event"] != "registration_verified"], summary, {"returncode": 0}, 420, cadence="firebase") if not c[1]]
    assert [c[0] for c in missing_verify] == ["registration verified by read-after-write (runtime + run documents)"]


def test_smoke_evidence_completes_only_with_every_signal_and_no_job_in_flight():
    base = _ev(register_ok=1, heartbeat_ok=2, claim_ok=2, upload_ok=1, gpu_sample=3, vllm_sample=2)
    assert stage_runner.smoke_evidence(base)["complete"] is True
    assert stage_runner.smoke_evidence(_ev(register_ok=1, heartbeat_ok=1, claim_ok=2, upload_ok=1, gpu_sample=3, vllm_sample=2))["complete"] is False
    assert stage_runner.smoke_evidence(base + _ev(local_inference_started=1))["complete"] is False
    assert stage_runner.smoke_evidence(base + _ev(local_inference_started=1, local_inference_completed=1))["complete"] is True


def test_smoke_stage_is_known_to_the_cli():
    assert cli.STAGES["smoke"] == cli.STAGES["full"]


def test_status_file_is_atomic_and_secret_free(tmp_path):
    class C:
        runtime_id, run_id, is_mock, fatal, last_heartbeat_ok = "r", "run", False, None, 123.0
        registration = {"workspace_id": "w", "project_id": "j", "runtime_name": "n", "verified": True}
        stats = {"jobs_done": 0}
    p = tmp_path / "status.json"
    cli.write_status(str(p), C(), "running", "full")
    d = json.loads(p.read_text())
    assert d["state"] == "running" and d["project_id"] == "j" and d["verified"] is True and not (tmp_path / "status.json.tmp").exists()
    assert "token" not in json.dumps(d).lower()


def _live_with(tmp_path, events, status=None):
    lc = LiveConnector(tmp_path, token_getter=lambda: "x", vllm_url="http://127.0.0.1:8000", model="m")
    lc.events = lambda: events                                                 # type: ignore[method-assign]
    lc.reported = lambda: status or {}                                         # type: ignore[method-assign]
    return lc


def test_live_verdict_is_honest(tmp_path):
    healthy = _ev(register_ok=1, registration_verified=1, heartbeat_ok=3, upload_ok=2, claim_ok=10)
    assert _live_with(tmp_path, healthy).playground_verdict()[0] == "PLAYGROUND_NOT_TESTED"
    ok = healthy + [{"event": "local_inference_started"}, {"event": "local_inference_completed", "outcome": "succeeded"}]
    assert _live_with(tmp_path, ok).playground_verdict()[0] == "PASS"
    bad = healthy + [{"event": "local_inference_started"}, {"event": "local_inference_completed", "outcome": "failed"}]
    assert _live_with(tmp_path, bad).playground_verdict()[0] == "FAIL"
    assert _live_with(tmp_path, healthy + _ev(claim_missing_index=1)).playground_verdict()[0] == "FAIL"
    assert _live_with(tmp_path, healthy + [{"event": "local_inference_started"}]).playground_verdict()[0] == "INCONCLUSIVE"


def test_live_scope_check_and_bounds(tmp_path):
    lc = _live_with(tmp_path, [], {"workspace_id": "w", "project_id": "j", "runtime_id": "r"})
    assert lc.verify_scope({"workspace_id": "w", "project_id": "j", "runtime_id": "r"}) == []
    assert lc.verify_scope({"project_id": "other"}) != []
    with pytest.raises(LiveConnectorError):
        lc.start(session_s=5)
    assert lc.stop()["stopped"] is False
