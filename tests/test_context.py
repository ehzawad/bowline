"""P1 and P8: every history the harness can produce is one the provider accepts, and it only grows at the end."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from bowline.context import Context, PrefixChanged, digest
from bowline.log import Log
from bowline.models import Rejected, Request
from bowline.models.scripted import sign, validate


def request(c: Context, messages: list[dict[str, Any]] | None = None) -> Request:
    return Request("m", c.system, c.tools, c.messages() if messages is None else messages, 100, None, "work")


class Harness:
    """Drives a Context through a log the way a session does."""

    def __init__(self, tmp: Path) -> None:
        self.log, self.c = Log(tmp / "s"), Context()
        self("harness", "epoch.opened", n=1, system="S", tools=[], params={}, opening=[])

    def __call__(self, by: Any, kind: str, **data: Any) -> None:
        self.c.apply(self.log.append(by, kind, **data))

    def reply(self, *blocks: dict[str, Any], kept: bool = True) -> None:
        r = request(self.c)
        validate(r)
        self("harness", "model.asked", purpose="work")
        self("model", "model.replied", purpose="work", kept=kept,
             content=[{"type": "thinking", "thinking": "", "signature": sign(r, r.messages)}, *blocks])
        self.c.mark_sent()


def use(i: int) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {}}


def test_roles_say_who_spoke(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h("human", "human.said", text="fix it")
    h("harness", "harness.noted", text="workspace is clean")
    h.reply(use(1))
    h("tool", "call.finished", id="t1", ok=True, shown=[{"type": "text", "text": "out"}])
    h("harness", "harness.noted", text="a process ended")
    h("human", "human.said", text="also this")
    assert [m["role"] for m in h.c.messages()] == ["user", "system", "assistant", "user", "user", "system"]
    validate(request(h.c))


def test_harness_text_is_never_dressed_up_as_the_user(tmp_path: Path) -> None:
    """Issues 60705, 44778: hook and harness text in the user role was taken as authorisation."""
    h = Harness(tmp_path)
    h("human", "human.said", text="hi")
    h.reply({"type": "text", "text": "done"})
    h("harness", "harness.noted", text="checks failed")
    m = h.c.messages()
    assert m[-1]["role"] == "system" and "not from the user" in m[-1]["content"][0]["text"]
    assert m[-2] == {"role": "user", "content": [{"type": "text", "text": "[automatic turn: the user has not written anything new]"}]}
    validate(request(h.c))


def test_text_that_arrives_while_the_model_is_answering_waits_its_turn(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h("human", "human.said", text="one")
    h("harness", "model.asked", purpose="work")
    h("human", "human.said", text="two")
    h("model", "model.replied", purpose="work", kept=True, content=[{"type": "text", "text": "ok"}])
    assert [m["content"][0]["text"] for m in h.c.messages()] == ["one", "ok", "two"]


def test_a_failed_or_discarded_attempt_leaves_no_trace_in_the_request(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h("human", "human.said", text="one")
    before = h.c.messages()
    h("harness", "model.asked", purpose="work")
    h("harness", "model.failed", purpose="work", why="connection lost")
    h.reply({"type": "text", "text": "cut off"}, kept=False)
    assert h.c.messages() == before


def test_a_changed_prefix_is_refused_not_sent(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h("human", "human.said", text="one")
    h.reply({"type": "text", "text": "ok"})
    h.c.settled[0]["content"][0]["text"] = "edited"
    with pytest.raises(PrefixChanged):
        h.c.messages()


@pytest.mark.parametrize("seed", range(24))
def test_any_interleaving_of_events_makes_a_request_the_provider_accepts(tmp_path: Path, seed: int) -> None:
    rng, h, n = random.Random(seed), Harness(tmp_path), 0
    h("human", "human.said", text="start")
    seen: list[Any] = []
    for _ in range(40):
        calls = [use(n := n + 1) for _ in range(rng.randrange(4))]
        extra = [{"type": "text", "text": "thinking aloud"}] if rng.random() < 0.5 or not calls else []
        for _ in range(rng.randrange(3)):  # lost connections and interrupts
            h("harness", "model.asked", purpose="work")
            h("harness", "model.failed", purpose="work", why="x")
        now = h.c.messages()
        assert now[: len(seen)] == seen, "an earlier message changed"
        h.reply(*extra, *calls, kept=True)
        seen = list(h.c.settled)
        for c in rng.sample(calls, len(calls)):  # parallel calls finish in any order
            if rng.random() < 0.3:
                h("human", "human.said", text="steer")
            h("tool", "call.finished", id=c["id"], ok=rng.random() < 0.8, shown=[{"type": "text", "text": "r"}])
            if rng.random() < 0.3:
                h("harness", "harness.noted", text="fact")
            if rng.random() < 0.2:
                h("peer", "message.arrived", note=rng.choice(["", "A message has arrived"]), text="NEVER SHOWN HERE")
        if not calls:
            h(*(("human", "human.said") if rng.random() < 0.5 else ("harness", "harness.noted")), text="next")
    validate(request(h.c))
    assert "NEVER SHOWN HERE" not in str(h.c.messages())
    rebuilt = Context()
    for e in h.log.events():
        rebuilt.apply(e)
    assert digest(rebuilt.messages()) == digest(h.c.messages()), "the log alone reproduces the request"


def test_the_stand_in_provider_does_reject_edited_history(tmp_path: Path) -> None:
    """Guards the tests above: if the stand-in accepted anything, they would prove nothing."""
    h = Harness(tmp_path)
    h("human", "human.said", text="one")
    h.reply({"type": "text", "text": "ok"}, use(1))
    h("tool", "call.finished", id="t1", ok=True, shown=[{"type": "text", "text": "r"}])
    good = h.c.messages()
    validate(request(h.c, good))
    edited = [{"role": "user", "content": [{"type": "text", "text": "ONE"}]}, *good[1:]]
    for bad in (edited, good[:-1], [*good[:2], {"role": "user", "content": [{"type": "text", "text": "x"}]}], good[1:]):
        with pytest.raises(Rejected):
            validate(request(h.c, bad))
