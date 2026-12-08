"""Pooled transport, cadence profiles, the delivery timer, finish reason, bounded timing and quota back-off. CPU only; all peers are test doubles."""
from __future__ import annotations

import io
import json
import socketserver
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

import pytest

from enigma_connector import transport
from enigma_connector.config import Config, ConfigError
from enigma_connector.firebase import FirebaseApi, FirebaseSession, QuotaExhausted, make_runtime_token, parse_runtime_token
from enigma_connector.http import Transient
from enigma_connector.jobs import JobExecutor
from enigma_connector.sse import Finish

TOKEN = make_runtime_token("k", "demo-enigma", "e@x", "pw", "w", "j", "r")
ENV = {"ENIGMA_RUNTIME_TOKEN": TOKEN, "ENIGMA_INSTANCE": "i-1", "ENIGMA_MODE": "mock"}


def cfg(**env):
    return Config.from_env({**ENV, **env})


# ------------------------------------------------------------------------------------------------ transport
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ports: list[int] = []

    def do_GET(self):                                    # noqa: N802
        Handler.ports.append(self.client_address[1])
        status = 429 if self.path.startswith("/quota") else 200
        body = json.dumps({"error": {"status": "RESOURCE_EXHAUSTED"}} if status == 429 else {"ok": 1}).encode()
        self.send_response(status)
        if status == 429:
            self.send_header("Retry-After", "7")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server():
    Handler.ports = []
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_pooled_opener_reuses_one_connection_and_keeps_urlopen_errors(server, monkeypatch):
    pytest.importorskip("httpx")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    opener = transport.PooledOpener()
    for _ in range(3):
        with opener(urllib.request.Request(server + "/a"), timeout=5) as r:
            assert json.loads(r.read()) == {"ok": 1}
    assert len(set(Handler.ports)) == 1
    s = FirebaseSession(parse_runtime_token(TOKEN), opener=opener)
    with pytest.raises(QuotaExhausted) as quota:
        s._http("GET", server + "/quota?key=secret-key")
    assert quota.value.retry_after_s == 7.0 and "secret-key" not in str(quota.value)
    with pytest.raises(urllib.error.URLError) as refused:
        opener(urllib.request.Request("http://127.0.0.1:1/x?key=secret-key"), timeout=2)
    assert "secret-key" not in str(refused.value)
    s.close()


@pytest.mark.parametrize("method,url,calls", [("GET", "https://x.invalid/doc", 2), ("POST", "https://x.invalid/d:runQuery", 2),
                                              ("POST", "https://x.invalid/d:commit", 1)])
def test_only_requests_that_cannot_change_state_are_repeated(method, url, calls):
    httpx = pytest.importorskip("httpx")
    seen = []

    class Client:
        def request(self, *a, **k):
            seen.append(1)
            raise httpx.RemoteProtocolError("server disconnected")

    with pytest.raises(urllib.error.URLError):
        transport.PooledOpener(Client())(urllib.request.Request(url, data=b"{}", method=method), timeout=1)
    assert len(seen) == calls


def test_stdlib_can_be_forced():
    assert transport.default_opener({"ENIGMA_HTTP": "urllib"}) is urllib.request.urlopen
    assert transport.opener_name(urllib.request.urlopen) == "urllib"


# ------------------------------------------------------------------------------------------------ profiles
def test_default_profile_keeps_the_conservative_cadence():
    c = cfg()
    assert (c.profile, c.claim_poll_s, c.claim_poll_idle_s, c.claim_hot_window_s, c.flush_interval_s, c.timing) == ("conservative", 3.0, 15.0, 120.0, 1.0, False)


def test_interactive_profile_is_opt_in_bounded_and_overridable():
    c = cfg(ENIGMA_PROFILE="interactive")
    assert (c.claim_poll_s, c.claim_poll_idle_s, c.flush_interval_s, c.timing, c.interactive_minutes) == (0.5, 2.0, 0.25, True, 30.0)
    assert c.fallback == {"claim_poll_s": 3.0, "claim_poll_idle_s": 15.0, "flush_interval_s": 1.0}
    c = cfg(ENIGMA_PROFILE="interactive", ENIGMA_FLUSH_S="0.4", ENIGMA_TIMING="0", ENIGMA_INTERACTIVE_MINUTES="5")
    assert c.flush_interval_s == 0.4 and "flush_interval_s" not in c.fallback and not c.timing and c.interactive_minutes == 5
    for bad in ({"ENIGMA_PROFILE": "turbo"}, {"ENIGMA_PROFILE": "interactive", "ENIGMA_INTERACTIVE_MINUTES": "600"}):
        with pytest.raises(ConfigError):
            cfg(**bad)


# ------------------------------------------------------------------------------------------------ claim
def test_expired_lease_recovery_runs_on_a_timer_not_on_every_poll():
    queries = []

    class Session:
        def query(self, parent, collection, filters, order=None, limit=10):
            queries.append(tuple(f[0] for f in filters))
            return []

        def now(self):
            from datetime import datetime, timezone
            return datetime.now(timezone.utc)

    api = FirebaseApi(cfg(), session=Session())
    api._last_sweep = time.monotonic()
    for _ in range(5):
        api.claim(30)
    assert sum("leaseExpiresAt" in q for q in queries) == 1 and sum(q == ("runtimeId", "status") for q in queries) == 5


# ------------------------------------------------------------------------------------------------ executor
class Api:
    def __init__(self, fail: list[Exception] | None = None):
        self.batches, self.done, self.fail = [], None, fail or []

    def post(self, path, body=None):
        if path.endswith("/events"):
            if self.fail:
                raise self.fail.pop(0)
            self.batches.append((time.monotonic(), [e.get("text") for e in body["events"]]))
            return {"last_event_seq": body["events"][-1]["event_seq"], "cancel_requested": False}
        if path.endswith("/complete"):
            self.done = body
        return {}


JOB = {"job_id": "job-00000001", "attempt": 1, "next_event_seq": 1, "claim_ms": 12.5,
       "request": {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "temperature": 0.0, "model": "m"}}


class Llm:
    def __init__(self, items):
        self.items = items

    def stream(self, messages, **kw):
        for pause, item in self.items:
            time.sleep(pause)
            yield item


def test_waiting_text_is_delivered_when_its_window_closes_even_if_the_model_goes_quiet():
    c = cfg(ENIGMA_FLUSH_S="0.2")
    api = Api()
    t0 = time.monotonic()
    assert JobExecutor(api, Llm([(0, "a"), (0.15, "b"), (1.0, "c")]), c).run(dict(JOB)) == "succeeded"
    assert [t for _, t in api.batches][:2] == [["a"], ["b"]]                  # first chunk at once, the next one within its window
    assert api.batches[1][0] - t0 < 0.7                                       # not held until the model produced "c" at ~1.15 s


def test_finish_reason_and_bounded_timing_reach_the_result():
    api = Api()
    assert JobExecutor(api, Llm([(0, "a"), (0, "b"), (0, Finish("length"))]), cfg(ENIGMA_TIMING="1", ENIGMA_FLUSH_S="0.05")).run(dict(JOB)) == "succeeded"
    result = api.done["result"]
    assert result["finish_reason"] == "length" and result["stream_chunks"] == 2
    t = result["timing"]
    assert t["schema"] == 1 and t["claim_ms"] == 12.5 and t["profile"] == "conservative" and t["commits"] >= 1 and 0 <= t["first_commit_ms"] < 5000
    assert not any(isinstance(v, (list, dict)) for v in t.values()) and "hi" not in json.dumps(t)


def test_timing_and_finish_reason_are_absent_unless_asked_for_or_reported():
    api = Api()
    JobExecutor(api, Llm([(0, "a")]), cfg(ENIGMA_FLUSH_S="0.05")).run(dict(JOB))
    assert "timing" not in api.done["result"] and "finish_reason" not in api.done["result"]


def test_quota_exhaustion_during_a_reply_backs_off_instead_of_retrying_every_200_ms():
    naps = []
    api = Api(fail=[QuotaExhausted("429"), QuotaExhausted("429", 9.0), Transient("503")])
    out = JobExecutor(api, Llm([(0, "a")]), cfg(ENIGMA_FLUSH_S="0.05"), sleep=naps.append).run(dict(JOB))
    assert out == "succeeded" and naps[:3] == [2.0, 9.0, 0.2]


# ------------------------------------------------------------------------------------------------ runner
def test_quota_pauses_polling_and_ends_the_interactive_profile(tmp_path):
    from enigma_connector.diag import NULL_DIAG
    from enigma_connector.runner import Connector
    from enigma_connector.spool import Spool

    events, waits = [], []

    class Diag(type(NULL_DIAG)):
        def emit(self, event, **kw):
            events.append((event, kw))

    class Quota:
        def post(self, path, body=None):
            raise QuotaExhausted("429")

    c = Connector(cfg(ENIGMA_PROFILE="interactive"), Quota(), Llm([]), None, None, Spool(str(tmp_path)), diag=Diag.__new__(Diag))

    def wait(seconds):
        waits.append(seconds)
        return len(waits) >= 3

    c._wait = wait
    c._job_loop()
    assert 60 <= waits[0] <= 72 and 120 <= waits[1] <= 144 and 180 <= waits[2] <= 216
    assert c.cfg.profile == "conservative" and c.cfg.claim_poll_s == 3.0 and c.cfg.flush_interval_s == 1.0
    assert [e for e, _ in events if e == "interactive_profile_ended"] == ["interactive_profile_ended"]
