"""Cell sources of notebook 08 (latency acceptance). Built by scripts/build_kaggle_firebase_notebooks.py; the shared prelude, environment,
wheel verification and gate cells come from the same maintained sources as the earlier notebooks. The decisions about which jobs count
live in connector/enigma_connector/latencyrun.py; tests/test_notebook08_dryrun.py runs these cells on CPU with stand-ins."""

INTRO = """# 08. Request latency: Stokastisk 0.1.0 build 7 with the Enigma connector 0.1.0 (Kaggle 2×T4)

**Not executed: nothing in this file is evidence until you run it.**

One model per run, loaded once. It measures the local vLLM server, then the same server behind Enigma with the `conservative` and the
`interactive` connector profile, then replays each of your remote requests locally so the two sides are paired.

**Before you start**
1. Accelerator **GPU T4 x2**, Internet **on**, Python 3.13.
2. Kaggle Secret `ENIGMA_RUNTIME_TOKEN` (a real, not mock, runtime key from Enigma → Runtimes). Gemma preset only: also `HF_TOKEN`.
3. In `08-0` set `ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = True` if you accept the downgrade described there. Otherwise the install stops.
4. In your browser open the Enigma Playground, choose this runtime, switch on **Record timings in this tab**, leave *Max new tokens* 256 and
   *Temperature* 0.2, and **do not reload the page** until you have downloaded the timings.

**Your part:** when a profile cell asks, send the listed prompts one at a time (a new conversation for each keeps them comparable). After the
second profile press **Download JSON** once. `08-8` imports that file; without it, browser times are reported as NOT_VERIFIED.

After a failure the notebook stops what it started and writes the evidence archive by itself. The connector only makes outbound HTTPS requests;
no port is exposed and no tunnel is used. Check that your use fits Kaggle's current rules; a Kaggle session is not production hosting. It uses
Firestore free quota: with the default mode about 40 prompts, the interactive profile costing more reads and writes.
"""

CONFIG = r'''# 08-0. Configuration: edit only here, before running anything.
PRESET = "qwen2.5-0.5b"     # one model per run (see MODEL_TABLE); for another model start a new session
MODE = "full"               # "full": 20 prompts per profile | "quick": 5 (a smoke test: its percentiles mean little)
WAIT_MINUTES = 20           # per profile, for your prompts
# Build 7 pins pydantic-settings==2.16.2, so pip replaces Kaggle's newer copy. Release 2.16.3 fixed symlinks escaping `secrets_dir` in
# SecretsSettingsSource; Stokastisk and its bundled vLLM do not use that class. This is your decision, so the default is False.
ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = False
BROWSER_EXPORT_PATH = ""    # 08-8: path of the downloaded JSON; empty = look for enigma-latency-*.json under /kaggle/input and /kaggle/working
BROWSER_EXPORT_JSON = ""    # 08-8: or paste the file's content between triple quotes
MAX_TOKENS, TEMPERATURE = 256, 0.2      # the Playground's defaults: keep both
PROFILES = ["conservative", "interactive"]
MODEL_TABLE = {
    "qwen2.5-0.5b":     {"id": "Qwen/Qwen2.5-0.5B-Instruct",     "tp": 1, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},
    "qwen2.5-3b":       {"id": "Qwen/Qwen2.5-3B-Instruct",       "tp": 1, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},
    "qwen2.5-coder-7b": {"id": "Qwen/Qwen2.5-Coder-7B-Instruct", "tp": 2, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},   # needs TP=2
    "gemma-3-1b-it":    {"id": "google/gemma-3-1b-it",           "tp": 1, "dtype": "float32", "util": 0.65, "gated": True,  "extra": ("--max-num-seqs", "8")},
}
assert PRESET in MODEL_TABLE and MODE in ("full", "quick") and 1 <= WAIT_MINUTES <= 25
PROMPTS_PER_PROFILE = {"full": 20, "quick": 5}[MODE]
M = MODEL_TABLE[PRESET]
'''

HELPERS = r'''# 08-3b. Helpers. Nothing starts here. cleanup() stops only what this notebook started and can be run at any time.
require("install", "runtime_scope")
import contextlib, csv, glob
from stokastisk import StokastiskConfig, serving
from stokastisk.config import NCCL_ENV_NO_P2P
from stokastisk.serving import ServerProcess
from enigma_connector import __version__ as CONNECTOR_VERSION
from enigma_connector import latencyrun as lr
from enigma_connector import serverctl
from enigma_connector.live import LiveConnector
assert CONNECTOR_VERSION == "0.1.0", CONNECTOR_VERSION
serverctl.prepare_loopback_env()
PROMPTS = list(lr.PROMPTS[:PROMPTS_PER_PROFILE])
EXPECTED = {k: SCOPE[k] for k in ("workspace_id", "project_id", "runtime_id")}
ENV_KEYS = ("ENIGMA_PROFILE", "ENIGMA_TIMING", "ENIGMA_INTERACTIVE_MINUTES")
server, live = None, None
SESSIONS, JOB_ROWS, REQUESTS = {}, [], {}          # REQUESTS keeps what was sent, in memory only, for the local replay


def cleanup():
    """Connector first, then the server. Never raises; safe when nothing, or only part, was started."""
    report = {}
    for name, stop in (("connector", lambda: None if live is None else live.stop()),
                       ("server", lambda: {"action": "none", "reason": "never created"} if server is None else serverctl.safe_stop(server))):
        try:
            report[name] = stop()
        except Exception as e:                                   # noqa: BLE001 - cleanup must not hide the original failure
            report[name] = {"error": f"{type(e).__name__}: {redact(str(e))[:200]}"}
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    mark("cleanup", server=report["server"], connector_stopped=bool(report["connector"]))
    return report


def scrub_scope():
    """Replace workspace, project and runtime ids in the evidence files with placeholders before they are archived."""
    for p in pathlib.Path(ATTEMPT_DIR).rglob("*"):
        if p.is_file() and p.suffix in (".json", ".jsonl", ".log", ".txt", ".csv"):
            text = p.read_text(errors="replace")
            for key, value in EXPECTED.items():
                text = text.replace(value, f"<{key}>")
            p.write_text(text)


@contextlib.contextmanager
def guarded(stage):
    """On any failure or interrupt: record it, stop everything, archive the partial evidence, then re-raise the original error."""
    try:
        yield
    except BaseException as e:
        try:
            mark("stage_failed", stage=stage, error=type(e).__name__, server_log_tail=None if server is None else server.log_tail(20))
            cleanup()
            scrub_scope()
            export_evidence()
        except Exception as other:                               # noqa: BLE001
            print(f"cleanup after the failure also had a problem: {type(other).__name__}", flush=True)
        raise


def local_stream(messages, max_tokens=MAX_TOKENS, temperature=TEMPERATURE):
    stamps, t0 = [], time.monotonic()
    for _ in serving.stream_chat(server.base_url, M["id"], messages, max_tokens=max_tokens, temperature=temperature):
        stamps.append(time.monotonic())
    assert stamps, "empty reply"
    return {"ttft_ms": (stamps[0] - t0) * 1000, "total_ms": (stamps[-1] - t0) * 1000, "chunks": len(stamps),
            "gaps_ms": [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]}
'''

DIRECT = r'''# 08-4. Load the model once and measure it alone: every listed prompt once to warm the server (prefix cache included), then once measured.
require("install")
with guarded("direct_baseline"):
    path = M["id"]
    if M["gated"]:                                              # the token goes to the download call only
        from huggingface_hub import snapshot_download
        from kaggle_secrets import UserSecretsClient
        path = snapshot_download(M["id"], token=UserSecretsClient().get_secret("HF_TOKEN").strip(), local_dir=f"/tmp/model-{PRESET}")
    if M["tp"] > 1:
        os.environ.update(NCCL_ENV_NO_P2P)
    cfg = StokastiskConfig(tensor_parallel_size=M["tp"], pipeline_parallel_size=1, dtype=M["dtype"], attention_backend="TRITON_ATTN",
                           max_model_len=2048, gpu_memory_utilization=M["util"])
    server = ServerProcess(path, cfg, host="127.0.0.1", port=8000, served_model_name=M["id"], cuda_visible_devices="0,1" if M["tp"] == 2 else "0",
                           extra_args=M["extra"], log_path=f"{ATTEMPT_DIR}/vllm-server.log")
    t0 = time.monotonic()
    server.start_and_wait(timeout=1500)
    mark("server_started", preset=PRESET, load_s=round(time.monotonic() - t0, 1), **gpu_query())
    for p in PROMPTS:
        local_stream([{"role": "user", "content": p}])
    runs = [local_stream([{"role": "user", "content": p}]) for p in PROMPTS]
    DIRECT = {"ttft_ms": lr.spread(r["ttft_ms"] for r in runs), "total_ms": lr.spread(r["total_ms"] for r in runs),
              "chunk_gap_ms": lr.spread(g for r in runs for g in r["gaps_ms"]), "chunks": lr.spread(r["chunks"] for r in runs)}
    print(json.dumps(DIRECT, indent=1), flush=True)
    pathlib.Path(f"{ATTEMPT_DIR}/latency-direct.json").write_text(json.dumps({"clock": "notebook monotonic", "preset": PRESET, "model": M,
        "max_tokens": MAX_TOKENS, "temperature": TEMPERATURE, "prompts": len(PROMPTS), "connector_revision": CONNECTOR_REV, "results": DIRECT}, indent=1))
    verdict("direct_baseline", "PASS", f"{len(runs)} requests after warm-up")
'''

SESSION = r'''# 08-5. One profile session: start a connector, count your jobs as they finish, stop the connector. The two cells below call this.
def finished_row(profile, job_id, ready_at, taken):
    doc = api.s.get(f"{api.base}/jobs/{job_id}") or {}           # one document read per job
    row = lr.classify_job(doc, job_id, profile=profile, ready_at=ready_at, max_tokens=MAX_TOKENS, temperature=TEMPERATURE,
                          version=CONNECTOR_VERSION, taken=taken)
    if row["excluded"] is None:
        REQUESTS[row["job"]] = doc["request"]
    return row


def run_profile(profile):
    global live, JOB_ROWS
    require("direct_baseline")
    with guarded(profile):
        JOB_ROWS = [r for r in JOB_ROWS if r["profile"] != profile]                      # running a cell again replaces its results
        os.environ.update({"ENIGMA_PROFILE": profile, "ENIGMA_TIMING": "1", "ENIGMA_INTERACTIVE_MINUTES": str(WAIT_MINUTES + 10)})
        rows, taken, seen, ready_at, stopped = [], set(), set(), None, {}
        try:
            live = LiveConnector(f"/kaggle/working/nb08-live/{ATTEMPT}-{profile}", token_getter=lambda: get_runtime_token()[0], vllm_url=server.base_url,
                                 model=M["id"], tp=M["tp"], assigned_gpus=(0, 1) if M["tp"] == 2 else (0,), max_model_len=2048)
            live.start_verified(WAIT_MINUTES * 60 + 300, EXPECTED, heartbeats=1)
            ready_at = api.s.now()
            print(f"\n>>> PROFILE {profile} IS READY. Send these in the Playground, one at a time (do not reload the page):", flush=True)
            for i, p in enumerate(PROMPTS, 1):
                print(f"   {i:2d}. {p}")
            deadline = time.monotonic() + WAIT_MINUTES * 60
            while live.running and time.monotonic() < deadline and len(taken) < len(PROMPTS):
                for j in live.job_evidence():
                    if j["completion_committed"] and j["job_id"] not in seen:
                        seen.add(j["job_id"])
                        rows.append(finished_row(profile, j["job_id"], ready_at, taken))
                        print(f"   {len(taken)}/{len(PROMPTS)} counted" + (f"  (last one not counted: {rows[-1]['excluded']})" if rows[-1]["excluded"] else ""), flush=True)
                time.sleep(2)
            for j in live.job_evidence():                        # claimed but not completed: recorded, never counted
                if j["claimed"] and j["job_id"] not in seen:
                    rows.append(finished_row(profile, j["job_id"], ready_at, taken))
        finally:
            if live is not None:
                stopped = live.stop()
            for k in ENV_KEYS:
                os.environ.pop(k, None)
            JOB_ROWS += rows
            SESSIONS[profile] = {"run_closed": bool(stopped.get("run_closed")), "returncode": stopped.get("returncode"), "counted": len(taken)}
            mark("profile_session", profile=profile, **SESSIONS[profile])
    print(f">>> {profile} finished: {SESSIONS[profile]}", flush=True)
'''

RUN_CONSERVATIVE = r'''# 08-5a. Conservative profile (the default settings).
run_profile("conservative")
'''

RUN_INTERACTIVE = r'''# 08-5b. Interactive profile. Wait for "IS READY" before sending. When it has finished, press Download JSON in the Latency panel.
run_profile("interactive")
'''

REPORT = r'''# 08-6. Paired local replay and results. Server times are Firestore timestamps, connector times its own clock, direct times this notebook's
# clock; they are never subtracted from one another. No prompt or reply text is written.
require("direct_baseline")
with guarded("results"):
    for row in JOB_ROWS:
        request = REQUESTS.get(row["job"])
        if row["excluded"] is None and request:
            r = local_stream(request["messages"], request["maxTokens"], request["temperature"])
            row["direct_ttft_ms"], row["direct_total_ms"], row["direct_chunks"] = round(r["ttft_ms"], 1), round(r["total_ms"], 1), r["chunks"]
    SUMMARY = lr.summarize(JOB_ROWS, PROFILES)
    for profile, s in SUMMARY.items():
        used = [r for r in JOB_ROWS if r["profile"] == profile and r["excluded"] is None]
        s["direct_replay_ttft_ms"] = lr.spread(r.get("direct_ttft_ms") for r in used)
        s["direct_replay_total_ms"] = lr.spread(r.get("direct_total_ms") for r in used)
    status, reason = lr.execution_verdict(SUMMARY, SESSIONS, PROMPTS_PER_PROFILE)
    record("paired_run", status, reason)
    p95 = SUMMARY["interactive"]["queue_wait_ms"]["p95"]         # a target is reported, never a pass or fail of the run
    TARGETS = {"interactive_pickup_p95_below_500ms": "NOT_MEASURED" if p95 is None else ("MET" if p95 < 500 else "NOT_MET"),
               "first_text_to_screen_p95_below_500ms": "NOT_MEASURED (no clock spans connector and browser)"}
    print(json.dumps({"summary": SUMMARY, "targets": TARGETS}, indent=1))
    pathlib.Path(f"{ATTEMPT_DIR}/latency-enigma.json").write_text(json.dumps({"preset": PRESET, "mode": MODE, "connector_revision": CONNECTOR_REV,
        "connector_version": CONNECTOR_VERSION, "wheel_sha256": WHEEL_SHA256, "sessions": SESSIONS, "summary": SUMMARY, "targets": TARGETS,
        "jobs": JOB_ROWS}, indent=1, default=str))


def write_csv():
    if JOB_ROWS:
        with open(f"{ATTEMPT_DIR}/latency-jobs.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(dict.fromkeys(k for r in JOB_ROWS for k in r)))
            w.writeheader()
            w.writerows(JOB_ROWS)


write_csv()
'''

SHUTDOWN = r'''# 08-7. Shutdown (idempotent; also safe after a failure or if nothing started).
if "cleanup" not in globals():
    print("nothing was started by this notebook")
else:
    rep = cleanup()
    server_report = rep["server"] or {}
    clean = server_report.get("action") == "none" or (server_report.get("action") == "package_stop" and (server_report.get("report") or {}).get("group_gone"))
    record("server_shutdown", "PASS" if clean else "FAIL", str(server_report)[:300])
'''

BROWSER = r'''# 08-8. Import the browser's timings (optional; run again after supplying the file, then run 08-9 again). Only known numeric fields and labels
# are read; samples are matched to jobs by the hashed job id, so no clock synchronisation is involved.
if "JOB_ROWS" not in globals() or not JOB_ROWS:
    print("no jobs to match: run the profile cells first")
else:
    texts = [BROWSER_EXPORT_JSON] if BROWSER_EXPORT_JSON.strip() else []
    paths = [BROWSER_EXPORT_PATH] if BROWSER_EXPORT_PATH else sorted(glob.glob("/kaggle/input/**/enigma-latency-*.json", recursive=True)
                                                                     + glob.glob("/kaggle/working/enigma-latency-*.json"))
    texts += [pathlib.Path(p).read_bytes() for p in paths]
    if not texts:
        record("browser_evidence", "NOT_VERIFIED", "no browser export supplied; server and connector times stand on their own")
    else:
        samples = [s for t in texts for s in lr.load_browser_export(t)]
        BROWSER = lr.merge_browser(JOB_ROWS, samples)
        print(json.dumps(BROWSER, indent=1))
        complete = all(v["matched"] == v["counted"] and v["counted"] for v in BROWSER.values())
        record("browser_evidence", "PASS" if complete else "INCONCLUSIVE", f"matched {sum(v['matched'] for v in BROWSER.values())} of {sum(v['counted'] for v in BROWSER.values())} counted jobs")
        pathlib.Path(f"{ATTEMPT_DIR}/latency-browser.json").write_text(json.dumps(BROWSER, indent=1))
        write_csv()
'''

EXPORT_PREFIX = '''# 08-9. Archive the evidence (ids of your workspace, project and runtime are replaced first).
if "scrub_scope" in globals():
    scrub_scope()
'''
