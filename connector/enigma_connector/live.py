"""LIVE_PLAYGROUND: a persistent, supervised connector for interactive use from a Kaggle notebook.

The diagnostic stages (stage_runner) are finite observations. For the Playground the connector must stay up while a human sends prompts, so this
module runs ONE ``--stage full`` child in the background, with a bounded lifetime, and gives the notebook separate operations:

    live = LiveConnector(workdir, token_getter=..., vllm_url=server.base_url, model=MODEL)
    live.start_verified(3600, expected)     # START + registration (read-after-write) + scope + heartbeat + telemetry; any failure stops the child
    live.connector_state()                  # CONNECTOR_STARTING / CONNECTOR_HEALTHY / CONNECTOR_STOPPED / CONNECTOR_FAILED
    live.status(); live.job_evidence()      # poll while people send prompts
    live.playground_verdict(min_jobs=2)     # PLAYGROUND_PASS / _PARTIAL / _IN_PROGRESS / _NOT_TESTED / _FAIL, or the connector state
    live.stop()                             # idempotent; only this child's own process group is signalled

A Playground job counts ONLY with all of: claimed by this runtime and run, local inference started, streamed events committed, completion
committed, a Firestore READ-BACK that verifies the terminal state and committed reply (FirebaseApi.verify_completion), and, for a real runtime,
a rising vLLM generated-token counter. A local "succeeded" alone is never end-to-end evidence.

Nothing here starts or stops the vLLM server or prints the key. The child exits by itself after ``session_s`` and also if the notebook kernel that
started it goes away, so a restarted kernel never leaves an orphaned worker. Kaggle's own session limits still apply.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .stage_runner import _count, _events, parallel_args, system_snapshot
from .supervise import ConnectorProcess

MAX_SESSION_S = 12 * 3600.0          # Kaggle GPU sessions end before this anyway; the connector never outlives the chosen window
HEARTBEAT_STALE_S = 190.0            # three missed 60 s Firebase heartbeats
STARTUP_LIMIT_S = 240.0

STARTING, HEALTHY, STOPPED, FAILED = "CONNECTOR_STARTING", "CONNECTOR_HEALTHY", "CONNECTOR_STOPPED", "CONNECTOR_FAILED"
PASS, PARTIAL, IN_PROGRESS, NOT_TESTED, FAIL = ("PLAYGROUND_PASS", "PLAYGROUND_PARTIAL", "PLAYGROUND_IN_PROGRESS", "PLAYGROUND_NOT_TESTED", "PLAYGROUND_FAIL")


class LiveConnectorError(RuntimeError):
    pass


class LiveStartupError(LiveConnectorError):
    """Startup verification failed. The owned child has already been stopped; ``diagnostics`` holds sanitized evidence."""

    def __init__(self, stage: str, detail: str, diagnostics: dict[str, Any]):
        super().__init__(f"live connector startup failed at {stage}: {detail}")
        self.stage, self.detail, self.diagnostics = stage, detail, diagnostics


def job_evidence(events: list[dict], *, require_gpu_counter: bool = True) -> list[dict[str, Any]]:
    """One record per DISTINCT job id seen by the connector, with every piece of evidence and what is missing."""
    jobs: dict[str, dict[str, Any]] = {}
    for e in events:
        jid = e.get("job_id")
        if not jid:
            continue
        j = jobs.setdefault(jid, {"job_id": jid, "claimed": False, "inference_started": False, "events_committed": False, "completion_committed": False,
                                  "outcome": None, "verified": False, "generation_delta": None, "run_id": None, "runtime_id": None, "problems": []})
        name = e.get("event")
        if name == "job_claimed":
            j["claimed"] = True
        elif name == "local_inference_started":
            j["inference_started"], j["outcome"] = True, None
        elif name == "job_events_committed":
            j["events_committed"] = True
        elif name == "job_completed":
            j["completion_committed"] = True
        elif name == "local_inference_completed":
            j["outcome"] = e.get("outcome")
        elif name == "job_verified":
            j.update(verified=True, generation_delta=e.get("generation_delta"), run_id=e.get("run_id"), runtime_id=e.get("runtime_id"), problems=[])
        elif name == "job_unverified" and not j["verified"]:
            j.update(generation_delta=e.get("generation_delta"), run_id=e.get("run_id"), runtime_id=e.get("runtime_id"), problems=list(e.get("failed") or ["unverified"]))
    for j in jobs.values():
        missing = [k for k in ("claimed", "inference_started", "events_committed", "completion_committed", "verified") if not j[k]]
        if require_gpu_counter and j["verified"] and not (j["generation_delta"] or 0) > 0:
            missing.append("vLLM generated-token counter did not rise")
        j["missing"] = missing
        j["accepted"] = not missing and j["outcome"] == "succeeded"
    return list(jobs.values())


class LiveConnector:
    def __init__(self, workdir: str | os.PathLike[str], *, token_getter: Callable[[], str], vllm_url: str, model: str, tp: int = 1,
                 max_model_len: int = 2048, extra_args: tuple[str, ...] = (), clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, mode: str = "stokastisk", pp: int = 1, assigned_gpus: tuple[int, ...] = ()):
        self.root = Path(workdir)
        self._token_getter, self.vllm_url, self.model, self.tp, self.max_model_len = token_getter, vllm_url, model, tp, max_model_len
        self.pp, self.assigned_gpus = pp, tuple(assigned_gpus)
        self.extra_args, self.clock, self.sleep, self.mode = tuple(extra_args), clock, sleep, mode        # "mock" exists only for emulator tests
        self._reset()

    def _reset(self) -> None:
        self.proc: ConnectorProcess | None = None
        self.dir: Path | None = None
        self.started_at: float | None = None
        self.session_s: float | None = None
        self.stop_requested = False
        self.stop_report: dict[str, Any] | None = None
        self.startup_failure: str | None = None

    def __repr__(self) -> str:
        return f"<LiveConnector pid={None if self.proc is None else self.proc.status()['pid']} running={self.running}>"

    # ------------------------------------------------------------------ lifecycle
    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.running

    @property
    def status_path(self) -> Path | None:
        return None if self.dir is None else self.dir / "status.json"

    def start(self, session_s: float = 3600.0) -> int:
        if self.running:
            raise LiveConnectorError("a live connector owned by this notebook attempt is already running; call stop() first")
        if not (30.0 <= float(session_s) <= MAX_SESSION_S):
            raise LiveConnectorError(f"session_s must be between 30 and {MAX_SESSION_S:.0f} seconds")
        token = self._token_getter().strip()                                        # before any state change: a failed read leaves nothing behind
        self._reset()                                                               # a retry starts from clean state; earlier logs stay on disk
        self.session_s = float(session_s)
        self.dir = self.root / f"live-{uuid.uuid4().hex[:6]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        pkg_parent = str(Path(__file__).resolve().parents[1])                       # the child imports THIS reviewed connector, not site-packages
        env = {**os.environ, "ENIGMA_VLLM_URL": self.vllm_url, "ENIGMA_MODE": self.mode, "ENIGMA_INSTANCE": f"live-{uuid.uuid4().hex[:10]}",
               "ENIGMA_SERVED_MODEL": self.model}
        env["PYTHONPATH"] = os.pathsep.join(x for x in (pkg_parent, env.get("PYTHONPATH", "")) if x)
        env["ENIGMA_RUNTIME_TOKEN"] = token                                         # environment of the child only; never argv, never printed
        del token
        args = ["--stage", "full", "--duration", str(self.session_s), "--mode", self.mode, *parallel_args(self.tp, self.pp, self.assigned_gpus),
                "--max-model-len", str(self.max_model_len), "--status-file", str(self.status_path), "--parent-pid", str(os.getpid()), *self.extra_args]
        self.proc = ConnectorProcess(args, env, self.dir)
        del env
        pid = self.proc.start()
        self.started_at = self.clock()
        return pid

    def diagnostics(self, lines: int = 12) -> dict[str, Any]:
        """Sanitized (redacted by the supervisor) tails of the child's own logs plus its status."""
        if self.proc is None:
            return {}
        return {"status": self.status(), "stderr_tail": self.proc.tail("stderr", lines), "diag_tail": self.proc.tail("diag", lines)}

    def start_verified(self, session_s: float, expected: dict[str, str], *, registration_timeout_s: float = 120.0, heartbeats: int = 2,
                       heartbeat_timeout_s: float = 150.0, uploads: int = 1, upload_timeout_s: float = 90.0,
                       on_step: Callable[[str, str], None] | None = None) -> dict[str, Any]:
        """Start and verify. On ANY failure (including KeyboardInterrupt) the child this call started is stopped before the error propagates,
        so a failed startup never leaves a live worker and the cell can simply be run again."""
        pid = self.start(session_s)
        stage = "registration"
        note = on_step or (lambda *_: None)
        try:
            reg = self.wait_until_registered(timeout_s=registration_timeout_s)
            if not reg["verified"]:
                raise LiveConnectorError(f"registration not verified (running={reg['running']} returncode={reg['returncode']})")
            note(stage, f"run {str(reg['run_id'])[:8]} registered and verified by read-after-write")
            stage = "scope"
            mismatch = self.verify_scope(expected)
            if mismatch:
                raise LiveConnectorError(f"connector scope differs from the verified scope: {mismatch}")
            note(stage, "connector runs as the expected runtime / project / workspace")
            stage = "heartbeat"
            if not self.wait_for("heartbeat_ok", heartbeats, timeout_s=heartbeat_timeout_s):
                raise LiveConnectorError(f"fewer than {heartbeats} acknowledged heartbeats")
            note(stage, f"{heartbeats} heartbeats acknowledged by Firestore")
            stage = "telemetry"
            if not self.wait_for("upload_ok", uploads, timeout_s=upload_timeout_s):
                raise LiveConnectorError("no telemetry batch acknowledged")
            note(stage, "telemetry batch acknowledged by Firestore")
            state, why = self.connector_state()
            if state != HEALTHY:
                stage = "health"
                raise LiveConnectorError(f"{state}: {why}")
        except BaseException as e:
            diag = self.diagnostics()
            self.stop(grace_s=20)
            self.startup_failure = stage
            if not isinstance(e, Exception):                                        # KeyboardInterrupt / SystemExit keep their type
                raise
            raise LiveStartupError(stage, str(e), diag) from e
        return {"pid": pid, **self.status()}

    def stop(self, grace_s: float = 20.0) -> dict[str, Any]:
        """Idempotent. SIGTERM lets the child flush telemetry and close ITS OWN run ('ended') before exiting; SIGKILL only after ``grace_s``."""
        if self.proc is None:
            return {"stopped": False, "reason": "never started"}
        if self.stop_report is None:
            was_running = self.proc.running
            if was_running:
                self.stop_requested = True
            rep = self.proc.stop(grace_s=grace_s, kill_after_s=5)
            self.stop_report = {"stopped": True, "was_running": was_running, "returncode": rep.get("returncode"), "signal": rep.get("killed_by_signal"),
                                "escalated_to_sigkill": rep.get("escalated_to_sigkill"), "signals_sent": rep.get("signals_sent"),
                                "signals_refused": rep.get("signals_refused"), "run_closed": _count(self.events(), "run_ended") >= 1}
        return {**self.stop_report, "state": self.connector_state()[0], "final": self.status()}

    # ------------------------------------------------------------------ observation
    def events(self) -> list[dict]:
        return [] if self.proc is None else _events(self.proc.diag_path)

    def reported(self) -> dict[str, Any]:
        """The child's own secret-free status file (empty until it has registered)."""
        p = self.status_path
        if p is None or not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def job_evidence(self) -> list[dict[str, Any]]:
        return job_evidence(self.events(), require_gpu_counter=self.mode != "mock")

    def status(self) -> dict[str, Any]:
        ev, rep = self.events(), self.reported()
        st = self.proc.status() if self.proc is not None else {"pid": None, "running": False, "returncode": None, "killed_by_signal": None}
        hb = rep.get("last_heartbeat_ok")
        jobs = job_evidence(ev, require_gpu_counter=self.mode != "mock")
        return {"pid": st["pid"], "running": st["running"], "returncode": st["returncode"], "signal": st["killed_by_signal"],
                "uptime_s": None if self.started_at is None else round(self.clock() - self.started_at, 1), "session_s": self.session_s,
                "workspace_id": rep.get("workspace_id"), "project_id": rep.get("project_id"), "runtime_id": rep.get("runtime_id"), "runtime_name": rep.get("runtime_name"),
                "run_id": rep.get("run_id"), "registration_verified": _count(ev, "registration_verified") >= 1,
                "heartbeats_ok": _count(ev, "heartbeat_ok"), "heartbeats_failed": _count(ev, "heartbeat_failed"),
                "last_heartbeat_age_s": None if not hb else round(time.time() - float(hb), 1),
                "telemetry_uploads": _count(ev, "upload_ok"), "telemetry_rejected": _count(ev, "upload_rejected"), "claim_polls": _count(ev, "claim_ok"),
                "missing_index_errors": _count(ev, "claim_missing_index"),
                "jobs_claimed": len([j for j in jobs if j["claimed"]]), "jobs_accepted": len([j for j in jobs if j["accepted"]]),
                "jobs_failed": len([j for j in jobs if _job_failed(j)]), "jobs_in_flight": len([j for j in jobs if j["inference_started"] and j["outcome"] is None]),
                "session_end_reason": next((e.get("reason") for e in reversed(ev) if e.get("event") == "session_ending"), None),
                "run_closed": _count(ev, "run_ended") >= 1,
                "fatal": rep.get("fatal") or (None if not _count(ev, "thread_crashed", ) else "thread_crashed"), "state": rep.get("state"),
                "oom_kill": system_snapshot().get("oom_kill")}

    def connector_state(self) -> tuple[str, str]:
        """(state, reason). A connector that ended for any reason other than our stop() or its own session limit is FAILED, never 'healthy'."""
        if self.proc is None:
            return STOPPED, "never started"
        s = self.status()
        if self.startup_failure:
            return FAILED, f"startup verification failed at {self.startup_failure}"
        if s["fatal"]:
            return FAILED, f"fatal: {s['fatal']}"
        if s["missing_index_errors"]:
            return FAILED, "job polling hit a missing Firestore index"
        if s["telemetry_rejected"]:
            return FAILED, f"{s['telemetry_rejected']} telemetry batch(es) rejected and dropped"
        if s["running"]:
            if not (s["registration_verified"] and s["heartbeats_ok"] >= 1):
                return (STARTING, "waiting for verified registration and a heartbeat") if (s["uptime_s"] or 0) <= STARTUP_LIMIT_S else (FAILED, "startup did not finish in time")
            age = s["last_heartbeat_age_s"]
            if age is not None and age > HEARTBEAT_STALE_S:
                return FAILED, f"heartbeat stale ({age:.0f}s)"
            recovered = f" ({s['heartbeats_failed']} transient heartbeat failure(s), recovered)" if s["heartbeats_failed"] else ""
            return HEALTHY, "registered and heartbeating" + recovered
        rc, reason = s["returncode"], s["session_end_reason"]
        escalated = bool(self.stop_report and self.stop_report.get("escalated_to_sigkill"))
        if rc != 0 or escalated:
            return FAILED, f"process ended abnormally (returncode={rc} signal={s['signal']}{', needed SIGKILL' if escalated else ''})"
        if self.stop_requested and reason == "stop_signal":
            return STOPPED, "stopped on request"
        if reason == "duration_elapsed":
            return STOPPED, "session limit reached"
        return FAILED, f"process exited without a stop request (reason={reason or 'unknown'})"

    def wait_for(self, event: str, n: int = 1, timeout_s: float = 180.0, poll_s: float = 2.0, **match: Any) -> bool:
        """Event-driven wait: True as soon as the child logged ``event`` ``n`` times; False on timeout or if the child exited first."""
        t0 = self.clock()
        while self.clock() - t0 < timeout_s:
            if _count(self.events(), event, **match) >= n:
                return True
            if not self.running:
                return _count(self.events(), event, **match) >= n
            self.sleep(poll_s)
        return False

    def wait_until_registered(self, timeout_s: float = 120.0) -> dict[str, Any]:
        ok = self.wait_for("registration_verified", 1, timeout_s)
        if ok:
            self.wait_for("register_ok", 1, 10.0)                                   # the status file is written right after registration
            t0 = self.clock()
            while not self.reported() and self.running and self.clock() - t0 < 10.0:
                self.sleep(0.2)
        return {"verified": ok, **self.status()}

    def verify_scope(self, expected: dict[str, str]) -> list[str]:
        """Compare the ids the child registered with (from its token) against ``expected`` {workspace_id, project_id, runtime_id}. Empty = match."""
        rep = self.reported()
        return [f"{k}: connector={str(rep.get(k))[:8]} expected={str(v)[:8]}" for k, v in expected.items() if v and rep.get(k) != v]

    def playground_verdict(self, min_jobs: int = 1) -> tuple[str, str]:
        """Honest end-to-end result for THIS connector session. PLAYGROUND_PASS needs ``min_jobs`` distinct jobs with complete evidence, every
        attributed to this run and runtime, no failed or unverified job, and a connector that is healthy or stopped cleanly."""
        state, why = self.connector_state()
        if state == FAILED:
            n = len([j for j in self.job_evidence() if j["accepted"]])
            return FAILED, f"{why}; {n} job(s) had been verified before"
        s, jobs = self.status(), self.job_evidence()
        failed = [j for j in jobs if _job_failed(j)]
        if failed:
            j = failed[0]
            return FAIL, f"{len(failed)} job(s) failed or could not be verified; first {j['job_id'][:12]}: outcome={j['outcome']} {j['problems'] or j['missing']}"
        wrong = [j for j in jobs if j["accepted"] and ((s["run_id"] and j["run_id"] != s["run_id"]) or (s["runtime_id"] and j["runtime_id"] != s["runtime_id"]))]
        if wrong:
            return FAIL, f"job evidence belongs to another run or runtime: {wrong[0]['job_id'][:12]}"
        in_flight = [j for j in jobs if j["inference_started"] and j["outcome"] is None]
        if in_flight and not s["running"]:
            return FAIL, f"{len(in_flight)} job(s) were interrupted when the connector stopped"
        accepted = [j for j in jobs if j["accepted"]]
        if len(accepted) >= max(1, min_jobs):
            return PASS, f"{len(accepted)} distinct job(s) verified in Firestore: {', '.join(j['job_id'][:12] for j in accepted)}"
        if in_flight:
            return IN_PROGRESS, f"{len(in_flight)} job(s) running; {len(accepted)}/{min_jobs} verified"
        if accepted:
            return PARTIAL, f"{len(accepted)}/{min_jobs} distinct job(s) verified"
        if state == STARTING:
            return STARTING, why
        if state == STOPPED and not (s["registration_verified"] and s["heartbeats_ok"]):
            return STOPPED, f"{why} before the connector became healthy"
        return NOT_TESTED, f"connector {'healthy' if state == HEALTHY else why}, but no Playground prompt was submitted"


def _job_failed(j: dict[str, Any]) -> bool:
    """A finished job that is not accepted is a failure, except one the user cancelled."""
    return j["outcome"] not in (None, "cancelled") and not j["accepted"]
