"""LIVE_PLAYGROUND: a persistent, supervised connector for interactive use from a Kaggle notebook.

The diagnostic stages (stage_runner) are finite observations. For the Playground the connector must stay up while a human sends prompts, so this
module runs ONE ``--stage full`` child in the background, with a bounded lifetime, and gives the notebook separate operations:

    live = LiveConnector(workdir, token_getter=..., vllm_url=server.base_url, model=MODEL)
    live.start(session_s=3600)          # START_CONNECTOR (refuses a second live connector owned by this attempt)
    live.wait_until_registered()        # WAIT_UNTIL_REGISTERED  (registration verified by read-after-write inside the child)
    live.verify_scope(expected)         # VERIFY_RUNTIME_SCOPE   (workspace / project / runtime ids the child reports)
    live.wait_for("heartbeat_ok", 2)    # VERIFY_HEARTBEAT
    live.wait_for("upload_ok", 1)       # VERIFY_TELEMETRY
    live.status()                       # SERVE_PLAYGROUND_REQUESTS: poll this while people send prompts
    live.playground_verdict()           # VALIDATE_COMPLETED_JOB: PLAYGROUND_PASS / PLAYGROUND_NOT_TESTED / FAIL
    live.stop()                         # STOP_CONNECTOR (idempotent; only this child's own process group is signalled)

Nothing here starts or stops the vLLM server, reads the key more than once, or prints it. The child's lifetime is bounded by ``session_s`` (it
exits by itself), so a forgotten notebook does not leave a connector running past the chosen window; Kaggle's own session limits still apply.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .stage_runner import _count, _events, system_snapshot
from .supervise import ConnectorProcess

MAX_SESSION_S = 12 * 3600.0          # Kaggle GPU sessions end before this anyway; the connector never outlives the chosen window


class LiveConnectorError(RuntimeError):
    pass


class LiveConnector:
    def __init__(self, workdir: str | os.PathLike[str], *, token_getter: Callable[[], str], vllm_url: str, model: str, tp: int = 1,
                 max_model_len: int = 2048, extra_args: tuple[str, ...] = (), clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.root = Path(workdir)
        self._token_getter, self.vllm_url, self.model, self.tp, self.max_model_len = token_getter, vllm_url, model, tp, max_model_len
        self.extra_args, self.clock, self.sleep = tuple(extra_args), clock, sleep
        self.proc: ConnectorProcess | None = None
        self.dir: Path | None = None
        self.started_at: float | None = None
        self.session_s: float | None = None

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
        self.session_s = float(session_s)
        self.dir = self.root / f"live-{uuid.uuid4().hex[:6]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        from pathlib import Path as _P
        pkg_parent = str(_P(__file__).resolve().parents[1])                        # the child imports THIS reviewed connector, not site-packages
        env = {**os.environ, "ENIGMA_VLLM_URL": self.vllm_url, "ENIGMA_MODE": "stokastisk", "ENIGMA_INSTANCE": f"live-{uuid.uuid4().hex[:10]}",
               "ENIGMA_SERVED_MODEL": self.model}
        env["PYTHONPATH"] = os.pathsep.join(x for x in (pkg_parent, env.get("PYTHONPATH", "")) if x)
        env["ENIGMA_RUNTIME_TOKEN"] = self._token_getter().strip()                 # environment of the child only; never argv, never printed
        args = ["--stage", "full", "--duration", str(self.session_s), "--mode", "stokastisk", "--tp", str(self.tp), "--max-model-len",
                str(self.max_model_len), "--status-file", str(self.status_path), *self.extra_args]
        self.proc = ConnectorProcess(args, env, self.dir)
        del env
        pid = self.proc.start()
        self.started_at = self.clock()
        return pid

    def stop(self, grace_s: float = 20.0) -> dict[str, Any]:
        """Idempotent. SIGTERM lets the child flush telemetry and close its run ('ended') before exiting; SIGKILL only after ``grace_s``."""
        if self.proc is None:
            return {"stopped": False, "reason": "never started"}
        rep = self.proc.stop(grace_s=grace_s, kill_after_s=5)
        return {"stopped": True, "returncode": rep.get("returncode"), "signal": rep.get("killed_by_signal"), "escalated_to_sigkill": rep.get("escalated_to_sigkill"),
                "signals_sent": rep.get("signals_sent"), "signals_refused": rep.get("signals_refused"), "final": self.status()}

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

    def status(self) -> dict[str, Any]:
        ev, rep = self.events(), self.reported()
        st = self.proc.status() if self.proc is not None else {"pid": None, "running": False, "returncode": None, "killed_by_signal": None}
        hb = rep.get("last_heartbeat_ok")
        return {"pid": st["pid"], "running": st["running"], "returncode": st["returncode"], "signal": st["killed_by_signal"],
                "uptime_s": None if self.started_at is None else round(self.clock() - self.started_at, 1), "session_s": self.session_s,
                "workspace_id": rep.get("workspace_id"), "project_id": rep.get("project_id"), "runtime_id": rep.get("runtime_id"), "runtime_name": rep.get("runtime_name"),
                "run_id": rep.get("run_id"), "registration_verified": _count(ev, "registration_verified") >= 1,
                "heartbeats_ok": _count(ev, "heartbeat_ok"), "heartbeats_failed": _count(ev, "heartbeat_failed"),
                "last_heartbeat_age_s": None if not hb else round(time.time() - float(hb), 1),
                "telemetry_uploads": _count(ev, "upload_ok"), "claim_polls": _count(ev, "claim_ok"), "missing_index_errors": _count(ev, "claim_missing_index"),
                "jobs_claimed": _count(ev, "job_claimed"), "jobs_succeeded": _count(ev, "local_inference_completed", outcome="succeeded"),
                "jobs_failed": _count(ev, "local_inference_completed", outcome="failed"), "jobs_in_flight": max(0, _count(ev, "local_inference_started") - _count(ev, "local_inference_completed")),
                "fatal": rep.get("fatal") or (None if not _count(ev, "thread_crashed") else "thread_crashed"), "state": rep.get("state"),
                "oom_kill": system_snapshot().get("oom_kill")}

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
        ok = self.wait_for("registration_verified", 1, timeout_s) or self.wait_for("register_ok", 1, 1.0)
        return {"registered": ok, "verified": _count(self.events(), "registration_verified") >= 1, **self.status()}

    def verify_scope(self, expected: dict[str, str]) -> list[str]:
        """Compare the ids the child registered with (from its token) against ``expected`` {workspace_id, project_id, runtime_id}. Empty = match."""
        rep = self.reported()
        return [f"{k}: connector={str(rep.get(k))[:8]} expected={str(v)[:8]}" for k, v in expected.items() if v and rep.get(k) != v]

    def playground_verdict(self) -> tuple[str, str]:
        """Honest end-to-end result. PASS needs a real Playground job that this connector claimed, ran on the local vLLM and completed."""
        s = self.status()
        if s["fatal"] or s["heartbeats_failed"] or s["missing_index_errors"]:
            return "FAIL", f"connector problem: fatal={s['fatal']} heartbeats_failed={s['heartbeats_failed']} missing_index={s['missing_index_errors']}"
        if s["jobs_failed"]:
            return "FAIL", f"{s['jobs_failed']} Playground job(s) failed"
        if s["jobs_succeeded"] >= 1:
            return "PASS", f"{s['jobs_succeeded']} real Playground job(s) completed"
        if s["jobs_in_flight"]:
            return "INCONCLUSIVE", "a Playground job is still running"
        return "PLAYGROUND_NOT_TESTED", "connector healthy, but no Playground prompt was submitted during the session"
