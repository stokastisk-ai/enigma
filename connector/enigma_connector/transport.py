"""Persistent HTTPS connections for the Firestore REST client.

``urllib.request.urlopen`` opens a new TCP + TLS connection for every call, so each claim query, event commit and read pays the handshake
again. :class:`PooledOpener` keeps a small ``httpx`` connection pool and exposes the SAME ``opener(request, timeout=...)`` contract as
``urlopen`` (context-managed ``read()``, ``urllib.error.HTTPError`` for >= 400, ``URLError`` for network failures), so error
classification in ``firebase.FirebaseSession`` is unchanged. ``httpx`` is optional: without it, or with ``ENIGMA_HTTP=urllib``, the
standard library is used. TLS verification is never disabled. Redirects are not followed (the APIs used here never redirect).

Retries: only a request that cannot change state (GET, ``:runQuery``) is repeated, once, when a reused connection turns out to be closed.
A ``:commit`` is never repeated here: its outcome is unknown, and the callers reconcile it against the document.
"""
from __future__ import annotations

import io
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Callable

MAX_BODY_BYTES = 4 * 1024 * 1024 + 1


class _Response(io.BytesIO):
    """What ``urlopen`` returns, as far as the callers use it: a context manager with ``read(n)``."""


class PooledOpener:
    name = "httpx"

    def __init__(self, client: Any = None):
        import httpx
        self._httpx = httpx
        # httpx logs every request URL at INFO, and the Identity Toolkit URLs carry the project's API key
        for logger in ("httpx", "httpcore"):
            logging.getLogger(logger).setLevel(logging.WARNING)
        self._client = client or httpx.Client(http2=False, follow_redirects=False,
                                              limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=50.0))

    def __call__(self, req: urllib.request.Request, timeout: float = 15.0) -> _Response:
        httpx = self._httpx
        url, method = req.full_url, req.get_method()
        repeatable = method == "GET" or url.endswith(":runQuery")
        for attempt in (1, 2):
            try:
                r = self._client.request(method, url, content=req.data, headers=dict(req.header_items()), timeout=timeout)
                break
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError) as e:
                if repeatable and attempt == 1:
                    continue
                raise urllib.error.URLError(type(e).__name__) from None
            except httpx.HTTPError as e:                      # timeouts, connect failures, TLS errors: the message may contain the URL
                raise urllib.error.URLError(type(e).__name__) from None
        body = r.content[:MAX_BODY_BYTES]
        if r.status_code >= 300:
            raise urllib.error.HTTPError(url.split("?", 1)[0], r.status_code, "http error", r.headers, io.BytesIO(body))
        return _Response(body)

    def close(self) -> None:
        self._client.close()


def default_opener(env: dict | None = None) -> Callable:
    e = os.environ if env is None else env
    if e.get("ENIGMA_HTTP", "").lower() == "urllib":
        return urllib.request.urlopen
    try:
        return PooledOpener()
    except Exception:                                        # noqa: BLE001 - not installed, or an unusable proxy setting: stdlib still works
        return urllib.request.urlopen


def opener_name(opener: Any) -> str:
    return "urllib" if opener is urllib.request.urlopen else getattr(opener, "name", "custom")
