"""NCCL preflight on N local GPUs, run as its OWN process:  ``python -m enigma_connector.ncclcheck --world 2 --out nccl.json``

Spawns one worker per rank, each on its own GPU, performs one all-reduce and records which physical GPU each rank used. Which transport NCCL
chose is read afterwards from NCCL's own INFO log (``parallel.parse_nccl_log``)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import traceback


def worker(rank: int, world: int, init_file: str, out_dir: str) -> None:
    import torch
    import torch.distributed as dist
    torch.cuda.set_device(rank)
    dist.init_process_group("nccl", init_method=f"file://{init_file}", rank=rank, world_size=world)
    try:
        t = torch.full((1 << 20,), float(rank + 1), device="cuda")
        dist.all_reduce(t)
        props = torch.cuda.get_device_properties(rank)
        with open(f"{out_dir}/rank{rank}.json", "w") as fh:
            json.dump({"rank": rank, "gpu_uuid": str(getattr(props, "uuid", "")), "gpu_name": props.name,
                       "sum_ok": bool((t == world * (world + 1) / 2).all().item())}, fh)
        dist.barrier()
    finally:
        dist.destroy_process_group()


def result(ranks: list[dict], world: int) -> dict:
    uuids = {r.get("gpu_uuid") for r in ranks}
    ok = len(ranks) == world and all(r.get("sum_ok") for r in ranks) and len(uuids) == world and "" not in uuids
    return {"ok": ok, "world_size": world, "ranks": ranks}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="enigma_connector.ncclcheck")
    ap.add_argument("--world", type=int, default=2)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    d = tempfile.mkdtemp(prefix="nccl-")
    try:
        import torch.multiprocessing as mp
        mp.spawn(worker, args=(a.world, f"{d}/init", d), nprocs=a.world, join=True)
        ranks = []
        for r in range(a.world):
            with open(f"{d}/rank{r}.json") as fh:
                ranks.append(json.load(fh))
        report = result(ranks, a.world)
    except BaseException as e:                                                # noqa: BLE001 - the parent needs the reason, then a non-zero exit
        traceback.print_exc()
        report = {"ok": False, "world_size": a.world, "error_type": type(e).__name__, "error": str(e)[:1000]}
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
