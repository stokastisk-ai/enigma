"""Independent live health check: what the vLLM server and Firestore show from OUTSIDE the connector process.

The connector's own status file and event log are not consulted. Read-only, with the runtime's own identity. No torch, no CUDA."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable

MAX_HEARTBEAT_AGE_S = 190.0                                          # three missed 60 s Firebase heartbeats


def snapshot(api: Any, run_id: str, server_health: Callable[[], bool]) -> dict[str, Any]:
    who = api.whoami()
    run = api.s.get(f"{api.base}/runs/{run_id}")
    beat = who.get("last_heartbeat_at")
    return {"server_healthy": bool(server_health()), "active_run_matches": who.get("active_run_id") == run_id, "disabled": bool(who.get("disabled")),
            "run_status": None if run is None else run.get("status"), "heartbeat_at": beat if isinstance(beat, datetime) else None,
            "heartbeat_age_s": None if not isinstance(beat, datetime) else round((api.s.now() - beat).total_seconds(), 1)}


def problems(s: dict[str, Any]) -> list[str]:
    bad = []
    if not s["server_healthy"]:
        bad.append("the vLLM server does not answer /health")
    if not s["active_run_matches"]:
        bad.append("the runtime document does not name this run as active")
    if s["run_status"] != "active":
        bad.append(f"the run document is {s['run_status'] or 'missing'}, not active")
    if s["disabled"]:
        bad.append("the runtime is disabled")
    if s["heartbeat_age_s"] is None:
        bad.append("no server-set heartbeat timestamp")
    elif s["heartbeat_age_s"] > MAX_HEARTBEAT_AGE_S:
        bad.append(f"heartbeat is {s['heartbeat_age_s']:.0f}s old")
    return bad


def watch(api: Any, run_id: str, *, server_health: Callable[[], bool], timeout_s: float = 150.0, poll_s: float = 10.0,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Healthy only if every observation is clean AND the stored heartbeat advances while being watched (a stale but recent value is not enough)."""
    first = last = snapshot(api, run_id, server_health)
    bad = problems(first)
    start, advanced = clock(), False
    while not bad and not advanced and clock() - start < timeout_s:
        sleep(poll_s)
        last = snapshot(api, run_id, server_health)
        bad = problems(last)
        advanced = bool(last["heartbeat_at"] and last["heartbeat_at"] > first["heartbeat_at"])
    if not bad and not advanced:
        bad = [f"the heartbeat did not advance within {timeout_s:.0f}s"]
    public = lambda s: {k: v for k, v in s.items() if k != "heartbeat_at"}  # noqa: E731
    return {"problems": bad, "heartbeat_advanced": advanced, "watched_s": round(clock() - start, 1), "first": public(first), "last": public(last)}
