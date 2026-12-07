"""Streaming chat against the LOCAL OpenAI-compatible server, keeping the server's own token accounting.

``stokastisk.serving.stream_chat`` (the frozen SDK) yields content deltas only and cannot read the final ``usage`` chunk that
``stream_options.include_usage`` adds (that chunk has ``choices: []``). This reader requests it and yields every content delta as ``str``,
followed by at most one :class:`FinishReason` and at most one
:class:`TokenUsage` once the stream ends with ``[DONE]``. Token counts come ONLY from that server-reported object:
they are never derived from chunk counts or from server-wide counters. Error messages match what ``jobs.classify_error`` expects and never
include an upstream body (it could echo prompt text)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterator

USAGE_SOURCE = "vllm_stream_usage"
_MAX_TOKENS = 100_000_000
_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # the server is on 127.0.0.1: never through a proxy


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class FinishReason:
    """The server's own ``finish_reason`` for the first choice (``stop``, ``length``, ...). Never inferred."""
    value: str


def parse_usage(value: Any) -> TokenUsage | None:
    """A complete, self-consistent OpenAI ``usage`` object, else None (the counts then stay "not reported")."""
    if not isinstance(value, dict):
        return None
    nums = [value.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")]
    if any(type(n) is not int or not 0 <= n <= _MAX_TOKENS for n in nums) or nums[0] + nums[1] != nums[2]:
        return None
    return TokenUsage(*nums)


def alternating_turns(messages: list[dict]) -> list[dict]:
    """Strict chat templates (Gemma) require user/assistant to alternate, starting with the user. A conversation breaks that after a failed
    or cancelled job (two user turns in a row) or when history is cut to the context budget (a leading assistant turn): merge neighbouring
    turns of one role and drop leading assistant turns. A well-formed history is returned unchanged."""
    out: list[dict] = []
    for m in messages:
        if m.get("role") == "assistant" and not any(x["role"] != "system" for x in out):
            continue
        if out and out[-1]["role"] == m.get("role") and m.get("role") in ("user", "assistant"):
            out[-1] = {**out[-1], "content": f"{out[-1]['content']}\n\n{m['content']}"}
        else:
            out.append(dict(m))
    return out


def stream_chat_with_usage(base_url: str, model: str, messages: list[dict], *, max_tokens: int, temperature: float,
                           timeout: float) -> Iterator[str | FinishReason | TokenUsage]:
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature, "stream": True,
            "stream_options": {"include_usage": True}}
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        response = _LOOPBACK.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        e.close()
        raise UpstreamError("the model server rejected the request", status=e.code) from None
    except (urllib.error.URLError, OSError):
        raise UpstreamError("could not reach the model server") from None
    usage: TokenUsage | None = None
    finish: FinishReason | None = None
    with response:
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":                                            # the first terminal marker ends the stream
                if finish is not None:
                    yield finish
                if usage is not None:
                    yield usage
                return
            try:
                event = json.loads(payload)
            except ValueError:
                raise UpstreamError("a stream event is not valid JSON") from None
            if not isinstance(event, dict):
                raise UpstreamError("a stream event is not a JSON object")
            if "error" in event:
                raise UpstreamError("the server sent an error event in the stream")
            usage = parse_usage(event.get("usage")) or usage                   # an invalid object never replaces a valid one
            choices = event.get("choices")
            if not choices:
                if event.get("usage") is not None:                             # the usage-only chunk
                    continue
                raise UpstreamError("a stream event has neither choices nor usage")
            first = choices[0] if isinstance(choices, list) else None
            if not isinstance(first, dict):
                raise UpstreamError("a stream event has malformed choices")
            reason = first.get("finish_reason")
            if isinstance(reason, str) and 0 < len(reason) <= 40:
                finish = FinishReason(reason)
            delta = (first.get("delta") or {}).get("content")
            if isinstance(delta, str) and delta:
                yield delta
    raise UpstreamError("the stream ended without a [DONE] marker (truncated)")
