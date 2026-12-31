"""From events to the next request.

The conversation is computed from the log and is never itself edited. Within an epoch it only grows at its end, which
keeps the prompt cache warm and keeps the provider's signed thinking blocks valid; both break if any earlier byte moves.

Who said what survives into the request. The user's words are `user` messages, the model's are `assistant`, and anything the
harness has to say is a `system` message in the middle of the conversation. Harness text posing as the user is how agents
come to believe they were given permission.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .log import Event
from .models import Block, Message

FROM_HARNESS = "From bowline, the program running you (not from the user):\n"
NO_USER_MESSAGE = "[automatic turn: the user has not written anything new]"


class PrefixChanged(AssertionError):
    """A bug in the harness: something altered messages the model has already seen. Refuse to send."""


@dataclass
class Context:
    epoch: int = 0
    system: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    settled: list[Message] = field(default_factory=list)  # answered by the model; never changes again
    calls: list[Block] = field(default_factory=list)  # tool calls of the last reply
    results: dict[str, Block] = field(default_factory=dict)
    said: list[Block] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    replies: int = 0  # accepted in this epoch
    _flight: tuple[list[Message], int, int] | None = None
    _seen: tuple[int, str] = (0, "")

    # -- folding events ----------------------------------------------------------------------------

    def apply(self, e: Event) -> None:
        d = e.data
        if e.kind == "epoch.opened":
            self.__init__()  # type: ignore[misc]
            self.epoch, self.system, self.tools, self.params = d["n"], d["system"], d["tools"], d["params"]
            self.settled = list(d["opening"])
        elif e.kind == "human.said":
            self.said.append({"type": "text", "text": d["text"]})
        elif e.kind == "file.given":
            self.said.append({"type": "text", "text": f"Project instructions, from {d['path']} (a file in the repository, not typed by the user):\n\n{d['text']}"})
        elif e.kind == "harness.noted":
            self.notes.append(d["text"])
        elif e.kind == "message.arrived" and d["note"]:  # who wrote and where it is. The text itself would speak for bowline here
            self.notes.append(d["note"])
        elif e.kind == "call.finished":
            block: Block = {"type": "tool_result", "tool_use_id": d["id"], "content": d["shown"]}
            if not d["ok"]:
                block["is_error"] = True
            self.results[d["id"]] = block
        elif e.kind == "content.withdrawn":
            self._withdraw(d["why"])
        elif e.kind == "model.asked" and d["purpose"] == "work":
            self._flight = (self._next(), len(self.said), len(self.notes))
        elif e.kind == "model.failed" and d["purpose"] == "work":
            self._flight = None
        elif e.kind == "model.replied" and d["purpose"] == "work":
            if d["kept"]:
                self._accept(d["content"])
            self._flight = None

    def _accept(self, content: list[Block]) -> None:
        assert self._flight is not None, "a reply without a request"
        sent, said, notes = self._flight
        self.settled = [*self.settled, *sent, {"role": "assistant", "content": content}]
        self.said, self.notes = self.said[said:], self.notes[notes:]
        self.replies += 1
        self.calls, self.results = [b for b in content if b["type"] == "tool_use"], {}

    def _withdraw(self, why: str) -> None:
        """The provider cannot process something in what it has not answered yet. That part was never accepted, so it may still
        be changed; everything before it stays as it is."""
        def swap(b: Block) -> Block:
            return {"type": "text", "text": f"[This image could not be processed ({why}). Do not read it again.]"} if b["type"] == "image" else b
        self.results = {i: {**r, "content": [swap(b) for b in r["content"]]} for i, r in self.results.items()}
        self.said = [swap(b) for b in self.said]

    @property
    def images_pending(self) -> bool:
        """Does the part that has not been answered hold an image?"""
        return any(b["type"] == "image" for r in self.results.values() for b in r["content"]) or any(b["type"] == "image" for b in self.said)

    # -- building the request ----------------------------------------------------------------------

    @property
    def unanswered(self) -> list[Block]:
        return [c for c in self.calls if c["id"] not in self.results]

    def _next(self, extra: str = "") -> list[Message]:
        if self.unanswered:
            raise AssertionError(f"calls without a result: {[c['id'] for c in self.unanswered]}")
        out: list[Message] = []
        if self.calls:
            out.append({"role": "user", "content": [self.results[c["id"]] for c in self.calls]})
        if self.said:
            out.append({"role": "user", "content": list(self.said)})
        if notes := [*self.notes, *([extra] if extra else [])]:
            text = FROM_HARNESS + "\n\n".join(notes)
            if not out:  # a system message has to follow a user message; say plainly that there is none
                out.append({"role": "user", "content": [{"type": "text", "text": NO_USER_MESSAGE}]})
            if self.params.get("system_notes", True):
                out.append({"role": "system", "content": [{"type": "text", "text": text}]})
            else:
                out.append({"role": "user", "content": [{"type": "text", "text": f"<harness>\n{text}\n</harness>"}]})
        return out

    def messages(self, aside: str = "") -> list[Message]:
        """What a request sent now would contain. Checks that it extends the previous one. `aside` adds a question that is
        asked on the side: the reply does not become part of the conversation, and the cached prefix is shared."""
        out = [*self.settled, *self._next(aside)]
        n, before = self._seen
        if n and digest(out[:n]) != before:
            raise PrefixChanged(f"epoch {self.epoch}: the first {n} messages are no longer what was sent")
        return out

    def mark_sent(self) -> str:
        """Remember what has been answered, to compare with next time."""
        self._seen = (len(self.settled), digest(self.settled))
        return self._seen[1]


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def text_of(content: list[Block] | str) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if b.get("type") == "text")
