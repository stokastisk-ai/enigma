"""Per-request token accounting and the declared parallel layout. The SSE server here is a FAKE on loopback: nothing is claimed about a real vLLM."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from enigma_connector.config import Config, ConfigError
from enigma_connector.jobs import JobExecutor, classify_error
from enigma_connector.live import LiveConnector
from enigma_connector.sse import USAGE_SOURCE, FinishReason, TokenUsage, UpstreamError, parse_usage, stream_chat_with_usage
from enigma_connector.stage_runner import parallel_args

USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


def delta(text):
    return {"choices": [{"delta": {"content": text}}]}


@pytest.fixture
def server():
    state = {"script": [], "status": 200, "requests": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            state["requests"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(state["status"])
            self.end_headers()
            try:
                for item in state["script"]:
                    line = item if isinstance(item, str) else json.dumps(item)
                    self.wfile.write(f"data: {line}\n\n".encode())
            except (BrokenPipeError, ConnectionResetError):          # the reader stops at the first [DONE]
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()
    srv.server_close()


def read(server, *script, status=200):
    server["script"], server["status"] = list(script), status
    return list(stream_chat_with_usage(server["url"], "m", [{"role": "user", "content": "hi"}], max_tokens=8, temperature=0.0, timeout=5.0))


def test_usage_only_final_chunk_is_reported_once_after_the_text(server, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")                       # loopback must never go through a proxy
    out = read(server, delta("a"), delta("b"), {"choices": [], "usage": USAGE}, "[DONE]")
    assert out == ["a", "b", TokenUsage(11, 7, 18)]
    sent = server["requests"][0]
    assert sent["stream"] is True and sent["stream_options"] == {"include_usage": True}


def test_usage_absent_stays_absent(server):
    assert read(server, delta("a"), {"choices": [{"delta": {}, "finish_reason": "stop"}]}, "[DONE]") == ["a", FinishReason("stop")]


def test_first_terminal_marker_ends_the_stream_and_duplicates_do_not_double_report(server):
    chunk = {"choices": [], "usage": USAGE}
    assert read(server, delta("a"), chunk, chunk, "[DONE]", "[DONE]", delta("late")) == ["a", TokenUsage(11, 7, 18)]


@pytest.mark.parametrize("bad", [None, 7, "18", {}, {"prompt_tokens": 1, "completion_tokens": 2},
                                 {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 99},
                                 {"prompt_tokens": -1, "completion_tokens": 2, "total_tokens": 1},
                                 {"prompt_tokens": 1.0, "completion_tokens": 2, "total_tokens": 3},
                                 {"prompt_tokens": True, "completion_tokens": 2, "total_tokens": 3}])
def test_malformed_usage_is_not_reported(server, bad):
    assert parse_usage(bad) is None
    out = read(server, delta("a"), {"choices": [{"delta": {}}], "usage": bad}, "[DONE]")
    assert out == ["a"]


def test_an_invalid_usage_object_never_replaces_a_valid_one(server):
    out = read(server, {"choices": [], "usage": USAGE}, {"choices": [], "usage": {"prompt_tokens": 1}}, "[DONE]")
    assert out == [TokenUsage(11, 7, 18)]


@pytest.mark.parametrize("script,status,code,retryable", [
    ((delta("a"),), 200, "stream_truncated", True),
    (({"choices": [], "usage": USAGE},), 200, "stream_truncated", True),          # usage without [DONE] is still a truncated stream
    ((), 400, "upstream_400", False),
    ((), 503, "upstream_503", True),
    (({"error": {"message": "secret prompt text"}},), 200, "connector_error", False),
    (({"object": "x"},), 200, "connector_error", False),
    (("not json",), 200, "connector_error", False),
])
def test_failures_are_classified_without_upstream_text(server, script, status, code, retryable):
    with pytest.raises(UpstreamError) as e:
        read(server, *script, status=status)
    got = classify_error(e.value)
    assert (got[0], got[2]) == (code, retryable) and "secret" not in got[1] and "secret" not in str(e.value)


def test_unreachable_server_is_retryable():
    with pytest.raises(UpstreamError) as e:
        list(stream_chat_with_usage("http://127.0.0.1:9", "m", [], max_tokens=1, temperature=0.0, timeout=2.0))
    assert classify_error(e.value)[0] == "upstream_unreachable"


class RecordingApi:
    def __init__(self):
        self.complete = None

    def post(self, path, body=None):
        if path.endswith("/events"):
            return {"last_event_seq": body["events"][-1]["event_seq"], "cancel_requested": False}
        if path.endswith("/complete"):
            self.complete = body
        return {}


class ListLlm:
    def __init__(self, *items):
        self.items = items

    def stream(self, messages, *, max_tokens, temperature, model):
        yield from self.items


def result_of(llm, **cfg):
    api = RecordingApi()
    c = Config(api_url="http://127.0.0.1:1", token="enig_rt_abcdefgh_" + "x" * 43, instance_id="t", mode="mock", flush_interval_s=0.01, **cfg).validate()
    job = {"job_id": "j" * 32, "attempt": 1, "next_event_seq": 1, "request": {"messages": [], "max_tokens": 8, "temperature": 0.0, "model": "m"}}
    assert JobExecutor(api, llm, c).run(job) == "succeeded"
    return api.complete["result"]


def test_job_result_carries_server_reported_tokens_with_provenance_and_does_not_count_usage_as_a_chunk():
    r = result_of(ListLlm("a", "b", TokenUsage(11, 7, 18)))
    assert (r["prompt_tokens"], r["completion_tokens"], r["total_tokens"], r["token_usage_source"]) == (11, 7, 18, USAGE_SOURCE)
    assert r["stream_chunks"] == 2 and "gpus" not in r                          # 2 chunks, 7 tokens: never conflated


def test_job_result_without_usage_reports_no_token_field_at_all():
    r = result_of(ListLlm("a", "b"))
    assert not {"prompt_tokens", "completion_tokens", "total_tokens", "token_usage_source"} & set(r)


def test_finish_reason_reaches_the_job_result_only_when_the_server_sent_one():
    assert result_of(ListLlm("a", FinishReason("length"), TokenUsage(11, 7, 18)))["finish_reason"] == "length"
    assert "finish_reason" not in result_of(ListLlm("a"))


def test_declared_parallel_layout_reaches_the_job_result():
    r = result_of(ListLlm("a"), tp=1, pp=2, assigned_gpus=(0, 1))
    assert (r["tp"], r["pp"], r["gpus"]) == (1, 2, [0, 1])


@pytest.mark.parametrize("kw", [{"tp": 0}, {"pp": 9}, {"tp": True}, {"tp": 2, "assigned_gpus": (0,)}, {"tp": 2, "assigned_gpus": (0, 0)},
                                {"pp": 2, "assigned_gpus": (0, -1)}, {"assigned_gpus": (0, 1)}])
def test_inconsistent_parallel_declarations_are_refused(kw):
    with pytest.raises(ConfigError):
        Config(api_url="http://127.0.0.1:1", token="enig_rt_abcdefgh_" + "x" * 43, instance_id="t", **kw).validate()


def test_live_connector_passes_tp_pp_and_assigned_gpus_to_its_child(tmp_path, monkeypatch):
    seen = {}

    class Proc:
        def __init__(self, args, env, workdir):
            seen["args"] = list(args)

        def start(self):
            return 1234

    monkeypatch.setattr("enigma_connector.live.ConnectorProcess", Proc)
    LiveConnector(tmp_path, token_getter=lambda: "t", vllm_url="http://127.0.0.1:8000", model="m", tp=1, pp=2, assigned_gpus=(0, 1)).start(60)
    a = seen["args"]
    assert a[a.index("--tp") + 1] == "1" and a[a.index("--pp") + 1] == "2" and a[a.index("--assigned-gpus") + 1] == "0,1"
    assert parallel_args(1) == ["--tp", "1", "--pp", "1"]                       # nothing is declared that the caller did not state


@pytest.mark.parametrize("argv", [["--tp", "2", "--pp", "1", "--assigned-gpus", "0"], ["--assigned-gpus", "a,b"], ["--pp", "0"]])
def test_cli_refuses_a_bad_layout(monkeypatch, capsys, argv):
    from enigma_connector import cli
    monkeypatch.setenv("ENIGMA_RUNTIME_TOKEN", "enig_rt_abcdefgh_" + "x" * 43)
    monkeypatch.setenv("ENIGMA_API_URL", "http://127.0.0.1:1")
    assert cli.main(["--mode", "mock", "--stage", "register", *argv]) == cli.EXIT_CONFIG
    assert "configuration error" in capsys.readouterr().err


def test_quota_exhaustion_asks_for_a_long_wait_and_other_transients_do_not():
    from enigma_connector.firebase import QuotaExhausted
    from enigma_connector.http import Transient
    assert QuotaExhausted.retry_floor_s >= 60 and Transient.retry_floor_s == 0
