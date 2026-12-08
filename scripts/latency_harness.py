#!/usr/bin/env python3
"""TEST_ONLY transport latency comparison: the real connector against the Firebase EMULATOR with an injected per-request network delay.

The model is a deterministic fake and the delay is assumed, so the output says how the transport code behaves (pickup wait, requests per
step, batch spacing), NOT what a GPU host or production Firestore will do. Connection set-up cost is not modelled at all, so reuse of
HTTPS connections gives no advantage here. All times come from one process's monotonic clock.

    firebase emulators:exec --only auth,firestore --project demo-enigma \\
      "python3.13 scripts/latency_harness.py --connector connector --label candidate --profile interactive --out /tmp/x.json"

To compare with another revision, point --connector at that checkout's ``connector`` directory.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None without data."""
    if not values:
        return None
    s = sorted(values)
    return round(s[max(0, math.ceil(q / 100 * len(s)) - 1)], 1)


def summary(values: list[float]) -> dict:
    return {"n": len(values), "p50": pct(values, 50), "p95": pct(values, 95), "p99": pct(values, 99), "max": pct(values, 100)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--connector", default=str(ROOT / "connector"))
    ap.add_argument("--label", required=True)
    ap.add_argument("--profile", default="conservative", choices=("conservative", "interactive"))
    ap.add_argument("--trials", type=int, default=20)
    ap.add_argument("--rtt-ms", type=float, default=80.0)
    ap.add_argument("--idle-s", type=float, default=30.0)
    ap.add_argument("--chunks", type=int, default=40)
    ap.add_argument("--chunk-gap-ms", type=float, default=40.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        sys.exit("run inside `firebase emulators:exec --only auth,firestore --project demo-enigma`")
    sys.path[:0] = [str(Path(a.connector).resolve()), str(ROOT / "tests" / "firebase_emulator")]
    import test_connector_firebase as emu                       # the emulator fixtures: rules-enforced users and the browser's submit batch
    from enigma_connector import __version__
    from enigma_connector.firebase import FirebaseApi
    from enigma_connector.runner import Connector
    from enigma_connector.spool import Spool

    rng = random.Random(a.seed)
    rtt = a.rtt_ms / 1000.0

    def new_world() -> dict:
        return emu.world.__wrapped__()

    world = new_world()
    env = {"ENIGMA_RUNTIME_TOKEN": world["token"], "ENIGMA_INSTANCE": "harness", "ENIGMA_MODE": "mock", "ENIGMA_PROFILE": a.profile}
    cfg = emu.Config.from_env(env)
    api = FirebaseApi(cfg)
    marks: dict[str, list] = {"claimed": [], "stored": [], "done": []}
    requests: list[tuple[float, str]] = []
    real_http = api.s._http

    def delayed(method, url, *args, **kw):
        time.sleep(rtt)
        requests.append((time.perf_counter(), "commit" if url.endswith(":commit") else "query" if url.endswith(":runQuery") else "get"))
        return real_http(method, url, *args, **kw)

    api.s._http = delayed
    real_claim, real_events = api.claim, api.events

    def claim(*args):
        r = real_claim(*args)
        if r.get("job"):
            marks["claimed"].append(time.perf_counter())
        return r

    def events(*args):
        r = real_events(*args)
        marks["stored"].append(time.perf_counter())
        return r

    api.claim, api.events = claim, events
    first_chunk: list[float] = []

    class Llm:
        def stream(self, messages, **kw):
            time.sleep(0.05)
            for i in range(a.chunks):
                if i == 0:
                    first_chunk.append(time.perf_counter())
                yield f"t{i} "
                time.sleep(a.chunk_gap_ms / 1000.0)

    done = threading.Event()
    outcomes: list[str] = []

    def on_done(outcome):
        outcomes.append(outcome)
        marks["done"].append(time.perf_counter())
        done.set()

    runner = Connector(cfg, api, Llm(), None, None, Spool(tempfile.mkdtemp()), on_job_done=on_done, features={"jobs"})
    runner.start()
    pickup, first_stored, gaps, total, per_job = [], [], [], [], []
    try:
        for i in range(a.trials):
            time.sleep(2.1 + rng.uniform(0.0, cfg.claim_poll_s))              # the rules' 2 s submit gap, then a random poll phase
            for m in marks.values():
                m.clear()
            first_chunk.clear()
            done.clear()
            n0 = len(requests)
            emu._submit(world, f"job-harness-{i:04d}")
            t0 = time.perf_counter()                                          # the durable job commit was acknowledged
            if not done.wait(90):
                outcomes.append("timeout")
                continue
            used = [k for _, k in requests[n0:]]
            pickup.append((marks["claimed"][0] - t0) * 1000)
            first_stored.append((marks["stored"][0] - first_chunk[0]) * 1000)
            gaps += [(y - x) * 1000 for x, y in zip(marks["stored"], marks["stored"][1:])]
            total.append((marks["done"][0] - t0) * 1000)
            per_job.append({k: used.count(k) for k in ("get", "query", "commit")} | {"batches": len(marks["stored"])})
        time.sleep(cfg.claim_hot_window_s if a.profile == "interactive" and cfg.claim_hot_window_s <= 10 else 0)
        n0 = len(requests)
        time.sleep(a.idle_s)
        idle = [k for _, k in requests[n0:]]
    finally:
        runner.stop()

    rev = subprocess.run(["git", "-C", a.connector, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", a.connector, "status", "--porcelain", "."], capture_output=True, text=True).stdout.strip())
    out = {"TEST_ONLY": "emulator + fake model + assumed network delay; not GPU or production latency", "run_id": uuid.uuid4().hex,
           "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "label": a.label, "revision": rev, "uncommitted_changes": dirty,
           "connector_version": __version__, "python": platform.python_version(), "machine": platform.machine(),
           "config": {"profile": a.profile, "claim_poll_s": cfg.claim_poll_s, "claim_poll_idle_s": cfg.claim_poll_idle_s, "flush_interval_s": cfg.flush_interval_s,
                      "rtt_ms": a.rtt_ms, "trials": a.trials, "chunks": a.chunks, "chunk_gap_ms": a.chunk_gap_ms, "seed": a.seed},
           "outcomes": {o: outcomes.count(o) for o in set(outcomes)},
           "pickup_ms": summary(pickup), "first_chunk_to_stored_ms": summary(first_stored), "stored_batch_gap_ms": summary(gaps), "submit_to_done_ms": summary(total),
           "requests_per_job_median": {k: pct([p[k] for p in per_job], 50) for k in ("get", "query", "commit", "batches")},
           "requests_while_hot_per_minute": {k: round(idle.count(k) * 60 / a.idle_s, 1) for k in ("get", "query", "commit")}}
    Path(a.out).write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
