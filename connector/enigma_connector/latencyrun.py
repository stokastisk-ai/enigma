"""Decisions of the latency acceptance notebook (08), kept here so they are testable without a GPU.

A job counts for a profile only if the connector session under test ran it, it was sent after that session was ready, with one of the
listed prompts and settings, succeeded on its first attempt, and reports that profile itself. Rows hold no prompt or reply text."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import timedelta
from typing import Any, Iterable

PROMPTS = (
    "Count from one to thirty in words.", "Explain what a hash table is.", "List ten fruits, one per line.", "Describe how rain forms.",
    "Write a short note thanking a colleague.", "What is the difference between TCP and UDP?", "Give three tips for better sleep.",
    "Explain recursion with a small example.", "Name five planets and one fact about each.", "Summarise how a bicycle stays upright.",
    "Write a haiku about winter.", "What does a compiler do?", "List the steps to brew tea.", "Explain what an index is in a database.",
    "Describe the water in a glacier.", "Why is the sky blue?", "Give an example of a prime number test.", "What is a checksum used for?",
    "Describe a quiet library in two sentences.", "Explain what latency means.",
)
EXPECTED_FLUSH_MS = {"conservative": 1000, "interactive": 250}
METRICS = ("queue_wait_ms", "claim_to_stored_ms", "stream_ms", "created_to_finished_ms", "model_ttft_ms", "first_commit_ms", "commit_p50_ms")
BROWSER_PHASES = ("submit_ack", "queue_wait", "claim_to_stored", "model_first", "first_store", "first_received", "ttft", "max_gap", "stream", "complete")
MAX_EXPORT_BYTES = 2 * 1024 * 1024
_LABEL = re.compile(r"^[A-Za-z0-9._/:+-]{1,100}$")
_PSEUDONYM = re.compile(r"^[0-9a-f]{12}$")


def pseudonym(job_id: str) -> str:
    """The same short hash the browser export uses, so the two can be matched without sharing job ids."""
    return hashlib.sha256(job_id.encode()).hexdigest()[:12]


def percentile(values: Iterable[float], q: float) -> float | None:
    s = sorted(values)
    return None if not s else round(s[max(0, math.ceil(q / 100 * len(s)) - 1)], 1)


def spread(values: Iterable[float | None]) -> dict[str, Any]:
    """n and nearest-rank percentiles of the values that exist. A missing value is never counted as zero."""
    v = [x for x in values if x is not None]
    return {"n": len(v), "p50": percentile(v, 50), "p95": percentile(v, 95), "p99": percentile(v, 99)}


def _between(a: Any, b: Any) -> float | None:
    return None if a is None or b is None else round((b - a).total_seconds() * 1000, 1)


def classify_job(doc: dict, job_id: str, *, profile: str, ready_at: Any, max_tokens: int, temperature: float, version: str,
                 taken: set[str]) -> dict[str, Any]:
    """One row for a job document. ``excluded`` is None for a counted sample, otherwise the reason. ``taken`` collects counted prompt ids."""
    request = doc.get("request") or {}
    messages = request.get("messages") or []
    result = doc.get("result") or {}
    timing = result.get("timing") or {}
    last = messages[-1].get("content") if messages else None
    prompt_id = PROMPTS.index(last) + 1 if last in PROMPTS else None
    created = doc.get("createdAt")
    if doc.get("status") != "succeeded":
        excluded = f"status {doc.get('status')}"
    elif doc.get("attempt") != 1:
        excluded = "retried"
    elif created is None or created < ready_at - timedelta(seconds=2):
        excluded = "sent before this profile was ready"
    elif prompt_id is None:
        excluded = "not one of the listed prompts"
    elif request.get("maxTokens") != max_tokens or abs(float(request.get("temperature", -1)) - temperature) > 1e-6:
        excluded = "different max tokens or temperature"
    elif timing.get("profile") != profile or timing.get("flush_interval_ms") != EXPECTED_FLUSH_MS[profile]:
        excluded = "the connector reported another profile"
    elif result.get("connector_version", timing.get("connector_version")) != version:
        excluded = "another connector version"
    elif f"{profile}:{prompt_id}" in taken:
        excluded = "this prompt was already counted"
    else:
        excluded = None
        taken.add(f"{profile}:{prompt_id}")
    return {"job": pseudonym(job_id), "profile": profile, "prompt_id": prompt_id, "excluded": excluded,
            "cohort": "single_turn" if len(messages) == 1 else "with_history", "history_messages": len(messages),
            "status": doc.get("status"), "finish_reason": result.get("finish_reason"),
            "queue_wait_ms": _between(created, doc.get("claimedAt")), "claim_to_stored_ms": _between(doc.get("claimedAt"), doc.get("firstTokenAt")),
            "stream_ms": _between(doc.get("firstTokenAt"), doc.get("finishedAt")), "created_to_finished_ms": _between(created, doc.get("finishedAt")),
            "model_ttft_ms": result.get("ttft_ms"), "first_commit_ms": timing.get("first_commit_ms"), "commits": timing.get("commits"),
            "commit_p50_ms": timing.get("commit_p50_ms"), "http": timing.get("http")}


def summarize(rows: list[dict], profiles: Iterable[str]) -> dict[str, Any]:
    out = {}
    for p in profiles:
        mine = [r for r in rows if r["profile"] == p]
        used = [r for r in mine if r["excluded"] is None]
        reasons: dict[str, int] = {}
        for r in mine:
            if r["excluded"]:
                reasons[r["excluded"]] = reasons.get(r["excluded"], 0) + 1
        out[p] = {"counted": len(used), "excluded": reasons, "cohorts": {c: sum(r["cohort"] == c for r in used) for c in ("single_turn", "with_history")},
                  **{m: spread(r[m] for r in used) for m in METRICS}}
    return out


def execution_verdict(summary: dict, sessions: dict, required: int) -> tuple[str, str]:
    """Did the experiment run as designed? Says nothing about whether any latency target was met."""
    problems = []
    for profile, s in summary.items():
        if s["counted"] < required:
            problems.append(f"{profile}: {s['counted']} of {required} prompts counted ({s['excluded'] or 'none excluded'})")
        if not sessions.get(profile, {}).get("run_closed"):
            problems.append(f"{profile}: the connector run was not closed cleanly")
    return ("PASS", "both profiles ran the requested prompts and closed cleanly") if summary and not problems else ("INCONCLUSIVE", "; ".join(problems) or "nothing ran")


def load_browser_export(data: bytes | str) -> list[dict[str, Any]]:
    """Samples of a Playground latency export, reduced to known fields with checked types. Anything else in the file is dropped."""
    if len(data) > MAX_EXPORT_BYTES:
        raise ValueError("browser export is too large")
    doc = json.loads(data)
    if not isinstance(doc, dict) or doc.get("schema") != "enigma-latency-export" or doc.get("schema_version") != 1 or not isinstance(doc.get("samples"), list):
        raise ValueError("not an Enigma latency export (schema version 1)")
    if len(doc["samples"]) > 500:
        raise ValueError("too many samples")

    def number(x: Any) -> float | None:
        return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0 else None

    out = []
    for s in doc["samples"]:
        if not isinstance(s, dict) or not isinstance(s.get("job"), str) or not _PSEUDONYM.match(s["job"]) or not isinstance(s.get("values"), dict):
            raise ValueError("malformed sample")
        label = {k: s[k] if isinstance(s.get(k), str) and _LABEL.match(s[k]) else None for k in ("status", "profile", "connector_version", "model", "finish_reason")}
        out.append({"job": s["job"], **label, "values": {k: number(s["values"].get(k)) for k in BROWSER_PHASES},
                    "update_gaps_ms": [g for g in (number(x) for x in (s.get("update_gaps_ms") or [])[:1000]) if g is not None]})
    return out


def merge_browser(rows: list[dict], samples: list[dict]) -> dict[str, Any]:
    """Adds ``browser_*`` fields to the rows whose job the browser also recorded; returns the browser-clock summary per profile."""
    by_job = {s["job"]: s for s in samples}
    gaps: dict[str, list[float]] = {}
    for r in rows:
        s = by_job.get(r["job"])
        if s is None or r["excluded"]:
            continue
        for k in ("submit_ack", "first_received", "ttft", "max_gap", "complete"):
            r[f"browser_{k}_ms"] = s["values"][k]
        gaps.setdefault(r["profile"], []).extend(s["update_gaps_ms"])
    out = {}
    for p in sorted({r["profile"] for r in rows}):
        used = [r for r in rows if r["profile"] == p and r["excluded"] is None]
        matched = [r for r in used if "browser_ttft_ms" in r]
        out[p] = {"matched": len(matched), "counted": len(used), "update_gap_ms": spread(gaps.get(p, [])),
                  **{f"browser_{k}_ms": spread(r.get(f"browser_{k}_ms") for r in matched) for k in ("submit_ack", "first_received", "ttft", "max_gap", "complete")}}
    return out
