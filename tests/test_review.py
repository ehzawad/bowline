"""The optional second pair of eyes: it can try things out, cannot change anything, and never decides."""

from __future__ import annotations

import json

import pytest

from bowline.models import Unavailable
from bowline.models.scripted import call, say

from world import DONE, World

FIX = call("edit", edits=[{"path": "calc.py", "old": "a - b", "new": "a + b"}])
OBJECTION = json.dumps({"objections": [{"requirement": "adds strings", "problem": "fails", "command": "python3 -c 'import calc'", "observed": "PRINTED-BY-A-PROGRAM"}], "unchecked": []})


def test_objections_reach_the_agent_once_and_as_a_file(calc: World) -> None:
    s = calc.session([FIX, say(DONE), call("bash", command="echo reviewer > planted; python3 -c 'import calc; print(calc.add(1, 2))'"), say(f"Tried it.\n```json\n{OBJECTION}\n```"),
                      call("bash", command="cat /run/bowline/review.md", readonly=True), say(DONE)], review=True)
    v = s.ask("fix add")
    assert v["word"] == "tested" and not (calc.ws / "planted").exists(), "the reviewer works on a copy"
    first, second = calc.model.requests[2], calc.model.requests[4]
    assert first.purpose == "review" and "fix add" in json.dumps(first.messages) and "+    return a + b" in json.dumps(first.messages) and "It adds now" not in json.dumps(first.messages)
    told = [b["text"] for m in second.messages if m["role"] == "system" for b in m["content"]][-1]
    assert "1 objection" in told and "/run/bowline/review.md" in told and "PRINTED-BY-A-PROGRAM" not in told
    assert "PRINTED-BY-A-PROGRAM" in json.dumps(calc.model.requests[5].messages[-1])
    assert set(s.state.spend) == {"work", "review"}, "what it cost is listed separately"


@pytest.mark.parametrize("answer", [say('{"objections": [], "unchecked": []}'), say("I could not find anything."), Unavailable("overloaded")])
def test_a_reviewer_without_objections_or_without_an_answer_changes_nothing(calc: World, answer: object) -> None:
    s = calc.session([FIX, say(DONE), answer], review=True)
    assert s.ask("fix add")["word"] == "tested" and s.state.review is not None


def test_failing_checks_come_before_a_review(calc: World) -> None:
    calc.write("calc.py", "def add(a, b):\n    return a + b\n")
    s = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return 0\n"), say(DONE)], review=True, fix_rounds=0)
    assert s.ask("simplify")["word"] == "failing" and len(calc.model.requests) == 2
