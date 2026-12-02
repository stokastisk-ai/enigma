"""Notebook 03 cells for the Firebase integration (imported by scripts/build_kaggle_firebase_notebooks.py; the strings are notebook source).

2026-12-01 redesign after attempt 20261130T193810Z-820b6b2d:
  * 03-1 checks the key's Firestore SCOPE and the job-claim query BEFORE any GPU work (missing index -> PRODUCTION_INDEX_NOT_READY).
  * 03-6 QUICK_SMOKE is event-driven (one child, ends when the evidence is in); EXTENDED_STABILITY keeps the earlier isolated sequence.
  * 03-7 LIVE_PLAYGROUND runs a supervised background connector for an interactive session instead of one finite 420 s window.
  * A healthy connector without a human prompt is CONNECTOR_HEALTHY + PLAYGROUND_NOT_TESTED (recorded, not raised); real failures still raise.
"""

RECORD = r'''# Non-raising result record for honest non-PASS outcomes that are not failures (PLAYGROUND_NOT_TESTED, CONNECTOR_HEALTHY, ...).
# verdict() still raises DiagnosticStop for every FAIL / INCONCLUSIVE.
def record(step, status, reason, **evidence):
    RESULTS[step] = {"status": status, "reason": reason, "attempt": ATTEMPT, **evidence}
    mark("record", step=step, status=status, reason=reason, **evidence)
    print(f"RESULT {step}: {status} | {reason}", flush=True)
'''

GATE = r'''# 03-1. PRODUCTION READINESS before any GPU work: connector provenance, the key, its Firestore scope, real mode, Firestore connectivity and the
# runtime-facing query (the exact job-claim query) - so a missing index or a wrong project costs no GPU quota. The DASHBOARD's own indexes are
# checked by the owner with scripts/audit_firestore_indexes.py --live (an admin diagnostic); this runtime identity is deliberately not allowed to.
api = firebase_api()                       # fetch_connector() verified the commit SHA and the resolved import path
verdict("runtime_token_preflight", "PASS", "ENIGMA_RUNTIME_TOKEN present, efb1 format, project engima-60fb0 (value never shown)")
try:
    who = api.whoami()
except Exception as e:                                                            # noqa: BLE001
    verdict("runtime_identity", "FAIL", f"identity rejected: {type(e).__name__} {redact(str(e))[:160]}")
if who["is_mock"]:
    verdict("runtime_identity", "FAIL", "this key belongs to a MOCK runtime; notebook 03 needs a real GPU runtime key")
SCOPE = {"firebase_project": who["firebase_project"], "database": who["database"], "workspace_id": api.ws, "project_id": api.project, "runtime_id": api.rt,
         "runtime_name": who.get("runtime_name"), "registered_before": who["status"] == "registered", "active_run_id": who.get("active_run_id")}
print(json.dumps(SCOPE, indent=1, default=str), flush=True)
pathlib.Path(f"{ATTEMPT_DIR}/runtime-scope.json").write_text(redact(json.dumps({**SCOPE, "connector_revision": CONNECTOR_REV}, indent=1, default=str)))
verdict("runtime_identity", "PASS", f"runtime {who['runtime_id'][:8]}… (real), Firestore backend")
problems = api.scope_problems(who)
verdict("runtime_scope", "PASS" if not problems else "FAIL",
        "; ".join(problems) or f"workspace {api.ws[:8]}… / project {api.project[:8]}… / runtime {api.rt[:8]}… consistent in Firestore")
from enigma_connector.http import ApiError as _ApiError
try:
    api.s.query(api.base, "jobs", [("runtimeId", "EQUAL", api.rt), ("status", "EQUAL", "pending")], [("createdAt", "ASCENDING")], limit=1)
except _ApiError as e:
    if e.code == "missing_index":
        record("production_index", "PRODUCTION_INDEX_NOT_READY", "the job-claim query needs a Firestore index that is missing or building")
        raise DiagnosticStop("PRODUCTION_INDEX_NOT_READY: deploy firebase/firestore.indexes.json and wait for READY (audit_firestore_indexes.py --live)")
    verdict("runtime_query", "FAIL", f"job-claim query rejected: {e.status} {e.code}")
verdict("runtime_query", "PASS", "job-claim query served by Firestore (index present)")
first = rcheck("diag_endpoint", "nb03_begin", stage="gate", note="firebase integration")
verdict("diag_endpoint", "PASS", f"durable marker acknowledged (seq {first.get('seq')})")
'''

STAGES = r'''# 03-6. Connector smoke test. Supervised subprocesses only (never this kernel). Firebase acceptance thresholds live in the reviewed connector
# (stage_runner.CADENCE_DIVISORS), so nothing here patches the connector.
#   QUICK_SMOKE        (default) ONE child with every subsystem; it ends as soon as registration (verified by read-after-write), 2 heartbeats,
#                      2 job polls, 1 telemetry batch, GPU and vLLM samples are all acknowledged (35 s minimum, 240 s maximum; ~70 s typical).
#   EXTENDED_STABILITY the earlier isolated sequence (nvml, vllm, register, heartbeat, idle jobs, telemetry) with fixed observation windows.
# Keep the Playground idle until 03-7. A stage result is reused only when attempt, connector revision, runtime, vLLM server and model are unchanged.
CONNECTOR_TEST_MODE = "QUICK_SMOKE"            # "QUICK_SMOKE" | "EXTENDED_STABILITY"
from enigma_connector.stage_runner import run_stage, MarkerLog
from enigma_connector import serverctl
INTERVAL_ARGS = ("--gpu-interval", "1.0", "--vllm-interval", "2.0", "--upload-interval", "30.0")
EXTENDED_ORDER = ("nvml", "vllm", "register", "heartbeat", "jobs", "telemetry")
DURATION = {"nvml": 30, "vllm": 30, "register": 0, "heartbeat": 130, "jobs": 60, "telemetry": 100, "smoke": 240}
assert CONNECTOR_TEST_MODE in ("QUICK_SMOKE", "EXTENDED_STABILITY"), CONNECTOR_TEST_MODE


def token_getter():
    t, res = get_runtime_token()
    if t is None:
        raise ValueError(f"ENIGMA_RUNTIME_TOKEN {res['code']}")
    return t


def stage_key():
    return {"attempt": ATTEMPT, "rev": CONNECTOR_REV, "runtime_id": api.rt, "server_pid": server.pid, "model": MODEL}


def stage(name):
    require("local_inference", "runtime_identity", "runtime_scope", "runtime_query")
    prev = RESULTS.get(f"stage_{name}", {})
    if prev.get("status") == "PASS" and prev.get("key") == stage_key():
        print(f"[03-6] {name}: reused (same attempt, connector revision, runtime, server and model)", flush=True)
        return prev
    assert server.health(), "local vLLM unhealthy"
    cloud = name not in ("nvml", "vllm")
    rcheck(f"stage_{name}_marker", f"before_stage_{name}", stage=name, phase="before")
    res = run_stage(name, token_getter=token_getter if cloud else None, vllm_url=server.base_url, model=MODEL, tp=1, server=server, duration=DURATION[name],
                    workdir=f"{ATTEMPT_DIR}/stages", extra_args=INTERVAL_ARGS, markers=MarkerLog(f"{ATTEMPT_DIR}/markers.jsonl", echo=print))
    stats = (res.get("summary") or {}).get("stats") or {}
    failed = [c[0] for c in res["checks"] if not c[1]]
    if name == "jobs" and (stats.get("jobs_done") or stats.get("jobs_failed")):
        failed.append("the idle job stage must not run a job")
    status = "PASS" if not failed else "FAIL"
    rmark(f"after_stage_{name}", stage=name, phase="after", exit_code=res["exit"]["returncode"], verdict=status, stats=stats, elapsed_s=res.get("elapsed_s"))
    verdict(f"stage_{name}", status, f"rc={res['exit']['returncode']} elapsed={res.get('elapsed_s')}s failed={failed}", key=stage_key(),
            run_id=(res.get("summary") or {}).get("run_id"), stats=stats, cadence=res.get("cadence"))
    return res


t0_smoke = time.monotonic()
for _name in (("smoke",) if CONNECTOR_TEST_MODE == "QUICK_SMOKE" else EXTENDED_ORDER):
    stage(_name)
verdict("connector_stages", "PASS", f"{CONNECTOR_TEST_MODE} passed in {time.monotonic() - t0_smoke:.0f}s (not a soak test)", mode=CONNECTOR_TEST_MODE)
'''

LIVE = r'''# 03-7. LIVE_PLAYGROUND: start ONE supervised background connector, verify it, then leave it serving. The cell returns while the connector keeps
# running; re-run 03-7b for status. If any startup check fails the connector this cell started is STOPPED, and the cell can simply be run again.
# The connector exits by itself after SESSION_MINUTES, and also if this kernel dies.
SESSION_MINUTES = 60                           # bounded lifetime of the live connector (Kaggle's own session limits still apply)
from enigma_connector.live import LiveConnector, LiveStartupError
require("connector_stages", "runtime_scope", "local_inference")
assert server.health(), "the local vLLM server is not healthy"
if globals().get("live") is not None and live.running:
    raise DiagnosticStop("a live connector from this attempt is already running: use 03-7b for status or 03-8 to stop it")
for _k in ("live_registration", "live_scope", "live_heartbeat", "live_telemetry", "live_health", "connector_health", "connector_shutdown", "playground"):
    RESULTS.pop(_k, None)                      # results of an earlier start in this attempt never carry over
live = LiveConnector(f"{ATTEMPT_DIR}/live", token_getter=token_getter, vllm_url=server.base_url, model=MODEL, tp=1, extra_args=INTERVAL_ARGS)
record("connector_health", "CONNECTOR_STARTING", "starting the supervised connector")
try:
    st = live.start_verified(SESSION_MINUTES * 60, {"workspace_id": api.ws, "project_id": api.project, "runtime_id": api.rt},
                             on_step=lambda step, why: verdict(f"live_{step}", "PASS", why))
except LiveStartupError as e:
    pathlib.Path(f"{ATTEMPT_DIR}/live-startup-failure.json").write_text(redact(json.dumps(e.diagnostics, indent=1, default=str)))
    print(redact(json.dumps(e.diagnostics, default=str))[-4000:], flush=True)
    record("connector_health", "CONNECTOR_FAILED", e.detail)
    verdict(f"live_{e.stage}", "FAIL", f"{e.detail}. The connector was stopped; fix the cause and run this cell again.")
rmark("live_connector_started", stage="live", pid=st["pid"], run_id=st["run_id"], session_minutes=SESSION_MINUTES)
record("connector_health", "CONNECTOR_HEALTHY", "registered, scope verified, heartbeating and uploading telemetry", run_id=st["run_id"])
print("=" * 100)
print(f"""LIVE CONNECTOR READY: Playground prompts are served for up to {SESSION_MINUTES} min (until 03-8).
  connector pid      {st['pid']}
  connector revision {CONNECTOR_REV}
  Firebase project   {SCOPE['firebase_project']} (database {SCOPE['database']})
  workspace id       {api.ws}
  Enigma project id  {api.project}
  runtime            {SCOPE['runtime_name']}  id {api.rt}
  run id             {st['run_id']}

  1. Open https://engima-60fb0.web.app/app/runtimes and select the project whose id starts with {api.project[:8]}.
     Runtime names are not unique: the runtime card shows its id; it must start with {api.rt[:8]} and read Online.
  2. Open https://engima-60fb0.web.app/app/playground, check the header shows ({api.rt[:8]}), and send at least TWO short prompts.
  3. Re-run 03-7b for status; run 03-8 when you are done.""")
print("=" * 100, flush=True)
'''

LIVE_STATUS = r'''# 03-7b. Status of the live connector (re-run freely; it never stops anything unless STOP_AFTER_REQUIRED_JOBS). A job counts only after the
# connector read it back from Firestore (terminal state, committed reply, streamed events) and the vLLM generated-token counter rose.
REQUIRED_DISTINCT_JOBS = 2                     # PLAYGROUND_PASS needs this many distinct verified Playground jobs
WAIT_MINUTES = 0                               # >0: keep polling until the required jobs are verified, a failure, or this many minutes
STOP_AFTER_REQUIRED_JOBS = False               # True = finite acceptance test: stop the connector once PLAYGROUND_PASS
require("live_registration")
t_end = time.monotonic() + WAIT_MINUTES * 60
while True:
    st = live.status()
    state, state_why = live.connector_state()
    print(time.strftime("%H:%M:%S"), state, "|", json.dumps({k: st[k] for k in ("pid", "run_id", "heartbeats_ok", "last_heartbeat_age_s", "telemetry_uploads",
          "claim_polls", "jobs_claimed", "jobs_accepted", "jobs_failed", "jobs_in_flight")}, default=str), "| vLLM", "healthy" if server.health() else "UNHEALTHY", flush=True)
    for j in live.job_evidence():
        print("   job", j["job_id"], "| outcome", j["outcome"], "| verified", j["verified"], "| generated tokens +", j["generation_delta"],
              "| missing", j["missing"] or "-", "| problems", j["problems"] or "-", flush=True)
    pv, why = live.playground_verdict(REQUIRED_DISTINCT_JOBS)
    if pv in ("PLAYGROUND_PASS", "PLAYGROUND_FAIL", "CONNECTOR_FAILED", "CONNECTOR_STOPPED") or time.monotonic() >= t_end:
        break
    time.sleep(20)
record("playground", pv, why)
if state == "CONNECTOR_FAILED":
    record("connector_health", state, state_why)
print(f"PLAYGROUND: {pv} | {why}", flush=True)
if pv == "PLAYGROUND_PASS" and STOP_AFTER_REQUIRED_JOBS:
    print("finite acceptance mode: stopping the connector", live.stop()["state"], flush=True)
'''

SHUTDOWN = r'''# 03-8. Safe shutdown (idempotent): the connector FIRST (it flushes telemetry and marks ITS OWN run 'ended'), then the vLLM server with the
# build-5-safe orchestration from the reviewed connector. Only processes started by this attempt are signalled. The Playground verdict is taken
# again AFTER stopping, so work interrupted by the shutdown is never reported as anything but a failure.
if globals().get("live") is not None and live.proc is not None:
    rep_live = live.stop(grace_s=20)
    mark("live_connector_stopped", report={k: v for k, v in rep_live.items() if k != "final"})
    state, why = live.connector_state()
    clean = state == "CONNECTOR_STOPPED" and rep_live.get("run_closed")
    record("connector_shutdown", "PASS" if clean else "FAIL", f"{state}: {why}; own run closed: {rep_live.get('run_closed')}")
    pv, pwhy = live.playground_verdict(globals().get("REQUIRED_DISTINCT_JOBS", 2))
    record("playground", pv, pwhy)
    pathlib.Path(f"{ATTEMPT_DIR}/job-evidence.json").write_text(redact(json.dumps({"run_id": rep_live["final"]["run_id"], "jobs": live.job_evidence(), "verdict": [pv, pwhy]}, indent=1)))
    pathlib.Path(f"{ATTEMPT_DIR}/shutdown-report.json").write_text(redact(json.dumps(rep_live, indent=1, default=str)))
if RESULTS.get("server_shutdown", {}).get("status") == "PASS":
    print("server already stopped in this attempt", flush=True)
else:
    rep = serverctl.safe_stop(server)
    mark("server_safe_stop", report=rep, **gpu_query())
    ok = rep.get("action") == "package_stop" and rep.get("report", {}).get("group_gone")
    rmark("shutdown_done", stage="shutdown", phase="after", verdict="PASS" if ok else "FAIL")
    verdict("server_shutdown", "PASS" if ok else "FAIL", f"{rep.get('action')}")
'''

OVERALL = r'''# 03-9. Honest acceptance. Each layer is reported separately; END_TO_END needs verified Playground jobs served by this connector.
S = lambda k: RESULTS.get(k, {}).get("status", "NOT_RUN")                                    # noqa: E731
layers = {
    "PLATFORM": S("environment"),
    "SDK": "PASS" if S("wheel_verified") == S("install") == S("server_start") == "PASS" else "FAIL",
    "LOCAL_INFERENCE": S("local_inference"),
    "FIREBASE_AUTH": "PASS" if S("runtime_identity") == S("runtime_scope") == "PASS" else "FAIL",
    "PRODUCTION_INDEX": "PRODUCTION_INDEX_NOT_READY" if S("production_index") == "PRODUCTION_INDEX_NOT_READY" else S("runtime_query"),
    "REGISTRATION": S("live_registration"),
    "HEARTBEAT": S("live_heartbeat"),
    "TELEMETRY": S("live_telemetry"),
    "PLAYGROUND": S("playground") if S("playground") != "NOT_RUN" else "PLAYGROUND_NOT_TESTED",
    "CONNECTOR_SHUTDOWN": S("connector_shutdown"),
    "SERVER_SHUTDOWN": S("server_shutdown"),
}
infra = [v for k, v in layers.items() if k != "PLAYGROUND"]
failed = any(v in ("FAIL", "CONNECTOR_FAILED", "PLAYGROUND_FAIL") for v in layers.values())
if all(v == "PASS" for v in infra) and layers["PLAYGROUND"] == "PLAYGROUND_PASS":
    outcome = "END_TO_END_PASS"
elif all(v == "PASS" for v in infra) and layers["PLAYGROUND"] == "PLAYGROUND_NOT_TESTED":
    outcome = "CONNECTOR_HEALTHY_PLAYGROUND_NOT_TESTED"
else:
    outcome = "FAIL" if failed else "INCONCLUSIVE"
fin = rmark("overall", stage="overall", verdict=outcome, layers=layers)
record("overall", outcome, "per-layer results above")
pathlib.Path(f"{ATTEMPT_DIR}/verdicts.json").write_text(redact(json.dumps({"overall": outcome, "layers": layers, "results": RESULTS}, indent=1, default=str)))
print(json.dumps(layers, indent=1), f"\nOVERALL: {outcome}" + ("" if fin else " (final durable marker NOT acknowledged)"), flush=True)
'''

INTRO = ("# 03. Enigma × Stokastisk build 5 — Firebase integration (2×T4)\nAccelerator = **GPU T4 x2**, Internet on. Kaggle Secret: "
         "`ENIGMA_RUNTIME_TOKEN` (a REAL runtime key from Enigma → Runtimes). Outbound HTTPS only: the vLLM server stays on 127.0.0.1, nothing is "
         "tunnelled or exposed.\n\n**Order:** 03-1 production readiness (no GPU) → 03-2..03-5 wheel, server, real local inference (TP=1, PP=1, "
         "Triton attention, Qwen2.5-0.5B-Instruct) → 03-6 QUICK_SMOKE (about 1-2 min, event-driven) → **03-7 LIVE_PLAYGROUND**: a supervised "
         "background connector serves Playground prompts for `SESSION_MINUTES`; send at least two, and re-run 03-7b for status → "
         "03-8 safe shutdown → 03-9 per-layer acceptance → export (download the single `…-evidence.zip` it prints).\n\n**Pick the right runtime in the console:** names are not unique. 03-1 and 03-7 "
         "print the workspace, project and runtime ids; the console shows the first 8 characters of each id next to every name. "
         "Firebase does not change Kaggle's session lifetime; a platform termination is still possible.")
