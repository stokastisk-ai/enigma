"""Notebook 04 cells: Gemma 3 1B IT on Stokastisk build 5, TP=1 / TP=2 with PP=1 / TP=1 with PP=2 on 2x Tesla T4, with Enigma + Firebase
(imported by scripts/build_kaggle_firebase_notebooks.py; the strings are notebook source).

The pinned vLLM inside the immutable build-5 wheel refuses float16 for model type gemma3_text, and the T4 (SM75) has no native bfloat16, so the
unchanged wheel can only run this checkpoint in float32 (unquantized; every BF16 value is represented exactly). The notebook proves the refusal
at run time and never patches the wheel, spoofs the model type or substitutes another model.

Logic lives in the reviewed connector package (gemma, parallel, rankprobe, ncclcheck, bench, evidencepack) so it is unit-tested; cells only
orchestrate. The kernel never initialises CUDA: every GPU activity is a separate process."""

INTRO = ("# 04. Enigma × Stokastisk build 5 — Gemma 3 1B IT, multi-GPU (2×T4)\n"
         "Accelerator = **GPU T4 x2**, Internet **on**. Kaggle Secrets: `ENIGMA_RUNTIME_TOKEN` (a REAL runtime key) and `HF_TOKEN` (read token). "
         "Gemma is gated: open https://huggingface.co/google/gemma-3-1b-it with the account that owns the token and **accept the license** first.\n\n"
         "**Precision:** the original BF16 safetensors are loaded as **float32**. The T4 has no native BF16, and the vLLM engine inside build 5 "
         "refuses FP16 for Gemma 3 (\"numerical instability\"); cell 04-5 demonstrates that refusal. No quantized or substitute model is ever used.\n\n"
         "**Modes** (set in 04-0): `TP1`, `TP2` (TP=2, PP=1), `PP2` (TP=1, PP=2, experimental), `ALL_SEQUENTIAL` (default), "
         "`TP2_PP2_CAPABILITY_CHECK`. TP=2 combined with PP=2 needs four GPUs and a world size the SDK refuses: it is gated, never reduced.\n\n"
         "**Order:** 04-1 Firebase readiness (no GPU) → 04-2 hardware → 04-3 wheel → 04-4 Gemma download → 04-5 precision → 04-6 NCCL → "
         "04-7..04-9 modes (per-worker proof, then serving + benchmark, then verified shutdown) → 04-10 combined-mode gate → 04-11 comparison → "
         "04-12/04-13 live Playground for ONE mode (`LIVE_MODE`) → 04-14 shutdown → 04-15 verdicts + evidence ZIP. "
         "**If a cell stops the run, still execute 04-15** to export what exists.\n\n"
         "A verdict applies only to its own mode and layer, in this session. Nothing is PASS until this notebook has shown it.")

CONFIG = r'''# 04-0. Configuration: edit ONLY these lines, before running. They are fixed for the whole attempt.
SELECTED_MODES = "ALL_SEQUENTIAL"      # "TP1" | "TP2" | "PP2" | "ALL_SEQUENTIAL" | "TP2_PP2_CAPABILITY_CHECK"
LIVE_MODE = "TP2"                      # mode served to the Enigma Playground in 04-12: "TP1" | "TP2" | "PP2" | "NONE"
SESSION_MODE = "FINITE_ACCEPTANCE"     # "FINITE_ACCEPTANCE" | "INTERACTIVE_PLAYGROUND"
NO_PROMPT_TEST = False                 # True = no human prompts: Playground verdict stays PLAYGROUND_NOT_TESTED
SESSION_MINUTES = 60
MODEL_DTYPE = "float32"                # explicit; see 04-5. Never "auto".
MAX_MODEL_LEN = 2048
GPU_MEMORY_UTILIZATION = 0.65
MAX_NUM_SEQS = 8
PORT = 8000
BENCH_MAX_TOKENS, BENCH_ROUNDS, BENCH_CONCURRENCY = 64, 2, 4
assert LIVE_MODE in ("TP1", "TP2", "PP2", "NONE") and SESSION_MODE in ("FINITE_ACCEPTANCE", "INTERACTIVE_PLAYGROUND")
assert MODEL_DTYPE == "float32", "build 5 refuses float16 for Gemma 3 and the T4 has no native bfloat16: only float32 can run unmodified"
# Evidence redaction additionally covers Hugging Face tokens in this notebook.
_SECRET_RE = re.compile(_SECRET_RE.pattern + r"|\bhf_[A-Za-z0-9]{20,}")
mark("config", selected=SELECTED_MODES, live=LIVE_MODE, session=SESSION_MODE, dtype=MODEL_DTYPE, max_model_len=MAX_MODEL_LEN,
     gpu_memory_utilization=GPU_MEMORY_UTILIZATION, max_num_seqs=MAX_NUM_SEQS)
'''

TOPOLOGY = r'''# 04-2b. Hardware topology (separate processes only; this kernel never initialises CUDA). Nonzero VRAM is not evidence of parallelism.
from enigma_connector import bench, parallel
parallel.selected_modes(SELECTED_MODES)                       # refuses an unknown selection before anything else
_cc = subprocess.run(["nvidia-smi", "--query-gpu=index,uuid,name,compute_cap,driver_version,memory.total", "--format=csv,noheader"], capture_output=True, text=True, timeout=30)
_topo = subprocess.run(["nvidia-smi", "topo", "-m"], capture_output=True, text=True, timeout=30)
GPUS = [[x.strip() for x in l.split(",")] for l in _cc.stdout.strip().splitlines()]
CAPABILITY = tuple(int(x) for x in GPUS[0][3].split("."))
BASELINE_MIB = {int(r["index"]): r["memory.used"] or 0.0 for r in bench.nvidia_smi_rows()}
open(f"{ATTEMPT_DIR}/topology.txt", "w").write(_cc.stdout + "\n" + _topo.stdout)
print(_cc.stdout, _topo.stdout, sep="\n")
verdict("topology", "PASS" if len(GPUS) == 2 and CAPABILITY == (7, 5) else "INCONCLUSIVE",
        f"{len(GPUS)} GPU(s), compute capability {GPUS[0][3]}, baseline memory {BASELINE_MIB}", gpu_uuids=[g[1] for g in GPUS], capability=GPUS[0][3])
'''

MODEL = r'''# 04-4. The ORIGINAL google/gemma-3-1b-it safetensors at a pinned immutable revision: downloaded once, verified file by file, reused by every
# mode. HF_TOKEN is read from Kaggle Secrets and handed to the download call only: never printed, never in argv, os.environ, logs or evidence.
require("install")
from enigma_connector import gemma
MODEL_ID = gemma.REPO_ID
MODEL_DIR = f"/tmp/enigma-hf/gemma-3-1b-it-{gemma.REVISION[:12]}"          # outside /kaggle/working: weights are never notebook output or evidence


def hf_token():
    try:
        from kaggle_secrets import UserSecretsClient
        return (UserSecretsClient().get_secret("HF_TOKEN") or "").strip()
    except Exception as e:                                                  # noqa: BLE001 - only the class name is reported
        print(f"Kaggle secret HF_TOKEN not attached/readable ({type(e).__name__})", flush=True)
        return ""


try:
    try:
        PROVENANCE = gemma.verify_snapshot(MODEL_DIR)
        mark("model_reused", revision=gemma.REVISION)
    except (gemma.ModelSourceError, OSError):
        mark("model_download_begin", model=MODEL_ID, revision=gemma.REVISION)
        t = time.monotonic()
        gemma.download(hf_token(), MODEL_DIR)
        mark("model_downloaded", seconds=round(time.monotonic() - t, 1))
        PROVENANCE = gemma.verify_snapshot(MODEL_DIR)
except gemma.ModelAccessBlocked as e:
    record("model_access", e.status, str(e))
    raise DiagnosticStop(f"{e.status}: {e}. No other model will be substituted. Run 04-15 to export evidence.")
except gemma.ModelSourceError as e:
    verdict("model_access", "FAIL", str(e))
pathlib.Path(f"{ATTEMPT_DIR}/model-provenance.json").write_text(json.dumps(PROVENANCE, indent=1))
print(json.dumps({k: PROVENANCE[k] for k in ("model_id", "revision", "architecture", "source_dtype", "source_parameters", "config")}, indent=1))
NUM_LAYERS = int(PROVENANCE["config"]["num_hidden_layers"])
verdict("model_access", "PASS", f"{MODEL_ID}@{gemma.REVISION[:12]}: {len(PROVENANCE['files'])} files verified, {PROVENANCE['source_dtype']}, "
        f"{PROVENANCE['source_parameters']} parameters, unquantized", revision=gemma.REVISION)
'''

COMPAT = r'''# 04-5. Architecture, precision and attention backend: static facts from the INSTALLED wheel (nothing imports vLLM here), then a real FP16
# attempt in a separate process to record the engine's own answer.
require("model_access")
import importlib.util
VLLM_ROOT = pathlib.Path(importlib.util.find_spec("vllm").origin).parent
_registry = (VLLM_ROOT / "model_executor" / "models" / "registry.py").read_text()
REFUSAL = gemma.engine_fp16_refusal(VLLM_ROOT / "config" / "model.py")
DECISIONS = {d: gemma.dtype_decision(d, engine_refusal=REFUSAL, capability=CAPABILITY) for d in ("float16", "bfloat16", "float32")}
from stokastisk.config import MAX_GPUS as SDK_MAX_WORLD
COMPAT_REPORT = {"architecture_registered": f'"{gemma.ARCHITECTURE}"' in _registry, "gemma3_source_present": (VLLM_ROOT / "model_executor" / "models" / "gemma3.py").is_file(),
                 "num_attention_heads": PROVENANCE["config"]["num_attention_heads"], "num_key_value_heads": PROVENANCE["config"]["num_key_value_heads"],
                 "heads_divisible_by_tp2": PROVENANCE["config"]["num_attention_heads"] % 2 == 0, "engine_float16_refusal": REFUSAL,
                 "dtype_decisions": DECISIONS, "attention_backend": "TRITON_ATTN", "sdk_max_world_size": SDK_MAX_WORLD,
                 "note": "static facts; runtime support is established only by the per-mode cells"}
print(json.dumps(COMPAT_REPORT, indent=1))
CHILD_ENV = {**os.environ, "PYTHONPATH": str(pathlib.Path(sys.modules["enigma_connector"].__file__).resolve().parents[1]), "HF_HUB_OFFLINE": "1"}
CHILD_ENV.pop("HF_TOKEN", None)


def probe_cmd(tp, pp, dtype, out):
    return [sys.executable, "-m", "enigma_connector.rankprobe", "--model", MODEL_DIR, "--tp", str(tp), "--pp", str(pp), "--dtype", dtype,
            "--max-model-len", str(MAX_MODEL_LEN), "--gpu-memory-utilization", str(GPU_MEMORY_UTILIZATION), "--out", out]


def child(cmd, name, *, gpus, timeout, extra=None):
    """One isolated GPU child; afterwards its process group must be gone and GPU memory back to baseline, otherwise nothing else may start."""
    log = f"{ATTEMPT_DIR}/{name}.log"
    oom0 = oom_kill_count()
    rep = parallel.run_isolated(cmd, {**CHILD_ENV, "CUDA_VISIBLE_DEVICES": gpus, **(extra or {})}, log, timeout)
    held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=rep["pgid"])
    oom1 = oom_kill_count()
    rep.update(oom_kill_delta=None if oom0 is None or oom1 is None else oom1 - oom0, still_held=held)
    mark("child_done", name=name, **{k: v for k, v in rep.items() if k != "log"})
    if held:
        verdict(f"{name}.release", "FAIL", f"resources not released after {name}: {held}; start a new session")
    return rep


def read_json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {"ok": False, "error": "the child wrote no report"}


_rep = child(probe_cmd(1, 1, "half", f"{ATTEMPT_DIR}/fp16-attempt.json"), "fp16-attempt", gpus="0", timeout=600)
_fp16 = read_json(f"{ATTEMPT_DIR}/fp16-attempt.json")
if _fp16.get("ok"):
    record("fp16_request", "PASS", "unexpected: this engine accepted float16; MODEL_DTYPE stays float32 until that is reviewed")
elif "does not support float16" in str(_fp16.get("error")):
    record("fp16_request", "BLOCKED_MODEL_COMPATIBILITY", f"engine: {str(_fp16.get('error'))[-300:]}")
else:
    record("fp16_request", "FAIL", f"float16 attempt failed for another reason: {_fp16.get('error_type')}: {str(_fp16.get('error'))[-300:]}")
verdict("compatibility", "PASS" if COMPAT_REPORT["architecture_registered"] and COMPAT_REPORT["gemma3_source_present"]
        and COMPAT_REPORT["heads_divisible_by_tp2"] and DECISIONS[MODEL_DTYPE][0] == "ALLOWED" else "FAIL",
        f"static checks; running in {MODEL_DTYPE} ({DECISIONS[MODEL_DTYPE][1]})", report=COMPAT_REPORT)
'''

NCCL = r'''# 04-6. Distributed preflight: one NCCL all-reduce across both T4s in its own processes, with the SDK's T4 NCCL settings. The transport is
# what NCCL's own log says; PCIe throughput is never presented as NCCL bandwidth.
require("compatibility", "topology")
from stokastisk.config import NCCL_ENV_NO_P2P
NCCL_ENV = {**NCCL_ENV_NO_P2P, "NCCL_DEBUG": "INFO", "NCCL_DEBUG_SUBSYS": "INIT,NET"}
rep = child([sys.executable, "-m", "enigma_connector.ncclcheck", "--world", "2", "--out", f"{ATTEMPT_DIR}/nccl.json"], "nccl", gpus="0,1", timeout=300, extra=NCCL_ENV)
NCCL_REPORT = {**read_json(f"{ATTEMPT_DIR}/nccl.json"), **parallel.parse_nccl_log(open(rep["log"], errors="replace").read())}
print(json.dumps(NCCL_REPORT, indent=1))
record("nccl", "PASS" if NCCL_REPORT.get("ok") and rep["returncode"] == 0 else "FAIL",
       f"all-reduce across 2 GPUs ok={NCCL_REPORT.get('ok')}; transports {NCCL_REPORT['transports'] or 'not logged'}")
'''

MODE_FUNCTIONS = r'''# 04-7a. One procedure for every mode: gate -> offline per-worker proof -> serving (workers' own rank lines, real inference, token counter,
# fair benchmark) -> shutdown with verified release. A failing mode is recorded and the next one runs; an unreleased resource stops everything.
require("compatibility", "nccl_ready")
from stokastisk import StokastiskConfig, serving
from stokastisk.serving import ServerProcess
from enigma_connector import serverctl
serverctl.prepare_loopback_env()
MODE_RESULTS = {}
REFERENCE = None                                    # the TP=1 worker report: tensor shards are proven against it


def layout_cfg(m):
    return StokastiskConfig(tensor_parallel_size=m.tp, pipeline_parallel_size=m.pp, dtype=MODEL_DTYPE, max_model_len=MAX_MODEL_LEN,
                            gpu_memory_utilization=GPU_MEMORY_UTILIZATION)


def offline_proof(m):
    global REFERENCE
    out = f"{ATTEMPT_DIR}/{m.key}-ranks.json"
    rep = child(probe_cmd(m.tp, m.pp, MODEL_DTYPE, out), f"{m.key}-offline", gpus=m.cuda_visible_devices, timeout=1200,
                extra=NCCL_ENV if m.world_size > 1 else None)
    r = read_json(out)
    problems = []
    if not r.get("ok") or rep["returncode"] != 0:
        problems.append(f"probe failed (rc={rep['returncode']}, timed_out={rep['timed_out']}): {r.get('error_type')}: {str(r.get('error'))[-400:]}")
    else:
        eff, gen = r["effective"], r["generation"]
        if (eff["tp"], eff["pp"], eff["world_size"]) != (m.tp, m.pp, m.world_size):
            problems.append(f"effective TP/PP/world {eff['tp']}/{eff['pp']}/{eff['world_size']} differs from the request")
        if eff["dtype"] != MODEL_DTYPE or eff["quantization"] not in (None, "None"):
            problems.append(f"effective dtype {eff['dtype']}, quantization {eff['quantization']}")
        if eff["attention_backend"] != "TRITON_ATTN":
            problems.append(f"attention backend {eff['attention_backend']}")
        if not gen["text"].strip() or gen["output_tokens"] < 2:
            problems.append("offline generation was empty")
        problems += parallel.verify_ranks(m, r["ranks"], NUM_LAYERS, reference=REFERENCE)
    if rep.get("oom_kill_delta"):
        problems.append(f"OS out-of-memory kills during the probe: {rep['oom_kill_delta']}")
    if m.world_size > 1:
        r["nccl"] = parallel.parse_nccl_log(open(rep["log"], errors="replace").read())
    if m.key == "TP1" and not problems:
        REFERENCE = r["ranks"][0]
    status = "PASS" if not problems else "FAIL"
    record(f"{m.key}.offline_distributed", status, "; ".join(problems) or
           "; ".join(f"pp{x['pp_rank']}/tp{x['tp_rank']} on {x['gpu_uuid'][:12]}: {len(x['layers'])} layers, {x['param_bytes'] / 2**30:.2f} GiB" for x in r["ranks"]))
    return r, status


def start_server(m, name):
    cfg = layout_cfg(m)
    os.makedirs(f"{ATTEMPT_DIR}/{name}", exist_ok=True)
    srv = ServerProcess(MODEL_DIR, cfg, host="127.0.0.1", port=PORT, served_model_name=MODEL_ID, cuda_visible_devices=m.cuda_visible_devices,
                        extra_args=("--max-num-seqs", str(MAX_NUM_SEQS)), log_path=f"{ATTEMPT_DIR}/{name}/vllm-server.log")
    saved = {k: os.environ.get(k) for k in ("HF_HUB_OFFLINE", "NCCL_DEBUG", "NCCL_DEBUG_SUBSYS")}
    os.environ.update({"HF_HUB_OFFLINE": "1", "NCCL_DEBUG": "INFO", "NCCL_DEBUG_SUBSYS": "INIT,NET"})
    try:
        t = time.monotonic()
        srv.start()
        try:
            srv.wait_ready(timeout=1200)
        except BaseException:
            mark("server_start_failed", name=name, log_tail=srv.log_tail(30))
            stop_verified(srv, name)
            raise
        srv.cold_start_s = round(time.monotonic() - t, 1)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return srv


def stop_verified(srv, name):
    pgid = getattr(srv, "_pgid", None)
    rep = serverctl.safe_stop(srv)
    held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=pgid)
    ok = rep.get("action") == "none" or (rep.get("action") == "package_stop" and rep.get("report", {}).get("group_gone"))
    mark("server_stopped", name=name, report=rep, still_held=held, **gpu_query())
    record(f"{name}.shutdown", "PASS" if ok and not held else "FAIL", f"{rep.get('action')}; still held: {held or 'nothing'}")
    if held:
        raise DiagnosticStop(f"{name}: the server's resources were not released ({held}). Start a new session; run 04-15 to export evidence.")


def local_check(srv, m, name):
    log = parallel.parse_server_log(open(srv.log_path, errors="replace").read())
    problems = parallel.verify_server_ranks(m, log)
    before = serving.fetch_metrics(srv.base_url)
    one = bench.timed_request(srv.base_url, MODEL_ID, "Count from one to ten in words.", max_tokens=64)
    time.sleep(2.5)
    after = serving.fetch_metrics(srv.base_url)
    key = next((k for k in after if k.startswith("vllm:generation_tokens")), None)
    delta = None if key is None else after[key] - before.get(key, 0)
    if not one["text_chars"]:
        problems.append("empty reply")
    if not (delta or 0) > 0:
        problems.append("the vLLM generated-token counter did not rise")
    return log, problems, {**one, "generated_token_counter_delta": delta}


def run_mode(key):
    m = parallel.MODES[key]
    state, why = parallel.gate(m, len(GPUS), SDK_MAX_WORLD)
    res = MODE_RESULTS[key] = {"tp": m.tp, "pp": m.pp, "world_size": m.world_size, "gpus": list(m.gpus), "gate": [state, why]}
    if state != "RUNNABLE":
        record(key, state, why)
        return
    if m.tp > 1 and REFERENCE is None:
        print(f"{key}: running the TP1 worker probe first (needed as the shard reference)", flush=True)
        offline_proof(parallel.MODES["TP1"])
    res["offline"], offline = offline_proof(m)
    srv = None
    try:
        srv = start_server(m, key)
        res["cold_start_s"] = srv.cold_start_s
        log, problems, one = local_check(srv, m, key)
        res.update(server_log=log, local_inference=one)
        if m.world_size > 1:
            res["server_nccl"] = parallel.parse_nccl_log(open(srv.log_path, errors="replace").read())
        record(f"{key}.serving", "PASS" if not problems else "FAIL", "; ".join(problems) or
               f"ranks {sorted(log['ranks'])} in server log, {one['completion_tokens']} output tokens, counter +{one['generated_token_counter_delta']}")
        if not problems:
            m0 = serving.fetch_metrics(srv.base_url)
            sampler = bench.GpuSampler().start()
            try:
                res["benchmark"] = bench.run_benchmark(srv.base_url, MODEL_ID, max_tokens=BENCH_MAX_TOKENS, rounds=BENCH_ROUNDS, concurrency=BENCH_CONCURRENCY)
            finally:
                res["gpu"] = sampler.stop()
            time.sleep(2.5)
            res["benchmark"]["server_itl_mean_s"] = bench.server_itl_mean_s(m0, serving.fetch_metrics(srv.base_url))
            record(f"{key}.benchmark", "PASS" if res["benchmark"]["sequential"]["ttft_s"]["n"] else "FAIL", "measured; see 04-11")
    except DiagnosticStop:
        raise
    except Exception as e:                                                     # noqa: BLE001 - one mode's failure is its verdict, not the session's
        record(f"{key}.serving", "FAIL", f"{type(e).__name__}: {redact(str(e))[-600:]}")
    finally:
        if srv is not None:
            stop_verified(srv, key)
        pathlib.Path(f"{ATTEMPT_DIR}/{key}-result.json").write_text(redact(json.dumps(res, indent=1, default=str)))
    layers = [RESULTS.get(f"{key}.{x}", {}).get("status", "NOT_TESTED") for x in ("offline_distributed", "serving", "benchmark", "shutdown")]
    record(key, "PASS" if all(x == "PASS" for x in layers) else "FAIL", f"offline/serving/benchmark/shutdown = {layers}")


def run_if_selected(key):
    if key in parallel.selected_modes(SELECTED_MODES):
        run_mode(key)
    else:
        record(key, "NOT_TESTED", f"not selected (SELECTED_MODES={SELECTED_MODES})")
'''

NCCL_GATE = r'''# 04-6b. Multi-GPU modes need the preflight; TP1 does not. A failed preflight is reported as the reason, never worked around.
require("compatibility")
_needs = any(parallel.MODES[k].world_size > 1 for k in parallel.selected_modes(SELECTED_MODES)) or LIVE_MODE in ("TP2", "PP2")
verdict("nccl_ready", "PASS" if not _needs or RESULTS.get("nccl", {}).get("status") == "PASS" else "FAIL",
        "NCCL preflight passed or no multi-GPU mode selected" if not _needs or RESULTS.get("nccl", {}).get("status") == "PASS" else "NCCL preflight failed")
'''

RUN_TP1 = '''# 04-7. TP=1, PP=1 baseline (one T4).
run_if_selected("TP1")'''
RUN_TP2 = '''# 04-8. TP=2, PP=1: both T4s hold a shard of every layer (proven per worker, not inferred from VRAM).
run_if_selected("TP2")'''
RUN_PP2 = '''# 04-9. TP=1, PP=2 (experimental): each T4 holds a distinct set of layers.
run_if_selected("PP2")'''

COMBINED = r'''# 04-10. TP=2 combined with PP=2: a capability gate evaluated BEFORE any CUDA allocation. The SDK's own error is preserved; nothing is reduced.
require("compatibility")
from stokastisk import StokastiskConfig
from stokastisk.errors import UnsupportedParallelismError
try:
    StokastiskConfig(tensor_parallel_size=2, pipeline_parallel_size=2, dtype=MODEL_DTYPE)
    SDK_COMBINED = "accepted by the SDK configuration"
except UnsupportedParallelismError as e:
    SDK_COMBINED = f"UnsupportedParallelismError: {e}"
state, why = parallel.gate(parallel.MODES["TP2_PP2"], len(GPUS), SDK_MAX_WORLD)
if state == "RUNNABLE":
    state, why = "NOT_TESTED", "the gate is open on this machine, but notebook 04 does not run the combined mode"
record("TP2_PP2", state, f"{why}. SDK: {SDK_COMBINED}", sdk=SDK_COMBINED)
'''

COMPARE = r'''# 04-11. Same snapshot, prompts, sampling, token limit, batch limit, dtype and backend in every mode; warm-up excluded. N/A = not measured.
# No mode is claimed faster than another without these numbers, and one session is not a statistical comparison.
def _f(v, scale=1.0, digits=1):
    return "N/A" if v is None else f"{v * scale:.{digits}f}"


rows = [("mode", "cold start s", "load s", "TTFT p50 ms", "e2e p50 ms", "server ITL ms", "out tok/s p50", f"x{BENCH_CONCURRENCY} tok/s", "VRAM peak MiB per GPU", "max °C")]
for key, r in globals().get("MODE_RESULTS", {}).items():
    b, g = r.get("benchmark"), r.get("gpu") or {}
    if not b:
        continue
    s, load = b["sequential"], (r.get("server_log") or {}).get("model_load") or []
    used = [g.get(str(i), {}) for i in r["gpus"]]
    rows.append((key, _f(r.get("cold_start_s")), _f(load[0]["seconds"] if load else None), _f(s["ttft_s"]["p50"], 1000), _f(s["e2e_s"]["p50"], 1000),
                 _f(b.get("server_itl_mean_s"), 1000, 2), _f(s["output_tokens_per_s"]["p50"]), _f(b["concurrent"]["aggregate_output_tokens_per_s"]),
                 " / ".join(_f(u.get("mem_used_mib_peak"), 1, 0) for u in used), " / ".join(_f(u.get("temp_c_max"), 1, 0) for u in used)))
table = "\n".join(" | ".join(str(c) for c in row) for row in rows)
print(table if len(rows) > 1 else "no mode produced a benchmark in this session")
pathlib.Path(f"{ATTEMPT_DIR}/benchmark-table.txt").write_text(table)
'''

LIVE = r'''# 04-12. LIVE Playground for ONE mode (LIVE_MODE): its server, local inference, then a supervised background connector that registers a NEW
# run declaring model, TP, PP and the assigned GPUs. FINITE_ACCEPTANCE (default): 04-13 waits for your prompts. INTERACTIVE_PLAYGROUND: 04-14
# holds until STOP_CONNECTOR_NOW = True. A LIVE-ONLY session of one mode (no sweep): in 04-0 set SELECTED_MODES = "TP2_PP2_CAPABILITY_CHECK"
# and LIVE_MODE to that mode, then Run All. TP2 and PP2 are served in separate sessions; their jobs are never counted together.
INTERVAL_ARGS = ("--gpu-interval", "1.0", "--vllm-interval", "2.0", "--upload-interval", "30.0")
if LIVE_MODE == "NONE":
    record("playground", "PLAYGROUND_NOT_TESTED", "LIVE_MODE = NONE")
else:
    require("compatibility", "nccl_ready", "runtime_identity", "runtime_scope", "runtime_query")
    from enigma_connector.live import LiveConnector, LiveStartupError
    if globals().get("live") is not None and live.running:
        raise DiagnosticStop("a live connector from this attempt is already running: use 04-13 for status or 04-14 to stop it")
    if globals().get("server") is not None and server.running:
        raise DiagnosticStop("a live server from this attempt is already running: use 04-14 first")
    M_LIVE = parallel.MODES[LIVE_MODE]
    state, why = parallel.gate(M_LIVE, len(GPUS), SDK_MAX_WORLD)
    if state != "RUNNABLE":
        record("playground", state, why)
        raise DiagnosticStop(f"{state}: {why}")
    for _k in ("live_registration", "live_scope", "live_heartbeat", "live_telemetry", "live_health", "connector_health", "connector_shutdown", "playground"):
        RESULTS.pop(_k, None)
    LIVE_KEY = f"live-{LIVE_MODE}"
    RESULTS.pop(f"{LIVE_KEY}.shutdown", None)
    server = start_server(M_LIVE, LIVE_KEY)
    log, problems, one = local_check(server, M_LIVE, LIVE_KEY)
    verdict(f"{LIVE_KEY}.local_inference", "PASS" if not problems else "FAIL", "; ".join(problems) or f"{one['completion_tokens']} output tokens", ranks=log["ranks"])

    def token_getter():
        t, res = get_runtime_token()
        if t is None:
            raise ValueError(f"ENIGMA_RUNTIME_TOKEN {res['code']}")
        return t

    live = LiveConnector(f"{ATTEMPT_DIR}/live", token_getter=token_getter, vllm_url=server.base_url, model=MODEL_ID, tp=M_LIVE.tp, pp=M_LIVE.pp,
                         assigned_gpus=M_LIVE.gpus, max_model_len=MAX_MODEL_LEN, extra_args=INTERVAL_ARGS)
    record("connector_health", "CONNECTOR_STARTING", "starting the supervised connector")
    try:
        st = live.start_verified(SESSION_MINUTES * 60, {"workspace_id": api.ws, "project_id": api.project, "runtime_id": api.rt},
                                 on_step=lambda step, why: verdict(f"live_{step}", "PASS", why))
    except LiveStartupError as e:
        pathlib.Path(f"{ATTEMPT_DIR}/live-startup-failure.json").write_text(redact(json.dumps(e.diagnostics, indent=1, default=str)))
        record("connector_health", "CONNECTOR_FAILED", e.detail)
        verdict(f"live_{e.stage}", "FAIL", f"{e.detail}. The connector was stopped; run 04-14, then fix the cause.")
    rmark("live_connector_started", stage="live", pid=st["pid"], run_id=st["run_id"], mode=LIVE_MODE)
    record("connector_health", "CONNECTOR_HEALTHY", f"{LIVE_MODE}: registered, scope verified, heartbeating and uploading telemetry", run_id=st["run_id"])
    print("=" * 100)
    print(f"""LIVE CONNECTOR READY ({LIVE_MODE}: {MODEL_ID}, {MODEL_DTYPE}, TP={M_LIVE.tp}, PP={M_LIVE.pp}, GPUs {list(M_LIVE.gpus)})
  connector revision {CONNECTOR_REV}
  runtime            {SCOPE['runtime_name']}  id {api.rt}
  run id             {st['run_id']}
  1. https://engima-60fb0.web.app/app/runtimes -> project id starting {api.project[:8]}; runtime id starting {api.rt[:8]} must read Online.
  2. https://engima-60fb0.web.app/app/playground -> same runtime; wait for ACCEPTANCE WINDOW OPEN in 04-13, then send TWO short prompts.""")
    print("=" * 100, flush=True)
'''

SHUTDOWN = r'''# 04-14. Safe shutdown (idempotent): the connector FIRST (flushes telemetry, ends its own run), then the live vLLM server, then verified
# release. In INTERACTIVE_PLAYGROUND a running connector without PLAYGROUND_PASS is held until STOP_CONNECTOR_NOW = True.
STOP_CONNECTOR_NOW = False
if (globals().get("live") is not None and live.running and SESSION_MODE == "INTERACTIVE_PLAYGROUND" and not (STOP_CONNECTOR_NOW or NO_PROMPT_TEST)
        and live.playground_verdict(globals().get("REQUIRED_DISTINCT_JOBS", 2))[0] != "PLAYGROUND_PASS"):
    raise DiagnosticStop("SHUTDOWN_HELD (not a failure): send prompts, re-run 04-13, then set STOP_CONNECTOR_NOW = True here.")
if globals().get("live") is not None and live.proc is not None:
    rep_live = live.stop(grace_s=20)
    state, why = live.connector_state()
    clean = state == "CONNECTOR_STOPPED" and rep_live.get("run_closed")
    record("connector_shutdown", "PASS" if clean else "FAIL", f"{state}: {why}; own run closed: {rep_live.get('run_closed')}")
    pv, pwhy = live.playground_verdict(globals().get("REQUIRED_DISTINCT_JOBS", 2))
    record("playground", pv, pwhy)
    pathlib.Path(f"{ATTEMPT_DIR}/job-evidence-{LIVE_MODE}.json").write_text(redact(json.dumps(
        {"mode": LIVE_MODE, "run_id": rep_live["final"]["run_id"], "runtime_id": rep_live["final"]["runtime_id"], "jobs": live.job_evidence(), "verdict": [pv, pwhy]}, indent=1)))
    pathlib.Path(f"{ATTEMPT_DIR}/shutdown-report.json").write_text(redact(json.dumps(rep_live, indent=1, default=str)))
if globals().get("server") is not None and getattr(server, "_proc", None) is not None:
    stop_verified(server, LIVE_KEY)
'''

OVERALL = r'''# 04-15. Verdicts and evidence. Run this even after a failure. Layers and modes are reported separately; nothing implies anything else.
S = lambda k, d="NOT_TESTED": RESULTS.get(k, {}).get("status", d)                                  # noqa: E731
MATRIX = {"firebase_readiness": "PASS" if S("runtime_identity") == S("runtime_scope") == S("runtime_query") == "PASS" else S("runtime_identity"),
          "wheel_build5": "PASS" if S("wheel_verified") == S("install") == "PASS" else S("install"),
          "gemma_access": S("model_access"), "static_compatibility": S("compatibility"), "fp16_request": S("fp16_request"), "nccl_preflight": S("nccl")}
for key in ("TP1", "TP2", "PP2"):
    MATRIX[key] = {x: S(f"{key}.{x}") for x in ("offline_distributed", "serving", "benchmark", "shutdown")} | {"overall": S(key)}
MATRIX["TP2_PP2"] = S("TP2_PP2")
MATRIX["live"] = {"mode": globals().get("LIVE_MODE"), "playground": S("playground", "PLAYGROUND_NOT_TESTED"), "registration": S("live_registration"),
                  "heartbeat": S("live_heartbeat"), "telemetry": S("live_telemetry"), "connector_shutdown": S("connector_shutdown"),
                  "server_shutdown": S(f"{globals().get('LIVE_KEY')}.shutdown")}
SUMMARY = {"notebook": NOTEBOOK, "attempt": ATTEMPT, "connector_revision": globals().get("CONNECTOR_REV"), "wheel_sha256": globals().get("WHEEL_SHA256"),
           "model": globals().get("PROVENANCE"), "dtype": globals().get("MODEL_DTYPE"), "compatibility": globals().get("COMPAT_REPORT"),
           "nccl": globals().get("NCCL_REPORT"), "modes": globals().get("MODE_RESULTS"), "matrix": MATRIX, "results": RESULTS}
pathlib.Path(f"{ATTEMPT_DIR}/verdicts.json").write_text(redact(json.dumps({"matrix": MATRIX, "results": RESULTS}, indent=1, default=str)))
print(json.dumps(MATRIX, indent=1), flush=True)
try:
    from enigma_connector import evidencepack
    info = evidencepack.build(ATTEMPT_DIR, f"/kaggle/working/enigma-diag-attempts/{NOTEBOOK}-{ATTEMPT}-evidence.zip", SUMMARY)
    problems = evidencepack.verify(info["path"])
    print(f"evidence ZIP: {info['path']}\n  {info['size']} bytes, {info['files']} files, redactions {info['redactions']}, sha256 {info['sha256']}\n"
          f"  manifest check: {problems or 'OK'}\nDownload this ZIP and the executed notebook.", flush=True)
except ImportError:
    print("connector not imported; falling back to the basic archive:", export_evidence(), flush=True)
'''
