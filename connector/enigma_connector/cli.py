"""``python -m enigma_connector --mode mock|stokastisk``. Configuration comes from the environment; the token is never printed.

stokastisk mode ATTACHES to a vLLM server you already started with ``stokastisk.serving.ServerProcess`` on 127.0.0.1 (see
docs/SDK_INTEGRATION.md). Nothing here starts the server, installs packages or opens an inbound port.

Diagnostic stages (``--stage``) switch the connector's subsystems on one at a time, so a crash can be attributed to the component that was running:

    register     registration only: no background thread of any kind          (exit as soon as the runtime is registered)
    heartbeat    registration + heartbeat only
    jobs         registration + job claiming only (use a runtime with no queued jobs)
    nvml         OFFLINE: repeated local NVML sampling, no network, no token
    vllm         OFFLINE: repeated local vLLM /metrics scraping, no network, no token
    upload-once  registration + local sampling for --duration seconds, then exactly ONE telemetry upload
    telemetry    registration + heartbeat + continuous sampling and upload (no job claiming)
    full         everything (the default, identical to the previous behaviour)
    smoke        everything, meant for a SHORT run that the supervisor ends (SIGTERM) as soon as the evidence it needs is in the log
                 (enigma_connector.stage_runner QUICK_SMOKE); behaves exactly like full

``--status-file PATH`` (any stage that talks to Enigma) atomically rewrites a small secret-free JSON status every few seconds: run/runtime ids,
registration scope, last acknowledged heartbeat, counters. The notebook's live-connector controls read it; it never contains the key.

Real GPU telemetry only ever comes from NVML in ``--mode stokastisk``; ``--mode mock`` is always labelled mock end to end. A stage never changes that."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time

from .config import Config, ConfigError, finite_number
from .diag import NULL_DIAG, DiagLog, FaultHandler
from .gpu import NvmlSampler, NvmlUnavailable
from .http import ApiClient, ApiError, AuthError
from .identity import collect_sdk_identity
from .localnet import ensure_loopback_bypass
from .jobs import StokastiskLlm
from .mock import MockGpu, MockLlm, MockVllm
from .runner import FEATURES, Connector
from .spool import Spool
from .vllm_metrics import VllmSampler

# exit codes: a supervising notebook can tell WHY the connector process ended
EXIT_OK, EXIT_FATAL, EXIT_CONFIG, EXIT_REFUSED, EXIT_AUTH, EXIT_API = 0, 1, 2, 3, 4, 5

STAGES: dict[str, frozenset[str]] = {
    "register": frozenset(),
    "heartbeat": frozenset({"heartbeat"}),
    "jobs": frozenset({"jobs"}),
    "upload-once": frozenset({"gpu", "vllm"}),            # sample only; stop() performs the single final upload
    "telemetry": frozenset({"heartbeat", "gpu", "vllm", "upload"}),
    "full": FEATURES,
    "smoke": FEATURES,
}
OFFLINE_STAGES = ("nvml", "vllm")


def build(cfg: Config, *, features=None, diag: DiagLog | None = None) -> Connector:
    if cfg.is_firebase:
        from .firebase import FirebaseApi
        api = FirebaseApi(cfg)                                                       # production: Firestore REST with the runtime's ID token
    else:
        api = ApiClient(cfg)                                                         # local FastAPI compatibility endpoint only
    spool = Spool(cfg.spool_dir or None, cfg.spool_max_bytes)
    if cfg.mode == "mock":
        mv = MockVllm()
        import os
        delay = float(os.environ.get("ENIGMA_MOCK_TOKEN_DELAY_S", "0.02"))        # slow it down to demo/test the Stop button
        return Connector(cfg, api, MockLlm(token_delay_s=delay, vllm=mv), MockGpu(), mv, spool, is_mock=True, features=features, diag=diag)
    from .gpu import local_gpu_forbidden
    if local_gpu_forbidden():
        raise SystemExit("refusing --mode stokastisk: ENIGMA_FORBID_LOCAL_GPU=1 (real GPU work runs only on an authorised remote GPU host)")
    try:
        gpu = NvmlSampler()
    except NvmlUnavailable as e:
        logging.getLogger("enigma").warning("GPU telemetry disabled: %s", e)
        gpu = None
    ident: dict = {}
    try:
        import stokastisk
        stok_version = getattr(stokastisk, "__version__", None)
    except ImportError:
        stok_version = None
    ident = collect_sdk_identity(cfg.vllm_url, stokastisk_version=stok_version)      # only verified local facts; self-reported to the API
    return Connector(cfg, api, StokastiskLlm(cfg.vllm_url, cfg.served_model, cfg.stream_read_timeout_s), gpu, VllmSampler(cfg.vllm_url), spool,
                     sdk_identity=ident, features=features, diag=diag)


def _summary(stage: str, code: int, c: Connector | None, extra: dict | None = None) -> None:
    """One JSON line on stdout, secret-free: what ran, how it ended, how much traffic it moved."""
    out = {"stage": stage, "exit_code": code, "mock": None if c is None else c.is_mock, "runtime_id": None if c is None else c.runtime_id,
           "run_id": None if c is None else c.run_id, "stats": None if c is None else dict(c.stats),
           "fatal": None if c is None or c.fatal is None else type(c.fatal).__name__, **(extra or {})}
    print(json.dumps(out), flush=True)


def offline_interval(stage: str, a: argparse.Namespace) -> float:
    """Sampling interval for an offline stage. An omitted ``--gpu-interval``/``--vllm-interval`` (argparse default None) falls back to the
    connector's normal Config default instead of reaching the probe loop as None (that raised TypeError: float - NoneType)."""
    flag, attr = (a.gpu_interval, "gpu_interval_s") if stage == "nvml" else (a.vllm_interval, "vllm_interval_s")
    return finite_number(attr, Config.__dataclass_fields__[attr].default if flag is None else flag)     # finite and > 0 (ConfigError is a ValueError)


def _offline(stage: str, a: argparse.Namespace, diag: DiagLog, stop: threading.Event) -> int:
    from .probe import ProbeWorkerError, run_local_nvml, run_local_vllm
    from .gpu import local_gpu_forbidden
    try:
        interval = offline_interval(stage, a)
    except ValueError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        diag.emit("config_error", reason="interval")
        return EXIT_CONFIG
    if stage == "nvml":
        if local_gpu_forbidden():
            print("refusing stage nvml: ENIGMA_FORBID_LOCAL_GPU=1 (real GPU work runs only on an authorised remote GPU host)", file=sys.stderr)
            diag.emit("refused", reason="local_gpu_forbidden")
            return EXIT_REFUSED
        try:
            sampler = NvmlSampler()
        except NvmlUnavailable as e:
            print(f"stage nvml: {e}", file=sys.stderr)
            diag.emit("refused", reason="nvml_unavailable")
            return EXIT_REFUSED
        try:
            res = run_local_nvml(sampler, diag, stop, interval_s=interval, duration_s=a.duration)
        except ProbeWorkerError as e:
            return _probe_failed(stage, e)
        finally:
            sampler.close()
    else:
        import os
        url = os.environ.get("ENIGMA_VLLM_URL", "http://127.0.0.1:8000")
        from urllib.parse import urlparse
        if urlparse(url).hostname not in ("127.0.0.1", "localhost", "::1", "[::1]"):
            print("configuration error: the vLLM server must be on localhost: it is never exposed or tunnelled", file=sys.stderr)
            return EXIT_CONFIG
        try:
            res = run_local_vllm(VllmSampler(url), diag, stop, interval_s=interval, duration_s=a.duration)
        except ProbeWorkerError as e:
            return _probe_failed(stage, e)
    _summary(stage, EXIT_OK, None, {"offline": True, "network_to_enigma": False, "result": res})
    return EXIT_OK


def _probe_failed(stage: str, e: Exception) -> int:
    """A crashed probe worker is a FAILED diagnostic: non-zero exit and a summary that says so (never 'exit_code 0' with partial counts)."""
    print(f"stage {stage}: {e}", file=sys.stderr)
    _summary(stage, EXIT_FATAL, None, {"offline": True, "network_to_enigma": False, "fatal": getattr(e, "error_type", type(e).__name__)})
    return EXIT_FATAL


STATUS_EVERY_S = 5.0


def write_status(path: str | None, c: Connector | None, state: str, stage: str, **extra) -> None:
    """Atomic (tmp + rename) secret-free status for a supervising notebook. Never raises."""
    if not path or c is None:
        return
    rec = {"state": state, "stage": stage, "pid": os.getpid(), "updated_at": time.time(), "runtime_id": c.runtime_id, "run_id": c.run_id,
           "is_mock": c.is_mock, **{k: v for k, v in (c.registration or {}).items()}, "last_heartbeat_ok": c.last_heartbeat_ok,
           "stats": dict(c.stats), "fatal": None if c.fatal is None else type(c.fatal).__name__, **extra}
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, default=str)
        os.replace(tmp, path)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="enigma_connector")
    ap.add_argument("--mode", choices=["mock", "stokastisk"], default=None)
    ap.add_argument("--model", default=None, help="served model name (stokastisk mode)")
    ap.add_argument("--tp", type=int, default=1, help="tensor-parallel size of the server this connector attaches to")
    ap.add_argument("--pp", type=int, default=1, help="pipeline-parallel size of that server")
    ap.add_argument("--assigned-gpus", default=None, help="comma list of the physical GPU indices the server runs on, one per rank (declared, not detected)")
    ap.add_argument("--max-model-len", type=int, default=2048)
    g = ap.add_argument_group("diagnostics (all optional; the defaults behave exactly like earlier versions)")
    g.add_argument("--stage", choices=[*STAGES, *OFFLINE_STAGES], default="full", help="which subsystems to enable (see the module docstring)")
    g.add_argument("--enable", default=None, help=f"comma list overriding the stage's subsystems: {','.join(sorted(FEATURES))}")
    g.add_argument("--duration", type=float, default=0.0, help="stop by itself after this many seconds (0 = run until SIGTERM/SIGINT)")
    g.add_argument("--gpu-interval", type=float, default=None)
    g.add_argument("--vllm-interval", type=float, default=None)
    g.add_argument("--upload-interval", type=float, default=None)
    g.add_argument("--diag-log", default=None, help="append-only JSONL, fsynced per line, secrets redacted")
    g.add_argument("--faulthandler-log", default=None, help="file that receives every thread's stack on a fatal signal")
    g.add_argument("--hang-dump-s", type=float, default=0.0, help="also dump all thread stacks this often (finds hangs)")
    g.add_argument("--status-file", default=None, help="secret-free JSON status, rewritten atomically every few seconds")
    g.add_argument("--parent-pid", type=int, default=0, help="stop gracefully if this process is no longer the parent (a restarted notebook kernel)")
    a = ap.parse_args(argv)
    try:                                                                           # 0 keeps its meaning: run until SIGTERM/SIGINT (or register-only exit)
        a.duration = finite_number("--duration", a.duration, maximum=86400.0, allow_minimum=True)
        a.hang_dump_s = finite_number("--hang-dump-s", a.hang_dump_s, maximum=86400.0, allow_minimum=True)
        for flag in ("gpu_interval", "vllm_interval", "upload_interval"):
            if getattr(a, flag) is not None:
                setattr(a, flag, finite_number("--" + flag.replace("_", "-"), getattr(a, flag)))
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ensure_loopback_bypass()                                                       # this process only: loopback vLLM traffic never goes through a proxy
    diag = DiagLog(a.diag_log) if a.diag_log else NULL_DIAG
    fh = FaultHandler(a.faulthandler_log, a.hang_dump_s) if a.faulthandler_log else None
    stop, orphaned = threading.Event(), threading.Event()
    code, c = EXIT_OK, None

    def request_stop() -> None:
        stop.set()
        if c is not None:
            c.stop_event.set()                     # also interrupts a registration that is still backing off
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: request_stop())
    if a.parent_pid:
        def watch_parent() -> None:                # covers registration too: a dead notebook kernel never leaves a worker behind
            while not stop.wait(0.5):
                if os.getppid() != a.parent_pid:
                    orphaned.set()
                    request_stop()
        threading.Thread(target=watch_parent, name="enigma-parent-watch", daemon=True).start()
    diag.emit("process_start", stage=a.stage, mode=a.mode, duration_s=a.duration)
    try:
        if a.stage in OFFLINE_STAGES:
            code = _offline(a.stage, a, diag, stop)
            return code
        features = STAGES[a.stage]
        if a.enable is not None:
            features = frozenset(x.strip() for x in a.enable.split(",") if x.strip())
            if features - FEATURES:
                print(f"configuration error: unknown --enable values {sorted(features - FEATURES)}", file=sys.stderr)
                code = EXIT_CONFIG
                return code
        over: dict = {"tp": a.tp, "pp": a.pp, "max_model_len": a.max_model_len}
        if a.assigned_gpus:
            try:
                over["assigned_gpus"] = tuple(int(x) for x in a.assigned_gpus.split(","))
            except ValueError:
                print("configuration error: --assigned-gpus must be a comma list of integers", file=sys.stderr)
                code = EXIT_CONFIG
                return code
        if a.mode:
            over["mode"] = a.mode
        if a.model:
            over["served_model"] = a.model
        for flag, attr in ((a.gpu_interval, "gpu_interval_s"), (a.vllm_interval, "vllm_interval_s"), (a.upload_interval, "upload_interval_s")):
            if flag is not None:
                over[attr] = flag
        try:
            cfg = Config.from_env(**over)
        except ConfigError as e:
            print(f"configuration error: {e}", file=sys.stderr)
            diag.emit("config_error")
            code = EXIT_CONFIG
            return code
        if cfg.mode == "mock":
            cfg.served_model = cfg.served_model or "mock-model"
        c = build(cfg, features=features, diag=diag)
        diag.emit("built", mode=cfg.mode, is_mock=c.is_mock, features=sorted(c.features), sdk_identity_fields=sorted(c.sdk_identity))
        try:
            if not stop.is_set():
                c.start()
        except RuntimeError:
            if not stop.is_set():
                raise
            diag.emit("session_ending", reason="parent_exited" if orphaned.is_set() else "stop_signal")
            diag.emit("stopped_before_registration")
            code = EXIT_OK
            return code
        except AuthError as e:
            print(f"registration refused: HTTP {e.status} {e.code} (check the runtime key)", file=sys.stderr)
            diag.emit("register_auth_error", status=e.status, code=e.code)
            code = EXIT_AUTH
            return code
        except ApiError as e:
            hint = " (this key belongs to a MOCK runtime; create a runtime with Mock off)" if e.code == "mock_mismatch" else ""
            print(f"registration failed: HTTP {e.status} {e.code}{hint}", file=sys.stderr)
            diag.emit("register_api_error", status=e.status, code=e.code)
            code = EXIT_API
            return code
        logging.getLogger("enigma").info("connected as runtime %s (%s mode, stage %s); Ctrl-C to stop", c.runtime_id, cfg.mode, a.stage)
        write_status(a.status_file, c, "running", a.stage)
        if a.stage != "register":
            deadline = None if a.duration <= 0 else time.monotonic() + a.duration
            next_status = time.monotonic() + STATUS_EVERY_S
            while not stop.is_set() and not c.stop_event.is_set() and (deadline is None or time.monotonic() < deadline):
                stop.wait(0.5)
                if time.monotonic() >= next_status:
                    write_status(a.status_file, c, "running", a.stage)
                    next_status = time.monotonic() + STATUS_EVERY_S
        reason = "parent_exited" if orphaned.is_set() else "stop_signal" if stop.is_set() else "fatal" if c.stop_event.is_set() else "duration_elapsed"
        diag.emit("session_ending", reason=reason)
        write_status(a.status_file, c, "stopping", a.stage)
        t0 = time.monotonic()
        c.stop()
        diag.emit("stopped", took_s=round(time.monotonic() - t0, 2), stats=dict(c.stats))
        if c.gpu is not None:
            c.gpu.close()
        c.spool.cleanup_if_empty()
        code = EXIT_FATAL if c.fatal else EXIT_OK
        write_status(a.status_file, c, "stopped", a.stage, exit_code=code)
        return code
    except SystemExit as e:                                                        # e.g. build() refusing a forbidden local GPU
        if isinstance(e.code, int):
            code = e.code
        else:
            print(e.code, file=sys.stderr)
            code = EXIT_REFUSED
        return code
    except BaseException:                                                          # the log must never say exit 0 while the process dies with a traceback
        code = EXIT_FATAL
        raise
    finally:
        diag.emit("process_exit", code=code)
        if c is not None or a.stage not in OFFLINE_STAGES:
            _summary(a.stage, code, c)
        if fh is not None:
            fh.close()
        diag.close()


if __name__ == "__main__":
    raise SystemExit(main())
