"""Offline distributed probe, run as its OWN process (never in the notebook kernel):

    python -m enigma_connector.rankprobe --model <local snapshot> --tp 2 --pp 1 --dtype float32 --out report.json

Builds ``stokastisk.LLM``, asks every worker what it actually holds (rank, GPU, layers, parameter sizes), counts layer executions while it
generates, then closes the engine. The functions run inside the workers through vLLM's ``apply_model``; shipping a function to a worker needs
``VLLM_ALLOW_INSECURE_SERIALIZATION=1`` (pickle between this process and its own children), which is set for this probe process only and never
for the server. The dtype is passed explicitly and nothing falls back: a refusal is recorded with the engine's own message."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import traceback
from typing import Any

_LAYER = re.compile(r"(?:^|\.)layers\.(\d+)\.")


def inspect_and_hook(model: Any) -> dict[str, Any]:
    """Runs inside one worker: describe its share of the model and start counting calls of each layer it really holds."""
    import torch
    from vllm.distributed.parallel_state import get_pp_group, get_tensor_model_parallel_rank, get_tensor_model_parallel_world_size

    params: dict[str, int] = {}
    dtypes: dict[str, int] = {}
    layers: set[int] = set()
    nbytes = 0
    for name, p in model.named_parameters():
        n = p.numel()
        params[name] = n
        key = str(p.dtype).replace("torch.", "")
        dtypes[key] = dtypes.get(key, 0) + n
        nbytes += n * p.element_size()
        m = _LAYER.search(name)
        if m:
            layers.add(int(m.group(1)))
    calls: dict[int, int] = {}
    handles = []
    for name, module in model.named_modules():
        m = re.search(r"(?:^|\.)layers\.(\d+)$", name)
        if m and int(m.group(1)) in layers:                       # a PPMissingLayer placeholder owns no parameter and is not hooked
            idx = int(m.group(1))
            calls[idx] = 0

            def count(_m, _i, _o, idx=idx):
                calls[idx] += 1

            handles.append(module.register_forward_hook(count))
    model._enigma_probe = (calls, handles)
    pp = get_pp_group()
    device = torch.cuda.current_device()
    props = torch.cuda.get_device_properties(device)
    uuid = getattr(props, "uuid", None)
    return {"pid": os.getpid(), "rank": torch.distributed.get_rank() if torch.distributed.is_initialized() else 0,
            "world_size": torch.distributed.get_world_size() if torch.distributed.is_initialized() else 1,
            "tp_rank": get_tensor_model_parallel_rank(), "tp_world": get_tensor_model_parallel_world_size(),
            "pp_rank": pp.rank_in_group, "pp_world": pp.world_size,
            "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"), "local_device": device, "gpu_name": props.name,
            "gpu_uuid": None if uuid is None else (str(uuid) if str(uuid).startswith("GPU-") else f"GPU-{uuid}"),
            "layers": sorted(layers), "params": params, "param_dtypes": dtypes, "param_bytes": nbytes,
            "has_embedding": any("embed_tokens" in n for n in params), "has_lm_head": any("lm_head" in n for n in params),
            "allocated_mib": round(torch.cuda.memory_allocated(device) / 2**20, 1), "reserved_mib": round(torch.cuda.memory_reserved(device) / 2**20, 1)}


def collect_calls(model: Any) -> dict[str, Any]:
    """Runs inside one worker after generation: the layer-call counts; removes the hooks."""
    calls, handles = model._enigma_probe
    for h in handles:
        h.remove()
    del model._enigma_probe
    return {"pid": os.getpid(), "layer_calls": {str(k): v for k, v in calls.items()}}


def merge(described: list[dict], counted: list[dict]) -> list[dict]:
    by_pid = {c["pid"]: c["layer_calls"] for c in counted}
    return [{**d, "layer_calls": by_pid.get(d["pid"], {})} for d in described]


def probe(model_dir: str, *, tp: int, pp: int, dtype: str, max_model_len: int, gpu_memory_utilization: float, max_tokens: int,
          prompt: str) -> dict[str, Any]:
    os.environ["VLLM_ALLOW_INSECURE_SERIALIZATION"] = "1"                     # this probe process and its workers only
    from stokastisk import LLM, StokastiskConfig
    cfg = StokastiskConfig(tensor_parallel_size=tp, pipeline_parallel_size=pp, dtype=dtype, max_model_len=max_model_len,
                           gpu_memory_utilization=gpu_memory_utilization)
    out: dict[str, Any] = {"requested": {"tp": tp, "pp": pp, "dtype": dtype, "max_model_len": max_model_len}}
    with LLM(model_dir, config=cfg, max_num_seqs=8, seed=0) as llm:
        engine_cfg = llm.engine.llm_engine.vllm_config
        out["effective"] = {"tp": engine_cfg.parallel_config.tensor_parallel_size, "pp": engine_cfg.parallel_config.pipeline_parallel_size,
                            "world_size": engine_cfg.parallel_config.world_size, "executor": str(engine_cfg.parallel_config.distributed_executor_backend),
                            "dtype": str(engine_cfg.model_config.dtype).replace("torch.", ""),
                            "quantization": engine_cfg.model_config.quantization, "attention_backend": llm.selected_attention_backend()}
        described = llm.engine.apply_model(inspect_and_hook)
        from vllm import SamplingParams
        result = llm.chat([{"role": "user", "content": prompt}], SamplingParams(temperature=0.0, max_tokens=max_tokens))[0]
        choice = result.outputs[0]
        out["generation"] = {"text": choice.text, "output_tokens": len(choice.token_ids), "prompt_tokens": len(result.prompt_token_ids),
                             "finish_reason": choice.finish_reason}
        out["ranks"] = merge(described, llm.engine.apply_model(collect_calls))
    out["engine_closed"] = True
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="enigma_connector.rankprobe")
    ap.add_argument("--model", required=True)
    ap.add_argument("--tp", type=int, default=1)
    ap.add_argument("--pp", type=int, default=1)
    ap.add_argument("--dtype", required=True)
    ap.add_argument("--max-model-len", type=int, default=2048)
    ap.add_argument("--gpu-memory-utilization", type=float, default=0.65)
    ap.add_argument("--max-tokens", type=int, default=48)
    ap.add_argument("--prompt", default="Explain in one sentence what a GPU does.")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        report = {"ok": True, **probe(a.model, tp=a.tp, pp=a.pp, dtype=a.dtype, max_model_len=a.max_model_len,
                                      gpu_memory_utilization=a.gpu_memory_utilization, max_tokens=a.max_tokens, prompt=a.prompt)}
    except BaseException as e:                                                # noqa: BLE001 - the parent needs the reason, then a non-zero exit
        traceback.print_exc()
        report = {"ok": False, "error_type": type(e).__name__, "error": str(e)[:2000]}
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, default=str)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    # Run the importable module, not this "__main__" copy: functions shipped to multi-GPU workers are pickled by module name, and a
    # worker cannot look them up in another process's "__main__".
    from enigma_connector import rankprobe
    sys.exit(rankprobe.main())
