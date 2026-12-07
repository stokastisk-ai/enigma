"""Notebook 04 support logic. Everything here is synthetic and CPU-only: it tests gating, provenance checks, the per-rank PROOF RULES, the
measurement arithmetic and the evidence exporter. It is not evidence that Gemma runs on any GPU."""
from __future__ import annotations

import hashlib
import json
import struct
import sys
import types
import zipfile

import pytest

from enigma_connector import bench, evidencepack, gemma, parallel, rankprobe
from enigma_connector.sse import TokenUsage, alternating_turns

M = parallel.MODES


# ------------------------------------------------------------------------------------------------------ modes and gates
def test_modes_and_selection():
    assert [(m.tp, m.pp, m.cuda_visible_devices) for m in (M["TP1"], M["TP2"], M["PP2"])] == [(1, 1, "0"), (2, 1, "0,1"), (1, 2, "0,1")]
    assert parallel.selected_modes("ALL_SEQUENTIAL") == ("TP1", "TP2", "PP2") and parallel.selected_modes("PP2") == ("PP2",)
    assert parallel.selected_modes("TP2_PP2_CAPABILITY_CHECK") == ()
    with pytest.raises(ValueError):
        parallel.selected_modes("TP4")


def test_combined_mode_is_blocked_not_reduced():
    status, why = parallel.gate(M["TP2_PP2"], 2, 2)
    assert status == "BLOCKED_INSUFFICIENT_GPUS" and "4 GPUs" in why and "would also be refused" in why
    assert parallel.gate(M["TP2_PP2"], 4, 2)[0] == "BLOCKED_SDK_UNSUPPORTED"
    assert parallel.gate(M["TP2_PP2"], 4, 4)[0] == "RUNNABLE"
    assert parallel.gate(M["TP2"], 1, 2)[0] == "BLOCKED_INSUFFICIENT_GPUS" and parallel.gate(M["PP2"], 2, 2)[0] == "RUNNABLE"
    assert M["TP2_PP2"].gpus == (0, 1, 2, 3)                                     # distinct devices, never duplicated ranks


# ------------------------------------------------------------------------------------------------------ dtype, revision, checkpoint
def test_fp16_is_refused_when_the_installed_engine_refuses_it_and_bf16_never_runs_on_sm75(tmp_path):
    src = tmp_path / "model.py"
    src.write_text('import torch\n_FLOAT16_NOT_SUPPORTED_MODELS = {"gemma3_text": "Numerical instability."}\n')
    why = gemma.engine_fp16_refusal(src)
    assert why == "Numerical instability."
    assert gemma.dtype_decision("half", engine_refusal=why, capability=(7, 5))[0] == "BLOCKED_MODEL_COMPATIBILITY"
    assert gemma.dtype_decision("bfloat16", engine_refusal=why, capability=(7, 5))[0] == "BLOCKED_MODEL_COMPATIBILITY"
    assert gemma.dtype_decision("float32", engine_refusal=why, capability=(7, 5))[0] == "ALLOWED"
    assert gemma.dtype_decision("auto", engine_refusal=None, capability=(7, 5))[0] == "BLOCKED_MODEL_COMPATIBILITY"
    src.write_text("X = 1\n")
    assert gemma.engine_fp16_refusal(src) is None


@pytest.mark.parametrize("bad", ["main", "dcc83ea", "", None, "DCC83EA841AB6100D6B47A070329E1BA4CF78752"])
def test_only_a_full_immutable_revision_is_accepted(bad):
    assert gemma.require_revision(gemma.REVISION)
    with pytest.raises(gemma.ModelSourceError):
        gemma.require_revision(bad)


class GatedRepoError(Exception):
    pass


def test_gated_access_failure_is_reported_without_the_token(tmp_path):
    token = "hf_" + "s" * 34

    def refuse(**kw):
        raise GatedRepoError(f"403 for Authorization {kw['token']}")
    for call in (lambda: gemma.download(token, tmp_path, snapshot_download=refuse), lambda: gemma.download("  ", tmp_path, snapshot_download=refuse)):
        with pytest.raises(gemma.ModelAccessBlocked) as e:
            call()
        assert e.value.status == "HF_MODEL_ACCESS_BLOCKED" and token not in str(e.value) and e.value.__suppress_context__ in (True, False)

    def offline(**kw):
        raise ConnectionError("dns")
    with pytest.raises(gemma.ModelSourceError):
        gemma.download(token, tmp_path, snapshot_download=offline)


def test_download_requests_only_the_pinned_files_of_the_pinned_revision(tmp_path):
    seen = {}
    gemma.download("hf_" + "t" * 34, tmp_path, snapshot_download=lambda **kw: seen.update(kw))
    assert seen["repo_id"] == "google/gemma-3-1b-it" and seen["revision"] == gemma.REVISION and set(seen["allow_patterns"]) == set(gemma.FILES)


def write_snapshot(d, config=None, dtype="BF16"):
    config = config or {"architectures": ["Gemma3ForCausalLM"], "model_type": "gemma3_text", "num_hidden_layers": 2, "torch_dtype": "bfloat16"}
    header = json.dumps({"__metadata__": {}, "w": {"dtype": dtype, "shape": [2, 3], "data_offsets": [0, 12]}}).encode()
    (d / "config.json").write_text(json.dumps(config))
    (d / "model.safetensors").write_bytes(struct.pack("<Q", len(header)) + header + b"\0" * 12)
    out = {}
    for name in ("config.json", "model.safetensors"):
        p = d / name
        kind = "git" if name == "config.json" else "sha256"
        out[name] = (p.stat().st_size, kind, gemma.file_digest(p, kind))
    return out


def test_git_blob_digest_matches_git():
    assert hashlib.sha1(b"blob 6\x00hello\n").hexdigest() == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_snapshot_verification_records_provenance_and_rejects_changes(tmp_path):
    files = write_snapshot(tmp_path)
    p = gemma.verify_snapshot(tmp_path, files=files)
    assert p["revision"] == gemma.REVISION and p["source_dtype"] == "BF16" and p["source_parameters"] == 6 and p["quantization"] is None
    (tmp_path / "config.json").write_text(" " * files["config.json"][0])
    with pytest.raises(gemma.ModelSourceError, match="digest"):
        gemma.verify_snapshot(tmp_path, files=files)


@pytest.mark.parametrize("config,dtype,extra,match", [
    ({"architectures": ["Gemma3ForCausalLM"], "model_type": "gemma3_text", "quantization_config": {"quant_method": "gptq"}}, "BF16", None, "quantized"),
    ({"architectures": ["Qwen2ForCausalLM"], "model_type": "qwen2"}, "BF16", None, "architectures"),
    (None, "I8", None, "stored as"),
    (None, "BF16", "model-q4.gguf", "unexpected weight files"),
])
def test_quantized_or_foreign_checkpoints_are_rejected(tmp_path, config, dtype, extra, match):
    files = write_snapshot(tmp_path, config, dtype)
    if extra:
        (tmp_path / extra).write_bytes(b"x")
    with pytest.raises(gemma.ModelSourceError, match=match):
        gemma.verify_snapshot(tmp_path, files=files)


# ------------------------------------------------------------------------------------------------------ per-rank proof rules
def rank(pp, tp, tpw, ppw, uuid, layers, params, dtype="float32", ran=True):
    return {"pp_rank": pp, "tp_rank": tp, "tp_world": tpw, "pp_world": ppw, "world_size": tpw * ppw, "gpu_uuid": uuid, "layers": layers,
            "layer_calls": {str(x): (5 if ran else 0) for x in layers}, "params": params, "param_dtypes": {dtype: sum(params.values())}}


REF = rank(0, 0, 1, 1, "GPU-a", [0, 1], {"layers.0.q": 100, "layers.1.q": 100, "norm": 10})
SHARD = {"layers.0.q": 50, "layers.1.q": 50, "norm": 10}


def test_rank_proof_accepts_correct_layouts():
    assert parallel.verify_ranks(M["TP1"], [REF], 2) == []
    tp = [rank(0, t, 2, 1, f"GPU-{t}", [0, 1], SHARD) for t in (0, 1)]
    assert parallel.verify_ranks(M["TP2"], tp, 2, reference=REF) == []
    pp = [rank(p, 0, 1, 2, f"GPU-{p}", [p], {f"layers.{p}.q": 100}) for p in (0, 1)]
    assert parallel.verify_ranks(M["PP2"], pp, 2) == []


@pytest.mark.parametrize("mode,reports,ref,match", [
    ("TP2", [rank(0, 0, 2, 1, "GPU-0", [0, 1], SHARD)], REF, "expected 2"),
    ("TP2", [rank(0, t, 2, 1, "GPU-0", [0, 1], SHARD) for t in (0, 1)], REF, "distinct"),
    ("TP2", [rank(0, t, 2, 1, f"GPU-{t}", [0, 1], REF["params"]) for t in (0, 1)], REF, "not sharded"),
    ("TP2", [rank(0, t, 2, 1, f"GPU-{t}", [0, 1], SHARD) for t in (0, 1)], None, "reference"),
    ("TP2", [rank(0, t, 2, 1, f"GPU-{t}", [0, 1], SHARD, ran=t == 0) for t in (0, 1)], REF, "never executed"),
    ("TP2", [rank(0, 0, 2, 1, f"GPU-{t}", [0, 1], SHARD) for t in (0, 1)], REF, "pairs"),
    ("PP2", [rank(p, 0, 1, 2, f"GPU-{p}", [0, 1], REF["params"]) for p in (0, 1)], None, "overlapping"),
    ("PP2", [rank(p, 0, 1, 2, f"GPU-{p}", [p], {f"layers.{p}.q": 100}) for p in (0, 1)], None, "cover"),
    ("TP1", [rank(0, 0, 1, 1, "GPU-a", [0, 1], REF["params"], dtype="int8")], None, "float"),
])
def test_rank_proof_rejects_unproven_layouts(mode, reports, ref, match):
    layers = 3 if match == "cover" else 2
    assert any(match in p for p in parallel.verify_ranks(M[mode], reports, layers, reference=ref))


def test_nccl_transports_come_only_from_nccl_lines():
    log = "NCCL INFO Channel 00/0 : 0[0] -> 1[1] via SHM/direct/direct\nNCCL INFO comm 0x1 rank 0 nranks 2 Init COMPLETE\n"
    p = parallel.parse_nccl_log(log)
    assert p["transports"] == {"SHM/direct/direct": 1} and p["init_complete"] == 1
    assert parallel.parse_nccl_log("PCIe rx 1200 KiB/s")["transports"] == {}


def test_worker_inspection_counts_only_layers_the_worker_holds(monkeypatch):
    class P:
        def __init__(self, n): self.n, self.dtype = n, "torch.float32"
        def numel(self): return self.n
        def element_size(self): return 4

    class Mod:
        def __init__(self): self.hooks = []
        def register_forward_hook(self, fn):
            self.hooks.append(fn)
            return types.SimpleNamespace(remove=lambda: self.hooks.remove(fn))

    held, missing = Mod(), Mod()
    model = types.SimpleNamespace(named_parameters=lambda: [("model.layers.1.q", P(8)), ("model.norm", P(2))],
                                  named_modules=lambda: [("model.layers.0", missing), ("model.layers.1", held)])
    cuda = types.SimpleNamespace(current_device=lambda: 0, memory_allocated=lambda d: 2**20, memory_reserved=lambda d: 2**21,
                                 get_device_properties=lambda d: types.SimpleNamespace(uuid="abc", name="T4"))
    dist = types.SimpleNamespace(is_initialized=lambda: False)
    torch = types.SimpleNamespace(cuda=cuda, distributed=dist)
    ps = types.SimpleNamespace(get_pp_group=lambda: types.SimpleNamespace(rank_in_group=1, world_size=2),
                               get_tensor_model_parallel_rank=lambda: 0, get_tensor_model_parallel_world_size=lambda: 1)
    for name, mod in (("torch", torch), ("vllm", types.ModuleType("vllm")), ("vllm.distributed", types.ModuleType("vllm.distributed")),
                      ("vllm.distributed.parallel_state", ps)):
        monkeypatch.setitem(sys.modules, name, mod)
    d = rankprobe.inspect_and_hook(model)
    assert d["layers"] == [1] and d["pp_rank"] == 1 and d["gpu_uuid"] == "GPU-abc" and d["param_bytes"] == 40 and not missing.hooks
    held.hooks[0](None, None, None)
    c = rankprobe.collect_calls(model)
    assert c["layer_calls"] == {"1": 1} and not held.hooks and rankprobe.merge([d], [c])[0]["layer_calls"] == {"1": 1}


def test_probe_process_records_a_refusal_and_exits_non_zero(tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise ValueError("The model type 'gemma3_text' does not support float16")
    monkeypatch.setattr(rankprobe, "probe", refuse)
    out = tmp_path / "r.json"
    assert rankprobe.main(["--model", str(tmp_path), "--dtype", "half", "--out", str(out)]) == 1
    r = json.loads(out.read_text())
    assert r["ok"] is False and "does not support float16" in r["error"]


# ------------------------------------------------------------------------------------------------------ chat turns, measurement, release
def test_turns_are_made_alternating_and_good_histories_are_untouched():
    good = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
    assert alternating_turns(good) == good
    broken = [{"role": "assistant", "content": "cut"}, {"role": "user", "content": "a"}, {"role": "user", "content": "b"}]
    assert alternating_turns(broken) == [{"role": "user", "content": "a\n\nb"}]


def test_timed_request_keeps_tokens_and_chunks_apart():
    t = iter([0.0, 0.5, 0.75, 1.5])

    def stream(*a, **k):
        yield "a"
        yield "b"
        yield TokenUsage(5, 11, 16)
    r = bench.timed_request("u", "m", "p", max_tokens=8, clock=lambda: next(t), stream=stream)
    assert (r["ttft_s"], r["e2e_s"], r["chunks"], r["completion_tokens"]) == (0.5, 1.5, 2, 11)
    assert r["output_tokens_per_s"] == pytest.approx(10.0) and r["inter_chunk_s"] == pytest.approx(0.25)


def test_benchmark_excludes_warmup_and_missing_usage_stays_none():
    calls = []

    def request(url, model, prompt, *, max_tokens):
        calls.append(prompt)
        return {"ttft_s": 0.1, "e2e_s": 0.2, "inter_chunk_s": None, "output_tokens_per_s": None, "completion_tokens": None, "chunks": 3}
    b = bench.run_benchmark("u", "m", request=request, rounds=1, concurrency=2, warmup=2)
    assert len(calls) == 2 + 4 + 2 and b["sequential"]["ttft_s"]["n"] == 4
    assert b["sequential"]["completion_tokens"]["mean"] is None and b["concurrent"]["aggregate_output_tokens_per_s"] is None


def test_server_itl_is_a_window_delta():
    k = "vllm:inter_token_latency_seconds"
    assert bench.server_itl_mean_s({k + "_sum{}": 1.0, k + "_count{}": 10}, {k + "_sum{}": 2.0, k + "_count{}": 60}) == pytest.approx(0.02)
    assert bench.server_itl_mean_s({}, {}) is None


def test_gpu_summary_keeps_unsupported_fields_empty():
    def run(*a, **k):
        return types.SimpleNamespace(returncode=0, stdout="0, GPU-x, 500, 10, 40, [N/A], 300, 0x0000000000000001, 3, 16\n")
    s = bench.summarize_gpu(bench.nvidia_smi_rows(run))["0"]
    assert s["mem_used_mib_peak"] == 500 and s["power_w_mean"] is None and s["uuid"] == "GPU-x"


def test_release_waits_and_reports_what_is_still_held():
    t = iter(range(0, 1000, 50))
    rows = [{"index": 0.0, "memory.used": 5000.0}]
    held = bench.wait_released({0: 10.0}, port=1, pgid=1, query=lambda: rows, group_alive=lambda g: True, is_port_free=lambda p: False,
                               sleep=lambda s: None, clock=lambda: next(t), timeout_s=60)
    assert len(held) == 3
    assert bench.wait_released({0: 10.0}, port=1, query=lambda: [{"index": 0.0, "memory.used": 12.0}], is_port_free=lambda p: True) == []
    assert bench.wait_released({}, port=1, query=lambda: [], is_port_free=lambda p: True, timeout_s=0) == ["GPU memory could not be read"]


# ------------------------------------------------------------------------------------------------------ evidence
def test_evidence_bundle_is_redacted_compact_and_verifiable(tmp_path):
    d = tmp_path / "attempt"
    (d / "enigma-src").mkdir(parents=True)
    (d / "enigma-src" / "x.py").write_text("source")
    token = "hf_" + "A" * 34
    (d / "markers.jsonl").write_text(f"token {token} and efb1.{'x' * 30}\n")
    (d / "big.log").write_text("head\n" + "y" * 3_000_000 + "\ntail\n")
    (d / "w.whl").write_bytes(b"x")
    (d / "model.safetensors").write_bytes(b"x")
    (d / "old.zip").write_bytes(b"x")
    info = evidencepack.build(d, tmp_path / "e.zip", {"verdicts": {"TP1": "FAIL"}, "note": token})
    assert evidencepack.verify(info["path"]) == [] and info["redactions"] >= 2
    with zipfile.ZipFile(info["path"]) as z:
        assert set(z.namelist()) == {"summary.json", "markers.jsonl", "big.log", evidencepack.MANIFEST}
        assert all(token not in z.read(n).decode() for n in z.namelist())
        log = z.read("big.log")
        assert len(log) < 1_100_000 and log.startswith(b"head") and log.endswith(b"tail\n") and b"removed by the evidence exporter" in log
    with zipfile.ZipFile(info["path"], "a") as z:
        z.writestr("added.txt", "later")
    assert evidencepack.verify(info["path"]) == ["not in manifest: added.txt"]


# ------------------------------------------------------------------------------------------------------ server logs and isolated children
LOG = "\n".join(f"INFO rank {r} in world size 2 is assigned as DP rank 0, PP rank {r}, PCP rank 0, TP rank 0, EP rank N/A, EPLB rank N/A" for r in (0, 1))


def test_server_rank_lines_must_match_the_requested_layout():
    log = parallel.parse_server_log(LOG + "\nModel loading took 1.86 GiB memory and 12.500000 seconds\n")
    assert log["model_load"] == [{"gib": 1.86, "seconds": 12.5}]
    assert parallel.verify_server_ranks(M["PP2"], log) == []
    assert parallel.verify_server_ranks(M["TP2"], log) and parallel.verify_server_ranks(M["TP1"], log)


def _vllm_0251(kind, roles=((0, 0), (1, 1))):
    """Lines as in the Kaggle 2xT4 logs: rank 1 never logs "is assigned as"."""
    lines = [f"(Worker pid={600 + r}) INFO 12-05 [parallel_state.py:1607] world_size=2 rank={r} local_rank={r} distributed_init_method=tcp://127.0.0.1:1 backend=nccl" for r in (0, 1)]
    lines.append("(Worker pid=600) INFO 12-05 [parallel_state.py:1942] rank 0 in world size 2 is assigned as DP rank 0, PP rank 0, PCP rank 0, TP rank 0, EP rank N/A")
    lines += [f"(Worker_{kind}{k} pid={600 + r}) INFO 12-05 [model_runner.py:281] Loading model from scratch..." for r, k in roles]
    return "\n".join(lines)


@pytest.mark.parametrize("kind, key, other", [("TP", "TP2", "PP2"), ("PP", "PP2", "TP2")])
def test_ranks_vllm_logs_only_per_worker_are_accepted_for_exactly_that_layout(kind, key, other):
    log = parallel.parse_server_log(_vllm_0251(kind))
    assert parallel.verify_server_ranks(M[key], log) == []
    assert parallel.verify_server_ranks(M[other], log) and parallel.verify_server_ranks(M["TP1"], log)


@pytest.mark.parametrize("text", [
    _vllm_0251("TP", roles=((0, 0),)),                                                   # rank 1 never named itself
    _vllm_0251("TP", roles=((0, 0), (1, 0))),                                            # both claim TP rank 0
    _vllm_0251("TP", roles=((0, 1), (1, 1))),                                            # rank 0 contradicts its own assignment line
    _vllm_0251("TP", roles=((0, 0), (1, 1), (1, 0))),                                    # one process, two roles
    _vllm_0251("TP").replace("pid=601", "pid=600"),                                      # one process reporting both ranks
    "\n".join(l for l in _vllm_0251("TP").splitlines() if "rank=1 " not in l),            # no init line for rank 1
    "prompt echo: " + _vllm_0251("TP").splitlines()[0],                                  # not a worker's own line
])
def test_incomplete_or_contradictory_worker_evidence_is_refused(text):
    assert parallel.verify_server_ranks(M["TP2"], parallel.parse_server_log(text))


def test_each_rank_process_must_hold_memory_on_its_own_assigned_gpu():
    log, uuids = parallel.parse_server_log(_vllm_0251("TP")), ["GPU-a", "GPU-b"]
    assert parallel.verify_server_gpus(M["TP2"], log, [(600, "GPU-a"), (601, "GPU-b")], uuids) == []
    for processes in (None, [], [(600, "GPU-a"), (601, "GPU-a")], [(600, "GPU-b"), (601, "GPU-a")]):
        assert parallel.verify_server_gpus(M["TP2"], log, processes, uuids), processes
    assert parallel.verify_server_gpus(M["TP2"], log, [(600, "GPU-a"), (601, "GPU-a")], ["GPU-a", "GPU-a"])


def test_rankprobe_run_as_a_module_hands_over_to_the_importable_copy(monkeypatch):
    """Worker functions are pickled by module name; from "__main__" a multi-GPU worker could not look them up."""
    import runpy
    from enigma_connector import rankprobe
    seen = []
    monkeypatch.setattr(rankprobe, "main", lambda argv=None: seen.append(rankprobe.inspect_and_hook.__module__) or 0)
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("enigma_connector.rankprobe", run_name="__main__")
    assert stop.value.code == 0 and seen == ["enigma_connector.rankprobe"]


def test_isolated_child_is_bounded_and_reports_signals(tmp_path):
    ok = parallel.run_isolated([sys.executable, "-c", "print('hi')"], dict(), str(tmp_path / "a.log"), 30)
    assert ok["returncode"] == 0 and not ok["timed_out"] and (tmp_path / "a.log").read_text().strip() == "hi"
    slow = parallel.run_isolated([sys.executable, "-c", "import time; time.sleep(60)"], dict(), str(tmp_path / "b.log"), 0.5)
    assert slow["timed_out"] and slow["signal"] == "SIGKILL"


def test_nccl_result_needs_distinct_gpus_and_a_correct_sum():
    from enigma_connector import ncclcheck
    good = [{"rank": i, "gpu_uuid": f"u{i}", "sum_ok": True} for i in range(2)]
    assert ncclcheck.result(good, 2)["ok"]
    assert not ncclcheck.result([good[0], {**good[1], "gpu_uuid": "u0"}], 2)["ok"] and not ncclcheck.result(good[:1], 2)["ok"]
