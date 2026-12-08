"""Executes one claimed job: stream tokens from the local model server and relay them, batched and ordered, to the Enigma API.

Protocol guarantees (see docs/ARCHITECTURE.md):
  * event_seq is monotonic per job and continues across attempts; a retried attempt starts with a ``reset`` event.
  * events stay in memory until the API acknowledges them (``last_event_seq``); a gap or a transient failure resends from there.
  * completion carries the SHA-256 of the full text and the final sequence; the server recomputes both before storing the message.
  * prompts and generated text are never logged here.
"""
from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from typing import Any, Callable, Iterator, Protocol

from . import __version__
from .config import Config
from .http import ApiClient, ApiError, AuthError, Transient
from .sse import USAGE_SOURCE, Finish, TokenUsage, alternating_turns, stream_chat_with_usage

log = logging.getLogger("enigma.jobs")
MAX_EVENTS_PER_REQUEST = 64
MAX_BATCH_CHUNKS = 32
COMPLETE_RETRY_DELAYS_S = (0.5, 1.0, 2.0, 4.0)       # /complete is idempotent (same text hash): a lost response is safe to repeat


class StreamingLlm(Protocol):
    """Yields content deltas (``str``), then optionally :class:`Finish` and :class:`TokenUsage` as reported by the server."""

    def stream(self, messages: list[dict], *, max_tokens: int, temperature: float, model: str | None) -> Iterator[str | Finish | TokenUsage]: ...


class StokastiskLlm:
    """Streams from the LOCAL server started by the SDK's ``stokastisk.serving.ServerProcess``, asking vLLM for its per-request token usage."""

    def __init__(self, base_url: str, served_model: str, read_timeout: float = 60.0):
        try:
            import stokastisk  # noqa: F401 - real mode runs only where the pinned SDK (which owns the server) is installed
        except ImportError as e:
            raise RuntimeError("stokastisk is not installed in this environment; run this mode on the GPU host after installing the pinned wheel") from e
        self.base_url, self.model, self.timeout = base_url, served_model, read_timeout

    def stream(self, messages, *, max_tokens, temperature, model):
        return stream_chat_with_usage(self.base_url, model or self.model, alternating_turns(messages), max_tokens=max_tokens, temperature=temperature, timeout=self.timeout)


def classify_error(e: BaseException) -> tuple[str, str, bool]:
    """(code, public message, retryable). Never includes the upstream body, which could echo prompt text."""
    status = getattr(e, "status", None)
    msg = str(e.args[0]) if e.args else type(e).__name__
    if isinstance(status, int):
        if 400 <= status < 500:
            return f"upstream_{status}", f"model server rejected the request (HTTP {status})", False
        return f"upstream_{status}", f"model server error (HTTP {status})", True
    if "could not reach" in msg:
        return "upstream_unreachable", "model server unreachable", True
    if "[DONE]" in msg or "truncated" in msg:
        return "stream_truncated", "model stream ended unexpectedly", True
    return "connector_error", f"{type(e).__name__} while generating", False


class _Aborted(Exception):
    """The lease is gone (another worker owns the job) or the job is terminal: stop quietly."""


class JobExecutor:
    def __init__(self, api: ApiClient, llm: StreamingLlm, cfg: Config, *, mono: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, is_mock: bool = False):
        self.api, self.llm, self.cfg, self.mono, self.sleep, self.is_mock = api, llm, cfg, mono, sleep, is_mock

    # ---------------------------------------------------------------- upload with ack tracking
    def _send(self, job_id: str, unacked: list[dict]) -> dict:
        """Send everything unacked (<=64 per request). Returns {'cancel': bool}. Mutates `unacked` to the still-unacknowledged tail."""
        cancel = False
        gap_retries = 0
        while unacked:
            chunk = unacked[:MAX_EVENTS_PER_REQUEST]
            try:
                r = self.api.post(f"/api/v1/jobs/{job_id}/events", {"events": chunk, "lease_seconds": self.cfg.lease_seconds})
            except ApiError as e:
                if e.code == "sequence_gap" and gap_retries < 3:
                    gap_retries += 1
                    expected = e.extra.get("expected_seq")
                    unacked[:] = [ev for ev in unacked if ev["event_seq"] >= expected]      # drop what the server already has, resend the rest
                    continue
                if e.code in ("lease_lost", "job_terminal", "not_found"):
                    raise _Aborted(e.code) from None
                raise
            last = r["last_event_seq"]
            unacked[:] = [ev for ev in unacked if ev["event_seq"] > last]
            cancel = cancel or bool(r.get("cancel_requested"))
        return {"cancel": cancel}

    # ---------------------------------------------------------------- main
    def run(self, job: dict) -> str:
        job_id, attempt, seq = job["job_id"], job["attempt"], job["next_event_seq"]
        req = job["request"]
        unacked: list[dict] = []
        parts: list[str] = []                 # text of THIS attempt only
        if attempt > 1:
            unacked.append({"event_seq": seq, "kind": "reset"})
            seq += 1

        q: queue.Queue = queue.Queue()
        stop = threading.Event()

        def produce():
            try:
                gen = self.llm.stream(req["messages"], max_tokens=req["max_tokens"], temperature=req["temperature"], model=req.get("model"))
                try:
                    for delta in gen:
                        if stop.is_set():
                            break
                        q.put(("usage" if isinstance(delta, TokenUsage) else "finish" if isinstance(delta, Finish) else "delta", delta, self.mono()))
                finally:
                    close = getattr(gen, "close", None)
                    if close:
                        close()                  # closing the SSE response lets vLLM abort the request
                q.put(("done", None, self.mono()))
            except BaseException as e:           # noqa: BLE001 - reported to the API, never raised into the thread
                q.put(("error", e, self.mono()))

        t_start = self.mono()
        th = threading.Thread(target=produce, name=f"job-{job_id[:8]}", daemon=True)
        th.start()
        pending: list[str] = []
        chunks = 0
        usage: TokenUsage | None = None
        finish: str | None = None
        commit_ms: list[float] = []           # time to acknowledge each batch (this process's monotonic clock)
        first_commit_ms: float | None = None  # first content from the model -> that content acknowledged as stored
        send_retries = 0
        quota_waits = 0
        t_first: float | None = None
        last_flush = last_send = t_start
        first_flushed = False
        cancelled = False
        failure: BaseException | None = None
        offline_since: float | None = None
        done = False

        def flush(force_keepalive: bool = False) -> None:
            nonlocal seq, pending, last_flush, last_send, first_flushed, cancelled, offline_since, first_commit_ms, send_retries, quota_waits
            if pending:
                unacked.append({"event_seq": seq, "kind": "delta", "text": "".join(pending), "chunk_count": len(pending)})   # chunks, NOT tokens: the stream does not report token counts
                seq += 1
                pending = []
                first_flushed = True
                last_flush = self.mono()
            elif force_keepalive and not unacked:
                unacked.append({"event_seq": seq, "kind": "status"})
                seq += 1
            if not unacked:
                return
            has_text = any(e["kind"] == "delta" for e in unacked)
            try:
                t_send = self.mono()
                res = self._send(job_id, unacked)
                offline_since = None
                quota_waits = 0
                last_send = self.mono()
                if len(commit_ms) < 512:
                    commit_ms.append((last_send - t_send) * 1000.0)
                if has_text and first_commit_ms is None and t_first is not None:
                    first_commit_ms = (last_send - t_first) * 1000.0
                if res["cancel"] and not cancelled:
                    cancelled = True
                    stop.set()
            except Transient as e:
                send_retries += 1
                offline_since = offline_since or self.mono()
                if self.mono() - offline_since > 2 * self.cfg.lease_seconds:
                    raise _Aborted("offline_too_long") from None
                if hasattr(e, "retry_after_s"):                     # quota exhausted: retrying every 200 ms would only prolong it
                    quota_waits += 1
                    self.sleep(min(15.0, max(e.retry_after_s or 0.0, 2.0 ** quota_waits)))
                else:
                    self.sleep(0.2)

        try:
            while not done:
                # with text waiting, wake exactly when its batch window closes, even if the model has gone quiet
                wait = self.cfg.flush_interval_s if not pending else max(0.001, last_flush + self.cfg.flush_interval_s - self.mono())
                try:
                    kind, val, t = q.get(timeout=wait)
                except queue.Empty:
                    kind, val, t = None, None, self.mono()
                if kind == "delta":
                    if t_first is None:
                        t_first = t
                    parts.append(val)
                    pending.append(val)
                    chunks += 1
                elif kind == "usage":
                    usage = val
                elif kind == "finish":
                    finish = val.reason
                elif kind == "error":
                    failure = val
                    done = True
                elif kind == "done":
                    done = True
                now = self.mono()
                if pending and (not first_flushed or now - last_flush >= self.cfg.flush_interval_s or len(pending) >= MAX_BATCH_CHUNKS or done):
                    flush()                                                 # the first chunk goes out immediately: that is the browser's TTFT
                elif not pending and unacked:
                    flush()                                                 # retry a transient failure
                elif not pending and now - last_send >= self.cfg.keepalive_s and not done:
                    flush(force_keepalive=True)                             # renew the lease during a long prefill; also surfaces cancel
                if cancelled:
                    break
            t_end = self.mono()
            stop.set()
            th.join(timeout=5)
            flush()                                                         # persist whatever is left (also the partial text of a cancelled job)
            for _ in range(5):
                if not unacked:
                    break
                self.sleep(0.5)
                flush()
            if unacked:
                raise _Aborted("could_not_deliver_events")
            if cancelled:
                self.api.post(f"/api/v1/jobs/{job_id}/ack-cancel")
                return "cancelled"
            if failure is not None:
                code, message, retryable = classify_error(failure)
                self.api.post(f"/api/v1/jobs/{job_id}/fail", {"code": code, "message": message, "retryable": retryable})
                log.warning("job %s failed: %s", job_id[:8], code)
                return "failed"
            text = "".join(parts)
            e2e = (t_end - t_start) * 1000.0
            result: dict[str, Any] = {"ttft_ms": (t_first - t_start) * 1000.0 if t_first is not None else None, "e2e_ms": e2e, "stream_chunks": chunks,
                                      "model": req.get("model"), "tp": self.cfg.tp, "pp": self.cfg.pp, "max_model_len": self.cfg.max_model_len,
                                      "is_mock": self.is_mock}
            if finish is not None:
                result["finish_reason"] = finish
            if self.cfg.timing:                          # bounded summary, written once with the completion: no per-span writes
                ordered = sorted(commit_ms)
                timing = {"schema": 1, "claim_ms": job.get("claim_ms"), "first_content_ms": result["ttft_ms"], "first_commit_ms": first_commit_ms,
                          "commits": len(ordered), "commit_p50_ms": ordered[len(ordered) // 2] if ordered else None,
                          "commit_max_ms": ordered[-1] if ordered else None, "send_retries": send_retries,
                          "flush_interval_ms": self.cfg.flush_interval_s * 1000.0, "profile": self.cfg.profile,
                          "http": getattr(getattr(self.api, "s", None), "http_name", None), "connector_version": __version__}
                result["timing"] = {k: v for k, v in timing.items() if v is not None}
            if t_first is not None and chunks > 1 and t_end > t_first:
                result["chunks_per_s"] = (chunks - 1) / (t_end - t_first)
            if usage is not None:                       # server-reported for THIS request; absent stays "not reported"
                result.update(prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens, total_tokens=usage.total_tokens,
                              token_usage_source=USAGE_SOURCE)
            if self.cfg.assigned_gpus:
                result["gpus"] = list(self.cfg.assigned_gpus)
            result = {k: v for k, v in result.items() if v is not None}
            done_body = {"final_seq": seq - 1, "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "result": result}
            for delay in (*COMPLETE_RETRY_DELAYS_S, None):
                try:
                    self.api.post(f"/api/v1/jobs/{job_id}/complete", done_body)
                    return "succeeded"
                except Transient:
                    if delay is None:
                        break
                    self.sleep(delay)
            log.warning("job %s: completion could not be confirmed", job_id[:8])
            return "completion_unconfirmed"                       # the runner reads the job back: only Firestore decides
        except _Aborted as a:
            stop.set()
            log.warning("job %s abandoned: %s", job_id[:8], a)
            return "abandoned"
        except AuthError:
            stop.set()
            raise
