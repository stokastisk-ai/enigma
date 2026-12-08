"""Connector main loop: register, heartbeat, telemetry (with spool), job polling. All traffic is OUTBOUND HTTPS; nothing listens.

Threads: heartbeat, telemetry sampler/uploader, job worker. A fatal AuthError (token revoked/rotated/expired) stops everything.
Offline behaviour: heartbeats/claims retry with jittered backoff; telemetry batches go to the bounded spool and are replayed in order."""
from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from . import __version__
from .config import Config
from .diag import NULL_DIAG, DiagLog
from .firebase import QuotaExhausted
from .http import ApiClient, ApiError, AuthError, Transient, backoff_delays
from .jobs import JobExecutor, StreamingLlm
from .pacing import ClaimPacer
from .spool import Spool

log = logging.getLogger("enigma.runner")

# Independently switchable subsystems. The default (None) enables all of them, exactly as before; diagnostic stages enable a subset so a crash can be
# attributed to the component that was running. "upload" = periodic telemetry upload; stop() still makes ONE final flush of whatever was sampled.
FEATURES = frozenset({"heartbeat", "jobs", "gpu", "vllm", "upload"})


class Connector:
    def __init__(self, cfg: Config, api: ApiClient, llm: StreamingLlm, gpu: Any, vllm: Any, spool: Spool, *, is_mock: bool = False,
                 sdk_identity: dict | None = None, on_job_done: Callable[[str], None] | None = None,
                 sleep: Callable[[float], None] = time.sleep, features: frozenset[str] | set[str] | None = None, diag: DiagLog | None = None):
        self.features = FEATURES if features is None else frozenset(features)
        unknown = self.features - FEATURES
        if unknown:
            raise ValueError(f"unknown connector features: {sorted(unknown)}")
        self.diag = diag or NULL_DIAG
        self.cfg, self.api, self.llm, self.gpu, self.vllm, self.spool = cfg, api, llm, gpu, vllm, spool
        self.is_mock, self.sdk_identity, self.sleep = is_mock, sdk_identity or {}, sleep
        self.on_job_done = on_job_done
        self.stop_event = threading.Event()
        self.fatal: Exception | None = None
        self.run_id: str | None = None
        self.runtime_id: str | None = None
        self.stats = {"batches_sent": 0, "batches_spooled": 0, "batches_dropped": 0, "jobs_done": 0, "jobs_failed": 0, "heartbeats_failed": 0, "jobs_succeeded": 0, "jobs_verified": 0}
        self._threads: list[threading.Thread] = []
        self.executor = JobExecutor(api, llm, cfg, sleep=sleep, is_mock=is_mock)
        self._gpu_buf: list[dict] = []
        self._vllm_buf: list[dict] = []
        self._lock = threading.Lock()
        self.last_heartbeat_ok: float | None = None             # wall-clock time of the last acknowledged heartbeat (status file)
        self.registration: dict = {}
        if hasattr(api, "on_event"):
            api.on_event = self.diag.emit                         # Firebase backend: registration/job lifecycle events in the same diag log

    # ---------------------------------------------------------------- lifecycle
    def _wait(self, seconds: float) -> bool:
        """Interruptible sleep. True if we should stop."""
        return self.stop_event.wait(seconds)

    def register(self) -> dict:
        inv = self.gpu.inventory() if self.gpu else []
        caps = {"nvml": self.gpu is not None, "vllm_metrics": self.vllm is not None, "mock": self.is_mock}
        layout = {"tp": self.cfg.tp, "pp": self.cfg.pp, "world_size": self.cfg.tp * self.cfg.pp,
                  **({"assigned_gpus": list(self.cfg.assigned_gpus)} if self.cfg.assigned_gpus else {})}       # "gpus" below = all detected devices
        body = {"connector_version": __version__, "is_mock": self.is_mock, "served_model": self.cfg.served_model or "unknown", "tp": self.cfg.tp, "pp": self.cfg.pp,
                "max_model_len": self.cfg.max_model_len, "parallelism": layout,
                "gpus": [{k: g.get(k) for k in ("index", "uuid", "name", "memory_total_mib")} for g in inv],
                "sdk": {k: v for k, v in {**self.sdk_identity, "driver_version": (inv[0].get("driver") if inv else None)}.items() if v}, "capabilities": caps}
        self.diag.emit("register_inventory", gpus=len(inv), nvml=self.gpu is not None)
        for attempt, delay in enumerate(backoff_delays(1.0, 30.0), 1):
            try:
                self.diag.emit("register_request_begin", attempt=attempt)        # the LAST line before the external call, flushed + fsynced
                r = self.api.post("/api/v1/runtimes/register", body)
                self.run_id, self.runtime_id = r["run_id"], r["runtime_id"]
                self.registration = {k: r.get(k) for k in ("workspace_id", "project_id", "runtime_name", "verified")}
                self.last_heartbeat_ok = time.time()                                 # registration sets lastHeartbeatAt server-side
                self.diag.emit("register_ok", runtime_id=self.runtime_id, run_id=self.run_id, is_mock=self.is_mock, features=sorted(self.features), **self.registration)
                return r
            except Transient as e:
                self.diag.emit("register_transient_failure", attempt=attempt, error=str(e))
                log.warning("register: API unreachable, retrying")
                if self._wait(delay):
                    raise RuntimeError("stopped before registration") from None

    def start(self) -> None:
        self.register()
        wanted = (("heartbeat", self._heartbeat_loop, "heartbeat" in self.features),
                  ("telemetry", self._telemetry_loop, bool(self.features & {"gpu", "vllm", "upload"})),
                  ("jobs", self._job_loop, "jobs" in self.features))
        for name, fn, enabled in wanted:
            if not enabled:
                self.diag.emit("thread_skipped", name=name)
                continue
            t = threading.Thread(target=self._guard(fn), name=f"enigma-{name}", daemon=True)
            t.start()
            self._threads.append(t)
            self.diag.emit("thread_started", name=name)

    def stop(self, timeout: float = 10.0) -> None:
        self.diag.emit("stopping", stats=dict(self.stats))
        self.stop_event.set()
        for t in self._threads:
            t.join(timeout)
            if t.is_alive():
                self.diag.emit("thread_join_timeout", name=t.name, timeout_s=timeout)
        try:
            self._upload_telemetry(final=True)
        except Exception:                                        # noqa: BLE001 - shutting down; the spool keeps what failed
            log.debug("final telemetry flush failed", exc_info=True)
        end = getattr(self.api, "end_run", None)
        if end is not None and self.run_id and not isinstance(self.fatal, AuthError):
            try:                                                 # bounded: one read + one commit with the request timeout
                end("ended" if self.fatal is None else "aborted")
            except Exception as e:                               # noqa: BLE001 - the next registration aborts a left-over active run anyway
                self.diag.emit("run_end_failed", error=type(e).__name__)
        close = getattr(getattr(self.api, "s", None), "close", None)
        if close is not None and not any(t.is_alive() for t in self._threads):
            close()                                              # pooled connections

    def _guard(self, fn):
        def run():
            try:
                fn()
            except AuthError as e:
                self.fatal = e
                self.diag.emit("thread_fatal_auth", name=threading.current_thread().name, status=e.status, code=e.code)
                log.error("credential rejected (%s): stopping connector; issue a new token in Enigma", e.code)
                self.stop_event.set()
            except Exception as e:                               # noqa: BLE001
                self.fatal = e
                self.diag.emit("thread_crashed", name=threading.current_thread().name, error=type(e).__name__)
                log.error("connector thread crashed: %s", type(e).__name__)
                self.stop_event.set()
        return run

    # ---------------------------------------------------------------- heartbeat
    def _heartbeat_loop(self) -> None:
        delays = backoff_delays(1.0, 15.0)
        while not self.stop_event.is_set():
            try:
                self.api.post(f"/api/v1/runtimes/{self.runtime_id}/heartbeat")
                self.last_heartbeat_ok = time.time()
                self.diag.emit("heartbeat_ok")
                delays = backoff_delays(1.0, 15.0)
                if self._wait(self.cfg.heartbeat_interval_s):
                    return
            except Transient as e:
                self.stats["heartbeats_failed"] += 1
                self.diag.emit("heartbeat_failed", error=str(e))
                pause = self.cfg.heartbeat_interval_s if isinstance(e, QuotaExhausted) else next(delays)
                if self._wait(pause):
                    return

    # ---------------------------------------------------------------- telemetry
    def _take_batch(self) -> dict | None:
        with self._lock:
            if not self._gpu_buf and not self._vllm_buf:
                return None
            gpu, self._gpu_buf = self._gpu_buf[:self.cfg.max_batch_gpu_rows], self._gpu_buf[self.cfg.max_batch_gpu_rows:]
            vl, self._vllm_buf = self._vllm_buf[:self.cfg.max_batch_vllm_rows], self._vllm_buf[self.cfg.max_batch_vllm_rows:]
        return {"batch_id": uuid.uuid4().hex, "run_id": self.run_id, "gpu": gpu, "vllm": vl}

    def _post_batch(self, batch: dict) -> bool:
        """True = delivered or permanently rejected (drop). False = keep for retry. AuthError propagates."""
        try:
            self.api.post("/api/v1/telemetry/batch", batch)
            self.stats["batches_sent"] += 1
            self.diag.emit("upload_ok", batch=batch.get("batch_id", "")[:8], gpu_rows=len(batch.get("gpu", [])), vllm_rows=len(batch.get("vllm", [])))
            return True
        except Transient as e:
            self.diag.emit("upload_transient_failure", error=str(e))
            return False
        except ApiError as e:
            if e.code in ("run_not_found",):
                batch["run_id"] = self.run_id                                    # a re-registration changed the run: retarget once
                return False
            self.stats["batches_dropped"] += 1                                   # validation failure: poison batch, never block the queue
            self.diag.emit("upload_rejected", status=e.status, code=e.code)
            log.warning("telemetry batch rejected (%s): dropped", e.code)
            return True

    def _upload_telemetry(self, final: bool = False) -> None:
        while True:                                                              # replay older spooled batches first, oldest-first
            item = self.spool.peek()
            if not item:
                break
            path, batch = item
            batch["run_id"] = batch.get("run_id") if batch.get("run_id") == self.run_id else None   # a stale run id from before a restart is dropped
            if not self._post_batch(batch):
                # still offline: move freshly collected samples to the spool too (in order, after the older ones) so the in-memory
                # buffer stays small and a long outage is bounded by the spool's byte cap, not by RAM
                while (fresh := self._take_batch()):
                    self.spool.put(fresh)
                    self.stats["batches_spooled"] += 1
                return
            self.spool.ack(path)
            if not final and self.stop_event.is_set():
                return
        batch = self._take_batch()
        while batch:
            if not self._post_batch(batch):
                self.spool.put(batch)
                self.stats["batches_spooled"] += 1
                break
            batch = self._take_batch()

    def _telemetry_loop(self) -> None:
        last_upload = time.monotonic()
        last_vllm = 0.0
        while not self.stop_event.is_set():
            t0 = time.monotonic()
            try:
                if self.gpu is not None and "gpu" in self.features:
                    t_s = time.monotonic()
                    rows = self.gpu.sample()
                    self.diag.emit("gpu_sample", gpus=len(rows), ms=round((time.monotonic() - t_s) * 1000, 1), mem_used_mib=[r.get("mem_used_mib") for r in rows])
                    with self._lock:
                        self._gpu_buf.extend(rows)
                        del self._gpu_buf[:-self.cfg.max_batch_gpu_rows * 4]
                if self.vllm is not None and "vllm" in self.features and t0 - last_vllm >= self.cfg.vllm_interval_s:
                    last_vllm = t0
                    t_s = time.monotonic()
                    s = self.vllm.sample()
                    self.diag.emit("vllm_sample", got=bool(s), ms=round((time.monotonic() - t_s) * 1000, 1), error=getattr(self.vllm, "last_error", None))
                    if s:
                        with self._lock:
                            self._vllm_buf.append(s)
                            del self._vllm_buf[:-self.cfg.max_batch_vllm_rows * 4]
                if "upload" in self.features and t0 - last_upload >= self.cfg.upload_interval_s:
                    last_upload = t0
                    self._upload_telemetry()
            except AuthError:
                raise
            except Exception as e:                                               # noqa: BLE001 - sampling must never kill the connector
                self.diag.emit("telemetry_tick_failed", error=type(e).__name__)
                log.warning("telemetry tick failed: %s", type(e).__name__)
            self._wait(max(0.0, self.cfg.gpu_interval_s - (time.monotonic() - t0)))

    # ---------------------------------------------------------------- jobs
    def _generation_tokens(self) -> float | None:
        read = getattr(self.vllm, "generation_tokens", None)
        return read() if read else None

    def _verify_job(self, job_id: str, outcome: str, tokens_before: float | None) -> str:
        """After a completion was ATTEMPTED, only a Firestore read-back decides the outcome (a lost response can hide either result)."""
        attempted = getattr(self.api, "completion_attempted", None)
        if attempted is None or not attempted(job_id):
            return "failed" if outcome == "completion_unconfirmed" else outcome
        after = self._generation_tokens()
        delta = None if after is None or tokens_before is None else after - tokens_before
        report: dict = {"verified": False, "failed": ["read-back did not complete"]}
        for wait in (0.0, 1.0, 3.0):
            if wait:
                self.sleep(wait)
            try:
                report = self.api.verify_completion(job_id)
                break
            except AuthError:
                raise
            except (Transient, ApiError) as e:
                report = {"verified": False, "failed": [f"read-back failed: {type(e).__name__}"]}
        ok = bool(report.get("verified"))
        self.diag.emit("job_verified" if ok else "job_unverified", job_id=job_id, run_id=self.run_id, runtime_id=self.runtime_id, local_outcome=outcome,
                       generation_delta=delta, **{k: report.get(k) for k in ("failed", "event_docs", "delta_events", "final_seq", "attempt", "assistant_message_id")})
        if ok:
            self.stats["jobs_verified"] += 1
            return "succeeded"
        return "unverified"

    # ---------------------------------------------------------------- profiles and quota
    def _end_interactive(self, reason: str) -> bool:
        """Return to the conservative cadences once. True if anything changed."""
        if self.cfg.profile != "interactive":
            return False
        for attr, value in self.cfg.fallback.items():
            setattr(self.cfg, attr, value)
        self.cfg.profile = "conservative"
        self.diag.emit("interactive_profile_ended", reason=reason)
        log.warning("interactive profile ended (%s): back to the conservative cadence", reason)
        return True

    def _new_pacer(self) -> ClaimPacer:
        return ClaimPacer(self.cfg.claim_poll_s, self.cfg.claim_poll_idle_s, self.cfg.claim_hot_window_s)

    def _job_loop(self) -> None:
        delays = backoff_delays(0.5, 15.0)
        pacer = self._new_pacer()
        interactive_until = time.monotonic() + self.cfg.interactive_minutes * 60.0
        quota_pauses = 0
        while not self.stop_event.is_set():
            if self.cfg.profile == "interactive" and time.monotonic() >= interactive_until and self._end_interactive("time limit"):
                pacer = self._new_pacer()
            try:
                t_claim = time.monotonic()
                r = self.api.post("/api/v1/jobs/claim", {"lease_seconds": self.cfg.lease_seconds})
                claim_ms = (time.monotonic() - t_claim) * 1000.0
                self.diag.emit("claim_ok", job=bool(r.get("job")))
                delays = backoff_delays(0.5, 15.0)
                quota_pauses = 0
            except QuotaExhausted as e:                           # Spark quota: pause long, tell the operator why, never hammer it
                if self._end_interactive("Firestore quota exhausted"):
                    pacer = self._new_pacer()
                quota_pauses += 1
                pause = max(e.retry_after_s or 0.0, min(300.0, 60.0 * quota_pauses)) * random.uniform(1.0, 1.2)
                self.diag.emit("quota_exhausted", pause_s=round(pause))
                log.warning("Firestore quota exhausted: job polling paused for %.0f s (daily quotas reset around midnight US Pacific time)", pause)
                if self._wait(pause):
                    return
                continue
            except Transient:
                if self._wait(next(delays)):
                    return
                continue
            except ApiError as e:
                if e.code == "missing_index":                     # configuration, not a race: say so, and poll slowly (quota) until it is built
                    self.diag.emit("claim_missing_index")
                    log.error("job polling needs a Firestore composite index that is missing or still building (firebase/firestore.indexes.json)")
                    if self._wait(60.0):
                        return
                    continue
                log.warning("claim rejected: %s", e.code)          # e.g. 429 rate limit: back off exponentially, never faster than 2 s
                if self._wait(max(2.0, next(delays))):
                    return
                continue
            job = r.get("job")
            if not job:
                if self._wait(pacer.next_wait(r.get("poll_after_ms", 1000) / 1000.0 if pacer.idle == pacer.fast else 0.0)):
                    return
                continue
            job_id = str(job.get("job_id", ""))
            job["claim_ms"] = claim_ms
            tokens_before = self._generation_tokens()
            self.diag.emit("local_inference_started", job_id=job_id, attempt=job.get("attempt"), run_id=self.run_id)
            try:
                outcome = self.executor.run(job)
            except AuthError:
                raise
            except Exception as e:                                               # noqa: BLE001
                log.error("job %s crashed: %s", job_id[:8], type(e).__name__)
                outcome = "failed"
            pacer.on_activity()
            outcome = self._verify_job(job_id, outcome, tokens_before)
            self.diag.emit("local_inference_completed", job_id=job_id, outcome=outcome)
            if outcome == "succeeded":
                self.stats["jobs_succeeded"] += 1
            self.stats["jobs_done" if outcome in ("succeeded", "cancelled") else "jobs_failed"] += 1
            if self.on_job_done:
                self.on_job_done(outcome)
