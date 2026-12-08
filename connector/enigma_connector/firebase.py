"""Firebase backend for the connector (Firebase Spark: no Enigma server exists).

The GPU host authenticates as a dedicated, revocable Firebase Auth user (a *runtime identity*) with the Identity Toolkit REST API and
talks to Cloud Firestore over REST with that user's ID token, so every write is checked by the production Security Rules
(firebase/firestore.rules). No service account, Admin SDK credential or owner OAuth token is ever used here.

``FirebaseApi`` exposes the same ``post(path, body)`` / ``get(path)`` surface as ``http.ApiClient`` and maps each former
``/api/v1/*`` runtime endpoint onto Firestore reads and atomic commits. Concurrency control replaces PostgreSQL row locks with
optimistic preconditions (``currentDocument.updateTime``); the Security Rules independently enforce every transition, lease
fencing (``attempt``), gap-free event order and terminal-state immutability, so a bug here cannot corrupt shared state.

No required third-party packages. If ``httpx`` is present (it is on Kaggle) connections are reused, see ``transport``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .http import ApiError, AuthError, Transient
from .transport import default_opener, opener_name

TOKEN_PREFIX = "efb1."
SERVER_TIME = object()                     # sentinel -> setToServerValue REQUEST_TIME (== request.time in the rules)
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TERMINAL = ("succeeded", "failed", "cancelled", "expired")
CAP_EVENTS, CAP_TEXT_CHARS, MAX_EVENTS_PER_DOC = 5000, 60000, 64
RECOVERY_INTERVAL_S = 10.0                 # how often claim() also looks for expired leases of earlier workers (lease: 30 s)


class QuotaExhausted(Transient):
    """Firestore RESOURCE_EXHAUSTED (Spark daily quota or rate). Retried with long back-off; never 'fixed' by enabling billing."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


MISSING_INDEX = "missing_index"


def _is_missing_index(status: str, msg: str) -> bool:
    """FAILED_PRECONDITION is ALSO what a stale ``currentDocument.updateTime`` returns (an optimistic-concurrency conflict). A query that needs a
    composite index that is absent or still building is a configuration error, never a retryable race: it is classified separately."""
    return status == "FAILED_PRECONDITION" and ("requires an index" in msg or "index is currently building" in msg)


# ---------------------------------------------------------------------------------------------------------------- credential
def parse_runtime_token(token: str) -> dict:
    """``efb1.<base64url(json)>`` issued once by the Enigma console (Runtimes -> Create). Keys: k apiKey, p projectId, e email,
    s password, w workspaceId, j projectId(Enigma), r runtimeId. The whole string is a secret: keep it in Kaggle Secrets only."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise ValueError("not an Enigma Firebase runtime token")
    raw = token[len(TOKEN_PREFIX):]
    try:
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise ValueError("malformed Enigma Firebase runtime token") from None
    need = ("k", "p", "e", "s", "w", "j", "r")
    if not isinstance(d, dict) or any(not isinstance(d.get(k), str) or not d.get(k) for k in need):
        raise ValueError("Enigma Firebase runtime token is missing fields")
    return {k: d[k] for k in need}


def make_runtime_token(api_key: str, firebase_project: str, email: str, password: str, workspace_id: str, project_id: str, runtime_id: str) -> str:
    body = json.dumps({"k": api_key, "p": firebase_project, "e": email, "s": password, "w": workspace_id, "j": project_id, "r": runtime_id},
                      separators=(",", ":")).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(body).decode().rstrip("=")


# ---------------------------------------------------------------------------------------------------------------- value codec
def _ts_str(d: datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def encode(v: Any) -> dict:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, datetime):
        return {"timestampValue": _ts_str(v)}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): encode(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [encode(x) for x in v]}}
    raise TypeError(f"cannot encode {type(v).__name__}")


def parse_ts(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    if "." in s:                                            # Firestore emits up to 9 fractional digits; Python accepts 6
        head, rest = s.split(".", 1)
        frac, tz = rest[:rest.index("+")] if "+" in rest else rest, rest[rest.index("+"):] if "+" in rest else ""
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    return datetime.fromisoformat(s)


def decode(v: dict) -> Any:
    (k, x), = v.items()
    if k == "nullValue":
        return None
    if k == "integerValue":
        return int(x)
    if k == "doubleValue":
        return float(x)
    if k == "timestampValue":
        return parse_ts(x)
    if k == "mapValue":
        return {a: decode(b) for a, b in (x.get("fields") or {}).items()}
    if k == "arrayValue":
        return [decode(y) for y in (x.get("values") or [])]
    return x                                                # booleanValue, stringValue, referenceValue, bytesValue


def decode_doc(d: dict) -> dict:
    out = {a: decode(b) for a, b in (d.get("fields") or {}).items()}
    out["_name"], out["_updateTime"] = d.get("name"), d.get("updateTime")
    return out


# ---------------------------------------------------------------------------------------------------------------- transport
class FirebaseSession:
    """ID-token lifecycle + Firestore REST transport for one runtime identity. Tokens are never logged or repr'd."""

    def __init__(self, cred: dict, *, opener: Callable | None = None, timeout: float = 15.0, clock: Callable[[], float] = time.time):
        self.cred, self._open, self.timeout, self.clock = cred, opener or default_opener(), timeout, clock
        self._id_token: str | None = None
        self._refresh: str | None = None
        self._exp = 0.0
        self.uid: str | None = None
        self.server_offset_s = 0.0                        # server time - local time, learned from commit responses
        self._lock = threading.Lock()
        auth_emu, fs_emu = os.environ.get("FIREBASE_AUTH_EMULATOR_HOST"), os.environ.get("FIRESTORE_EMULATOR_HOST")
        self.auth_base = f"http://{auth_emu}/identitytoolkit.googleapis.com/v1" if auth_emu else "https://identitytoolkit.googleapis.com/v1"
        self.token_base = f"http://{auth_emu}/securetoken.googleapis.com/v1" if auth_emu else "https://securetoken.googleapis.com/v1"
        root = f"http://{fs_emu}/v1" if fs_emu else "https://firestore.googleapis.com/v1"
        self.db = f"projects/{cred['p']}/databases/(default)"
        self.docs_url = f"{root}/{self.db}/documents"
        self.docs_name = f"{self.db}/documents"

    def __repr__(self) -> str:                             # never leak the credential
        return f"FirebaseSession(project={self.cred['p']!r}, runtime={self.cred['r']!r})"

    @property
    def http_name(self) -> str:
        return opener_name(self._open)

    def close(self) -> None:
        close = getattr(self._open, "close", None)
        if close:
            close()

    # -- raw http
    def _http(self, method: str, url: str, body: Any = None, headers: dict | None = None, form: bool = False) -> dict:
        if form:
            data, ctype = urllib.parse.urlencode(body).encode(), "application/x-www-form-urlencoded"
        else:
            data, ctype = (None if body is None else json.dumps(body, separators=(",", ":")).encode()), "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype, "User-Agent": "enigma-connector-firebase/0.2", **(headers or {})})
        try:
            with self._open(req, timeout=self.timeout) as r:
                raw = r.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise Transient("response_too_large")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read(65536).decode("utf-8", "replace")).get("error", {})
            except (ValueError, AttributeError):
                err = {}
            status, msg = err.get("status", ""), str(err.get("message", ""))
            if e.code == 429 or status == "RESOURCE_EXHAUSTED":
                try:
                    after = float((e.headers or {}).get("Retry-After", ""))
                except (TypeError, ValueError):
                    after = None
                raise QuotaExhausted(f"{e.code} RESOURCE_EXHAUSTED", after) from None
            if e.code >= 500 or status in ("UNAVAILABLE", "DEADLINE_EXCEEDED", "ABORTED"):
                raise Transient(f"{e.code} {status or 'server_error'}") from None
            if _is_missing_index(status, msg):                       # the console URL is dropped: it is long and adds nothing to a log line
                raise ApiError(e.code, MISSING_INDEX, "Firestore query requires a composite index that is missing or still building") from None
            raise ApiError(e.code, status or msg.split(" ")[0] or "http_error", msg[:200]) from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            raise Transient(type(e).__name__) from None

    # -- auth
    def _sign_in(self) -> None:
        try:
            r = self._http("POST", f"{self.auth_base}/accounts:signInWithPassword?key={urllib.parse.quote(self.cred['k'])}",
                           {"email": self.cred["e"], "password": self.cred["s"], "returnSecureToken": True})
        except ApiError as e:                                # INVALID_LOGIN_CREDENTIALS / USER_DISABLED / ...: fatal
            raise AuthError(401, "runtime_sign_in_rejected", e.code) from None
        self._take(r.get("idToken"), r.get("refreshToken"), r.get("expiresIn"), r.get("localId"))

    def _refresh_token(self) -> None:
        try:
            r = self._http("POST", f"{self.token_base}/token?key={urllib.parse.quote(self.cred['k'])}",
                           {"grant_type": "refresh_token", "refresh_token": self._refresh}, form=True)
        except ApiError as e:                                # TOKEN_EXPIRED / USER_DISABLED: Auth user revoked by the admin
            raise AuthError(401, "runtime_refresh_rejected", e.code) from None
        self._take(r.get("id_token"), r.get("refresh_token"), r.get("expires_in"), r.get("user_id"))

    def _take(self, idt, rt, exp, uid) -> None:
        if not idt or not rt:
            raise Transient("auth_response_incomplete")
        self._id_token, self._refresh, self.uid = idt, rt, uid or self.uid
        self._exp = self.clock() + float(exp or 3600) - 300          # refresh 5 min early

    def token(self) -> str:
        with self._lock:
            if self._id_token is None:
                self._sign_in()
            elif self.clock() >= self._exp:
                self._refresh_token()
            return self._id_token                                     # type: ignore[return-value]

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock() + self.server_offset_s, tz=timezone.utc)

    # -- firestore
    def _fs(self, method: str, url: str, body: Any = None) -> dict:
        try:
            return self._http(method, url, body, {"Authorization": f"Bearer {self.token()}"})
        except ApiError as e:
            if e.status == 401:                                       # token expired between check and use: refresh once
                with self._lock:
                    self._exp = 0
                return self._http(method, url, body, {"Authorization": f"Bearer {self.token()}"})
            raise

    def get(self, path: str) -> dict | None:
        try:
            return decode_doc(self._fs("GET", f"{self.docs_url}/{path}"))
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    def query(self, parent: str, collection: str, filters: list[tuple[str, str, Any]], order: list[tuple[str, str]] | None = None, limit: int = 10) -> list[dict]:
        def ff(f, op, v):
            return {"fieldFilter": {"field": {"fieldPath": f}, "op": op, "value": encode(v)}}
        where = ff(*filters[0]) if len(filters) == 1 else {"compositeFilter": {"op": "AND", "filters": [ff(*f) for f in filters]}}
        sq: dict = {"from": [{"collectionId": collection}], "where": where, "limit": limit}
        if order:
            sq["orderBy"] = [{"field": {"fieldPath": f}, "direction": d} for f, d in order]
        rows = self._fs("POST", f"{self.docs_url}/{parent}:runQuery", {"structuredQuery": sq})
        return [decode_doc(r["document"]) for r in rows if isinstance(r, dict) and r.get("document")]

    def write(self, path: str, fields: dict, *, mask: bool = True, exists: bool | None = None, update_time: str | None = None) -> dict:
        """One Write. SERVER_TIME values become REQUEST_TIME transforms. mask=True: patch only these fields."""
        plain = {k: v for k, v in fields.items() if v is not SERVER_TIME}
        w: dict = {"update": {"name": f"{self.docs_name}/{path}", "fields": {k: encode(v) for k, v in plain.items()}}}
        if mask:
            w["updateMask"] = {"fieldPaths": list(plain)}
        st = [k for k, v in fields.items() if v is SERVER_TIME]
        if st:
            w["updateTransforms"] = [{"fieldPath": k, "setToServerValue": "REQUEST_TIME"} for k in st]
        if update_time:
            w["currentDocument"] = {"updateTime": update_time}
        elif exists is not None:
            w["currentDocument"] = {"exists": exists}
        return w

    def commit(self, writes: list[dict]) -> datetime:
        return self.commit_results(writes)[0]

    def commit_results(self, writes: list[dict]) -> tuple[datetime, list[str | None]]:
        """Commit and also return each written document's new ``updateTime`` (None if the server did not report one)."""
        r = self._fs("POST", f"{self.docs_url}:commit", {"writes": writes})
        t = parse_ts(r["commitTime"])
        self.server_offset_s = t.timestamp() - self.clock()                   # keeps lease timestamps inside the rules' window
        results = r.get("writeResults") or []
        return t, [(results[i] or {}).get("updateTime") if i < len(results) else None for i in range(len(writes))]


def _denied(e: Exception) -> bool:
    return isinstance(e, ApiError) and e.status == 403


def _precondition(e: Exception) -> bool:
    """A lost optimistic-concurrency race or an already-existing document. Never a missing index."""
    return isinstance(e, ApiError) and e.code != MISSING_INDEX and (e.status in (409, 412) or e.code in ("FAILED_PRECONDITION", "ALREADY_EXISTS", "ABORTED"))


# ---------------------------------------------------------------------------------------------------------------- endpoint adapter
class FirebaseApi:
    """Drop-in for ``ApiClient`` used by ``Connector`` and ``JobExecutor``. Each method returns the JSON the former FastAPI route returned."""

    def __init__(self, cfg, session: FirebaseSession | None = None):
        self.cfg = cfg
        self.cred = parse_runtime_token(cfg.token)
        self.s = session or FirebaseSession(self.cred, timeout=cfg.request_timeout_s)
        self.ws, self.project, self.rt = self.cred["w"], self.cred["j"], self.cred["r"]
        self.base = f"workspaces/{self.ws}"
        self._jobs: dict[str, dict] = {}                 # job_id -> {owner, attempt, text_parts} for leases held by this process
        self._last_sweep = 0.0
        self._last_recovery = float("-inf")
        self._ident: dict | None = None
        self.on_event: Callable[..., None] | None = None  # set by the Connector: sanitised lifecycle events into its diagnostic log
        self.run_id: str | None = None
        self._completions: dict[str, dict] = {}           # job_id -> what this process tried to commit (hash, final_seq, attempt)

    def _emit(self, event: str, **fields: Any) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event, **fields)
            except Exception:                            # noqa: BLE001 - evidence must never break the runtime
                pass

    # ---- routing (same paths as the FastAPI runtime plane)
    def post(self, path: str, body: Any = None) -> dict:
        body = body or {}
        p = path.removeprefix("/api/v1/")
        try:
            if p == "runtimes/register":
                return self.register(body)
            if p.startswith("runtimes/") and p.endswith("/heartbeat"):
                return self.heartbeat()
            if p == "telemetry/batch":
                return self.telemetry(body)
            if p == "jobs/claim":
                return self.claim(int(body.get("lease_seconds", self.cfg.lease_seconds)))
            if p.startswith("jobs/"):
                _, job_id, action = p.split("/", 2)
                if action == "events":
                    return self.events(job_id, body["events"], int(body.get("lease_seconds", self.cfg.lease_seconds)))
                if action == "complete":
                    return self.complete(job_id, int(body["final_seq"]), body["text_sha256"], body.get("result") or {})
                if action == "fail":
                    return self.fail(job_id, body.get("code", "connector_error"), body.get("message", ""), bool(body.get("retryable")))
                if action == "ack-cancel":
                    return self.ack_cancel(job_id)
            if p == "diag/events":
                return self.diag(body)
        except ApiError as e:
            if _denied(e):
                self._classify_denial()
            raise
        raise ApiError(404, "not_found", f"no Firebase mapping for {path}")

    def get(self, path: str) -> dict:
        if path.removeprefix("/api/v1/") == "runtimes/me":
            return self.whoami()
        raise ApiError(404, "not_found", f"no Firebase mapping for {path}")

    def _classify_denial(self) -> None:
        """A rules denial is either 'this identity is revoked/expired/disabled' (fatal) or an invalid transition (job-level)."""
        try:
            ident = self.s.get(f"runtimeIdentities/{self.s.uid}") if self.s.uid else None
            rt = self.s.get(f"{self.base}/runtimes/{self.rt}") if ident else None
        except ApiError:
            ident, rt = None, None
        exp = ident.get("expiresAt") if ident else None
        if not ident or ident.get("revoked") or (exp and exp <= self.s.now()) or not rt or rt.get("disabled"):
            raise AuthError(403, "runtime_revoked", "runtime identity revoked, expired or disabled") from None

    # ---- identity / registration
    def identity(self) -> dict:
        self.s.token()
        ident = self.s.get(f"runtimeIdentities/{self.s.uid}")
        if not ident or ident.get("revoked") or ident.get("workspaceId") != self.ws or ident.get("runtimeId") != self.rt:
            raise AuthError(403, "runtime_identity_unbound", "this Firebase user is not bound to the runtime in the token")
        self._ident = ident
        return ident

    def whoami(self) -> dict:
        ident = self.identity()
        rt = self.s.get(f"{self.base}/runtimes/{self.rt}") or {}
        return {"runtime_id": self.rt, "project_id": ident.get("projectId"), "is_mock": bool(ident.get("isMock")), "status": "registered" if rt.get("registeredAt") else "never_connected",
                "backend": "firebase", "firebase_project": self.cred["p"], "database": "(default)", "workspace_id": self.ws, "token_project_id": self.project,
                "runtime_name": rt.get("name"), "runtime_project_id": rt.get("projectId"), "disabled": bool(rt.get("disabled")),
                "registered_at": rt.get("registeredAt"), "last_heartbeat_at": rt.get("lastHeartbeatAt"), "active_run_id": rt.get("activeRunId")}

    def scope_problems(self, who: dict | None = None) -> list[str]:
        """Every way the token's (workspace, project, runtime) disagrees with Firestore. Empty = consistent. Read-only, runtime identity only."""
        w = who or self.whoami()
        bad = []
        if w.get("project_id") != self.project:
            bad.append(f"identity project {str(w.get('project_id'))[:8]} != token project {self.project[:8]}")
        if w.get("runtime_project_id") != self.project:
            bad.append(f"runtime document project {str(w.get('runtime_project_id'))[:8]} != token project {self.project[:8]}")
        if w.get("disabled"):
            bad.append("runtime is disabled")
        if w.get("runtime_name") is None:
            bad.append("runtime document not readable")
        return bad

    def register(self, b: dict) -> dict:
        ident = self.identity()
        if bool(b.get("is_mock")) != bool(ident.get("isMock")):
            raise ApiError(409, "mock_mismatch", "this credential was issued for a " + ("mock" if ident.get("isMock") else "real") + " runtime")
        run_id = uuid.uuid4().hex
        writes = []
        for old in self.s.query(self.base, "runs", [("runtimeId", "EQUAL", self.rt), ("status", "EQUAL", "active")], limit=20):
            writes.append(self.s.write(old["_name"].split("/documents/", 1)[1], {"status": "aborted", "endedAt": SERVER_TIME}, update_time=old["_updateTime"]))
        writes.append(self.s.write(f"{self.base}/runs/{run_id}", {
            "projectId": self.project, "runtimeId": self.rt, "kind": "session", "isMock": bool(ident.get("isMock")), "model": b.get("served_model"),
            "tp": b.get("tp"), "pp": b.get("pp"), "maxModelLen": b.get("max_model_len"), "status": "active", "startedAt": SERVER_TIME, "endedAt": None, "summary": {}},
            mask=False, exists=False))
        caps = dict(b.get("capabilities") or {})
        caps["gpus"] = b.get("gpus") or []
        if b.get("parallelism"):
            caps["parallelism"] = dict(b["parallelism"])
        writes.append(self.s.write(f"{self.base}/runtimes/{self.rt}", {
            "servedModel": b.get("served_model") or "unknown", "tp": b.get("tp"), "pp": b.get("pp"), "maxModelLen": b.get("max_model_len"),
            "capabilities": caps, "binaryIdentity": {k: str(v) for k, v in (b.get("sdk") or {}).items() if v is not None},
            "lastHeartbeatAt": SERVER_TIME, "registeredAt": SERVER_TIME, "activeRunId": run_id}))
        self._emit("registration_started", run_id=run_id, aborted_runs=len(writes) - 2)
        self.s.commit(writes)
        self._emit("registration_committed", run_id=run_id)
        verified = self.verify_registration(run_id)
        self.run_id = run_id
        self._emit("registration_verified", run_id=run_id, project_id=self.project, runtime_name=verified["runtime_name"])
        self._audit("runtime.register", "runtime", self.rt, {"is_mock": bool(ident.get("isMock")), "connector_version": str(b.get("connector_version", ""))[:40]})
        return {"runtime_id": self.rt, "run_id": run_id, "workspace_id": self.ws, "project_id": self.project, "runtime_name": verified["runtime_name"], "verified": True}

    def verify_registration(self, run_id: str) -> dict:
        """Read-after-write with the runtime's own identity: a 200 from :commit is not accepted as proof. The runtime document must name THIS run, in
        THIS project, with server-set registeredAt/lastHeartbeatAt, and the run document must exist, be active and belong to this runtime and project."""
        rt = self.s.get(f"{self.base}/runtimes/{self.rt}")
        run = self.s.get(f"{self.base}/runs/{run_id}")
        bad = []
        if rt is None:
            bad.append("runtime document missing")
        else:
            if rt.get("activeRunId") != run_id:
                bad.append("runtime.activeRunId is not this run")
            if rt.get("projectId") != self.project:
                bad.append("runtime.projectId differs from the key's project")
            if not isinstance(rt.get("registeredAt"), datetime) or not isinstance(rt.get("lastHeartbeatAt"), datetime):
                bad.append("registeredAt/lastHeartbeatAt not server timestamps")
            if rt.get("disabled"):
                bad.append("runtime is disabled")
        if run is None:
            bad.append("run document missing")
        elif run.get("runtimeId") != self.rt or run.get("projectId") != self.project or run.get("status") != "active":
            bad.append("run document does not match this runtime/project or is not active")
        if bad:
            raise ApiError(409, "registration_unverified", "; ".join(bad))
        return {"runtime_name": rt.get("name"), "registered_at": rt.get("registeredAt")}

    def end_run(self, status: str = "ended") -> bool:
        """Close this session's run on a clean stop (rules: active -> ended|aborted, runtime-owned). Historical runs then read 'ended', not 'active'."""
        if not self.run_id or status not in ("ended", "aborted"):
            return False
        path = f"{self.base}/runs/{self.run_id}"
        run = self.s.get(path)
        if not run or run.get("status") != "active":
            return False
        self.s.commit([self.s.write(path, {"status": status, "endedAt": SERVER_TIME}, update_time=run["_updateTime"])])
        self._emit("run_ended", run_id=self.run_id, status=status)
        return True

    def heartbeat(self) -> dict:
        t = self.s.commit([self.s.write(f"{self.base}/runtimes/{self.rt}", {"lastHeartbeatAt": SERVER_TIME})])
        return {"server_time": t.isoformat()}

    def _audit(self, action: str, ttype: str | None, tid: str | None, meta: dict) -> None:
        try:
            self.s.commit([self.s.write(f"{self.base}/audit/{uuid.uuid4().hex}", {"actor": f"runtime:{self.rt}", "action": action, "targetType": ttype,
                                                                                  "targetId": tid, "meta": meta, "at": SERVER_TIME}, mask=False, exists=False)])
        except (ApiError, Transient):
            pass                                                     # audit is best-effort, never blocks the runtime

    # ---- telemetry: one bounded doc per batch (the quota unit); id = runtime + batch id makes retries idempotent
    def telemetry(self, b: dict) -> dict:
        gpu, vl = list(b.get("gpu") or []), list(b.get("vllm") or [])
        now = self.s.now()
        rows = []
        for r in gpu + vl:
            t = parse_ts(r["captured_at"]) if isinstance(r.get("captured_at"), str) else r.get("captured_at")
            if not isinstance(t, datetime) or t > now + timedelta(seconds=55) or t < now - timedelta(hours=23, minutes=59):
                raise ApiError(422, "timestamp_out_of_range", "captured_at must be within the last 24 h and not in the future")
            rows.append(t)
        if not rows:
            return {"duplicate": False, "gpu_rows": 0, "vllm_rows": 0}
        if len(gpu) > 600 or len(vl) > 120:
            raise ApiError(413, "batch_too_large", "batch too large")
        batch_id = str(b["batch_id"])
        conv = lambda r: {k: (parse_ts(v) if k == "captured_at" and isinstance(v, str) else v) for k, v in r.items()}   # noqa: E731
        doc = {"projectId": self.project, "runtimeId": self.rt, "runId": b.get("run_id"), "batchId": batch_id, "isMock": bool((self._ident or self.identity()).get("isMock")),
               "firstAt": min(rows), "lastAt": max(rows), "gpu": [conv(r) for r in gpu], "vllm": [conv(r) for r in vl], "receivedAt": SERVER_TIME}
        path = f"{self.base}/telemetry/{self.rt}_{batch_id}"
        try:
            self.s.commit([self.s.write(path, doc, mask=False, exists=False)])
        except ApiError as e:
            if (_precondition(e) or _denied(e)) and self.s.get(path) is not None:
                return {"duplicate": True, "gpu_rows": 0, "vllm_rows": 0}
            if _denied(e) and b.get("run_id"):
                raise ApiError(404, "run_not_found", "run not found") from None
            raise
        return {"duplicate": False, "gpu_rows": len(gpu), "vllm_rows": len(vl)}

    # ---- jobs
    def _job_path(self, job_id: str) -> str:
        return f"{self.base}/jobs/{job_id}"

    def _sweep(self) -> None:
        """Housekeeping the server used to do (enigma_expire_jobs), bounded: a few documents, at most every 60 s."""
        if time.monotonic() - self._last_sweep < 60:
            return
        self._last_sweep = time.monotonic()
        now = self.s.now()
        for j in self.s.query(self.base, "jobs", [("runtimeId", "EQUAL", self.rt), ("status", "IN", ["claimed", "running", "cancel_requested"])], limit=10):
            le = j.get("leaseExpiresAt")
            if not le or le >= now:
                continue
            path = j["_name"].split("/documents/", 1)[1]
            deadline = j["createdAt"] + timedelta(seconds=600)
            if j["status"] == "cancel_requested":
                upd = {"status": "cancelled", "finishedAt": SERVER_TIME}
            elif j["attempt"] >= j["maxAttempts"] or deadline < now:
                upd = {"status": "failed", "finishedAt": SERVER_TIME, "errorCode": "lease_expired", "errorMessage": "runtime stopped responding and no attempts remain", "leaseExpiresAt": None}
            else:
                continue                                              # re-claimable: claim() picks it up
            try:
                self.s.commit([self.s.write(path, upd, update_time=j["_updateTime"])])
            except ApiError:
                pass

    def claim(self, lease_seconds: int) -> dict:
        lease_s = min(max(lease_seconds, 5), 110)
        try:
            self._sweep()
        except (ApiError, Transient):
            pass
        now = self.s.now()
        cands = self.s.query(self.base, "jobs", [("runtimeId", "EQUAL", self.rt), ("status", "EQUAL", "pending")], [("createdAt", "ASCENDING")], limit=5)
        # Expired leases are rare, and an empty query still costs a read: look for them on a timer, not on every poll.
        if time.monotonic() - self._last_recovery >= RECOVERY_INTERVAL_S:
            self._last_recovery = time.monotonic()
            cands += [j for j in self.s.query(self.base, "jobs", [("runtimeId", "EQUAL", self.rt), ("status", "IN", ["claimed", "running"]),
                                                                  ("leaseExpiresAt", "LESS_THAN", now)], [("leaseExpiresAt", "ASCENDING")], limit=3)
                      if j["attempt"] < j["maxAttempts"]]
        for j in cands:
            path = j["_name"].split("/documents/", 1)[1]
            job_id = path.rsplit("/", 1)[1]
            if j["createdAt"] + timedelta(seconds=600) <= now:
                if j["status"] == "pending":
                    try:
                        self.s.commit([self.s.write(path, {"status": "expired", "finishedAt": SERVER_TIME, "errorCode": "deadline",
                                                           "errorMessage": "job was not completed before its deadline"}, update_time=j["_updateTime"])])
                    except ApiError:
                        pass
                continue
            attempt = int(j["attempt"]) + 1
            lease_until = self.s.now() + timedelta(seconds=lease_s)
            try:
                _, (claimed_at,) = self.s.commit_results([self.s.write(path, {"status": "claimed", "attempt": attempt, "leaseOwner": self.cfg.instance_id,
                                                                              "leaseExpiresAt": lease_until, "claimedAt": SERVER_TIME, "firstTokenAt": None},
                                                                       update_time=j["_updateTime"])])
            except ApiError as e:
                if _precondition(e) or _denied(e):
                    continue                                          # lost the race (another worker) or no longer claimable
                raise
            req = j["request"]
            self._jobs[job_id] = {"owner": self.cfg.instance_id, "attempt": attempt, "parts": [], "text_chars": 0}
            if claimed_at:                                            # what the document looks like now: the first events() needs no read
                self._jobs[job_id]["doc"] = {**j, "status": "claimed", "attempt": attempt, "leaseOwner": self.cfg.instance_id,
                                             "leaseExpiresAt": lease_until, "firstTokenAt": None, "_updateTime": claimed_at}
            self._emit("job_claimed", job_id=job_id, attempt=attempt, runtime_id=self.rt, run_id=self.run_id, project_id=str(j.get("projectId", "")))
            return {"job": {"job_id": job_id, "conversation_id": j["conversationId"], "attempt": attempt, "lease_expires_at": lease_until.isoformat(),
                            "next_event_seq": int(j["lastEventSeq"]) + 1,
                            "request": {"messages": req["messages"], "max_tokens": req["maxTokens"], "temperature": req["temperature"], "model": req.get("model")}},
                    "poll_after_ms": 0}
        return {"job": None, "poll_after_ms": 1000}

    def _held(self, job_id: str, j: dict | None) -> dict:
        """Lease checks the SQL functions did, done before writing (the rules re-check them)."""
        if j is None:
            raise ApiError(404, "not_found", "not found")
        if j["status"] in TERMINAL:
            raise ApiError(409, "job_terminal", "job is terminal", {"status": j["status"]})
        mine = self._jobs.get(job_id)
        le = j.get("leaseExpiresAt")
        if not mine or j.get("leaseOwner") != mine["owner"] or int(j["attempt"]) != mine["attempt"] or not le or le <= self.s.now():
            raise ApiError(409, "lease_lost", "lease lost")
        return mine

    def events(self, job_id: str, events: list[dict], lease_seconds: int) -> dict:
        lease_s = min(max(lease_seconds, 5), 110)
        for _ in range(4):                                            # optimistic concurrency: re-read on precondition failure
            # Hot path: reuse the document as this process last wrote it. The updateTime precondition makes the commit fail if anyone
            # else (a Stop button, an expiry) changed it since, and the next iteration then reads the real document.
            held = self._jobs.get(job_id) or {}
            j = held.pop("doc", None)
            cached = j is not None and j.get("leaseExpiresAt") is not None and j["leaseExpiresAt"] > self.s.now()
            if not cached:
                j = self.s.get(self._job_path(job_id))
            mine = self._held(job_id, j)
            last = int(j["lastEventSeq"])
            evs = sorted(events, key=lambda e: int(e["event_seq"]))
            dups = sum(1 for e in evs if int(e["event_seq"]) <= last)
            fresh = [e for e in evs if int(e["event_seq"]) > last]
            if cached and (not fresh or int(fresh[0]["event_seq"]) != last + 1):
                continue                                              # duplicates or a gap are judged against the real document only
            if not fresh:
                return {"last_event_seq": last, "accepted": 0, "duplicates": dups, "cancel_requested": j["status"] == "cancel_requested"}
            if int(fresh[0]["event_seq"]) != last + 1:
                raise ApiError(409, "sequence_gap", "sequence gap", {"expected_seq": last + 1, "last_event_seq": last})
            run = [fresh[0]]
            for e in fresh[1:MAX_EVENTS_PER_DOC]:
                if int(e["event_seq"]) != int(run[-1]["event_seq"]) + 1:
                    break
                run.append(e)
            text_chars, parts, has_delta = int(j.get("textChars") or 0), list(mine["parts"]), False
            for e in run:
                kind = e.get("kind") or "delta"
                if kind == "reset":
                    text_chars, parts = 0, []
                elif kind == "delta":
                    has_delta = True
                    text_chars += len(e.get("text") or "")
                    parts.append(e.get("text") or "")
            count = int(j["eventCount"]) + len(run)
            if cached and (count > CAP_EVENTS or text_chars > CAP_TEXT_CHARS):
                continue
            if count > CAP_EVENTS or text_chars > CAP_TEXT_CHARS:
                self.s.commit([self.s.write(self._job_path(job_id), {"status": "failed", "finishedAt": SERVER_TIME, "errorCode": "cap_exceeded",
                                                                     "errorMessage": "job output exceeded the event or text cap", "leaseExpiresAt": None}, update_time=j["_updateTime"])])
                raise ApiError(413, "job_cap_exceeded", "job cap exceeded")
            first, lastseq = int(run[0]["event_seq"]), int(run[-1]["event_seq"])
            doc = {"firstSeq": first, "lastSeq": lastseq, "attempt": mine["attempt"], "receivedAt": SERVER_TIME,
                   "events": [{"seq": int(e["event_seq"]), "kind": e.get("kind") or "delta", "text": e.get("text"), "chunkCount": e.get("chunk_count"),
                               "emittedAt": e.get("emitted_at")} for e in run]}
            upd = {"lastEventSeq": lastseq, "eventCount": count, "textChars": text_chars,
                   "status": "cancel_requested" if j["status"] == "cancel_requested" else "running", "leaseExpiresAt": self.s.now() + timedelta(seconds=lease_s)}
            if has_delta and j.get("firstTokenAt") is None:
                upd["firstTokenAt"] = SERVER_TIME
            try:
                _, (_, job_updated) = self.s.commit_results([self.s.write(f"{self._job_path(job_id)}/events/{first}", doc, mask=False, exists=False),
                                                             self.s.write(self._job_path(job_id), upd, update_time=j["_updateTime"])])
            except ApiError as e:
                if _precondition(e) or (cached and _denied(e)):       # a stale cache can be refused by the rules before the precondition
                    continue
                raise
            mine["parts"], mine["text_chars"] = parts, text_chars
            if job_updated:
                mine["doc"] = {**j, **upd, "firstTokenAt": j.get("firstTokenAt") or ("committed" if has_delta else None), "_updateTime": job_updated}
            if has_delta:
                self._emit("job_events_committed", job_id=job_id, first_seq=first, last_seq=lastseq, attempt=mine["attempt"])
            return {"last_event_seq": lastseq, "accepted": len(run), "duplicates": dups, "first_new_seq": first,
                    "cancel_requested": j["status"] == "cancel_requested"}
        raise Transient("job_contended")

    def complete(self, job_id: str, final_seq: int, text_sha256: str, result: dict) -> dict:
        for _ in range(4):                                            # a user pressing Stop changes updateTime: re-read and re-check
            j = self.s.get(self._job_path(job_id))
            if j and j["status"] == "succeeded":
                if (j.get("result") or {}).get("textSha256") == text_sha256:
                    self._jobs.pop(job_id, None)
                    self._emit("job_completed", job_id=job_id, final_seq=final_seq, idempotent=True)
                    return {"status": "succeeded", "idempotent": True, "assistant_message_id": j.get("assistantMessageId")}
                raise ApiError(409, "conflict", "conflict")
            mine = self._held(job_id, j)
            if final_seq != int(j["lastEventSeq"]):
                raise ApiError(409, "sequence_mismatch", "sequence mismatch", {"expected_seq": int(j["lastEventSeq"])})
            text = "".join(mine["parts"])
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != text_sha256:
                raise ApiError(422, "hash_mismatch", "hash mismatch")
            msg = f"a_{job_id}"
            res = {**{k: v for k, v in result.items() if v is not None}, "finalSeq": final_seq, "textSha256": text_sha256}
            self._completions[job_id] = {"text_sha256": text_sha256, "final_seq": final_seq, "attempt": mine["attempt"]}
            try:
                self.s.commit([
                    self.s.write(f"{self.base}/conversations/{j['conversationId']}/messages/{msg}",
                                 {"role": "assistant", "content": text, "jobId": job_id, "meta": {"measured": result, "runtimeId": self.rt}, "createdAt": SERVER_TIME},
                                 mask=False, exists=False),
                    self.s.write(self._job_path(job_id), {"status": "succeeded", "result": res, "assistantMessageId": msg, "finishedAt": SERVER_TIME, "leaseExpiresAt": None},
                                 update_time=j["_updateTime"])])
            except ApiError as e:
                if _precondition(e):
                    continue
                raise
            self._jobs.pop(job_id, None)
            self._emit("job_completed", job_id=job_id, final_seq=final_seq, idempotent=False)
            return {"status": "succeeded", "idempotent": False, "assistant_message_id": msg}
        raise Transient("job_contended")

    def completion_attempted(self, job_id: str) -> bool:
        return job_id in self._completions

    def verify_completion(self, job_id: str) -> dict:
        """READ BACK what this process committed, with the runtime's own identity. Durable success means: the job document is ``succeeded`` for this
        runtime/project/lease/attempt with the committed hash and final sequence, and this attempt's stored event documents are gap-free up to that
        sequence and reassemble to exactly that hash. The assistant message cannot be read by a runtime (by design), but the Security Rules only
        allow ``succeeded`` if ``a_<job>`` exists after the same atomic commit, and only allow that message if its SHA-256 equals
        ``result.textSha256``; a job document in this state therefore proves the committed message."""
        want = self._completions.get(job_id)
        if want is None:
            return {"verified": False, "failed": ["no completion was attempted by this process"]}
        j = self.s.get(self._job_path(job_id))
        if j is None:
            return {"verified": False, "failed": ["job document not found"]}
        res = j.get("result") or {}
        checks = {
            "status is succeeded": j.get("status") == "succeeded",
            "job belongs to this runtime": j.get("runtimeId") == self.rt,
            "job belongs to this project": j.get("projectId") == self.project,
            "lease owner is this connector": j.get("leaseOwner") == self.cfg.instance_id,
            "attempt matches": int(j.get("attempt") or 0) == want["attempt"],
            "assistant message id committed": j.get("assistantMessageId") == f"a_{job_id}",
            "result hash matches": res.get("textSha256") == want["text_sha256"],
            "final sequence matches": res.get("finalSeq") == want["final_seq"] == j.get("lastEventSeq"),
            "finishedAt is a server timestamp": isinstance(j.get("finishedAt"), datetime),
        }
        docs = self.s.query(self._job_path(job_id), "events", [("attempt", "EQUAL", want["attempt"])], limit=1000)
        events = sorted((e for d in docs for e in (d.get("events") or [])), key=lambda e: int(e["seq"]))
        seqs = [int(e["seq"]) for e in events]
        parts: list[str] = []
        deltas = 0
        for e in events:
            if e.get("kind") == "reset":
                parts = []
            elif e.get("kind") == "delta":
                deltas += 1
                parts.append(e.get("text") or "")
        checks["streamed events are gap-free to the final sequence"] = bool(seqs) and seqs == list(range(seqs[0], want["final_seq"] + 1))
        checks["at least one streamed delta"] = deltas > 0
        checks["streamed events reassemble to the committed hash"] = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest() == want["text_sha256"]
        failed = [name for name, ok in checks.items() if not ok]
        return {"verified": not failed, "failed": failed, "status": j.get("status"), "event_docs": len(docs), "delta_events": deltas,
                "final_seq": want["final_seq"], "attempt": want["attempt"], "assistant_message_id": j.get("assistantMessageId")}

    def fail(self, job_id: str, code: str, message: str, retryable: bool) -> dict:
        j = self.s.get(self._job_path(job_id))
        if j and j["status"] in TERMINAL:
            return {"status": j["status"], "idempotent": True}
        self._held(job_id, j)
        code, message = str(code)[:60] or "connector_error", (str(message)[:500] or None)
        if retryable and int(j["attempt"]) < int(j["maxAttempts"]) and j["status"] != "cancel_requested":
            upd, status = {"status": "pending", "leaseExpiresAt": None, "errorCode": code, "errorMessage": message}, "pending"
        else:
            status = "cancelled" if j["status"] == "cancel_requested" else "failed"
            upd = {"status": status, "finishedAt": SERVER_TIME, "errorCode": code, "errorMessage": message, "leaseExpiresAt": None}
        self.s.commit([self.s.write(self._job_path(job_id), upd, update_time=j["_updateTime"])])
        self._jobs.pop(job_id, None)
        return {"status": status, "idempotent": False, **({"requeued": True} if status == "pending" else {})}

    def ack_cancel(self, job_id: str) -> dict:
        j = self.s.get(self._job_path(job_id))
        if j and j["status"] in TERMINAL:
            return {"status": j["status"], "idempotent": True}
        mine = self._held(job_id, j)
        if j["status"] != "cancel_requested":
            raise ApiError(409, "not_cancel_requested", "not cancel requested", {"status": j["status"]})
        text = "".join(mine["parts"])
        writes, upd = [], {"status": "cancelled", "finishedAt": SERVER_TIME, "leaseExpiresAt": None}
        if text:
            msg = f"a_{job_id}"
            writes.append(self.s.write(f"{self.base}/conversations/{j['conversationId']}/messages/{msg}",
                                       {"role": "assistant", "content": text, "jobId": job_id, "meta": {"cancelled": True}, "createdAt": SERVER_TIME}, mask=False, exists=False))
            upd["assistantMessageId"] = msg
        writes.append(self.s.write(self._job_path(job_id), upd, update_time=j["_updateTime"]))
        self.s.commit(writes)
        self._jobs.pop(job_id, None)
        return {"status": "cancelled", "idempotent": False}

    # ---- Kaggle diagnostic markers (former /api/v1/diag/events)
    def diag(self, b: dict) -> dict:
        writes = []
        for e in (b.get("events") or [])[:100]:
            attempt, seq = str(e["attempt"]), int(e["seq"])
            writes.append(self.s.write(f"{self.base}/diagnostics/{attempt}_{seq}", {"runtimeId": self.rt, "attempt": attempt, "seq": seq, "nb": str(e.get("nb", ""))[:80] or "nb",
                                       "marker": str(e.get("marker", ""))[:80] or "marker", "utc": str(e.get("utc", ""))[:40] or "-", "payload": e.get("payload") or {},
                                       "receivedAt": SERVER_TIME}, mask=False, exists=False))
        accepted = 0
        for w in writes:                                              # one commit per marker: a duplicate must not reject its neighbours
            try:
                self.s.commit([w])
                accepted += 1
            except ApiError as e:
                if not (_precondition(e) or _denied(e)):
                    raise
        return {"accepted": accepted, "duplicates": len(writes) - accepted}
