"""Connector <-> Firebase integration against the Emulator Suite (Auth + Firestore) with the PRODUCTION Security Rules.

Run:  firebase emulators:exec --only auth,firestore --project demo-enigma "python3.13 -m pytest -q tests/firebase_emulator"
Skipped unless FIRESTORE_EMULATOR_HOST and FIREBASE_AUTH_EMULATOR_HOST are set. The project id has the `demo-` prefix, so nothing here can
reach a real Firebase project. The LLM is a deterministic in-process test double: synthetic data only inside this isolated test,
never presented as inference or telemetry evidence.
"""
from __future__ import annotations

import hashlib
import json
import time
import os
import threading
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from enigma_connector.config import Config
from enigma_connector.firebase import SERVER_TIME, FirebaseApi, FirebaseSession, make_runtime_token, parse_runtime_token
from enigma_connector.http import ApiError, AuthError
from enigma_connector.jobs import JobExecutor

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


def _submit(world, job_id, content="Say hi"):
    """Exactly the batch the browser sends (web/lib/firebase/data.ts submitJob), authenticated as the member, rules enforced."""
    s = _user_session(world)
    s.commit([
        s.write(f"workspaces/{WS}/jobs/{job_id}", {
            "projectId": PRJ, "conversationId": "c1", "runtimeId": RT, "requestedBy": world["uid"], "status": "pending",
            "request": {"messages": [{"role": "user", "content": content}], "maxTokens": 32, "temperature": 0.0, "model": None},
            "attempt": 0, "maxAttempts": 2, "leaseOwner": None, "leaseExpiresAt": None, "lastEventSeq": 0, "eventCount": 0, "textChars": 0,
            "createdAt": SERVER_TIME, "claimedAt": None, "firstTokenAt": None, "finishedAt": None, "cancelRequestedAt": None, "errorCode": None,
            "errorMessage": None, "result": None, "assistantMessageId": None, "userMessageId": f"u_{job_id}"}, mask=False, exists=False),
        s.write(f"workspaces/{WS}/conversations/c1/messages/u_{job_id}", {"role": "user", "content": content, "jobId": job_id, "meta": {}, "createdAt": SERVER_TIME},
                mask=False, exists=False),
        s.write(f"workspaces/{WS}/conversations/c1", {"updatedAt": SERVER_TIME, "runtimeId": RT}),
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
