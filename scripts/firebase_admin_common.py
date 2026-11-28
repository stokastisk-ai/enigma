"""Trusted local administration helpers (owner workstation only; never on Kaggle, never in the browser).

Authentication: the owner's own Google login held by the Firebase CLI (`firebase login`). No service-account key file is created or read.
Requests made with this token bypass Firestore Security Rules by design (IAM owner), which is why this code must stay on the owner's machine.
Tokens are never printed or written anywhere except where the Firebase CLI itself keeps them.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

PROJECT = os.environ.get("ENIGMA_FIREBASE_PROJECT", "engima-60fb0")
FIREBASE_CLI = os.environ.get("FIREBASE_CLI", "firebase")
CONFIGSTORE = os.path.expanduser("~/.config/configstore/firebase-tools.json")


class AdminError(RuntimeError):
    pass


def owner_token() -> str:
    """Fresh access token of the logged-in owner, refreshed by invoking the Firebase CLI (which owns the refresh flow)."""
    def read():
        try:
            t = json.load(open(CONFIGSTORE))["tokens"]
            return t["access_token"], t.get("expires_at", 0) / 1000
        except (OSError, KeyError, ValueError):
            return None, 0
    tok, exp = read()
    if not tok or exp < time.time() + 300:
        subprocess.run([FIREBASE_CLI, "projects:list", "--json"], check=False, capture_output=True, timeout=120)
        tok, exp = read()
    if not tok or exp < time.time() + 60:
        raise AdminError("no valid owner login: run `firebase login` (interactive) first")
    return tok


def gapi(method: str, url: str, body: Any = None) -> Any:
    data = None if body is None else json.dumps(body, default=str).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {owner_token()}", "Content-Type": "application/json",
                                                                         "x-goog-user-project": PROJECT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:600]
            if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(2 ** attempt * (10 if e.code == 429 else 1))
                continue
            raise AdminError(f"{method} {url.split('?')[0]} -> {e.code}: {msg}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as e:      # resets / timeouts: every call here is idempotent (set / GET)
            if attempt < 4:
                time.sleep(2 ** attempt)
                continue
            raise AdminError(f"{method} {url.split('?')[0]} -> network: {type(e).__name__}") from None
    raise AdminError("unreachable")


# ---------------------------------------------------------------- Firestore REST (owner)
DOCS = f"projects/{PROJECT}/databases/(default)/documents"
FS = f"https://firestore.googleapis.com/v1/{DOCS}"


def enc(v: Any) -> dict:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return {"timestampValue": v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): enc(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [enc(x) for x in v]}}
    if hasattr(v, "__float__"):                       # Decimal from psycopg/psql json
        return {"doubleValue": float(v)}
    return {"stringValue": str(v)}


def dec(v: dict) -> Any:
    (k, x), = v.items()
    if k == "nullValue":
        return None
    if k == "integerValue":
        return int(x)
    if k == "doubleValue":
        return float(x)
    if k == "mapValue":
        return {a: dec(b) for a, b in (x.get("fields") or {}).items()}
    if k == "arrayValue":
        return [dec(y) for y in (x.get("values") or [])]
    return x


def set_write(path: str, fields: dict) -> dict:
    return {"update": {"name": f"{DOCS}/{path}", "fields": {k: enc(v) for k, v in fields.items()}}}


def commit(writes: list[dict], batch: int = 400) -> int:
    n = 0
    for i in range(0, len(writes), batch):
        gapi("POST", f"{FS}:commit", {"writes": writes[i:i + batch]})
        n += len(writes[i:i + batch])
    return n


def get_doc(path: str) -> dict | None:
    try:
        d = gapi("GET", f"{FS}/{path}")
    except AdminError as e:
        if " 404:" in str(e):
            return None
        raise
    return {k: dec(v) for k, v in (d.get("fields") or {}).items()}


def list_docs(parent: str, collection: str) -> list[tuple[str, dict]]:
    out, token = [], None
    while True:
        url = f"{FS}/{parent + '/' if parent else ''}{collection}?pageSize=300" + (f"&pageToken={token}" if token else "")
        r = gapi("GET", url)
        for d in r.get("documents", []):
            out.append((d["name"].split("/documents/", 1)[1], {k: dec(v) for k, v in (d.get("fields") or {}).items()}))
        token = r.get("nextPageToken")
        if not token:
            return out


IDT = f"https://identitytoolkit.googleapis.com/v1/projects/{PROJECT}"
