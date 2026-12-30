"""A model that follows a script, behind an API that enforces the real one's rules.

It rejects what the provider rejects: a tool call without its result, a misplaced system message, a thinking block whose
history was edited. It simulates the prompt cache as the common prefix with the previous request. So the tests that use it
check the harness against the contract, not against a mock that agrees with everything.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from . import Block, Cancelled, Message, Price, Rejected, Reply, Request, Usage

Step = Any  # a Reply, a list of blocks, an exception, or a function of the Request returning one of those


def say(text: str) -> list[Block]:
    return [{"type": "text", "text": text}]


def call(name: str, **args: Any) -> Block:
    return {"type": "tool_use", "name": name, "input": args}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


class Scripted:
    window = 1_000_000
    max_output = 128_000
    system_notes = True
    cache_seconds = 300

    def __init__(self, steps: Iterable[Step], *, name: str = "scripted", think: bool = True) -> None:
        self.name = name
        self.steps: Iterator[Step] = iter(steps)
        self.think = think
        self.requests: list[Request] = []
        self._n = 0
        self._sent = ""

    def send(self, request: Request, on_text: Callable[[str, str], None], cancelled: Callable[[], bool]) -> Reply:
        self.requests.append(request)
        validate(request)
        wire = json.dumps([request.tools, request.system, *request.messages], sort_keys=True)
        common = next((i for i, (a, b) in enumerate(zip(wire, self._sent, strict=False)) if a != b), min(len(wire), len(self._sent)))
        self._sent = wire
        try:
            step = next(self.steps)
        except StopIteration:
            raise AssertionError(f"the script ended, but the harness asked again ({request.purpose}): {request.messages[-1]}") from None
        if callable(step):
            step = step(request)
        if isinstance(step, BaseException):
            raise step
        if cancelled():
            raise Cancelled
        if isinstance(step, Reply):
            return step
        blocks = [dict(b) for b in ([step] if isinstance(step, dict) else step)]
        for b in blocks:
            if b["type"] == "tool_use":
                self._n += 1
                b.setdefault("id", f"call_{self._n:03}")
            elif b["type"] == "text":
                on_text("text", b["text"])
        if self.think:
            blocks.insert(0, {"type": "thinking", "thinking": "", "signature": sign(request, request.messages)})
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = Usage(fresh=4, cache_read=common // 4, cache_write=(len(wire) - common) // 4, output=len(json.dumps(blocks)) // 4)
        return Reply(blocks, stop, usage, self.name, f"msg_{len(self.requests):03}")

    priced = True

    def price(self, usage: Usage) -> Price | None:
        return Price(4, 20, 0.2, 5, 8)


def sign(request: Request, before: list[Message]) -> str:
    """Binds a thinking block to everything that came before it, as the provider does."""
    bare = [[m["role"], [b for b in _blocks(m) if b["type"] != "thinking"]] for m in before]
    return digest([request.system, sorted(request.tools, key=lambda t: t["name"]), bare])


def _blocks(m: Message) -> list[Block]:
    c = m["content"]
    return [{"type": "text", "text": c}] if isinstance(c, str) else c


def validate(r: Request) -> None:
    msgs = r.messages
    if not msgs or msgs[0]["role"] != "user":
        raise Rejected("messages: first message must use the user role")
    if msgs[-1]["role"] == "assistant":
        raise Rejected("this model does not support assistant message prefill")
    json.dumps(msgs, ensure_ascii=False).encode()  # lone surrogates cannot be sent
    awaiting: list[str] = []
    for i, m in enumerate(msgs):
        blocks = _blocks(m)
        if not blocks or any(b["type"] == "text" and not b["text"].strip() for b in blocks):
            raise Rejected(f"messages.{i}: text content blocks must be non-empty")
        results = [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"]
        if m["role"] == "user":
            if awaiting and results != awaiting:
                raise Rejected(f"messages.{i}: `tool_use` ids were found without `tool_result` blocks immediately after: {awaiting}")
            if results and not awaiting:
                raise Rejected(f"messages.{i}: unexpected `tool_use_id` found in `tool_result` blocks")
            awaiting = []
        elif awaiting:
            raise Rejected(f"messages.{i}: tool results must follow tool use")
        if m["role"] == "system" and (msgs[i - 1]["role"] != "user" or (i + 1 < len(msgs) and msgs[i + 1]["role"] != "assistant")):
            raise Rejected(f"messages.{i}: a system message must follow a user message and be last or precede an assistant turn")
        if m["role"] == "assistant":
            awaiting = [b["id"] for b in blocks if b["type"] == "tool_use"]
            for b in blocks:
                if b["type"] == "thinking" and b["signature"] != sign(r, msgs[:i]):
                    raise Rejected(f"messages.{i}: Invalid `signature` in `thinking` block. The block is bound to a different conversation.")
        for b in blocks:
            if b["type"] == "image" and not b["source"]["data"]:
                raise Rejected(f"messages.{i}: Could not process image")
    if awaiting:
        raise Rejected(f"`tool_use` ids were found without `tool_result` blocks: {awaiting}")
