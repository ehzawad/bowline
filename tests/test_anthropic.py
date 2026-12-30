"""The Claude adapter against a local server that speaks the real streaming protocol."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

anthropic = pytest.importorskip("anthropic")

from bowline.models import Cancelled, NotAllowed, Rejected, Request, Unavailable  # noqa: E402
from bowline.models.anthropic import SPECS, Claude  # noqa: E402

TOOLS = [{"name": "bash", "description": "d", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}]


class Server(ThreadingHTTPServer):
    bodies: list[dict[str, Any]]
    headers_seen: list[dict[str, str]]
    script: list[Any]


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, *a: Any) -> None: ...

    def do_POST(self) -> None:
        self.server.bodies.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
        self.server.headers_seen.append(dict(self.headers))
        step = self.server.script.pop(0)
        if isinstance(step, tuple):
            status, kind = step
            body = json.dumps({"type": "error", "error": {"type": kind, "message": "said why"}}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in step:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        self.close_connection = True


def stream(blocks: list[dict[str, Any]], stop: str = "tool_use", model: str = "claude-opus-5-6", **extra: Any) -> list[dict[str, Any]]:
    usage = {"input_tokens": 3, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
             "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 10}, "output_tokens": 1}
    out: list[dict[str, Any]] = [{"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                                  "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}}]
    for i, b in enumerate(blocks):
        start, deltas = dict(b), []
        if b["type"] == "text":
            start["text"], deltas = "", [{"type": "text_delta", "text": b["text"]}]
        elif b["type"] == "thinking":
            start |= {"thinking": "", "signature": ""}
            deltas = [{"type": "thinking_delta", "thinking": b["thinking"]}] if b["thinking"] else []
            deltas.append({"type": "signature_delta", "signature": b["signature"]})
        elif b["type"] == "tool_use":
            raw = b["input"] if isinstance(b["input"], str) else json.dumps(b["input"])
            start["input"], deltas = {}, [{"type": "input_json_delta", "partial_json": raw[j:j + 5]} for j in range(0, len(raw), 5)]
        out.append({"type": "content_block_start", "index": i, "content_block": start})
        out += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        out.append({"type": "content_block_stop", "index": i})
    return [*out, {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None, **extra}, "usage": {"output_tokens": 77}}, {"type": "message_stop"}]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    s = Server(("127.0.0.1", 0), Handler)
    s.bodies, s.headers_seen, s.script = [], [], []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()


def claude(s: Server, name: str = "claude-opus-5-6") -> Claude:
    c = Claude(name, client=anthropic.Anthropic(api_key="k", base_url=f"http://127.0.0.1:{s.server_port}", max_retries=0))
    c._direct = True
    return c


def ask(**k: Any) -> Request:
    return Request(**{"model": "claude-opus-5-6", "system": "S", "tools": TOOLS, "messages": [{"role": "user", "content": "hi"}],
                      "max_tokens": 128_000, "effort": "medium", "purpose": "work"} | k)


def quiet(kind: str, text: str) -> None: ...


def never() -> bool:
    return False


def test_reply_comes_back_whole_and_can_be_sent_back_unchanged(server: Server) -> None:
    blocks = [{"type": "thinking", "thinking": "", "signature": "sig=="}, {"type": "thinking", "thinking": "Looking at the parser.", "signature": "sig2"},
              {"type": "text", "text": "ok"}, {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls \"é\""}}]
    server.script = [stream(blocks), stream([{"type": "text", "text": "done"}], "end_turn")]
    heard: list[tuple[str, str]] = []
    c = claude(server)
    r = c.send(ask(), lambda k, t: heard.append((k, t)), never)
    assert r.content == blocks, "an extra or missing field here makes the next request fail"
    assert (r.stop, r.usage.fresh, r.usage.cache_read, r.usage.cache_write, r.usage.cache_write_1h, r.usage.output) == ("tool_use", 3, 100, 40, 10, 77)
    assert ("note", "Looking at the parser.") in heard and ("text", "ok") in heard
    c.send(ask(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": r.content},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}]), quiet, never)
    assert server.bodies[1]["messages"][1]["content"] == blocks
    assert server.bodies[1]["diagnostics"] == {"previous_message_id": "msg_1"}


def test_request_shape(server: Server) -> None:
    server.script = [stream([{"type": "text", "text": "x"}], "end_turn")]
    claude(server).send(ask(), quiet, never)
    b = server.bodies[0]
    assert b["thinking"] == {"type": "adaptive", "display": "updates"} and b["output_config"] == {"effort": "medium"}
    assert b["cache_control"] == b["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert b["fallbacks"] == "default" and b["stream"] is True and "tool_choice" not in b and "temperature" not in b
    beta = {k.lower(): v for k, v in server.headers_seen[0].items()}["anthropic-beta"]
    assert {"thinking-display-updates-2026-08-18", "server-side-fallback-2026-07-01"} <= set(beta.split(","))


def test_someone_watching_takes_breaks_so_the_cache_lives_longer(server: Server) -> None:
    server.script = [stream([{"type": "text", "text": "x"}], "end_turn")]
    c = claude(server)
    c.cache_seconds = 3600
    c.send(ask(), quiet, never)
    b = server.bodies[0]
    assert b["cache_control"] == b["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_a_model_without_a_feature_is_not_sent_it(server: Server) -> None:
    server.script = [stream([{"type": "text", "text": "x"}], "end_turn")] * 2
    claude(server, "claude-sonnet-5").send(ask(), quiet, never)
    assert "display" not in server.bodies[0]["thinking"] and "fallbacks" not in server.bodies[0]
    claude(server, "some-future-model").send(ask(), quiet, never)
    assert not {"thinking", "output_config", "fallbacks"} & set(server.bodies[1])


@pytest.mark.parametrize("status,kind,expected", [(400, "invalid_request_error", Rejected), (413, "request_too_large", Rejected),
    (401, "authentication_error", NotAllowed), (402, "billing_error", NotAllowed), (404, "not_found_error", NotAllowed),
    (429, "rate_limit_error", Unavailable), (500, "api_error", Unavailable), (529, "overloaded_error", Unavailable)])
def test_each_kind_of_failure_is_told_apart(server: Server, status: int, kind: str, expected: type[Exception]) -> None:
    server.script = [(status, kind)]
    with pytest.raises(expected, match="said why"):
        claude(server).send(ask(), quiet, never)


def test_an_error_in_the_middle_of_a_stream_is_not_a_reply(server: Server) -> None:
    server.script = [[*stream([{"type": "text", "text": "half"}])[:3], {"type": "error", "error": {"type": "overloaded_error", "message": "said why"}}]]
    with pytest.raises(Unavailable):
        claude(server).send(ask(), quiet, never)


def test_refusal_and_substitute_model_are_reported(server: Server) -> None:
    server.script = [stream([], "refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": "e"}),
                     stream([{"type": "text", "text": "x"}], "end_turn", model="claude-opus-4-8")]
    c = claude(server)
    r = c.send(ask(), quiet, never)
    assert r.stop == "refusal" and r.notes["refusal"]["category"] == "cyber"
    assert c.send(ask(), quiet, never).notes["served_by"] == "claude-opus-4-8"


def test_interrupt_stops_the_stream(server: Server) -> None:
    server.script = [stream([{"type": "text", "text": "x"}], "end_turn")]
    with pytest.raises(Cancelled):
        claude(server).send(ask(), quiet, lambda: True)


def test_nothing_identifying_is_sent(server: Server) -> None:
    """Issue 107757: an email address travelled in a request header."""
    server.script = [stream([{"type": "text", "text": "x"}], "end_turn")]
    claude(server).send(ask(), quiet, never)
    sent = json.dumps(server.headers_seen[0]) + json.dumps(server.bodies[0])
    assert "@" not in sent and "metadata" not in server.bodies[0] and "user_profile_id" not in server.bodies[0]


def test_long_prompts_use_the_long_price() -> None:
    from bowline.models import Usage

    c = Claude("claude-haiku-5-5", client=object())
    assert c.price(Usage(fresh=1000)).fresh == 0.1 and c.price(Usage(cache_read=200_000)).fresh == 0.5  # type: ignore[union-attr]
    assert Claude("unlisted", client=object()).price(Usage()) is None
    assert set(SPECS) >= {"claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"}
