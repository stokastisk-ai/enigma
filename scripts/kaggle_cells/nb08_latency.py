"""Cell sources of notebook 08 (latency acceptance). Built by scripts/build_kaggle_firebase_notebooks.py; the shared prelude, environment,
wheel verification and shutdown cells come from the same maintained sources as the earlier notebooks."""

INTRO = """# 08. Request latency with Stokastisk build 7 and connector 0.2.0 (Kaggle 2×T4)

**Not executed yet: nothing in this file is evidence until you run it.**

Measures (1) the local vLLM server alone, over streaming HTTP on the notebook's own loopback, then (2) the same server behind
Enigma, once with the `conservative` and once with the `interactive` connector profile.

- Accelerator **GPU T4 x2**, Internet **on**, Python 3.13.
- Kaggle Secret `ENIGMA_RUNTIME_TOKEN` (a real, not mock, runtime key from Enigma → Runtimes). Only for the Gemma preset also `HF_TOKEN`
  (read token, licence accepted).
- Part 2 needs **you**: send prompts from the Enigma Playground when the notebook asks. Switch on "Record timings in this tab" there;
  the browser numbers stay in your tab, so screenshot the Latency panel after each profile.
- The connector only makes outbound HTTPS requests. No port is opened to the internet and no tunnel is used. Check that your use fits
  Kaggle's current rules; a Kaggle session is not production hosting.
- It uses Firestore free quota (the interactive profile more than the default).
"""

CONFIG = r'''# 08-0. Configuration: edit only here, before running anything.
PRESETS = ["qwen2.5-0.5b"]        # measured one after another, each model loaded once; the LAST one also serves part 2
N_DIRECT = 20                     # local requests per preset (after one warm-up)
MAX_TOKENS = 128
PROFILES = ["conservative", "interactive"]
PROMPTS_PER_PROFILE = 20          # fewer is allowed; p95 means little below 20
WAIT_MINUTES = 15                 # per profile, for your prompts
MODEL_TABLE = {
    "qwen2.5-0.5b":     {"id": "Qwen/Qwen2.5-0.5B-Instruct",     "tp": 1, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},
    "qwen2.5-3b":       {"id": "Qwen/Qwen2.5-3B-Instruct",       "tp": 1, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},
    "qwen2.5-coder-7b": {"id": "Qwen/Qwen2.5-Coder-7B-Instruct", "tp": 2, "dtype": "float16", "util": 0.88, "gated": False, "extra": ()},   # needs TP=2
    "gemma-3-1b-it":    {"id": "google/gemma-3-1b-it",           "tp": 1, "dtype": "float32", "util": 0.65, "gated": True,  "extra": ("--max-num-seqs", "8")},
}
assert PRESETS and all(p in MODEL_TABLE for p in PRESETS), PRESETS
assert set(PROFILES) <= {"conservative", "interactive"} and 1 <= PROMPTS_PER_PROFILE <= 40 and 1 <= WAIT_MINUTES <= 25
'''

DIRECT = r'''# 08-4. Part 1: the model alone. Times are this process's monotonic clock; one request at a time over loopback.
require("install")
import csv, math
from stokastisk import StokastiskConfig, serving
from stokastisk.config import NCCL_ENV_NO_P2P
from stokastisk.serving import ServerProcess
from enigma_connector import serverctl
serverctl.prepare_loopback_env()
PROMPTS = ["Count from one to thirty in words.", "Explain what a hash table is.", "List ten fruits, one per line.", "Describe how rain forms.",
           "Write a short note thanking a colleague."]
server, DIRECT_RESULTS = None, {}


def pct(values, q):
    s = sorted(values)
    return None if not s else round(s[max(0, math.ceil(q / 100 * len(s)) - 1)], 1)


def spread(values):
    return {"n": len(values), "p50": pct(values, 50), "p95": pct(values, 95), "p99": pct(values, 99)}


def start_server(key):
    m = MODEL_TABLE[key]
    path = m["id"]
    if m["gated"]:                                      # the token goes to the download call only
        from huggingface_hub import snapshot_download
        from kaggle_secrets import UserSecretsClient
        path = snapshot_download(m["id"], token=UserSecretsClient().get_secret("HF_TOKEN").strip(), local_dir=f"/tmp/model-{key}")
    if m["tp"] > 1:
        os.environ.update(NCCL_ENV_NO_P2P)
    cfg = StokastiskConfig(tensor_parallel_size=m["tp"], pipeline_parallel_size=1, dtype=m["dtype"], attention_backend="TRITON_ATTN",
                           max_model_len=2048, gpu_memory_utilization=m["util"])
    srv = ServerProcess(path, cfg, host="127.0.0.1", port=8000, served_model_name=m["id"], cuda_visible_devices="0,1" if m["tp"] == 2 else "0",
                        extra_args=m["extra"], log_path=f"{ATTEMPT_DIR}/vllm-{key}.log")
    t0 = time.monotonic()
    srv.start_and_wait(timeout=1500)
    mark("server_started", preset=key, load_s=round(time.monotonic() - t0, 1), **gpu_query())
    return srv


def direct_run(srv, model_id):
    ttft, gaps, total, chunks_per_reply = [], [], [], []
    for i in range(N_DIRECT + 1):
        stamps, t0 = [], time.monotonic()
        for _ in serving.stream_chat(srv.base_url, model_id, [{"role": "user", "content": PROMPTS[i % len(PROMPTS)]}], max_tokens=MAX_TOKENS):
            stamps.append(time.monotonic())
        if i == 0:                                      # warm-up, not counted
            continue
        assert stamps, "empty reply"
        ttft.append((stamps[0] - t0) * 1000)
        total.append((stamps[-1] - t0) * 1000)
        gaps += [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]
        chunks_per_reply.append(len(stamps))
    return {"ttft_ms": spread(ttft), "chunk_gap_ms": spread(gaps), "total_ms": spread(total), "median_chunks": pct(chunks_per_reply, 50)}


for key in PRESETS:
    if server is not None:
        assert server.stop() is not None and server.shutdown_report.get("group_gone"), "the previous server did not release the GPUs"
        server = None
    server = start_server(key)
    DIRECT_RESULTS[key] = direct_run(server, MODEL_TABLE[key]["id"])
    print(key, json.dumps(DIRECT_RESULTS[key]), flush=True)
pathlib.Path(f"{ATTEMPT_DIR}/latency-direct.json").write_text(json.dumps({"clock": "notebook monotonic", "max_tokens": MAX_TOKENS,
    "connector_revision": CONNECTOR_REV, "presets": {k: {**MODEL_TABLE[k], "results": v} for k, v in DIRECT_RESULTS.items()}}, indent=1))
verdict("direct_baseline", "PASS", f"{len(DIRECT_RESULTS)} preset(s), {N_DIRECT} requests each")
'''

ENIGMA = r'''# 08-5. Part 2: through Enigma. For each profile this starts a connector, waits for YOUR prompts, stops it, then reads those jobs back.
require("direct_baseline", "runtime_scope")
from enigma_connector.live import LiveConnector
LIVE = MODEL_TABLE[PRESETS[-1]]
EXPECTED = {k: SCOPE[k] for k in ("workspace_id", "project_id", "runtime_id")}
JOB_ROWS, SESSIONS = [], {}


def ms_between(a, b):
    return None if a is None or b is None else round((b - a).total_seconds() * 1000, 1)


def job_row(profile, job_id):
    d = api.s.get(f"{api.base}/jobs/{job_id}") or {}
    r = d.get("result") or {}
    t = r.get("timing") or {}
    return {"profile": profile, "preset": PRESETS[-1], "job": job_id[:8], "status": d.get("status"), "finish_reason": r.get("finish_reason"),
            "queue_wait_ms": ms_between(d.get("createdAt"), d.get("claimedAt")), "claim_to_stored_ms": ms_between(d.get("claimedAt"), d.get("firstTokenAt")),
            "stream_ms": ms_between(d.get("firstTokenAt"), d.get("finishedAt")), "created_to_finished_ms": ms_between(d.get("createdAt"), d.get("finishedAt")),
            "model_ttft_ms": r.get("ttft_ms"), "first_commit_ms": t.get("first_commit_ms"), "commits": t.get("commits"), "commit_p50_ms": t.get("commit_p50_ms"),
            "reported_profile": t.get("profile"), "http": t.get("http"), "connector_version": t.get("connector_version")}


for profile in PROFILES:
    os.environ.update({"ENIGMA_PROFILE": profile, "ENIGMA_TIMING": "1", "ENIGMA_INTERACTIVE_MINUTES": "30"})
    live = LiveConnector(f"{ATTEMPT_DIR}/live-{profile}", token_getter=lambda: get_runtime_token()[0], vllm_url=server.base_url, model=LIVE["id"],
                         tp=LIVE["tp"], assigned_gpus=(0, 1) if LIVE["tp"] == 2 else (0,), max_model_len=2048)
    live.start_verified(WAIT_MINUTES * 60 + 240, EXPECTED, heartbeats=1)
    print(f"\n>>> PROFILE {profile}: reload the Playground, turn on 'Record timings', and send {PROMPTS_PER_PROFILE} short prompts, one at a time.\n"
          f">>> Use the same prompts for both profiles. Waiting up to {WAIT_MINUTES} minutes.\n", flush=True)
    deadline, seen = time.monotonic() + WAIT_MINUTES * 60, -1
    while live.running and time.monotonic() < deadline:
        done = [j for j in live.job_evidence() if j["completion_committed"]]
        if len(done) != seen:
            seen = len(done)
            print(f"{profile}: {seen}/{PROMPTS_PER_PROFILE} completed", flush=True)
        if seen >= PROMPTS_PER_PROFILE:
            break
        time.sleep(5)
    time.sleep(5)                                       # let the last read-back finish
    jobs = [j["job_id"] for j in live.job_evidence() if j["claimed"]]
    stopped = live.stop()
    SESSIONS[profile] = {"jobs": len(jobs), "returncode": stopped.get("returncode"), "run_closed": stopped.get("run_closed")}
    JOB_ROWS += [job_row(profile, j) for j in jobs]
    if profile != PROFILES[-1]:
        print(f"Screenshot the Latency panel now, then press Clear.", flush=True)
for k in ("ENIGMA_PROFILE", "ENIGMA_TIMING", "ENIGMA_INTERACTIVE_MINUTES"):
    os.environ.pop(k, None)
'''

REPORT = r'''# 08-6. Results. Server times come from Firestore timestamps, connector times from its own clock; they are never mixed. Browser times are
# not collected here (see the Playground's Latency panel). No prompt or reply text is read into these files.
METRICS = ["queue_wait_ms", "claim_to_stored_ms", "stream_ms", "created_to_finished_ms", "model_ttft_ms", "first_commit_ms", "commit_p50_ms"]
SUMMARY = {}
for profile in PROFILES:
    ok = [r for r in JOB_ROWS if r["profile"] == profile and r["status"] == "succeeded"]
    SUMMARY[profile] = {"succeeded": len(ok), "jobs": sum(r["profile"] == profile for r in JOB_ROWS),
                        **{m: spread([r[m] for r in ok if r[m] is not None]) for m in METRICS}}
print(json.dumps(SUMMARY, indent=1))
pathlib.Path(f"{ATTEMPT_DIR}/latency-enigma.json").write_text(json.dumps({"preset": PRESETS[-1], "connector_revision": CONNECTOR_REV,
    "wheel_sha256": WHEEL_SHA256, "sessions": SESSIONS, "summary": SUMMARY, "jobs": JOB_ROWS}, indent=1, default=str))
if JOB_ROWS:
    with open(f"{ATTEMPT_DIR}/latency-jobs.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(JOB_ROWS[0])); w.writeheader(); w.writerows(JOB_ROWS)
short = {p: s["succeeded"] for p, s in SUMMARY.items() if s["succeeded"] < PROMPTS_PER_PROFILE}
wrong = [r["job"] for r in JOB_ROWS if r["status"] == "succeeded" and r["reported_profile"] != r["profile"]]
record("enigma_comparison", "PASS" if not short and not wrong else "INCONCLUSIVE",
       "both profiles completed the requested prompts" if not short and not wrong else f"fewer prompts than requested {short}; profile mismatch {wrong}")
'''
