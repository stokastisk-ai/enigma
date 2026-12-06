"""Notebook 05 cells: Qwen2.5 end-to-end regression of the experimental 7rc1 candidate on 2x Tesla T4 (imported by
scripts/build_kaggle_firebase_notebooks.py; the strings are notebook source). Standalone: no Enigma traffic and no secret."""

INTRO = ("# 05. Stokastisk candidate 7rc1: Qwen2.5 regression on 2×T4 (finite, unattended)\n"
         "Accelerator = **GPU T4 x2**, Internet **on**, **no secrets**. **Run All** in a new session; no variable ever needs editing.\n\n"
         "| Step | Layout | GPUs | Models (FP16) |\n|---|---|---|---|\n"
         "| 1 | TP=1, PP=1 | one T4 | 0.5B, 3B (Coder-7B does not fit on one T4) |\n"
         "| 2 | TP=2, PP=1 | two T4 | 0.5B, 3B, Coder-7B |\n"
         "| 3 | TP=1, PP=2 | two T4 | 0.5B, 3B, Coder-7B |\n"
         "| 4 | TP=2, PP=2 | needs four | capability gate only |\n\n"
         "To run one step only, run every cell above Step 1, then that step's cell, then the last section. Each case checks the serving "
         "workers' own rank evidence and GPU placement, a streamed reply, the vLLM token counter, schema-constrained output, shutdown and "
         "GPU release, and is judged on its own. About 22 GB of public weights are downloaded to /tmp (not to the 20 GB output directory) "
         "and deleted at the end.\n\n"
         "The session installs build 5's pins, which downgrades `pydantic-settings` 2.16.3 → 2.16.2 (2.16.3 is a security release). "
         "Use it only in a disposable session.")

CONFIG = r'''# 05-0. Fixed policy: Run All, no edits.
SELECTED_MODES = "ALL_SEQUENTIAL"
SDK_ARTIFACT = "candidate-7rc1"
ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = True      # disposable acceptance session only (see the introduction)
MAX_MODEL_LEN, GPU_MEMORY_UTILIZATION, PORT = 2048, 0.88, 8000      # the settings of the build-3 evidence (notebooks 18 and 19)
MODELS = {"qwen25-0.5b": ("Qwen/Qwen2.5-0.5B-Instruct", "7ae557604adf67be50417f59c2c2f167def9a775"),
          "qwen25-3b": ("Qwen/Qwen2.5-3B-Instruct", "aa8e72537993ba99e69dfaafa59ed015b17504d1"),
          "qwen25-coder-7b": ("Qwen/Qwen2.5-Coder-7B-Instruct", "c03e6d358207e414f1eca0bb1891e29f1db0e242")}
STEPS = {"TP1": ("qwen25-0.5b", "qwen25-3b"),
         "TP2": ("qwen25-0.5b", "qwen25-3b", "qwen25-coder-7b"),
         "PP2": ("qwen25-0.5b", "qwen25-3b", "qwen25-coder-7b")}
TOO_LARGE = {"qwen25-coder-7b.TP1": "not attempted: about 14 GiB of FP16 weights exceed the 0.88 x 15360 MiB engine budget of one T4"}
mark("config", sdk_artifact=SDK_ARTIFACT, steps=STEPS)
'''

PREPARE = r'''# 05-4. Server helpers and an NCCL preflight in its own processes.
require("sdk_artifact", "topology")
import urllib.request
from stokastisk import StokastiskConfig, serving
from stokastisk.config import NCCL_ENV_NO_P2P
from stokastisk.serving import ServerProcess
from enigma_connector import experiment, ncclcheck, serverctl
serverctl.prepare_loopback_env()
_out, _log = f"{ATTEMPT_DIR}/nccl.json", f"{ATTEMPT_DIR}/nccl.log"
_env = {**os.environ, **NCCL_ENV_NO_P2P, "NCCL_DEBUG": "INFO", "NCCL_DEBUG_SUBSYS": "INIT,NET", "CUDA_VISIBLE_DEVICES": "0,1",
        "PYTHONPATH": str(pathlib.Path(sys.modules["enigma_connector"].__file__).resolve().parents[1])}
_rep = parallel.run_isolated(cmd=[sys.executable, "-m", "enigma_connector.ncclcheck", "--world", "2", "--out", _out], env=_env, log_path=_log, timeout_s=300)
try:
    NCCL_REPORT = {**json.load(open(_out)), **parallel.parse_nccl_log(open(_log, errors="replace").read())}
except (OSError, ValueError):
    NCCL_REPORT = {"ok": False, "error": "no report"}
_bad = ncclcheck.problems(NCCL_REPORT, [g[1] for g in GPUS[:2]], returncode=_rep["returncode"], timed_out=_rep["timed_out"])
_held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=_rep["pgid"])
record("nccl", "PASS" if not (_bad or _held) else "FAIL", "; ".join(_bad + _held) or "all-reduce across 2 distinct GPUs")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["device", "memory_gib"],
          "properties": {"device": {"type": "string", "maxLength": 24}, "memory_gib": {"type": "integer", "minimum": 1, "maximum": 64}}}


def structured_reply(base_url, model):
    body = {"model": model, "temperature": 0, "max_tokens": 96, "response_format": {"type": "json_schema", "json_schema": {"name": "gpu", "schema": SCHEMA}},
            "messages": [{"role": "user", "content": "Describe a Tesla T4 GPU as JSON with its device name and memory in GiB."}]}
    req = urllib.request.Request(base_url + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])


CASE_RESULTS = {}


def run_case(label, model_id, model_dir, mode):
    m = parallel.MODES[mode]
    tp, pp, key = m.tp, m.pp, f"{label}.{mode}"
    res = CASE_RESULTS[key] = {"model": model_id, "tp": tp, "pp": pp, "dtype": "float16"}
    layers = {x: "NOT_TESTED" for x in ("serving", "streaming", "structured_output", "shutdown")}
    if m.world_size > 1 and RESULTS["nccl"]["status"] != "PASS":
        return record(key, "BLOCKED_BY_PREREQUISITE", "the NCCL preflight did not pass", layers=layers)
    cfg = StokastiskConfig(tensor_parallel_size=tp, pipeline_parallel_size=pp, dtype="float16", attention_backend="TRITON_ATTN", max_model_len=MAX_MODEL_LEN,
                           gpu_memory_utilization=GPU_MEMORY_UTILIZATION, enforce_eager=True, disable_custom_all_reduce=True)
    srv = ServerProcess(model_dir, cfg, host="127.0.0.1", port=PORT, served_model_name=model_id, cuda_visible_devices=m.cuda_visible_devices,
                        log_path=f"{ATTEMPT_DIR}/{key}-server.log")
    problems, stage, held = [], "serving", []
    os.environ["HF_HUB_OFFLINE"] = "1"
    try:
        t = time.monotonic()
        srv.start()
        srv.wait_ready(timeout=1200)
        res["cold_start_s"] = round(time.monotonic() - t, 1)
        before = serving.fetch_metrics(srv.base_url)
        one = bench.timed_request(srv.base_url, model_id, "Count from one to twenty in words.", max_tokens=96)
        delta = 0
        for _ in range(6):                                                     # the counter is flushed shortly after the reply
            time.sleep(2.5)
            after = serving.fetch_metrics(srv.base_url)
            delta = sum(after[k] - before.get(k, 0) for k in after if k.startswith("vllm:generation_tokens") and not k.endswith("_created"))
            if delta > 0:
                break
        log = parallel.parse_server_log(open(srv.log_path, errors="replace").read())
        res.update(request=one, generated_token_counter_delta=delta, server_log=log, gpu=bench.nvidia_smi_rows())
        bad = parallel.verify_server_ranks(m, log) + ([] if one["text_chars"] else ["empty reply"]) + ([] if delta > 0 else ["token counter did not rise"])
        if m.world_size > 1:
            res["gpu_processes"] = parallel.gpu_processes()
            bad += parallel.verify_server_gpus(m, log, res["gpu_processes"], [GPUS[i][1] for i in m.gpus])
        layers["serving"] = "FAIL" if bad else "PASS"
        layers["streaming"] = "PASS" if one["chunks"] > 1 else "FAIL"
        problems += bad
        stage = "structured_output"
        res["structured_reply"] = structured_reply(srv.base_url, model_id)
        ok = set(res["structured_reply"]) == set(SCHEMA["required"]) and isinstance(res["structured_reply"]["memory_gib"], int)
        layers["structured_output"] = "PASS" if ok else "FAIL"
    except Exception as e:                                                   # noqa: BLE001 - one case's failure is its verdict, not the session's
        layers[stage] = "FAIL"
        tail = open(srv.log_path, errors="replace").read() if os.path.exists(srv.log_path) else ""
        cause = experiment.root_cause(tail)
        problems.append(f"{stage}: {cause['message'] if cause else type(e).__name__ + ': ' + redact(str(e))[-400:]}")
    finally:
        os.environ.pop("HF_HUB_OFFLINE", None)
        pgid = getattr(srv, "_pgid", None)
        stop = serverctl.safe_stop(srv)
        held = bench.wait_released(BASELINE_MIB, port=PORT, pgid=pgid)
        verdict_ = experiment.release_verdict(stop, held)
        layers["shutdown"], res["release"] = verdict_["status"], verdict_
    overall = "PASS" if all(v == "PASS" for v in layers.values()) else "FAIL"
    record(key, overall, "; ".join(problems) or f"{layers}", layers=layers)
    pathlib.Path(f"{ATTEMPT_DIR}/{key}-result.json").write_text(redact(json.dumps(res, indent=1, default=str)))
    if held:
        raise DiagnosticStop(f"{key}: GPU resources were not released ({held}). Start a new session; run the last section to export evidence.")
'''

STEP_HELPERS = r'''# 05-5. One step = one parallel layout over its models. Weights are downloaded once, kept in /tmp and reused by later steps.
require("sdk_artifact", "nccl")
from huggingface_hub import snapshot_download
DOWNLOADED = {}


def model_dir(label):
    model_id, revision = MODELS[label]
    if label not in DOWNLOADED:
        path = f"/tmp/enigma-hf/{label}-{revision[:12]}"                   # outside /kaggle/working: weights are never notebook output or evidence
        snapshot_download(model_id, revision=revision, local_dir=path, token=False, allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model"])
        mark("model_downloaded", model=model_id, revision=revision, tmp_free_gib=round(shutil.disk_usage("/tmp").free / 2**30, 1))
        DOWNLOADED[label] = path
    return DOWNLOADED[label]


def checkpoint(stage):
    try:
        from enigma_connector import evidencepack
        evidencepack.build(ATTEMPT_DIR, f"/kaggle/working/{NOTEBOOK}-{ATTEMPT}-checkpoint.zip", {"attempt": ATTEMPT, "stage": stage, "results": RESULTS})
    except Exception as e:                                                  # noqa: BLE001 - a checkpoint must not change a verdict
        print(f"checkpoint after {stage} failed: {type(e).__name__}", flush=True)


def run_step(mode):
    for label in STEPS[mode]:
        try:
            path = model_dir(label)
        except Exception as e:                                              # noqa: BLE001
            record(f"{label}.{mode}", "BLOCKED_BY_PREREQUISITE", f"download failed: {type(e).__name__}")
            continue
        run_case(label, MODELS[label][0], path, mode)
    checkpoint(mode)
    for label in STEPS[mode]:
        print(f"{label}.{mode}: {RESULTS.get(f'{label}.{mode}', {}).get('status', 'NOT_TESTED')}")
'''

STEP_TP1 = r'''# Step 1. TP=1, PP=1: one T4.
run_step("TP1")
for key, why in TOO_LARGE.items():
    record(key, "BLOCKED_INSUFFICIENT_MEMORY", why)
'''
STEP_TP2 = r'''# Step 2. TP=2, PP=1: both T4s hold a shard of every layer.
run_step("TP2")
'''
STEP_PP2 = r'''# Step 3. TP=1, PP=2 (experimental): each T4 holds a distinct set of layers.
run_step("PP2")
'''
STEP_COMBINED = r'''# Step 4. TP=2 with PP=2: capability gate only, decided before any CUDA allocation. Nothing is started or reduced.
state, why = parallel.gate(parallel.MODES["TP2_PP2"], len(GPUS), 2)
record("TP2_PP2", state if state != "RUNNABLE" else "NOT_TESTED", why)
'''

OVERALL = r'''# 05-6. Verdicts and evidence (run even after a failure). Unexecuted cases are NOT_TESTED, never PASS.
_keys = [f"{label}.{mode}" for mode, labels in STEPS.items() for label in labels] + list(TOO_LARGE)
S = lambda k: RESULTS.get(k, {}).get("status", "NOT_TESTED")                                      # noqa: E731
MATRIX = {"wheel_build5": "PASS" if S("wheel_verified") == S("install") == "PASS" else S("install"),
          "sdk_artifact": {**(globals().get("SDK") or {}), "installed": S("sdk_artifact")}, "nccl_preflight": S("nccl"),
          "cases": {k: {"overall": S(k), **RESULTS.get(k, {}).get("layers", {})} for k in _keys}, "TP2_PP2": S("TP2_PP2")}
SUMMARY = {"notebook": NOTEBOOK, "attempt": ATTEMPT, "connector_revision": globals().get("CONNECTOR_REV"), "wheel_sha256": globals().get("WHEEL_SHA256"),
           "sdk": globals().get("SDK"), "nccl": globals().get("NCCL_REPORT"), "cases": globals().get("CASE_RESULTS"), "matrix": MATRIX, "results": RESULTS}
pathlib.Path(f"{ATTEMPT_DIR}/verdicts.json").write_text(redact(json.dumps({"matrix": MATRIX, "results": RESULTS}, indent=1, default=str)))
print(json.dumps(MATRIX, indent=1), flush=True)
for _path in globals().get("DOWNLOADED", {}).values():
    shutil.rmtree(_path, ignore_errors=True)
try:
    from enigma_connector import evidencepack
    info = evidencepack.build(ATTEMPT_DIR, f"/kaggle/working/{NOTEBOOK}-{ATTEMPT}-evidence.zip", SUMMARY)
    print(f"evidence ZIP: {info['path']}\n  {info['size']} bytes, {info['files']} files, sha256 {info['sha256']}\n  manifest check: {evidencepack.verify(info['path']) or 'OK'}", flush=True)
except ImportError:
    print("connector not imported; falling back to the basic archive:", export_evidence(), flush=True)
'''
