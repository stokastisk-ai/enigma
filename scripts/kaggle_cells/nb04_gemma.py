"""Notebook 04 cells: Gemma 3 1B IT on Stokastisk, TP=1 / TP=2 with PP=1 / TP=1 with PP=2 on 2x Tesla T4, with Enigma + Firebase
(imported by scripts/build_kaggle_firebase_notebooks.py; the strings are notebook source).

The pinned vLLM refuses float16 for model type gemma3_text and the T4 (SM75) has no native bfloat16, so this checkpoint runs in float32
(unquantized). In float32 the immutable build-5 wheel cannot compile the global-attention prefill within the T4's 64 KiB of shared memory
(81920 bytes), so the notebook runs either build 5 (to reproduce that) or the experimental 7rc1 candidate built in the session from build 5 by a
pinned, reviewed script of the Stokastisk repository. Each result belongs to the artifact it names. The guard against float16 is never bypassed,
the model type never spoofed and no other model substituted.

Logic lives in the reviewed connector package (gemma, parallel, rankprobe, ncclcheck, bench, evidencepack, experiment) so it is unit-tested;
cells only orchestrate. The kernel never initialises CUDA: every GPU activity is a separate process."""

INTRO = ("# 04. Enigma × Stokastisk — Gemma 3 1B IT on 2×T4\n"
         "Accelerator = **GPU T4 x2**, Internet **on**. Kaggle Secrets: `ENIGMA_RUNTIME_TOKEN` (a REAL runtime key) and `HF_TOKEN` (read token). "
         "Gemma is gated: open https://huggingface.co/google/gemma-3-1b-it with the account that owns the token and **accept the license** first.\n\n"
         "**Precision:** the original BF16 safetensors are loaded as **float32**. The T4 has no native BF16 and the engine refuses FP16 for Gemma 3. "
         "No quantized or substitute model is ever used.\n\n"
         "**SDK artifact** (`SDK_ARTIFACT`, 04-0): build 5 cannot start this model on a T4 (global attention needs 81920 bytes of shared memory; "
         "the limit is 65536). `candidate-7rc1` is an **experimental, unpublished** build derived in-session from build 5 by changing one attention "
         "source file. `build5` reproduces the failure. A result is evidence only for the artifact that produced it.\n\n"
         "**Run All needs no edits:** kernel check, then TP=1, TP=2 and PP=2 in sequence, benchmark, verified shutdown and evidence export; no "
         "live connector (notebooks 06 and 07 serve the Playground). The default acknowledges that installing build 5 downgrades "
         "`pydantic-settings` 2.16.3 → 2.16.2 (2.16.3 is a security release): use a disposable session. TP=2 combined with PP=2 needs four "
         "GPUs and a world size the SDK refuses: it is gated.\n\n"
         "A mode is served to Enigma only after its offline proof, serving check and verified shutdown PASSED **in the same session**. A failure that "
         "repeats deterministically is remembered on this VM and not re-run unless `RETRY_FAILED = True`; a PASS is never reused.\n\n"
         "**If a cell stops the run, still execute 04-15** (and, if that fails, 04-16). A checkpoint ZIP is also written after the kernel check and "
         "after every mode. If the Kaggle session itself dies, its files die with it unless the notebook was saved: download the checkpoint ZIP early.\n\n"
         "A verdict applies only to its own mode and layer, in this session. Nothing is PASS until this notebook has shown it.")

CONFIG = r'''# 04-0. Configuration. The defaults are a finite automatic acceptance (Run All, no edits). Values are fixed for the whole attempt.
SELECTED_MODES = "ALL_SEQUENTIAL"      # "KERNEL_CHECK_ONLY" | "TP1" | "TP2" | "PP2" | "ALL_SEQUENTIAL" | "TP2_PP2_CAPABILITY_CHECK"
SDK_ARTIFACT = "candidate-7rc1"        # "candidate-7rc1" (experimental, derived from build 5 in this session) | "build5" (published)
LIVE_MODE = "NONE"                     # mode served to the Enigma Playground in 04-12: "TP1" | "TP2" | "PP2" | "NONE"
ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = True    # set True deliberately: build 5 pins pydantic-settings==2.16.2; Kaggle ships 2.16.3 (a security release)
REPRODUCE_FP16_REFUSAL = False         # True = also start the engine once in float16 to record its refusal (the installed source is always read)
RETRY_FAILED = False                   # True = run again a configuration that already failed deterministically on this VM
DIAGNOSTIC_SERVER_REPRODUCTION = False # True = start a server even after a failed offline proof, only to capture its error; never with the connector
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
assert SDK_ARTIFACT in ("build5", "candidate-7rc1")
assert not (DIAGNOSTIC_SERVER_REPRODUCTION and LIVE_MODE != "NONE"), "a diagnostic reproduction session never starts the connector"
assert MODEL_DTYPE == "float32", "build 5 refuses float16 for Gemma 3 and the T4 has no native bfloat16: only float32 can run unmodified"
# Evidence redaction additionally covers Hugging Face tokens in this notebook.
_SECRET_RE = re.compile(_SECRET_RE.pattern + r"|\bhf_[A-Za-z0-9]{20,}")
mark("config", selected=SELECTED_MODES, sdk_artifact=SDK_ARTIFACT, retry_failed=RETRY_FAILED, live=LIVE_MODE, session=SESSION_MODE, dtype=MODEL_DTYPE, max_model_len=MAX_MODEL_LEN,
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

SDK = r'''# 04-3b. The SDK artifact under test. The two reviewed files come from one pinned commit of the Stokastisk repository and are used only if
# their SHA-256 matches. For the candidate, the published build-5 file verified in 04-3 is the only input; build 5 itself is never modified.
require("install")
from enigma_connector import experiment
STOKASTISK_REV = "4257b99cfdd04ba9c9387a23acd693533b1d30ea"
PINNED = {"sm75_shmem_candidate.py": "c7d7892cefe12848ef39e18c351e54bc1bcfff062ca6ce50dcfdc867d13c8815",
          "sm75_attention_check.py": "0f4e0ad7522d89a733559c0e851fa603ed7303407c496c765eeaa189f3b21887"}
CANDIDATE_CONTENT_DIGEST = "4c0b43ded64d83406b0ad3adba1ffb7179bac8cd6eb089dcfb40cc023e47973e"
PATCHED_MEMBER_SHA256 = "b0dba9779077743376f47614806ae07cf48a4bda40a7bf48c95f2ea0d917c76c"
SDK_WORK = pathlib.Path(f"/tmp/enigma-sdk/{ATTEMPT}")               # outside /kaggle/working: wheels are never notebook output or evidence
SDK_WORK.mkdir(parents=True, exist_ok=True)
try:
    for _n, _h in PINNED.items():
        experiment.fetch_pinned(f"https://raw.githubusercontent.com/stokastisk-ai/stokastisk/{STOKASTISK_REV}/candidate/{_n}", _h, SDK_WORK / _n)
except (OSError, ValueError) as e:
    verdict("sdk_artifact", "FAIL", f"pinned Stokastisk files: {type(e).__name__}: {e}")
CHECKER = str(SDK_WORK / "sm75_attention_check.py")
if os.path.exists(wheel_path):
    shutil.move(wheel_path, SDK_WORK / os.path.basename(wheel_path))
BASE_WHEEL = SDK_WORK / os.path.basename(wheel_path)
SDK = {"artifact": SDK_ARTIFACT, "build": "5", "sha256": WHEEL_SHA256, "content_digest": None, "patch_sha256": None}
if SDK_ARTIFACT == "candidate-7rc1":
    _report = f"{ATTEMPT_DIR}/candidate-build-report.json"
    r = subprocess.run([sys.executable, "-I", str(SDK_WORK / "sm75_shmem_candidate.py"), str(BASE_WHEEL), str(SDK_WORK / "candidate"), "--report", _report],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        verdict("sdk_artifact", "FAIL", f"candidate build failed: {r.stderr[-600:]}")
    _c = json.load(open(_report))
    if _c["content_digest"] != CANDIDATE_CONTENT_DIGEST:
        verdict("sdk_artifact", "FAIL", f"candidate content {_c['content_digest']} differs from the reviewed one")
    _before = inventory()
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--force-reinstall", _c["path"]], capture_output=True, text=True, timeout=600)
    open(f"{ATTEMPT_DIR}/pip-install-candidate.log", "w").write(r.stdout[-50000:] + r.stderr[-20000:])
    import importlib.metadata as md
    _dist = md.distribution("stokastisk")
    _build = next((l.split(":", 1)[1].strip() for l in (_dist.read_text("WHEEL") or "").splitlines() if l.startswith("Build:")), None)
    _installed = hashlib.sha256(pathlib.Path(_dist.locate_file("vllm/v1/attention/ops/triton_unified_attention.py")).read_bytes()).hexdigest()
    if r.returncode != 0 or _build != "7rc1" or _installed != PATCHED_MEMBER_SHA256 or inventory() != _before:
        verdict("sdk_artifact", "FAIL", f"candidate install: rc={r.returncode}, build={_build}, patched file {_installed[:16]}, other packages changed={inventory() != _before}")
    SDK = {"artifact": SDK_ARTIFACT, "build": _build, "sha256": _c["sha256"], "content_digest": _c["content_digest"], "patch_sha256": _installed, "base_sha256": WHEEL_SHA256}
pathlib.Path(f"{ATTEMPT_DIR}/sdk-artifact.json").write_text(json.dumps({**SDK, "stokastisk_rev": STOKASTISK_REV, "files": PINNED}, indent=1))
verdict("sdk_artifact", "PASS", f"{SDK['artifact']}: installed build {SDK['build']}, wheel sha256 {SDK['sha256'][:16]}", sdk=SDK)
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


def unique(stem, suffix):
    return experiment.unique_path(ATTEMPT_DIR, stem, suffix)


def probe_cmd(tp, pp, dtype, out):
    return [sys.executable, "-m", "enigma_connector.rankprobe", "--model", MODEL_DIR, "--tp", str(tp), "--pp", str(pp), "--dtype", dtype,
            "--max-model-len", str(MAX_MODEL_LEN), "--gpu-memory-utilization", str(GPU_MEMORY_UTILIZATION), "--out", out]


def child(cmd, name, *, gpus, timeout, extra=None):
    """One isolated GPU child; afterwards its process group must be gone and GPU memory back to baseline, otherwise nothing else may start."""
    log = unique(name, ".log")
    oom0 = oom_kill_count()
    rep = parallel.run_isolated(cmd=cmd, env={**CHILD_ENV, "CUDA_VISIBLE_DEVICES": gpus, **(extra or {})}, log_path=log, timeout_s=timeout)
    held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=rep["pgid"])
    oom1 = oom_kill_count()
    rep.update(oom_kill_delta=None if oom0 is None or oom1 is None else oom1 - oom0, still_held=held)
    mark("child_done", label=name, **{k: v for k, v in rep.items() if k != "log"})
    if held:
        verdict(f"{name}.release", "FAIL", f"resources not released after {name}: {held}; start a new session")
    return rep


def read_json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {"ok": False, "error": "the child wrote no report"}


def checkpoint(stage):
    """Best-effort evidence ZIP after a stage, so that a later crash cannot lose what already exists. Never raises."""
    try:
        from enigma_connector import evidencepack
        evidencepack.build(ATTEMPT_DIR, f"{pathlib.Path(ATTEMPT_DIR).parent}/{NOTEBOOK}-{ATTEMPT}-checkpoint.zip",
                           {"attempt": ATTEMPT, "stage": stage, "sdk": globals().get("SDK"), "results": RESULTS})
    except Exception as e:                                                     # noqa: BLE001 - a checkpoint must not change a verdict
        print(f"checkpoint after {stage} failed: {type(e).__name__}", flush=True)


# --- end of helpers ---
if not REPRODUCE_FP16_REFUSAL:
    record("fp16_request", "NOT_TESTED", f"not started (REPRODUCE_FP16_REFUSAL=False); installed engine source says: {REFUSAL or 'no refusal found'}")
else:
    _out = unique("fp16-attempt", ".json")
    child(probe_cmd(1, 1, "half", _out), "fp16-attempt", gpus="0", timeout=600)
    _fp16 = read_json(_out)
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

KERNEL = r'''# 04-5b. Focused GPU kernel check (minutes, one T4, its own process): the installed engine's unified-attention kernel for Gemma 3 1B shapes
# (local and global, prefill and decode), FP16/GQA/Qwen shapes, each against an independent PyTorch reference, with the shared memory the compiled
# kernel itself reports. With build5 the global FP32 prefill is expected to fail; with the candidate every case must pass.
require("compatibility", "sdk_artifact")
_out = unique("attention-gpu", ".json")
_rep = child([sys.executable, "-B", CHECKER, "--mode", "gpu", "--out", _out], "attention-gpu", gpus="0", timeout=900)
ATTENTION = read_json(_out)
_bad = experiment.kernel_check_problems(ATTENTION)
if _rep["returncode"] != 0 and not _bad:
    _bad = [f"the checker exited with {_rep['returncode']}"]
record("kernel_gpu", "PASS" if not _bad else "FAIL", "; ".join(_bad)[:900] or
       f"{len(ATTENTION['cases'])} cases match the PyTorch reference and fit {ATTENTION['device']['shared_memory_limit']} bytes on {ATTENTION['device']['name']}",
       sdk=SDK["artifact"])
checkpoint("kernel_gpu")
'''

NCCL = r'''# 04-6. Distributed preflight: one NCCL all-reduce across both T4s in its own processes, with the SDK's T4 NCCL settings. It proves the
# transport only, not the engine. The transport is what NCCL's own log says; PCIe throughput is never presented as NCCL bandwidth.
require("compatibility", "topology")
from stokastisk.config import NCCL_ENV_NO_P2P
from enigma_connector import ncclcheck
NCCL_ENV = {**NCCL_ENV_NO_P2P, "NCCL_DEBUG": "INFO", "NCCL_DEBUG_SUBSYS": "INIT,NET"}
NCCL_NEEDED = any(parallel.MODES[k].world_size > 1 for k in parallel.selected_modes(SELECTED_MODES)) or LIVE_MODE in ("TP2", "PP2")
if not NCCL_NEEDED:
    NCCL_REPORT = None
    record("nccl", "NOT_TESTED", "no multi-GPU mode selected")
else:
    _out = unique("nccl", ".json")
    rep = child([sys.executable, "-m", "enigma_connector.ncclcheck", "--world", "2", "--out", _out], "nccl", gpus="0,1", timeout=300, extra=NCCL_ENV)
    NCCL_REPORT = {**read_json(_out), **parallel.parse_nccl_log(open(rep["log"], errors="replace").read())}
    print(json.dumps(NCCL_REPORT, indent=1))
    _bad = ncclcheck.problems(NCCL_REPORT, [g[1] for g in GPUS[:2]], returncode=rep["returncode"], timed_out=rep["timed_out"])
    record("nccl", "PASS" if not _bad else "FAIL", "; ".join(_bad) or
           f"all-reduce across 2 distinct GPUs, NCCL {NCCL_REPORT['ranks'][0].get('nccl_version')}; transports {NCCL_REPORT['transports'] or 'not logged'}")
'''

MODE_FUNCTIONS = r'''# 04-7a. One procedure for every mode: gate -> offline per-worker proof -> serving (workers' own rank lines, real inference, token counter,
# fair benchmark) -> shutdown with verified release. A failing mode is recorded and the next one runs; an unreleased resource stops everything.
require("compatibility", "nccl_ready", "sdk_artifact")
from stokastisk import StokastiskConfig, serving
from stokastisk.serving import ServerProcess
from enigma_connector import serverctl
serverctl.prepare_loopback_env()
CACHE = experiment.FailureCache(pathlib.Path(ATTEMPT_DIR).parent / "experiment-cache.json")      # deterministic FAILURES of this VM only
MODE_RESULTS = {}
REFERENCE = None                                    # the TP=1 worker report: tensor shards are proven against it


def layout_cfg(m):
    return StokastiskConfig(tensor_parallel_size=m.tp, pipeline_parallel_size=m.pp, dtype=MODEL_DTYPE, max_model_len=MAX_MODEL_LEN,
                            gpu_memory_utilization=GPU_MEMORY_UTILIZATION)


def experiment_key(m):
    return experiment.attempt_key(sdk_sha256=SDK["sha256"], connector_rev=globals().get("CONNECTOR_REV"), model_revision=gemma.REVISION,
                                  dtype=MODEL_DTYPE, attention_backend="TRITON_ATTN", tp=m.tp, pp=m.pp,
                                  engine_settings=[MAX_MODEL_LEN, GPU_MEMORY_UTILIZATION], gpu_uuids=[GPUS[i][1] for i in m.gpus],
                                  patch_sha256=SDK["patch_sha256"])


def offline_proof(m):
    global REFERENCE
    key = experiment_key(m)
    if RETRY_FAILED:
        CACHE.forget(key)
    known = CACHE.get(key)
    if known:
        record(f"{m.key}.offline_distributed", "BLOCKED_BY_PREREQUISITE", f"not run: this exact configuration already failed deterministically in attempt "
               f"{known['attempt']}: {known['category']}: {known['message']} (RETRY_FAILED = True runs it again)", root_cause=known)
        return {"ok": False, "error": known["message"]}, "BLOCKED_BY_PREREQUISITE"
    out = unique(f"{m.key}-ranks", ".json")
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
    cause = None
    if problems:
        cause = experiment.root_cause(str(r.get("error")), open(rep["log"], errors="replace").read())
        if cause:
            CACHE.remember(key, cause, ATTEMPT, m.key)
            problems.insert(0, f"{cause['category']}: {cause['message']}")
    record(f"{m.key}.offline_distributed", status, "; ".join(problems) or
           "; ".join(f"pp{x['pp_rank']}/tp{x['tp_rank']} on {x['gpu_uuid'][:12]}: {len(x['layers'])} layers, {x['param_bytes'] / 2**30:.2f} GiB" for x in r["ranks"]),
           root_cause=cause)
    return r, status


def start_server(m, name):
    cfg = layout_cfg(m)
    os.makedirs(f"{ATTEMPT_DIR}/{name}", exist_ok=True)
    srv = ServerProcess(MODEL_DIR, cfg, host="127.0.0.1", port=PORT, served_model_name=MODEL_ID, cuda_visible_devices=m.cuda_visible_devices,
                        extra_args=("--max-num-seqs", str(MAX_NUM_SEQS)), log_path=unique(f"{name}/vllm-server", ".log"))
    saved = {k: os.environ.get(k) for k in ("HF_HUB_OFFLINE", "NCCL_DEBUG", "NCCL_DEBUG_SUBSYS")}
    os.environ.update({"HF_HUB_OFFLINE": "1", "NCCL_DEBUG": "INFO", "NCCL_DEBUG_SUBSYS": "INIT,NET"})
    try:
        t = time.monotonic()
        srv.start()
        try:
            srv.wait_ready(timeout=1200)
        except BaseException as e:
            try:
                text = open(srv.log_path, errors="replace").read()
            except OSError:
                text = ""
            cause = experiment.root_cause(text)
            why = f"{type(e).__name__}: {redact(str(e))[-400:]}"
            why = f"{cause['category']}: {cause['message']} (reported as {why})" if cause else why
            mark("server_start_failed", label=name, root_cause=cause, log_tail=srv.log_tail(30))
            record(f"{name}.serving", "FAIL", why, root_cause=cause)             # recorded BEFORE shutdown: nothing later can mask it
            stop_verified(srv, name)
            raise
        srv.cold_start_s = round(time.monotonic() - t, 1)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return srv


def stop_verified(srv, name):
    """Stop and classify. An engine that had already crashed is a clean release when its group, port and GPU memory are verifiably free;
    its failure stays recorded under serving. Only resources that are really held stop the run."""
    pgid = getattr(srv, "_pgid", None)
    rep = serverctl.safe_stop(srv)
    held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=pgid)
    v = experiment.release_verdict(rep, held)
    mark("server_stopped", label=name, report=rep, release=v, still_held=held, **gpu_query())
    record(f"{name}.shutdown", v["status"], v["reason"], release=v)
    if held:
        raise DiagnosticStop(f"{name}: the server's resources were not released ({held}). Start a new session; run 04-15 to export evidence.")


def local_check(srv, m, name):
    """Real inference first, then what the serving workers logged about themselves and which GPU each of their processes holds."""
    before = serving.fetch_metrics(srv.base_url)
    one = bench.timed_request(srv.base_url, MODEL_ID, "Count from one to ten in words.", max_tokens=64)
    delta = None
    for _ in range(6):                                                         # the counter is flushed shortly after the reply
        time.sleep(2.5)
        after = serving.fetch_metrics(srv.base_url)
        keys = [k for k in after if k.startswith("vllm:generation_tokens") and not k.endswith("_created")]
        delta = sum(after[k] - before.get(k, 0) for k in keys) if keys else None
        if (delta or 0) > 0:
            break
    log = parallel.parse_server_log(open(srv.log_path, errors="replace").read())
    problems = parallel.verify_server_ranks(m, log)
    if m.world_size > 1:
        log["gpu_processes"] = parallel.gpu_processes()
        problems += parallel.verify_server_gpus(m, log, log["gpu_processes"], [GPUS[i][1] for i in m.gpus])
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
    for x in ("offline_distributed", "serving", "benchmark", "shutdown"):
        RESULTS.pop(f"{key}.{x}", None)                                        # an earlier execution of this cell proves nothing about this one

    def blocked(why):
        record(f"{key}.offline_distributed", "BLOCKED_BY_PREREQUISITE", why)
        record(key, "BLOCKED_BY_PREREQUISITE", why)

    kernel = RESULTS.get("kernel_gpu", {}).get("status", "NOT_TESTED")
    if kernel != "PASS" and not DIAGNOSTIC_SERVER_REPRODUCTION:
        return blocked(f"the GPU kernel check (04-5b) is {kernel}: {RESULTS.get('kernel_gpu', {}).get('reason', 'not run')[:300]}")
    if m.tp > 1 and REFERENCE is None:
        if "TP1.offline_distributed" not in RESULTS:
            print(f"{key}: running the TP1 worker probe first (needed as the shard reference)", flush=True)
            offline_proof(parallel.MODES["TP1"])
        if REFERENCE is None:
            tp1 = RESULTS["TP1.offline_distributed"]
            return blocked(f"no TP=1 reference worker: TP1 offline is {tp1['status']}: {tp1['reason'][:400]}")
    res["offline"], offline = offline_proof(m)
    if offline != "PASS" and not DIAGNOSTIC_SERVER_REPRODUCTION:
        record(f"{key}.serving", "BLOCKED_BY_PREREQUISITE", f"offline proof is {offline}; no server is started")
        record(key, offline, RESULTS[f"{key}.offline_distributed"]["reason"][:600])
        pathlib.Path(unique(f"{key}-result", ".json")).write_text(redact(json.dumps(res, indent=1, default=str)))
        return checkpoint(key)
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
        if RESULTS.get(f"{key}.serving", {}).get("status") != "FAIL":             # a start failure already recorded the engine's own cause
            record(f"{key}.serving", "FAIL", f"{type(e).__name__}: {redact(str(e))[-600:]}")
    finally:
        if srv is not None:
            stop_verified(srv, key)
        pathlib.Path(unique(f"{key}-result", ".json")).write_text(redact(json.dumps(res, indent=1, default=str)))
    layers = [RESULTS.get(f"{key}.{x}", {}).get("status", "NOT_TESTED") for x in ("offline_distributed", "serving", "benchmark", "shutdown")]
    record(key, "PASS" if all(x == "PASS" for x in layers) else "FAIL", f"offline/serving/benchmark/shutdown = {layers}", sdk=SDK["artifact"])
    checkpoint(key)


def run_if_selected(key):
    if key in parallel.selected_modes(SELECTED_MODES):
        run_mode(key)
    else:
        record(key, "NOT_TESTED", f"not selected (SELECTED_MODES={SELECTED_MODES})")
'''

NCCL_GATE = r'''# 04-6b. Multi-GPU modes need the preflight; TP1 does not. A failed preflight is reported as the reason, never worked around.
require("compatibility")
_ok = not NCCL_NEEDED or RESULTS.get("nccl", {}).get("status") == "PASS"
verdict("nccl_ready", "PASS" if _ok else "FAIL", "NCCL preflight passed or no multi-GPU mode selected" if _ok else "NCCL preflight failed")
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
# run declaring model, TP, PP and the assigned GPUs. The gate opens only if that mode's offline proof, serving check and verified shutdown PASSED
# earlier in THIS session: set SELECTED_MODES = LIVE_MODE = that mode in 04-0. FINITE_ACCEPTANCE (default): 04-13 waits for your prompts.
# INTERACTIVE_PLAYGROUND: 04-14 holds until STOP_CONNECTOR_NOW = True. TP2 and PP2 are served in separate sessions; jobs are never counted together.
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
    _closed = experiment.live_gate(LIVE_MODE, RESULTS, ATTEMPT, model_verified=RESULTS.get("model_access", {}).get("status") == "PASS")
    if _closed:
        record("playground", "PLAYGROUND_NOT_TESTED", f"live gate closed: {_closed}")
        raise DiagnosticStop(f"{LIVE_MODE} is not served: {_closed}. In 04-0 set SELECTED_MODES = LIVE_MODE = {LIVE_MODE!r} and run this session from the top.")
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
          "sdk_artifact": {**(globals().get("SDK") or {}), "installed": S("sdk_artifact")}, "gemma_access": S("model_access"),
          "static_compatibility": S("compatibility"), "gpu_kernel_check": S("kernel_gpu"), "fp16_request": S("fp16_request"), "nccl_preflight": S("nccl")}
for key in ("TP1", "TP2", "PP2"):
    MATRIX[key] = {x: S(f"{key}.{x}") for x in ("offline_distributed", "serving", "benchmark", "shutdown")} | {"overall": S(key)}
MATRIX["TP2_PP2"] = S("TP2_PP2")
MATRIX["live"] = {"mode": globals().get("LIVE_MODE"), "playground": S("playground", "PLAYGROUND_NOT_TESTED"), "registration": S("live_registration"),
                  "heartbeat": S("live_heartbeat"), "telemetry": S("live_telemetry"), "connector_shutdown": S("connector_shutdown"),
                  "server_shutdown": S(f"{globals().get('LIVE_KEY')}.shutdown")}
SUMMARY = {"notebook": NOTEBOOK, "attempt": ATTEMPT, "connector_revision": globals().get("CONNECTOR_REV"), "wheel_sha256": globals().get("WHEEL_SHA256"),
           "model": globals().get("PROVENANCE"), "dtype": globals().get("MODEL_DTYPE"), "compatibility": globals().get("COMPAT_REPORT"),
           "sdk": globals().get("SDK"), "attention_gpu": globals().get("ATTENTION"), "nccl": globals().get("NCCL_REPORT"), "modes": globals().get("MODE_RESULTS"), "matrix": MATRIX, "results": RESULTS}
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

EMERGENCY = r'''# 04-16. EMERGENCY export, only needed if 04-15 failed or the kernel was restarted. Standard library only and independent of every other cell:
# it may be run alone. Small text evidence of the newest attempt, secrets scrubbed, with a manifest; never wheels, weights, caches or environment dumps.
import hashlib, json, pathlib, re, time, zipfile
_root = pathlib.Path("/kaggle/working/enigma-diag-attempts")
_dirs = [d for d in _root.glob("04_*/*") if d.is_dir()]
_pat = re.compile(r"efb1\.[A-Za-z0-9_-]{16,}|\bhf_[A-Za-z0-9]{20,}|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}|\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*"
                  r"|\bAMf-v[A-Za-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*")
if not _dirs:
    print("no attempt directory: nothing to export")
else:
    _src = max(_dirs, key=lambda d: d.stat().st_mtime)
    _zip = _root / f"{_src.name}-emergency-{time.strftime('%H%M%S', time.gmtime())}.zip"
    _man, _total = {}, 0
    with zipfile.ZipFile(_zip, "x", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(_src.rglob("*")):
            if p.is_symlink() or not p.is_file() or p.suffix not in (".json", ".jsonl", ".log", ".txt") or "enigma-src" in p.parts or _total > 20_000_000:
                continue
            with open(p, "rb") as fh:
                fh.seek(max(0, p.stat().st_size - 3_000_000))
                data = fh.read()
            body = _pat.sub("<REDACTED>", data.decode("utf-8", "replace"))[-1_000_000:].encode()
            name = p.relative_to(_src).as_posix()
            z.writestr(name, body)
            _man[name], _total = {"sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}, _total + len(body)
        z.writestr("MANIFEST.sha256.json", json.dumps({"files": _man}, indent=1))
    print(f"emergency ZIP: {_zip} ({_zip.stat().st_size} bytes, {len(_man)} files)")
'''
