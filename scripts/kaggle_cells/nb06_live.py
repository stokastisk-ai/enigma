"""Cells of notebooks 06 (Playground acceptance per layout) and 07 (interactive Playground runtime per layout). Setup, validation and
evidence cells are those of notebook 04; the live procedure here is one function, so every step is a cell that needs no edited variable."""

_COMMON = ("Accelerator = **GPU T4 x2**, Internet **on**. Kaggle Secrets: `ENIGMA_RUNTIME_TOKEN` (a REAL runtime key) and `HF_TOKEN`; accept the "
           "Gemma license with that Hugging Face account. **No variable ever needs editing.** The experimental `7rc1` candidate is "
           "derived in-session from build 5 (build 5 cannot start Gemma 3 on a T4). Gemma 3 1B IT runs unquantized in float32. The session "
           "downgrades `pydantic-settings` 2.16.3 → 2.16.2 (2.16.3 is a security release): use a disposable session.\n\n"
           "| Step | Layout | GPUs |\n|---|---|---|\n| 1 | TP=1, PP=1 | one T4 |\n| 2 | TP=2, PP=1 | two T4 |\n| 3 | TP=1, PP=2 | two T4 |\n"
           "| 4 | TP=2, PP=2 | needs four: capability gate only |\n\n"
           "Each of steps 1–3 has two cells: **A** validates the layout (offline per-worker proof, serving, benchmark, shutdown) and **B** "
           "serves it to the Playground, which opens only if A passed in this session. Setup cells keep notebook 04's `04-n` labels. "
           "To run one step only, run every cell above Step 1, then that step's two cells, then the last sections.\n\n")

INTRO_06 = ("# 06. Enigma Playground acceptance: TP=1, TP=2 and PP=2 with independent live health\n" + _COMMON +
            "**Run All** goes through the three layouts. In each B cell, when `ACCEPTANCE WINDOW OPEN` appears, send **two** different short "
            "prompts at https://engima-60fb0.web.app/app/playground. The window closes after two verified jobs or 15 minutes; the notebook "
            "then stops its own connector and server and moves on. Send prompts only while a window is open. Without prompts that layout's "
            "verdict stays `PLAYGROUND_NOT_TESTED`.")

INTRO_07 = ("# 07. Interactive Enigma Playground runtime: TP=1, TP=2 or PP=2\n" + _COMMON +
            "This is a **serving session, not an acceptance run**. Each B cell serves its layout for 30 minutes and then shuts down cleanly. "
            "To end a layout sooner, **interrupt the running cell**: it stops the connector and server and records the result. Run the cells "
            "one at a time if you want only one layout (Run All serves all three, about 90 minutes of serving plus validation).")

CONFIG_EXTRA_06 = "ACCEPT_MINUTES, REQUIRED_DISTINCT_JOBS, SERVE_MINUTES = 15, 2, 0      # acceptance windows\n"
CONFIG_EXTRA_07 = "ACCEPT_MINUTES, REQUIRED_DISTINCT_JOBS, SERVE_MINUTES = 0, 1, 30      # interactive serving, per layout\n"

LIVE_HELPERS = r'''# 04-12. One live procedure for every layout: gate -> server -> local inference -> supervised connector (a NEW run) -> INDEPENDENT health
# check -> Playground (acceptance window, or interactive serving) -> connector stop -> server stop with verified release.
from enigma_connector import healthcheck
from enigma_connector.live import LiveConnector, LiveStartupError
INTERVAL_ARGS = ("--gpu-interval", "1.0", "--vllm-interval", "2.0", "--upload-interval", "30.0")
LIVE_KEYS = ("live_registration", "live_scope", "live_heartbeat", "live_telemetry", "live_health", "connector_health", "connector_shutdown", "playground")
LIVE_BY_MODE = {}
live = server = None


def token_getter():
    t, res = get_runtime_token()
    if t is None:
        raise ValueError(f"ENIGMA_RUNTIME_TOKEN {res['code']}")
    return t


def playground_window(key):
    """Report jobs the connector read back from Firestore until the window closes. Interrupting the cell closes the window early."""
    interactive = SERVE_MINUTES > 0
    minutes = SERVE_MINUTES if interactive else ACCEPT_MINUTES
    print(f"{'SERVING' if interactive else 'ACCEPTANCE WINDOW OPEN'} {key} for {minutes} min: send "
          f"{'prompts' if interactive else str(REQUIRED_DISTINCT_JOBS) + ' different prompts'} at https://engima-60fb0.web.app/app/playground "
          f"(project {api.project[:8]}, runtime {api.rt[:8]}).", flush=True)
    t_end, last = time.monotonic() + minutes * 60, None
    try:
        while True:
            st, (state, why) = live.status(), live.connector_state()
            pv, pwhy = live.playground_verdict(REQUIRED_DISTINCT_JOBS)
            left = t_end - time.monotonic()
            line = (state, pv, st["jobs_claimed"], st["jobs_accepted"], st["jobs_failed"], int(max(left, 0) // 60))
            if line != last:
                last = line
                print(time.strftime("%H:%M:%S"), key, state, pv, f"| {line[5]} min left | claimed {line[2]} accepted {line[3]} failed {line[4]}",
                      "| vLLM", "healthy" if server.health() else "UNHEALTHY", flush=True)
            if state in ("CONNECTOR_FAILED", "CONNECTOR_STOPPED"):
                break
            if not interactive and pv in ("PLAYGROUND_PASS", "PLAYGROUND_FAIL"):
                break
            if left <= 0 and (interactive or pv != "PLAYGROUND_IN_PROGRESS" or left < -180):
                break
            time.sleep(5)
    except KeyboardInterrupt:
        print(f"{key}: window ended by interrupt; shutting down cleanly", flush=True)


def close_live(key):
    """Connector first (it flushes telemetry and ends its own run), then the server. Safe to call when nothing is running."""
    global live, server
    if live is not None and live.proc is not None:
        rep = live.stop(grace_s=20)
        state, why = live.connector_state()
        clean = state == "CONNECTOR_STOPPED" and rep.get("run_closed")
        record("connector_shutdown", "PASS" if clean else "FAIL", f"{state}: {why}; own run closed: {rep.get('run_closed')}")
        pv, pwhy = live.playground_verdict(REQUIRED_DISTINCT_JOBS)
        record("playground", pv, pwhy)
        pathlib.Path(unique(f"job-evidence-{key}", ".json")).write_text(redact(json.dumps(
            {"mode": key, "run_id": rep["final"]["run_id"], "runtime_id": rep["final"]["runtime_id"], "jobs": live.job_evidence(), "verdict": [pv, pwhy]}, indent=1)))
        pathlib.Path(unique(f"shutdown-report-{key}", ".json")).write_text(redact(json.dumps(rep, indent=1, default=str)))
        live = None
    if server is not None:
        s, server = server, None
        stop_verified(s, f"live-{key}")                                    # raises only if GPU, port or process group are still held


def live_session(key):
    global live, server
    require("compatibility", "nccl_ready", "runtime_identity", "runtime_scope", "runtime_query")
    close_live(key)
    for k in LIVE_KEYS + (f"live-{key}.shutdown", f"live-{key}.local_inference"):
        RESULTS.pop(k, None)
    closed = experiment.live_gate(key, RESULTS, ATTEMPT, model_verified=RESULTS.get("model_access", {}).get("status") == "PASS")
    if closed:
        record(f"live-{key}", "BLOCKED_BY_PREREQUISITE", f"not served; run this step's A cell first and let it PASS: {closed}")
        LIVE_BY_MODE[key] = {"overall": "BLOCKED_BY_PREREQUISITE"}
        return
    m = parallel.MODES[key]
    held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=None)
    if held:
        raise DiagnosticStop(f"resources are still held before serving {key}: {held}")
    error = None
    try:
        server = start_server(m, f"live-{key}")
        log, problems, one = local_check(server, m, f"live-{key}")
        record(f"live-{key}.local_inference", "FAIL" if problems else "PASS", "; ".join(problems) or f"{one['completion_tokens']} output tokens", ranks=log["ranks"])
        if not problems:
            live = LiveConnector(f"{ATTEMPT_DIR}/live-{key}-connector-{int(time.time())}", token_getter=token_getter, vllm_url=server.base_url, model=MODEL_ID,
                                 tp=m.tp, pp=m.pp, assigned_gpus=m.gpus, max_model_len=MAX_MODEL_LEN, extra_args=INTERVAL_ARGS)
            record("connector_health", "CONNECTOR_STARTING", "starting the supervised connector")
            st = live.start_verified((max(SERVE_MINUTES, ACCEPT_MINUTES) + 15) * 60, {"workspace_id": api.ws, "project_id": api.project, "runtime_id": api.rt},
                                     on_step=lambda step, why: record(f"live_{step}", "PASS", why))
            record("connector_health", "CONNECTOR_HEALTHY", f"{key}: registered, scope verified, heartbeating and uploading telemetry", run_id=st["run_id"])
            health = healthcheck.watch(api, st["run_id"], server_health=server.health)
            record("live_health", "FAIL" if health["problems"] else "PASS", "; ".join(health["problems"]) or
                   f"server healthy, run active, heartbeat advanced within {health['watched_s']}s", observation=health)
            playground_window(key)
    except LiveStartupError as e:
        pathlib.Path(unique(f"live-startup-failure-{key}", ".json")).write_text(redact(json.dumps(e.diagnostics, indent=1, default=str)))
        error = f"connector startup failed at {e.stage}: {e.detail}"
        record("connector_health", "CONNECTOR_FAILED", error)
    except DiagnosticStop:
        raise
    except Exception as e:                                                 # noqa: BLE001 - one layout's failure is its verdict, not the session's
        error = f"{type(e).__name__}: {redact(str(e))[-600:]}"
    finally:
        try:
            close_live(key)
        finally:
            S = lambda k: RESULTS.get(k, {}).get("status", "NOT_TESTED")   # noqa: E731
            layers = {"local_inference": S(f"live-{key}.local_inference"), "registration": S("live_registration"), "scope": S("live_scope"),
                      "heartbeat": S("live_heartbeat"), "telemetry": S("live_telemetry"), "independent_health": S("live_health"),
                      "connector_shutdown": S("connector_shutdown"), "server_shutdown": S(f"live-{key}.shutdown")}
            play = RESULTS.get("playground", {}).get("status", "PLAYGROUND_NOT_TESTED")
            infra = all(v == "PASS" for v in layers.values())
            overall = "FAIL" if not infra or play in ("PLAYGROUND_FAIL", "CONNECTOR_FAILED") else "PASS" if play == "PLAYGROUND_PASS" else "PLAYGROUND_NOT_TESTED"
            LIVE_BY_MODE[key] = {**layers, "playground": play, "overall": overall, **({"error": error} if error else {})}
            record(f"live-{key}", overall, json.dumps(LIVE_BY_MODE[key]), sdk=SDK["artifact"])
            checkpoint(f"live-{key}")
'''

SHUTDOWN = r'''# 04-14. Safety net (idempotent): every B cell already shuts down; this only releases whatever an unexpected stop left behind.
for _key in ("TP1", "TP2", "PP2"):
    if globals().get("live") is not None or globals().get("server") is not None:
        close_live(_key)
print("held resources:", bench.wait_released(BASELINE_MIB, port=PORT, pgid=None) or "none", flush=True)
'''


def validate_cell(number: int, key: str) -> str:
    return f'# Step {number}A. {key}: offline per-worker proof, serving, benchmark, verified shutdown.\nrun_mode("{key}")'


def live_cell(number: int, key: str) -> str:
    return f'# Step {number}B. {key}: serve it to the Enigma Playground (only if step {number}A passed in this session).\nlive_session("{key}")'
