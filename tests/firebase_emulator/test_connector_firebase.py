"""Connector <-> Firebase integration against the Emulator Suite (Auth + Firestore) with the PRODUCTION Security Rules.

Run:  firebase emulators:exec --only auth,firestore --project demo-enigma "python3.13 -m pytest -q tests/firebase_emulator"
Skipped unless FIRESTORE_EMULATOR_HOST and FIREBASE_AUTH_EMULATOR_HOST are set. The project id has the `demo-` prefix, so nothing here can
reach a real Firebase project. The LLM is a deterministic in-process test double: synthetic data only inside this isolated test,
never presented as inference or telemetry evidence.
"""
from __future__ import annotations

import hashlib
import json
import signal
import time
import os
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from enigma_connector.config import Config
from enigma_connector.firebase import SERVER_TIME, FirebaseApi, FirebaseSession, make_runtime_token, parse_runtime_token
from enigma_connector.http import ApiError, AuthError
from enigma_connector.diag import DiagLog
from enigma_connector.jobs import JobExecutor
from enigma_connector.live import LiveConnector, job_evidence
from enigma_connector.runner import Connector
from enigma_connector.spool import Spool
from enigma_connector.stage_runner import _events

FS, AUTH = os.environ.get("FIRESTORE_EMULATOR_HOST"), os.environ.get("FIREBASE_AUTH_EMULATOR_HOST")
pytestmark = pytest.mark.skipif(not (FS and AUTH), reason="needs the Firebase Emulator Suite (auth + firestore)")
PROJECT, KEY = "demo-enigma", "fake-api-key"
WS, PRJ, RT = "wsT", "pT", "rtT"


def _req(method, url, body=None, token="owner"):
    r = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method,
                               headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def _admin_session():
    """Emulator-only: 'Bearer owner' bypasses rules (stands in for the trusted admin CLI)."""
    s = FirebaseSession({"k": KEY, "p": PROJECT, "e": "x", "s": "x", "w": WS, "j": PRJ, "r": RT})
    s.token = lambda: "owner"                                        # type: ignore[method-assign]
    return s


def _sign_up(email: str, password: str, verified: bool) -> str:
    r = _req("POST", f"http://{AUTH}/identitytoolkit.googleapis.com/v1/accounts:signUp?key={KEY}", {"email": email, "password": password, "returnSecureToken": True})
    if verified:
        _req("POST", f"http://{AUTH}/identitytoolkit.googleapis.com/v1/projects/{PROJECT}/accounts:update", {"localId": r["localId"], "emailVerified": True})
    return r["localId"]


def _id_token(email, password):
    return _req("POST", f"http://{AUTH}/identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={KEY}",
                {"email": email, "password": password, "returnSecureToken": True})["idToken"]


@pytest.fixture()
def world():
    _req("DELETE", f"http://{FS}/emulator/v1/projects/{PROJECT}/databases/(default)/documents")
    _req("DELETE", f"http://{AUTH}/emulator/v1/projects/{PROJECT}/accounts")
    a = _admin_session()
    now = datetime.now(timezone.utc)
    user_email, user_pw = "member@example.test", uuid.uuid4().hex
    uid = _sign_up(user_email, user_pw, verified=True)
    rt_email, rt_pw = f"rt-{uuid.uuid4().hex[:8]}@runtimes.invalid", uuid.uuid4().hex
    rt_uid = _sign_up(rt_email, rt_pw, verified=False)
    w = lambda p, d: a.write(p, d, mask=False)                       # noqa: E731
    a.commit([
        w(f"users/{uid}", {"email": user_email, "betaApproved": True, "disabled": False, "ownedWorkspaces": 1, "maxWorkspaces": 5, "lastJobAt": None}),
        w(f"workspaces/{WS}", {"name": "T", "slug": "ws-t", "createdBy": uid, "createdAt": now}),
        w(f"workspaces/{WS}/members/{uid}", {"uid": uid, "role": "owner", "createdAt": now}),
        w(f"workspaces/{WS}/projects/{PRJ}", {"name": "Default", "createdBy": uid, "createdAt": now, "archivedAt": None}),
        w(f"workspaces/{WS}/runtimes/{RT}", {"projectId": PRJ, "name": "kaggle", "isMock": False, "servedModel": None, "tp": None, "pp": None, "maxModelLen": None,
                                             "capabilities": {}, "binaryIdentity": {}, "lastHeartbeatAt": None, "registeredAt": None, "disabled": False,
                                             "activeRunId": None, "createdBy": uid, "createdAt": now}),
        w(f"runtimeIdentities/{rt_uid}", {"workspaceId": WS, "projectId": PRJ, "runtimeId": RT, "isMock": False, "label": "test", "createdBy": uid, "createdAt": now,
                                          "expiresAt": now + timedelta(days=1), "revoked": False, "revokedAt": None}),
        w(f"workspaces/{WS}/conversations/c1", {"projectId": PRJ, "runtimeId": RT, "title": "t", "createdBy": uid, "createdAt": now, "updatedAt": now}),
    ])
    token = make_runtime_token(KEY, PROJECT, rt_email, rt_pw, WS, PRJ, RT)
    return {"admin": a, "uid": uid, "user": (user_email, user_pw), "rt_uid": rt_uid, "token": token}


def _cfg(token, instance="inst-1"):
    return Config.from_env({"ENIGMA_RUNTIME_TOKEN": token, "ENIGMA_INSTANCE": instance, "ENIGMA_MODE": "mock"})


def _user_session(world):
    s = FirebaseSession({"k": KEY, "p": PROJECT, "e": world["user"][0], "s": world["user"][1], "w": WS, "j": PRJ, "r": RT})
    return s


def _submit(world, job_id, content="Say hi", runtime=RT):
    """Exactly the batch the browser sends (web/lib/firebase/data.ts submitJob), authenticated as the member, rules enforced."""
    s = _user_session(world)
    s.commit([
        s.write(f"workspaces/{WS}/jobs/{job_id}", {
            "projectId": PRJ, "conversationId": "c1", "runtimeId": runtime, "requestedBy": world["uid"], "status": "pending",
            "request": {"messages": [{"role": "user", "content": content}], "maxTokens": 32, "temperature": 0.0, "model": None},
            "attempt": 0, "maxAttempts": 2, "leaseOwner": None, "leaseExpiresAt": None, "lastEventSeq": 0, "eventCount": 0, "textChars": 0,
            "createdAt": SERVER_TIME, "claimedAt": None, "firstTokenAt": None, "finishedAt": None, "cancelRequestedAt": None, "errorCode": None,
            "errorMessage": None, "result": None, "assistantMessageId": None, "userMessageId": f"u_{job_id}"}, mask=False, exists=False),
        s.write(f"workspaces/{WS}/conversations/c1/messages/u_{job_id}", {"role": "user", "content": content, "jobId": job_id, "meta": {}, "createdAt": SERVER_TIME},
                mask=False, exists=False),
        s.write(f"workspaces/{WS}/conversations/c1", {"updatedAt": SERVER_TIME, "runtimeId": runtime}),
        # admission control (rules): 2 s gap + per-UTC-day counter, exactly as lib/auth/onboarding.ts nextJobCount computes it
        s.write(f"users/{world['uid']}", {"lastJobAt": SERVER_TIME, "jobDay": int(time.time() // 86400), "jobsToday": world.setdefault("jobs_today", 0) + 1}),
    ])
    world["jobs_today"] += 1


class _EchoLlm:
    """Deterministic test double (isolated test only)."""
    def __init__(self, chunks):
        self.chunks = chunks

    def stream(self, messages, *, max_tokens, temperature, model):
        yield from self.chunks


def test_token_roundtrip_and_repr_hides_secret():
    t = make_runtime_token("k", "p", "e@x", "secret-pw", "w", "j", "r")
    assert parse_runtime_token(t)["s"] == "secret-pw"
    assert "secret-pw" not in repr(FirebaseSession(parse_runtime_token(t)))
    with pytest.raises(ValueError):
        parse_runtime_token("enig_rt_abcdefgh_x")


def test_register_claim_stream_complete(world):
    api = FirebaseApi(_cfg(world["token"]))
    reg = api.post("/api/v1/runtimes/register", {"is_mock": False, "served_model": "Qwen/Qwen2.5-0.5B-Instruct", "tp": 1, "pp": 1, "max_model_len": 2048,
                                                 "gpus": [], "sdk": {"stokastisk": "0.1.0"}, "capabilities": {"nvml": False}})
    assert reg["runtime_id"] == RT and reg["run_id"]
    api.post(f"/api/v1/runtimes/{RT}/heartbeat")
    assert api.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"] is None
    _submit(world, "job-e2e-0001")
    claimed = api.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"]
    assert claimed["job_id"] == "job-e2e-0001" and claimed["attempt"] == 1 and claimed["next_event_seq"] == 1
    chunks = ["Hel", "lo", ", ", "world", "!"]
    cfg = api.cfg
    cfg.flush_interval_s = 0.01
    out = JobExecutor(api, _EchoLlm(chunks), cfg).run(claimed)
    assert out == "succeeded"
    a = world["admin"]
    job = a.get(f"workspaces/{WS}/jobs/job-e2e-0001")
    msg = a.get(f"workspaces/{WS}/conversations/c1/messages/a_job-e2e-0001")
    assert job["status"] == "succeeded" and msg["content"] == "Hello, world!"
    assert job["result"]["textSha256"] == hashlib.sha256(b"Hello, world!").hexdigest()
    evs = a.query(f"workspaces/{WS}/jobs/job-e2e-0001", "events", [("attempt", "EQUAL", 1)], [("firstSeq", "ASCENDING")], limit=50)
    seqs = [e["seq"] for d in evs for e in d["events"]]
    assert seqs == list(range(1, job["lastEventSeq"] + 1))                    # gap-free, ordered, no duplicates
    # idempotent complete retry
    assert api.complete("job-e2e-0001", job["lastEventSeq"], job["result"]["textSha256"], {})["idempotent"] is True


def test_concurrent_claim_has_exactly_one_winner(world):
    _submit(world, "job-race-0001")
    apis = [FirebaseApi(_cfg(world["token"], f"inst-{i}")) for i in range(4)]
    for x in apis:
        x.s.token()
    got, barrier = [], threading.Barrier(len(apis))

    def go(x):
        barrier.wait()
        try:
            got.append(x.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"])
        except Exception as e:                                              # noqa: BLE001
            got.append(e)
    ts = [threading.Thread(target=go, args=(x,)) for x in apis]
    [t.start() for t in ts]
    [t.join() for t in ts]
    winners = [g for g in got if isinstance(g, dict) and g]
    assert len(winners) == 1, got
    assert world["admin"].get(f"workspaces/{WS}/jobs/job-race-0001")["attempt"] == 1


def test_stale_worker_is_fenced_after_reassignment(world):
    _submit(world, "job-stale-0001")
    a1, a2 = FirebaseApi(_cfg(world["token"], "inst-old")), FirebaseApi(_cfg(world["token"], "inst-new"))
    j1 = a1.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"]
    a1.post("/api/v1/jobs/job-stale-0001/events", {"events": [{"event_seq": 1, "kind": "delta", "text": "old"}], "lease_seconds": 30})
    adm = world["admin"]                                                    # simulate the old worker going silent: its lease runs out
    adm.commit([adm.write(f"workspaces/{WS}/jobs/job-stale-0001", {"leaseExpiresAt": datetime.now(timezone.utc) - timedelta(seconds=5)})])
    j2 = a2.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"]
    assert j2 and j2["attempt"] == 2 and j1["attempt"] == 1 and j2["next_event_seq"] == 2
    with pytest.raises(ApiError) as e:
        a1.post("/api/v1/jobs/job-stale-0001/events", {"events": [{"event_seq": 2, "kind": "delta", "text": "stale"}], "lease_seconds": 30})
    assert e.value.code == "lease_lost"
    # raw write by the stale worker bypassing its own checks is still rejected by the rules (fencing on attempt/owner)
    j = adm.get(f"workspaces/{WS}/jobs/job-stale-0001")
    with pytest.raises(ApiError) as e2:
        a1.s.commit([a1.s.write(f"workspaces/{WS}/jobs/job-stale-0001/events/2", {"firstSeq": 2, "lastSeq": 2, "attempt": 1, "events": [{"seq": 2}], "receivedAt": SERVER_TIME}, mask=False, exists=False),
                     a1.s.write(f"workspaces/{WS}/jobs/job-stale-0001", {"lastEventSeq": 2, "eventCount": 2, "textChars": 8, "status": "running", "leaseOwner": "inst-old",
                                                                         "leaseExpiresAt": datetime.now(timezone.utc) + timedelta(seconds=20)}, update_time=j["_updateTime"])])
    assert e2.value.status == 403
    r = a2.post("/api/v1/jobs/job-stale-0001/events", {"events": [{"event_seq": 2, "kind": "reset"}, {"event_seq": 3, "kind": "delta", "text": "new"}], "lease_seconds": 30})
    assert r["last_event_seq"] == 3 and r["accepted"] == 2


def test_gap_and_duplicate_semantics(world):
    _submit(world, "job-seq-0001")
    api = FirebaseApi(_cfg(world["token"]))
    api.post("/api/v1/jobs/claim", {"lease_seconds": 30})
    with pytest.raises(ApiError) as e:
        api.post("/api/v1/jobs/job-seq-0001/events", {"events": [{"event_seq": 2, "kind": "delta", "text": "x"}]})
    assert e.value.code == "sequence_gap" and e.value.extra["expected_seq"] == 1
    r1 = api.post("/api/v1/jobs/job-seq-0001/events", {"events": [{"event_seq": 1, "kind": "delta", "text": "a"}, {"event_seq": 2, "kind": "delta", "text": "b"}]})
    r2 = api.post("/api/v1/jobs/job-seq-0001/events", {"events": [{"event_seq": 1, "kind": "delta", "text": "a"}, {"event_seq": 2, "kind": "delta", "text": "b"}]})
    assert (r1["accepted"], r2["accepted"], r2["duplicates"]) == (2, 0, 2)


def test_cancel_flow(world):
    _submit(world, "job-cancel-0001")
    api = FirebaseApi(_cfg(world["token"]))
    api.post("/api/v1/jobs/claim", {"lease_seconds": 30})
    api.post("/api/v1/jobs/job-cancel-0001/events", {"events": [{"event_seq": 1, "kind": "delta", "text": "part"}]})
    u = _user_session(world)
    u.commit([u.write(f"workspaces/{WS}/jobs/job-cancel-0001", {"status": "cancel_requested", "cancelRequestedAt": SERVER_TIME})])
    r = api.post("/api/v1/jobs/job-cancel-0001/events", {"events": [{"event_seq": 2, "kind": "status"}]})
    assert r["cancel_requested"] is True
    assert api.post("/api/v1/jobs/job-cancel-0001/ack-cancel")["status"] == "cancelled"
    assert world["admin"].get(f"workspaces/{WS}/conversations/c1/messages/a_job-cancel-0001")["content"] == "part"


def test_telemetry_duplicate_and_revocation(world):
    api = FirebaseApi(_cfg(world["token"]))
    reg = api.post("/api/v1/runtimes/register", {"is_mock": False, "served_model": "m", "tp": 1, "pp": 1, "max_model_len": 2048, "gpus": [], "sdk": {}, "capabilities": {}})
    now = datetime.now(timezone.utc).isoformat()
    b = {"batch_id": uuid.uuid4().hex, "run_id": reg["run_id"], "gpu": [{"captured_at": now, "gpu_index": 0, "util_gpu_pct": 1.0}], "vllm": []}
    assert api.post("/api/v1/telemetry/batch", b)["duplicate"] is False
    assert api.post("/api/v1/telemetry/batch", b)["duplicate"] is True
    with pytest.raises(ApiError) as e:
        api.post("/api/v1/telemetry/batch", {**b, "batch_id": uuid.uuid4().hex, "gpu": [{"captured_at": "2020-01-01T00:00:00+00:00", "gpu_index": 0}]})
    assert e.value.code == "timestamp_out_of_range"
    with pytest.raises(ApiError) as e3:
        api.post("/api/v1/runtimes/register", {"is_mock": True, "served_model": "m", "gpus": [], "sdk": {}, "capabilities": {}})
    assert e3.value.code == "mock_mismatch"
    adm = world["admin"]
    adm.commit([adm.write(f"runtimeIdentities/{world['rt_uid']}", {"revoked": True, "revokedAt": datetime.now(timezone.utc)})])
    with pytest.raises(AuthError):
        api.post(f"/api/v1/runtimes/{RT}/heartbeat")


def test_unbound_firebase_user_cannot_act_as_runtime(world):
    email, pw = "stranger@example.test", uuid.uuid4().hex
    _sign_up(email, pw, verified=True)                                      # open sign-up does not grant anything
    t = make_runtime_token(KEY, PROJECT, email, pw, WS, PRJ, RT)
    api = FirebaseApi(_cfg(t))
    with pytest.raises(AuthError):
        api.post("/api/v1/runtimes/register", {"is_mock": False, "served_model": "m", "gpus": [], "sdk": {}, "capabilities": {}})
    with pytest.raises(ApiError):
        api.post(f"/api/v1/runtimes/{RT}/heartbeat")


# ------------------------------------------------------------------ 2026-12-01: verified registration, run closure, scope, project isolation
def _register(api):
    return api.post("/api/v1/runtimes/register", {"is_mock": False, "served_model": "Qwen/Qwen2.5-0.5B-Instruct", "tp": 1, "pp": 1, "max_model_len": 2048,
                                                  "gpus": [], "sdk": {}, "capabilities": {}})


def test_registration_is_verified_by_read_after_write_and_reports_scope(world):
    api = FirebaseApi(_cfg(world["token"]))
    events = []
    api.on_event = lambda name, **f: events.append(name)
    reg = _register(api)
    assert reg["verified"] is True and reg["workspace_id"] == WS and reg["project_id"] == PRJ and reg["runtime_name"] == "kaggle"
    assert events[:3] == ["registration_started", "registration_committed", "registration_verified"]
    rt = world["admin"].get(f"workspaces/{WS}/runtimes/{RT}")
    run = world["admin"].get(f"workspaces/{WS}/runs/{reg['run_id']}")
    assert rt["activeRunId"] == reg["run_id"] and rt["projectId"] == PRJ and run["projectId"] == PRJ and run["runtimeId"] == RT and run["status"] == "active"
    who = api.whoami()
    assert who["runtime_project_id"] == PRJ and who["active_run_id"] == reg["run_id"] and api.scope_problems(who) == []


def test_a_clean_stop_ends_the_run_and_history_stays(world):
    api = FirebaseApi(_cfg(world["token"]))
    first = _register(api)["run_id"]
    assert api.end_run("ended") is True
    assert world["admin"].get(f"workspaces/{WS}/runs/{first}")["status"] == "ended"
    assert api.end_run("ended") is False                                      # idempotent: an ended run is never rewritten (rules: active only)
    second = _register(api)["run_id"]                                         # a new session keeps the older run readable as history
    assert world["admin"].get(f"workspaces/{WS}/runs/{first}")["status"] == "ended"
    assert world["admin"].get(f"workspaces/{WS}/runs/{second}")["status"] == "active"


def test_registration_verification_rejects_a_document_from_another_project(world):
    api = FirebaseApi(_cfg(world["token"]))
    reg = _register(api)
    world["admin"].commit([world["admin"].write(f"workspaces/{WS}/runtimes/{RT}", {"projectId": "another-project"})])   # simulated drift (admin only)
    with pytest.raises(ApiError) as e:
        api.verify_registration(reg["run_id"])
    assert e.value.code == "registration_unverified" and "projectId" in e.value.message
    assert any("runtime document project" in p for p in api.scope_problems())


def test_a_job_for_another_project_runtime_is_never_claimed(world):
    """Same workspace, same display name, different runtime id: a job for runtime B is invisible to runtime A's connector."""
    a = world["admin"]
    now = datetime.now(timezone.utc)
    a.commit([a.write(f"workspaces/{WS}/projects/p2", {"name": "kaggle", "createdBy": world["uid"], "createdAt": now, "archivedAt": None}, mask=False),
              a.write(f"workspaces/{WS}/runtimes/rt2", {"projectId": "p2", "name": "kaggle", "isMock": False, "servedModel": None, "tp": None, "pp": None,
                                                         "maxModelLen": None, "capabilities": {}, "binaryIdentity": {}, "lastHeartbeatAt": None, "registeredAt": None,
                                                         "disabled": False, "activeRunId": None, "createdBy": world["uid"], "createdAt": now}, mask=False),
              a.write(f"workspaces/{WS}/jobs/job-other-rt", {"projectId": "p2", "conversationId": "c1", "runtimeId": "rt2", "requestedBy": world["uid"], "status": "pending",
                                                              "request": {"messages": [], "maxTokens": 8, "temperature": 0.0, "model": None}, "attempt": 0, "maxAttempts": 2,
                                                              "leaseOwner": None, "leaseExpiresAt": None, "lastEventSeq": 0, "eventCount": 0, "textChars": 0, "createdAt": now},
                      mask=False)])
    api = FirebaseApi(_cfg(world["token"]))
    _register(api)
    assert api.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"] is None
    assert a.get(f"workspaces/{WS}/jobs/job-other-rt")["status"] == "pending"


# ------------------------------------------------------------------ 2026-12-02: durable completion evidence (real runner, real rules)
class _CountingVllm:
    """Isolated test double for the vLLM counter: it moves only when the echo model below generates."""
    def __init__(self):
        self.n = 0.0
        self.last_error = None

    def generation_tokens(self):
        return self.n

    def sample(self):
        return None


class _CountingEcho(_EchoLlm):
    def __init__(self, chunks, vllm):
        super().__init__(chunks)
        self.vllm = vllm

    def stream(self, messages, *, max_tokens, temperature, model):
        for c in self.chunks:
            self.vllm.n += 1
            yield c


def _faulty_opener(plan):
    """Injects faults into the TERMINAL commit only (the one that creates the assistant message). plan: list consumed per terminal commit:
    'ok' | 'refuse' (never sent) | 'lose' (applied by Firestore, response lost)."""
    def opener(req, timeout):
        terminal = req.full_url.endswith(":commit") and req.data and b"/messages/a_" in req.data
        action = plan.pop(0) if terminal and plan else "ok"
        if action == "refuse":
            raise urllib.error.URLError("injected: commit never sent")
        resp = urllib.request.urlopen(req, timeout=timeout)
        if action == "lose":
            resp.read()
            resp.close()
            raise urllib.error.URLError("injected: response lost after commit")
        return resp
    return opener


def _run_jobs(world, tmp_path, job_ids, plan=()):
    cfg = _cfg(world["token"], f"inst-{uuid.uuid4().hex[:6]}")
    cfg.flush_interval_s, cfg.claim_poll_s, cfg.claim_poll_idle_s, cfg.heartbeat_interval_s = 0.01, 0.2, 0.2, 30.0
    session = FirebaseSession(parse_runtime_token(world["token"]), opener=_faulty_opener(list(plan)))
    api, vllm = FirebaseApi(cfg, session=session), _CountingVllm()
    diag = DiagLog(tmp_path / "diag.jsonl")
    c = Connector(cfg, api, _CountingEcho(["Hel", "lo"], vllm), None, vllm, Spool(str(tmp_path / "spool"), 1_000_000),
                  features={"jobs"}, diag=diag, sleep=lambda s: time.sleep(min(s, 0.05)))
    c.start()
    try:
        for i, jid in enumerate(job_ids):
            if i:
                time.sleep(2.1)                                              # admission control in the rules: 2 s between prompts
            _submit(world, jid)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not any(e.get("event") == "local_inference_completed" and e.get("job_id") == jid for e in _events(tmp_path / "diag.jsonl")):
                time.sleep(0.1)
    finally:
        c.stop()
    events = _events(tmp_path / "diag.jsonl")
    return c, events, {j["job_id"]: j for j in job_evidence(events)}


def test_a_completed_job_is_verified_by_read_back(world, tmp_path):
    c, events, jobs = _run_jobs(world, tmp_path, ["job-verify-01"])
    j = jobs["job-verify-01"]
    assert j["accepted"], j
    assert j["generation_delta"] == 2 and j["runtime_id"] == RT and j["run_id"] == c.run_id and c.stats["jobs_verified"] == 1
    names = [e["event"] for e in events if e.get("job_id") == "job-verify-01"]
    assert names.index("job_claimed") < names.index("local_inference_started") < names.index("job_events_committed") < names.index("job_completed") < names.index("job_verified")


def test_events_uploaded_but_terminal_write_fails_is_not_success(world, tmp_path):
    c, _, jobs = _run_jobs(world, tmp_path, ["job-verify-02"], plan=["refuse"] * 10)
    j = jobs["job-verify-02"]
    a = world["admin"]
    assert j["claimed"] and j["inference_started"] and j["events_committed"]
    assert not j["accepted"] and not j["verified"] and not j["completion_committed"] and j["outcome"] == "unverified"
    assert "status is succeeded" in j["problems"]
    assert a.get(f"workspaces/{WS}/jobs/job-verify-02")["status"] == "running"
    assert a.get(f"workspaces/{WS}/conversations/c1/messages/a_job-verify-02") is None
    assert c.stats["jobs_failed"] == 1 and c.stats["jobs_verified"] == 0


def test_a_transient_completion_failure_is_retried_and_then_verified(world, tmp_path):
    _, _, jobs = _run_jobs(world, tmp_path, ["job-verify-03"], plan=["refuse", "refuse"])
    assert jobs["job-verify-03"]["accepted"], jobs


def test_a_lost_completion_response_is_idempotent_not_duplicated(world, tmp_path):
    _, events, jobs = _run_jobs(world, tmp_path, ["job-verify-04"], plan=["lose"])
    assert jobs["job-verify-04"]["accepted"], jobs
    assert [e.get("idempotent") for e in events if e.get("event") == "job_completed"] == [True]          # the retry found it already committed
    assert world["admin"].get(f"workspaces/{WS}/conversations/c1/messages/a_job-verify-04")["content"] == "Hello"


def test_multiple_distinct_jobs_are_each_verified(world, tmp_path):
    c, _, jobs = _run_jobs(world, tmp_path, ["job-multi-001", "job-multi-002"])
    assert len(jobs) == 2 and all(j["accepted"] for j in jobs.values()) and c.stats["jobs_verified"] == 2


def test_verification_rejects_a_job_this_process_did_not_commit(world):
    api = FirebaseApi(_cfg(world["token"]))
    assert api.verify_completion("never-attempted")["verified"] is False


# ------------------------------------------------------------------ 2026-12-02: the supervised live connector end to end (emulator, mock runtime)
@pytest.fixture()
def mock_world(world):
    a, now = world["admin"], datetime.now(timezone.utc)
    email, pw = f"rt-{uuid.uuid4().hex[:8]}@runtimes.invalid", uuid.uuid4().hex
    uid = _sign_up(email, pw, verified=False)
    a.commit([a.write(f"workspaces/{WS}/runtimes/rtM", {"projectId": PRJ, "name": "kaggle", "isMock": True, "servedModel": None, "tp": None, "pp": None,
                                                        "maxModelLen": None, "capabilities": {}, "binaryIdentity": {}, "lastHeartbeatAt": None, "registeredAt": None,
                                                        "disabled": False, "activeRunId": None, "createdBy": world["uid"], "createdAt": now}, mask=False),
              a.write(f"runtimeIdentities/{uid}", {"workspaceId": WS, "projectId": PRJ, "runtimeId": "rtM", "isMock": True, "label": "emu", "createdBy": world["uid"],
                                                   "createdAt": now, "expiresAt": now + timedelta(days=1), "revoked": False, "revokedAt": None}, mask=False)])
    return {**world, "mock_token": make_runtime_token(KEY, PROJECT, email, pw, WS, PRJ, "rtM")}


def _live(mock_world, tmp_path, monkeypatch):
    for k, v in {"ENIGMA_HEARTBEAT_S": "1", "ENIGMA_UPLOAD_S": "1", "ENIGMA_CLAIM_POLL_S": "0.5", "ENIGMA_CLAIM_POLL_IDLE_S": "1", "ENIGMA_MOCK_TOKEN_DELAY_S": "0.01"}.items():
        monkeypatch.setenv(k, v)
    return LiveConnector(tmp_path, token_getter=lambda: mock_world["mock_token"], vllm_url="http://127.0.0.1:9", model="mock-model", mode="mock",
                         extra_args=("--gpu-interval", "0.3", "--vllm-interval", "0.5", "--upload-interval", "1"))


SCOPE = {"workspace_id": WS, "project_id": PRJ, "runtime_id": "rtM"}


def _wait_verdict(lc, n, want="PLAYGROUND_PASS", timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = lc.playground_verdict(n)
        if v[0] == want:
            return v
        time.sleep(0.3)
    return lc.playground_verdict(n)


def test_live_connector_serves_two_prompts_then_stops_cleanly_and_history_remains(mock_world, tmp_path, monkeypatch):
    a, lc = mock_world["admin"], _live(mock_world, tmp_path, monkeypatch)
    lc.start_verified(120, SCOPE, registration_timeout_s=30, heartbeat_timeout_s=30, upload_timeout_s=30)
    try:
        assert lc.connector_state()[0] == "CONNECTOR_HEALTHY" and lc.playground_verdict(2)[0] == "PLAYGROUND_NOT_TESTED"
        run = lc.status()["run_id"]
        _submit(mock_world, "job-live-0001", runtime="rtM")
        assert _wait_verdict(lc, 2, "PLAYGROUND_PARTIAL")[0] == "PLAYGROUND_PARTIAL", lc.job_evidence()
        time.sleep(2.1)
        _submit(mock_world, "job-live-0002", runtime="rtM")
        assert _wait_verdict(lc, 2)[0] == "PLAYGROUND_PASS", lc.job_evidence()
        assert lc.running                                                    # keeps serving: it does not stop after a successful job
    finally:
        first, second = lc.stop(), lc.stop()                                 # explicit and repeated stop
    assert first["state"] == "CONNECTOR_STOPPED" and first["run_closed"] and second["returncode"] == 0
    assert lc.playground_verdict(2)[0] == "PLAYGROUND_PASS"
    assert a.get(f"workspaces/{WS}/runs/{run}")["status"] == "ended"
    assert a.get(f"workspaces/{WS}/jobs/job-live-0001")["status"] == "succeeded"


def test_session_timeout_ends_the_run(mock_world, tmp_path, monkeypatch):
    lc = _live(mock_world, tmp_path, monkeypatch)
    lc.start_verified(30, SCOPE, registration_timeout_s=30, heartbeat_timeout_s=20, upload_timeout_s=20)
    run = lc.status()["run_id"]
    deadline = time.monotonic() + 60
    while lc.running and time.monotonic() < deadline:
        time.sleep(0.5)
    assert lc.connector_state() == ("CONNECTOR_STOPPED", "session limit reached")
    assert mock_world["admin"].get(f"workspaces/{WS}/runs/{run}")["status"] == "ended"


def test_process_death_is_failure_and_a_restart_aborts_only_the_dead_run(mock_world, tmp_path, monkeypatch):
    a, lc = mock_world["admin"], _live(mock_world, tmp_path, monkeypatch)
    lc.start_verified(120, SCOPE, registration_timeout_s=30, heartbeat_timeout_s=30, upload_timeout_s=30)
    dead_run = lc.status()["run_id"]
    os.kill(lc.proc.status()["pid"], signal.SIGKILL)
    lc.proc.wait(10)
    assert lc.connector_state()[0] == "CONNECTOR_FAILED" and lc.playground_verdict()[0] == "CONNECTOR_FAILED"
    assert a.get(f"workspaces/{WS}/runs/{dead_run}")["status"] == "active"                  # nobody could close it
    lc.stop()
    lc.start_verified(120, SCOPE, registration_timeout_s=30, heartbeat_timeout_s=30, upload_timeout_s=30)
    try:
        new_run = lc.status()["run_id"]
        assert a.get(f"workspaces/{WS}/runs/{dead_run}")["status"] == "aborted" and a.get(f"workspaces/{WS}/runs/{new_run}")["status"] == "active"
    finally:
        lc.stop()
    assert a.get(f"workspaces/{WS}/runs/{new_run}")["status"] == "ended" and a.get(f"workspaces/{WS}/runs/{dead_run}")["status"] == "aborted"


@pytest.mark.parametrize("prompts,expected", [(2, "PLAYGROUND_PASS"), (1, "PLAYGROUND_PARTIAL"), (0, "PLAYGROUND_NOT_TESTED")])
def test_notebook_03_acceptance_window_and_shutdown_cells_with_the_real_live_connector(mock_world, tmp_path, monkeypatch, prompts, expected):
    """The generated 03-7b / 03-8 cell sources run against a real supervised connector: prompts arrive while 03-7b is waiting ("Run All")."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("nb03_cells", Path(__file__).resolve().parents[2] / "scripts" / "kaggle_cells" / "nb03_firebase.py")
    cells = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cells)
    results: dict[str, dict] = {}
    lc = _live(mock_world, tmp_path, monkeypatch)

    class Serverctl:
        def safe_stop(self, server):
            assert not lc.running, "the connector is stopped before the model server"
            return {"action": "package_stop", "report": {"group_gone": True}}

    def put(step, status, reason, **_):
        results[step] = {"status": status, "reason": reason}

    ns = {"RESULTS": results, "record": put, "verdict": put, "require": lambda *a: None, "mark": lambda *a, **k: None, "rmark": lambda *a, **k: True,
          "redact": lambda s: s, "gpu_query": dict, "json": json, "time": time, "pathlib": __import__("pathlib"), "ATTEMPT_DIR": str(tmp_path),
          "server": type("S", (), {"health": lambda self: True})(), "serverctl": Serverctl(), "DiagnosticStop": RuntimeError, "live": lc,
          "api": type("A", (), {"project": PRJ, "rt": "rtM"})(), "SESSION_MODE": "FINITE_ACCEPTANCE", "NO_PROMPT_TEST": False}

    def human():
        for i in range(prompts):
            time.sleep(2.5)
            _submit(mock_world, f"job-cell-{i}001", runtime="rtM")

    lc.start_verified(120, SCOPE, registration_timeout_s=30, heartbeat_timeout_s=30, upload_timeout_s=30)
    th = threading.Thread(target=human)
    try:
        th.start()
        window = cells.LIVE_STATUS if prompts == 2 else cells.LIVE_STATUS.replace("WAIT_MINUTES = 20", "WAIT_MINUTES = 0.3")
        exec(window, ns)
        th.join()
        assert results["playground"]["status"] == expected, lc.job_evidence()
        assert lc.running, "the acceptance window never stops the connector itself"
        exec(cells.SHUTDOWN, ns)
    finally:
        th.join()
        lc.stop()
    assert results["playground"]["status"] == expected and results["connector_shutdown"]["status"] == "PASS" and results["server_shutdown"]["status"] == "PASS"
    evidence = json.loads((tmp_path / "job-evidence.json").read_text())
    assert len([j for j in evidence["jobs"] if j["accepted"]]) == prompts


def test_streaming_hot_path_writes_without_reading_first_and_stores_finish_reason(world):
    """Real rules: after a claim each batch is ONE commit; a Stop in between is still seen (the updateTime precondition fails)."""
    _submit(world, "job-hot-0001")
    api = FirebaseApi(_cfg(world["token"]))
    api.post("/api/v1/jobs/claim", {"lease_seconds": 30})
    calls, real = [], api.s._http

    def counting(method, url, *a, **k):
        calls.append((method, url.rsplit(":", 1)[-1] if ":commit" in url or ":runQuery" in url else "document"))
        return real(method, url, *a, **k)

    api.s._http = counting                                                    # type: ignore[method-assign]
    for seq in (1, 2, 3):
        r = api.post("/api/v1/jobs/job-hot-0001/events", {"events": [{"event_seq": seq, "kind": "delta", "text": str(seq)}]})
        assert r["last_event_seq"] == seq and r["cancel_requested"] is False
    assert calls == [("POST", "commit")] * 3
    u = _user_session(world)
    u.commit([u.write(f"workspaces/{WS}/jobs/job-hot-0001", {"status": "cancel_requested", "cancelRequestedAt": SERVER_TIME})])
    r = api.post("/api/v1/jobs/job-hot-0001/events", {"events": [{"event_seq": 4, "kind": "delta", "text": "4"}]})
    assert r["cancel_requested"] is True and r["last_event_seq"] == 4
    api.post("/api/v1/jobs/job-hot-0001/ack-cancel")
    assert world["admin"].get(f"workspaces/{WS}/conversations/c1/messages/a_job-hot-0001")["content"] == "1234"


def test_finish_reason_and_timing_are_accepted_by_the_rules(world):
    from enigma_connector.sse import Finish
    _submit(world, "job-fin-0001")
    api = FirebaseApi(_cfg(world["token"]))
    claimed = api.post("/api/v1/jobs/claim", {"lease_seconds": 30})["job"]
    api.cfg.flush_interval_s, api.cfg.timing = 0.01, True
    assert JobExecutor(api, _EchoLlm(["cut ", "off", Finish("length")]), api.cfg).run(claimed) == "succeeded"
    a = world["admin"]
    assert a.get(f"workspaces/{WS}/jobs/job-fin-0001")["result"]["finish_reason"] == "length"
    meta = a.get(f"workspaces/{WS}/conversations/c1/messages/a_job-fin-0001")["meta"]
    assert meta["measured"]["finish_reason"] == "length" and meta["measured"]["timing"]["schema"] == 1
