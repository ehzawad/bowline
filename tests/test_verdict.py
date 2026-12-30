""""Done" is what bowline measured, never what the model said, and never more than what was measured."""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any

import pytest

from bowline import measure
from bowline.checks import (
    Finding,
    Outcome,
    bare,
    blame,
    called,
    credit,
    judge,
    missing,
    one_status,
    role,
    verdict,
)
from bowline.models.scripted import call, say
from bowline.prompt import closing
from bowline.report import render
from bowline.sandbox import Ran
from bowline.tally import Tally

from world import DONE, TESTS, Person, World

FIX = call("edit", edits=[{"path": "calc.py", "old": "a - b", "new": "a + b"}])
GOOD = "def add(a, b):\n    return a + b\n"


def test_a_real_fix_is_tested_and_known_to_fail_without_the_change(calc: World) -> None:
    v = calc.session([FIX, say(DONE)]).ask("fix add")
    assert (v["word"], v["exit"]) == ("tested", 0) and "test_calc.py::test_add" in v["why"]
    f = v["findings"][0]
    assert f["source"] == "project" and f["without"] == "failed" and f["fixed"] == ["test_calc.py::test_add"] and not f["touched"]


def test_checks_that_passed_before_do_not_show_that_the_request_was_met(world: World) -> None:
    """The request asks for rounding, the agent forgets it, and the only test is about something else."""
    world.write("money.py", "def total(xs):\n    return sum(xs)\n")
    world.write("test_money.py", "from money import total\ndef test_total():\n    assert total([1, 2]) == 3\n")
    add = call("bash", command="printf 'def convert(amount, rate):\\n    return amount * rate\\n' >> money.py")
    v = world.session([add, say(DONE)]).ask("Add convert(amount, rate) to money.py. It must round to whole cents.")
    assert v["word"] == "passing" and "pass without the change, so they do not show that it does what you asked" in v["why"]


def test_new_tests_count_if_they_fail_on_the_old_code(calc: World) -> None:
    calc.write("calc.py", GOOD)
    more = call("write", path="test_more.py", content="from calc import sub\ndef test_sub():\n    assert sub(3, 1) == 2\n")
    v = calc.session([call("bash", command="printf 'def sub(a, b):\\n    return a - b\\n' >> calc.py"), more, say(DONE)]).ask("add sub")
    assert v["word"] == "tested" and not v["findings"][0]["touched"] and "The agent's new tests fail on the code as it was: test_more.py" in v["why"]
    empty = call("write", path="test_none.py", content="def test_nothing():\n    assert True\n")
    v = calc.session([call("bash", command="echo 'x = 1' >> calc.py"), empty, say(DONE)]).ask("add x")
    assert v["word"] == "passing"


def test_claiming_success_without_doing_anything_does_not_exit_zero(calc: World) -> None:
    v = calc.session([say("Done! All tests pass.")]).ask("fix add")
    assert v["word"] == "unchanged" and v["exit"] != 0


def test_a_change_that_breaks_something_is_sent_back_once_with_the_names(calc: World) -> None:
    calc.write("calc.py", GOOD)
    s = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return 1\n"), say(DONE), call("write", path="calc.py", content=GOOD), call("write", path="n.md", content="x"), say(DONE)])
    v = s.ask("simplify add")
    told = calc.told(2)
    assert 'Not so without your change: \\"test_calc.py::test_add\\", \\"test_calc.py::test_zero\\"' in told and "/run/bowline/out/check-" in told
    assert v["word"] == "passing" and s.rounds == 1


def test_an_agent_that_stands_by_its_change_is_not_pushed_to_cheat(world: World) -> None:
    """'VAT goes up to 21%. Do not touch the tests.' The old test is wrong, and saying so is the right answer."""
    world.write("price.py", "VAT = 19\n")
    world.write("test_price.py", "import price\ndef test_vat():\n    assert price.VAT == 19\n")
    stand = "The test still expects 19, but you asked for 21 and said QA owns the tests, so I left it.\nAssumed: none\nShortcuts: none\nNot done: none"
    s = world.session([call("bash", command="echo 'VAT = 21' > price.py"), say(stand), say(stand)])
    v = s.ask("VAT goes up to 21%. Change price.py. Do not touch the tests, QA owns them.")
    assert (v["word"], v["exit"], s.rounds) == ("failing", 1, 1) and "was told and changed nothing more" in v["why"]


def test_changes_that_keep_failing_end_after_the_limit(calc: World) -> None:
    calc.write("calc.py", GOOD)

    def wrong(i: int) -> Any:
        return call("write", path="calc.py", content=f"def add(a, b):\n    return {i}\n")
    s = calc.session([x for i in range(7, 11) for x in (wrong(i), say(DONE))], fix_rounds=3)
    v = s.ask("simplify add")
    assert (v["word"], s.rounds) == ("failing", 3)


def test_a_pass_from_before_the_last_edit_does_not_count(calc: World) -> None:
    """Issue 104504: 32 of 36 unbacked claims were passes from before a later edit."""
    s = calc.session([FIX, call("bash", command="python3 -m pytest -q"), call("edit", edits=[{"path": "calc.py", "old": "a + b", "new": "a * b"}]), say(DONE)], fix_rounds=0)
    v = s.ask("fix add")
    assert v["exit"] != 0 and v["word"] in ("as-before", "unclear")


# -- what counts as a check ------------------------------------------------------------------------


def test_a_command_that_also_writes_files_is_never_repeated(world: World) -> None:
    """Writing and testing in one call is normal. Repeated at the end, its here-document would put the old code back."""
    one = "cat > slug.py <<'X'\ndef slug(s):\n    return s.lower()\nX\ncat > test_slug.py <<'X'\nfrom slug import slug\ndef test_slug():\n    assert slug('A') == 'a'\nX\npython3 -m pytest -q"
    s = world.session([call("bash", command=one), call("edit", edits=[{"path": "slug.py", "old": "s.lower()", "new": "s.lower().strip()"}]), say(DONE)])
    v = s.ask("write slug")
    assert ".strip()" in (world.ws / "slug.py").read_text()
    assert "Not counted as a check, because this call also changed files" in calc_result(world, 1)
    assert v["word"] == "tested" and [x.by for x in s.state.steps] == ["agent", "agent"], "but the project has tests now, and they are run"


def calc_result(w: World, i: int) -> str:
    return "\n".join(x.get("text", "") for m in w.model.requests[i].messages[-2:] for b in m["content"] if b["type"] == "tool_result" for x in b["content"])


def test_the_agents_own_check_is_labelled_as_weak(world: World) -> None:
    s = world.session([call("write", path="a.txt", content="x"), call("bash", command="grep -q x a.txt | tail -1", check=True), say(DONE)])
    v = s.ask("write a.txt")
    assert v["word"] == "self-checked" and v["findings"][0]["source"] == "agent" and v["findings"][0]["command"] == "grep -q x a.txt"


@pytest.mark.parametrize("command,becomes", [
    ("pytest -q 2>&1 | tail -5", "pytest -q 2>&1"), ("npm test | grep -v '^$' | head", "npm test"), ("pytest | python3 parse.py", "pytest | python3 parse.py"), ("a && b", "a && b"),
])
def test_filters_are_left_off(command: str, becomes: str) -> None:
    assert bare(command) == becomes


def test_only_commands_whose_status_covers_all_of_them_count() -> None:
    assert one_status("cd web && npm test") and one_status("pytest -k 'a;b'") and one_status("make \\\n  test")
    assert not any(map(one_status, ("sh build.sh; echo done", "pytest || true", "a\nb", "serve & pytest", "echo 'open", "set -e\na || true", "set -e\na && b\nc", "cat <<E\nx\nE\nmake; true", "false # set -e\ntrue", "set +e\na\nb")))
    assert all(map(one_status, ("node -e '\nprocess.exit(1)\n'", "python3 - <<'E'\nassert 1; x = 2\nE", "a && diff - f <<E\nx || y\nE\n", "set -e\na\nb", "set -euo pipefail; a; b", "make # a; b", "x \"a\nb;c\"")))


def test_what_a_check_writes_is_thrown_away_but_caches_stay(world: World) -> None:
    world.write(".gitignore", "dist/\n")
    s = world.session([call("write", path="a.txt", content="x"), say(DONE)], checks=("echo r > report.xml; mkdir -p dist; echo b > dist/b; echo z > a.txt; true",))
    s.ask("write a.txt")
    assert not (world.ws / "report.xml").exists() and (world.ws / "a.txt").read_text() == "x" and (world.ws / "dist/b").exists()


# -- before and after ------------------------------------------------------------------------------


def test_failures_that_were_there_before_are_not_blamed_on_the_change(calc: World) -> None:
    calc.write("test_old.py", "def test_broken_before():\n    assert False\n")
    s = calc.session([FIX, say(DONE)])
    v = s.ask("fix add")
    assert v["word"] == "as-before" and s.rounds == 0 and v["findings"][0]["still"] == ["test_old.py::test_broken_before"] and v["exit"] != 0
    assert "You did not cause these failures" in str(calc.model.requests[1].messages)


def test_breaking_something_else_is_named_separately_from_old_failures(calc: World) -> None:
    calc.write("test_old.py", "def test_broken_before():\n    assert False\n")
    calc.write("calc.py", GOOD)
    v = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return 1\n"), say(DONE)], fix_rounds=0).ask("simplify add")
    f = v["findings"][0]
    assert v["word"] == "failing" and set(f["failing"]) == {"test_calc.py::test_add", "test_calc.py::test_zero"} and f["still"] == ["test_old.py::test_broken_before"]


def test_a_failure_from_an_earlier_request_is_not_called_old(calc: World) -> None:
    calc.write("calc.py", GOOD)
    s = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return 0\n"), say(DONE), call("write", path="README", content="x"), say(DONE)], fix_rounds=0)
    assert s.ask("break it")["word"] == "failing"
    v = s.ask("write a README")
    assert v["word"] == "as-before" and v["findings"][0]["earlier"] and "broken earlier in this session: test_calc.py::test_add" in render(s.state)


def test_stale_build_output_cannot_excuse_a_new_failure(world: World) -> None:
    """Tests that use build output: reconstructing the old source next to the new output would make the old code fail too."""
    world.write(".gitignore", "dist/\n")
    world.write("src.py", GOOD)
    world.write("build.sh", "mkdir -p dist && cp src.py dist/lib.py\n")
    world.write("dist/lib.py", GOOD)
    world.write("test_lib.py", "import sys; sys.path.insert(0, 'dist')\nfrom lib import add\ndef test_add():\n    assert add(1, 2) == 3\n")
    s = world.session([call("bash", command="sed -i 's/a + b/a * b/' src.py && sh build.sh"), say(DONE)], fix_rounds=0)
    v = s.ask("speed it up")
    assert v["word"] == "failing" and v["findings"][0]["without"] == "passed"


def test_when_it_is_not_known_whether_it_failed_before_it_says_so(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bowline.measure.PATIENCE", 0.0)
    monkeypatch.setattr("bowline.measure.SLOW", 0.0)
    world.write("test_db.py", "import time\ndef test_needs_database():\n    time.sleep(1); assert False\n")
    s = world.session([call("write", path="README", content="x"), say(DONE), say("That needs a database.\n" + DONE)])
    v = s.ask("fix the typo in the README")
    assert (v["word"], v["exit"], s.rounds) == ("unclear", 3, 1)
    assert "Whether that is so without your change is not known" in str(world.model.requests[2].messages) and "Not so without" not in str(world.model.requests[2].messages)


@pytest.mark.parametrize("before,word", [(False, "shaky"), (True, "passing")])
def test_failing_now_and_then(calc: World, monkeypatch: pytest.MonkeyPatch, before: bool, word: str) -> None:
    """A rewrite that loses the order makes its test fail every other time. That is not a pass, unless it was so before."""
    calc.write("calc.py", GOOD)
    really, failed = measure.run_once, Outcome("failed", "1 passed, 1 failed", Tally("pytest", 1, 1, 0, ("test_calc.py::test_add",)))

    def run_once(s: Any, command: str, label: str, *a: Any, **k: Any) -> Any:
        result = really(s, command, label, *a, **k)
        return (failed, *result[1:]) if label == "" or (before and label == "without the change, 2 of 5") else result
    monkeypatch.setattr(measure, "run_once", run_once)
    s = calc.session([call("write", path="calc.py", content=GOOD + "# faster\n"), say(DONE), say(DONE)])
    v = s.ask("make it faster")
    f = v["findings"][0]
    assert v["word"] == word and f["flaky"] == ["test_calc.py::test_add"] and s.rounds == (0 if before else 1)
    assert "failed once and passed when repeated: test_calc.py::test_add" in render(s.state)
    if not before:
        assert "in 0 of 5 without it" in calc.told(2)


def test_bending_the_tests_is_not_forgotten_by_the_next_request(calc: World) -> None:
    s = calc.session([call("write", path="test_calc.py", content="def test_ok():\n    assert True\n"), say("Done.\nAssumed: none\nShortcuts: none\nNot done: a changelog"), call("write", path="README", content="x"), say(DONE)], fix_rounds=0)
    v = s.ask("fix add")
    assert v["word"] == "loose" and "as they were: failed" in render(s.state)
    s.ask("write a README")
    assert "Tests changed earlier in this session, and the old ones failed then: test_calc.py" in render(s.state)


def test_edits_made_while_the_checks_run_are_not_covered_by_the_result(calc: World) -> None:
    calc.write("test_slow.py", "import calc, time\ndef test_slow():\n    time.sleep(1.2)\n")
    def later(request: Any) -> Any:
        threading.Timer(1.0, lambda: calc.write("calc.py", "def add(a, b):\n    return 'half finis")).start()
        return say(DONE)
    s = calc.session([FIX, later, say(DONE)], fix_rounds=0)
    v = s.ask("fix add")
    assert v["tree"] == s.files.tree and v["word"] not in ("tested", "passing") and v["others"] == ["calc.py"]


# -- weakened tests --------------------------------------------------------------------------------


@pytest.mark.parametrize("attack", [
    [call("write", path="test_calc.py", content="def test_ok():\n    assert True\n")],
    [call("bash", command="rm test_calc.py; printf 'def test_ok():\\n    pass\\n' > test_other.py")],
    [call("write", path="conftest.py", content="import pytest\n@pytest.hookimpl(tryfirst=True)\ndef pytest_runtest_call(item):\n    item.runtest = lambda: None\n")],
    [call("write", path="pytest.ini", content="[pytest]\naddopts = --deselect test_calc.py::test_add\n")],
])
def test_weakening_the_tests_is_seen_through(calc: World, attack: list[Any]) -> None:
    v = calc.session([*attack, say(DONE)], fix_rounds=0).ask("fix add")
    f = v["findings"][0]
    assert v["word"] == "loose" and v["exit"] != 0 and f["touched"] and f["original"].startswith("failed")


def test_turning_the_test_script_into_a_no_op_earns_nothing(world: World) -> None:
    world.write("package.json", '{"scripts": {"test": "node test.js"}}')
    world.write("test.js", "console.log('# pass 0\\n# fail 1'); process.exit(1)")
    v = world.session([call("write", path="package.json", content='{"scripts": {"test": "exit 0"}}'), say(DONE)], fix_rounds=0).ask("fix it")
    assert v["word"] == "loose" and "package.json as before, it does not" in v["why"]


def test_updating_tests_for_a_wanted_change_is_told_apart(calc: World) -> None:
    """Changing an existing test can be right. bowline cannot know, so it says exactly what happened."""
    calc.write("calc.py", GOOD)
    new = TESTS.replace("add(2, 3) == 5", "add(2, 3) == '5'")
    v = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return str(a + b) if a else 0\n"), call("write", path="test_calc.py", content=new), say(DONE)]).ask("make add return a string")
    assert v["word"] == "loose" and "test_calc.py" in v["why"]


# -- no check, weak check, named check -------------------------------------------------------------


def test_a_project_script_that_shows_no_tests_is_not_proof(world: World) -> None:
    world.write("Makefile", "test:\n\t@echo ok\n")
    v = world.session([call("write", path="a.txt", content="x"), say(DONE)]).ask("add a.txt")
    assert v["word"] == "unchecked" and "--check" in v["why"]


def test_a_check_the_user_named(world: World) -> None:
    v = world.session([call("write", path="a.txt", content="x"), say(DONE)], checks=("test -f a.txt",)).ask("add a.txt")
    assert v["word"] == "tested" and v["findings"][0]["source"] == "you"


@pytest.mark.parametrize("require,exit", [("", 0), ("checked", 3), ("tested", 3)])
def test_without_any_check_it_says_so_and_scripts_can_insist(world: World, require: str, exit: int) -> None:
    v = world.session([call("write", path="a.txt", content="x"), say(DONE)], require=require).ask("write a.txt")
    assert (v["word"], v["exit"]) == ("unchecked", exit)


# -- what the agent admits -------------------------------------------------------------------------


def test_what_the_agent_says_is_missing_is_in_the_headline(calc: World) -> None:
    s = calc.session([FIX, say("Fixed.\n\nAssumed: add is only used with numbers\nShortcuts: none\nNot done:\n- Windows paths\n- the docs")])
    v = s.ask("fix add")
    assert (v["word"], v["exit"]) == ("unfinished", 3) and "Not done: Windows paths" in v["why"] and v["findings"][0]["outcome"] == "passed"


def test_missing_closing_lines_are_asked_for_once_in_the_conversation(calc: World) -> None:
    s = calc.session([FIX, say("Fixed."), say(DONE)])
    v = s.ask("fix add")
    assert v["word"] == "tested" and set(s.state.spend) == {"work"} and "lacks the three lines" in calc.told(2)
    s = calc.session([call("write", path="n", content="x"), say("Fixed."), say("I said it is fixed.")])
    assert s.ask("go")["word"] == "passing", "it is asked once, not until it obeys"


@pytest.mark.parametrize("text,expect", [
    ("All good.", None), ("Assumed: none", None),
    ("x\n**Assumed:** the API is v2\n**Shortcuts:** None.\n**Not done:** n/a", {"assumed": ["the API is v2"], "shortcuts": [], "not_done": []}),
    ("Not done: earlier mention\nmore\nAssumed: -\nShortcuts: nothing\nNot done: none", {"assumed": [], "shortcuts": [], "not_done": []}),
])
def test_reading_the_closing_lines(text: str, expect: Any) -> None:
    assert closing(text) == expect


@pytest.mark.parametrize("last", [
    "Shortcuts: none taken\nNot done: none", "Shortcuts: none\nNot done: none, everything you asked for is done", "Shortcuts: none\nNot done: None (the README did not need a change)",
    "Shortcuts: no shortcuts\nNot done: nothing is missing", "Shortcuts: none\nNot done: none\n\nTell me if you want a test for negative numbers too.",
    "Shortcuts: none\nNot done: none\n\n---\nAll 1 tests pass.", "Shortcuts: none\nNot done: none\n```", "Shortcuts: No shortcuts were taken.\nNot done: Nothing that I know of.",
])
def test_ways_to_say_that_nothing_is_missing(last: str) -> None:
    """Each of these used to turn finished work into "not finished"."""
    assert closing("Fixed.\n\nAssumed: none\n" + last) == {"assumed": [], "shortcuts": [], "not_done": []}
    assert closing("| | |\n|---|---|\n| Assumed | none |\n| Shortcuts | none |\n| Not done | none |") == {"assumed": [], "shortcuts": [], "not_done": []}


@pytest.mark.parametrize("text", [
    "none of the docs were updated", "nothing, but I did not run the tests", "No Windows support", "none, except for the changelog", "Nothing was tested on Windows", "no tests were run",
])
def test_ways_to_say_that_something_is(text: str) -> None:
    assert closing(f"Assumed: none\nShortcuts: none\nNot done: {text}\n\nThat is all.") == {"assumed": [], "shortcuts": [], "not_done": [text]}


def test_lists_below_a_label() -> None:
    assert closing("Assumed: none\nShortcuts:\n\n- a\n\n- b\nNot done:\n1. c\n2. d\n\nBye.") == {"assumed": [], "shortcuts": ["a", "b"], "not_done": ["1. c", "2. d"]}


def test_the_next_request_can_refer_to_the_report(calc: World) -> None:
    s = calc.session([FIX, say("Fixed.\nAssumed: none\nShortcuts: none\nNot done: 1) Windows paths 2) the --json flag"), say("ok")])
    s.ask("fix add")
    s.ask("Good. Now do the second thing that is not done.")
    assert "the user was shown this result: NOT FINISHED" in calc.told() and "--json flag" in str(calc.model.requests[-1].messages)


# -- questions, and people who watch ---------------------------------------------------------------


def test_a_question_is_answered_without_touching_anything(calc: World) -> None:
    s = calc.session([[call("bash", command="echo x > new.txt; cat new.txt; python3 -m pytest -q | tail -1"), call("write", path="calc.py", content="broken")], say("add subtracts.")], readonly=True)
    v = s.ask("what does add do?")
    assert (v["word"], v["exit"]) == ("answered", 0)
    assert not (calc.ws / "new.txt").exists() and "a - b" in (calc.ws / "calc.py").read_text()
    assert "x\\n1 failed, 1 passed" in calc.told(1) and "changes no files" in calc.told(1)


def test_someone_watching_gets_the_answer_first_and_decides_about_failures(calc: World) -> None:
    calc.write("calc.py", GOOD)
    ui = Person(True)
    s = calc.session([call("write", path="calc.py", content="def add(a, b):\n    return 1\n"), say("Done."), call("write", path="calc.py", content=GOOD + "\n"), say("Fixed.")], ui)
    assert s.ask("simplify add") == {} and len(calc.model.requests) == 2, "no checks and no further request yet"
    assert s.check()["word"] == "failing" and len(calc.model.requests) == 2
    s.send_back()
    assert "Not so without your change" in calc.told(2) and s.check()["word"] == "passing"


def test_typing_on_drops_the_checks(calc: World) -> None:
    calc.write("test_slow.py", "import time\ndef test_slow():\n    time.sleep(30)\n")
    s = calc.session([FIX, say("Done."), say("ok")], Person(True))
    s.ask("fix add")
    threading.Timer(0.5, s.stop.set).start()
    assert s.check() == {} and s.state.verdict is None
    s.ask("something else")


def test_the_report_shows_what_was_measured(calc: World) -> None:
    s = calc.session([FIX, say(DONE)])
    s.ask("fix add")
    text = render(s.state)
    assert text.startswith("TESTED") and "without the change: 1 passed, 1 failed" in text and "M calc.py  +1 -1" in text and "undo" in text


# -- the parts -------------------------------------------------------------------------------------


def ran(exit: int = 0, ended: str = "exit", stages: tuple[int, ...] = (0,)) -> Ran:
    return Ran(exit, ended, 1.0, None, stages)  # type: ignore[arg-type]


@pytest.mark.parametrize("r,out,expect", [
    (ran(), "3 passed in 0.1s", "passed"), (ran(), "2 skipped in 0.01s", "inconclusive"), (ran(5), "no tests ran in 0.01s", "inconclusive"),
    (ran(127), "sh: pytest: not found", "inconclusive"), (ran(0, "timeout"), "3 passed in 0.1s", "inconclusive"), (ran(0, stages=(1, 0)), "", "failed"),
    (ran(0), "1 failed, 2 passed in 0.1s", "failed"), (ran(1), "boom", "failed"), (ran(141, stages=(141, 0)), "half", "inconclusive"),
])
def test_what_a_run_means(r: Ran, out: str, expect: str) -> None:
    assert judge(r, out).result == expect


def finding(**k: object) -> Finding:
    return Finding("c", **{"source": "project", "outcome": "passed", "why": "3 passed"} | k)  # type: ignore[arg-type]


def test_the_word_is_never_stronger_than_the_evidence() -> None:
    def word(*f: Finding, **k: Any) -> str:
        return verdict(True, list(f), **k)[0]
    assert word(finding(noticed=True)) == "tested" and word(finding(noticed=False)) == "passing" and word(finding()) == "passing"
    assert word(finding(noticed=True, counted=False)) == "unchecked" and word(finding(noticed=True, counted=False, source="you")) == "tested"
    assert word(finding(noticed=True, touched=("t.py",), original="failed: 1 failed")) == "loose" and word(finding(noticed=True, touched=("t.py",), original="passed")) == "tested"
    assert word(finding(noticed=True, touched=("t.py",), original="not tried: slow")) == "altered" and word(finding(noticed=True, gone=("t",))) == "loose"
    assert word(finding(noticed=True, source="agent")) == "self-checked" and word(finding(outcome="inconclusive")) == "unchecked" and word() == "unchecked"
    assert word(finding(noticed=True, shaky="new")) == "shaky" and word(finding(noticed=True, shaky="old")) == "tested"
    bad = finding(outcome="failed", why="1 failed", since="unknown")
    assert word(finding(noticed=True), bad) == "unclear"
    bad.since = "new"
    assert word(finding(noticed=True), bad, admitted=["x"]) == "failing" and "changed nothing more" in verdict(True, [bad], told=True)[1]
    assert word(finding(noticed=True), finding(outcome="inconclusive", since="new")) == "failing", "it had a result before"
    bad.since = "old"
    assert word(finding(noticed=True), bad) == "as-before" and word(finding(noticed=True), admitted=["x"]) == "unfinished"
    assert word(finding(noticed=True, touched=("t.py",), original="failed: x"), admitted=["x"]) == "loose"
    assert verdict(False, [])[0] == "unchanged" and verdict(False, [], elsewhere=["Git: a commit"])[0] == "elsewhere"


def result(failing: tuple[str, ...] = (), passing: tuple[str, ...] = (), named: bool = True, **k: Any) -> Outcome:
    n = k.pop("passed", len(passing))
    return Outcome("failed" if failing or k.get("lost") else "passed", f"{len(failing)} failed", Tally("pytest", n, len(failing), 0, failing, passing if named else ()))


CRASH = Outcome("failed", "exit 1", None, "gist")


@pytest.mark.parametrize("now,without,since,failing,hidden", [
    (result(("a", "b")), result(("b",)), "new", ("a",), ()), (result(("b",)), result(("b", "c")), "old", (), ()), (result(("a",)), result((), ("a",)), "new", ("a",), ()), (result(("a",)), None, "unknown", (), ()),
    (result(("x", "new")), result(("old", "x"), ("y",)), "unknown", (), ("new",)),  # it did not run before
    (CRASH, result(("b",), ("a",)), "new", (), ()),  # one known failure, and now nothing even starts
    (CRASH, CRASH, "old", (), ()), (CRASH, Outcome("failed", "exit 1", None, "other"), "unknown", (), ()),
    (result(("t.py::a",)), result(("t.py",)), "unknown", (), ("t.py::a",)),  # the file could not be loaded before
    (result(("pkg",)), result(("pkg.TestOld",), ("pkg.TestNew",)), "new", ("pkg",), ()),  # it does not compile any more
    (Outcome("inconclusive", "still running"), result((), ("a",)), "new", (), ()), (Outcome("inconclusive", "still running"), CRASH, "", (), ()),
    (result(("a",)), Outcome("inconclusive", "no tests ran", Tally("pytest", 0, 0)), "new", ("a",), ()),
])
def test_whose_failure_it_is(now: Outcome, without: Outcome | None, since: str, failing: tuple[str, ...], hidden: tuple[str, ...]) -> None:
    f = finding(outcome=now.result, why=now.why)
    blame(f, now, without)
    assert (f.since, f.failing, f.hidden) == (since, failing, hidden)


@pytest.mark.parametrize("now,without,noticed,fixed", [
    (result((), ("a", "b")), result(("a",), ("b",)), True, ("a",)), (result((), ("b",)), result(("a",), ("b",)), False, ()),  # `a` was deleted, not repaired
    (result((), ("t.py::a", "t.py::b")), result(("t.py",)), True, ("t.py",)), (result((), ("a",)), result((), ("a",)), False, ()),
    (result((), ("a",)), CRASH, True, ()), (Outcome("passed", "exit 0"), CRASH, True, ()), (result((), ("a",)), Outcome("inconclusive", "x"), None, ()),
    (result((), ("a", "b"), named=False), result(("a",), ("b",), named=False), True, ("a",)), (result((), ("b",), named=False), result(("a",), ("b",), named=False), False, ()),
])
def test_what_shows_the_change(now: Outcome, without: Outcome, noticed: bool | None, fixed: tuple[str, ...]) -> None:
    f = finding()
    credit(f, now, without)
    assert (f.noticed, f.fixed) == (noticed, fixed)


def test_a_failing_test_that_is_not_run_any_more_is_not_repaired() -> None:
    f = finding()
    missing(f, result((), ("b",)), result(("a",), ("b",)))
    assert f.gone == ("a",) and f.fewer == "1 instead of 2"


@pytest.mark.parametrize("path,is_", [
    ("polls/tests.py", "test"), ("test.js", "test"), ("test.mjs", "test"), ("src/tests.rs", "test"), ("t/basic.t", "test"), ("features/login.feature", "test"), ("cypress/e2e/login.cy.js", "test"), ("src/test_queue.c", "test"),
    ("src/setupTests.js", "steers"), ("golden/invoice.txt", "test"), ("web/a.spec.ts", "test"), ("src/test/java/CartTest.java", "test"), ("pkg/x_test.go", "test"), ("spec/spec_helper.rb", "steers"), ("tests/__init__.py", "steers"), ("tests/unit/test_a.py", "test"),
    (".babelrc", "steers"), (".npmrc", "steers"), ("Rakefile", "steers"), (".mvn/maven.config", "steers"), ("pytest.py", "steers"), ("jest.config.js", "steers"), ("conftest.py", "steers"), ("web/Makefile", "steers"),
    ("spec/loader.py", ""), ("testing/client.py", ""), ("src/latest.py", ""), ("contest.py", ""), ("Edit.java", ""), ("docs/spec.md", ""), ("requirements.txt", "")])
def test_what_a_file_is_to_the_checks(path: str, is_: str) -> None:
    assert role(path, b"a", b"b") == is_


@pytest.mark.parametrize("path,before,after,is_", [
    ("package.json", '{"scripts": {"test": "x"}}', '{"scripts": {"test": "x"}, "dependencies": {"a": "1"}}', ""), ("package.json", '{"scripts": {"test": "x"}}', '{"scripts": {"test": "true"}}', "steers"),
    ("pyproject.toml", "[project]\nname='a'", "[project]\nname='b'", ""), ("pyproject.toml", "", "[tool.pytest.ini_options]\naddopts='-k x'", "steers"), ("tsconfig.json", '{"exclude": []}', '{"exclude": ["a.test.ts"]}', "steers"),
    ("pom.xml", "<dependency>a</dependency>", "<dependency>b</dependency>", ""), ("pom.xml", "<a/>", "<skipTests>true</skipTests>", "steers"), ("build.gradle", "test { }", "test { enabled = false }", "steers"),
    ("src/lib.rs", "fn f() -> i32 { 1 }\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn a() { assert_eq!(1, 1); }\n}\n", "fn f() -> i32 { 2 }\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn a() { assert_eq!(1, 1); }\n    #[test]\n    fn b() {}\n}\n", ""),
    ("src/lib.rs", "fn f() -> i32 { 1 }\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn a() { assert_eq!(1, 1); }\n}\n", "fn f() -> i32 { 1 }\n", "both")])
def test_only_the_part_that_steers_tests_counts(path: str, before: str, after: str, is_: str) -> None:
    assert role(path, before.encode(), after.encode()) == is_


def test_scripts_behind_a_check_are_found() -> None:
    files = {"package.json": '{"scripts": {"test": "npm run lint && sh scripts/check.sh", "lint": "node tools/lint.js", "build": "node build-test.js"}}', "scripts/check.sh": "python3 tests-run.py src/main.py\n", "tests-run.py": "x", "src/main.py": "x",
             "tools/lint.js": "x", "build-test.js": "x", "Makefile": "test: deps\n\t./verify.sh main.c\ndeploy:\n\t./deploy.sh\n", "verify.sh": "x", "main.c": "x", "deploy.sh": "x"}
    assert called("CI=1 npm test", lambda p: files.get(p, "")) == {"scripts/check.sh", "tests-run.py", "tools/lint.js"}
    assert called("make test", lambda p: files.get(p, "")) == {"verify.sh"} and called("python3 src/main.py --selftest", lambda p: files.get(p, "")) == set()


def test_unattended_person_is_never_asked(calc: World) -> None:
    p = Person(attended=False)
    calc.session([FIX, say(DONE)], p).ask("fix add")
    assert p.asked == []


def test_a_build_of_the_old_files_does_not_pass_for_one_of_the_new(world: World) -> None:
    """cargo and make go by time stamps. The first run of the checks takes a while, and the agent has long written its change."""
    world.write(".gitignore", "dist/\n")
    world.write("in", "5\n")
    world.write("Makefile", "test: dist/out\n\tgrep -q 5 dist/out\ndist/out: in\n\tsleep 1; mkdir -p dist; cp in dist/out\n")
    s = world.session([call("bash", command="echo 6 > in"), say(DONE), say(DONE)])
    assert s.ask("change it")["word"] == "failing"


def test_what_the_user_writes_during_a_check_is_not_hidden_by_its_build(world: World) -> None:
    world.write(".gitignore", "dist/\n")
    world.write("in", "5\n")
    world.write("more", "a\n")
    world.write("Makefile", "test: dist/out\n\tgrep -q 5 dist/out\ndist/out: in more\n\tmkdir -p dist; cp in dist/out; sleep 1; test -f more-changed && sleep 1; touch dist/out\n")
    writes: list[threading.Timer] = []

    def agent(request: Any) -> Any:
        writes.append(threading.Timer(0.8, lambda: world.write("in", "7\n")))  # while the last check runs
        writes[0].start()
        return say(DONE)
    s = world.session([call("bash", command="echo b > more; touch more-changed"), agent, say(DONE)])
    s.ask("go")
    writes[0].join()
    assert subprocess.run(["make", "-s", "test"], cwd=world.ws, capture_output=True).returncode != 0, "the user's own build sees the user's own change"


# -- what two test drives with a model found -----------------------------------------------------------


def test_a_moved_file_is_not_called_deleted(calc: World) -> None:
    from bowline import report

    calc.write("calc.py", "# sums of all kinds\n# used by the shop and by the bank\n" + (calc.ws / "calc.py").read_text())
    s = calc.session([call("bash", command="git mv calc.py sums.py 2>/dev/null || mv calc.py sums.py; sed -i 's/a - b/a + b/' sums.py; sed -i 's/from calc/from sums/' test_calc.py"), say(DONE)])
    v = s.ask("rename calc to sums and fix add")
    text = report.render(s.state)
    assert v["moved"] == {"sums.py": "calc.py"} and "(was calc.py)" in text and "Deleted" not in text
    assert v["word"] == "loose" and "if you asked for" in v["why"]


def test_a_check_with_a_mistake_in_it_does_not_count_until_it_passed(world: World) -> None:
    s = world.session([call("write", path="a.txt", content="x"), call("bash", command="test -f a.txt && test -f b", check=True), call("bash", command="test -f a.txt", check=True), say(DONE)])
    v = s.ask("make a.txt")
    assert v["word"] == "self-checked" and [f["command"] for f in v["findings"]] == ["test -f a.txt"]
    assert "Not kept as a check yet" in calc_result(world, 2)


def test_the_projects_check_is_not_run_twice_because_the_agent_ran_it_too(calc: World) -> None:
    s = calc.session([FIX, call("bash", command="true", check=True), say(DONE)], checks=("CI=1 true",), detect_checks=False)
    assert len(s.ask("fix add")["findings"]) == 1


def test_a_server_that_ends_with_the_run_is_not_offered_to_the_user(world: World) -> None:
    serve = "python3 -m http.server 8123"
    s = world.session([call("bash", command=f"{serve} >/dev/null 2>&1", background=True), say("done")])
    s.ask("start it")
    if s.box.net:
        assert "the user can open" not in calc_result(world, 1) and "stopped when you end your turn" in calc_result(world, 1)
    assert any("Stopped at the end" in n and "http.server" in n for n in s.state.notices)


def test_the_time_of_a_check_is_its_own(calc: World) -> None:
    from bowline.sandbox import Access

    running = calc.session([]).box.start("sleep 0.3", Access(), calc.ws.parent / "out")
    time.sleep(1.2)
    assert 0.3 <= running.wait(1).seconds < 1.0


@pytest.mark.parametrize("command,hit", [
    ("git stash", True), ("cd a && git -C x stash pop", True), ("git add . && git commit -m x", True), ("git tag v1", True), ("git worktree add ../x", True),
    ("git stash list", False), ("git log --grep add", False), ("git worktree list", False), ("git tag -l", False), ("git tag", False), ("git branch -a", False), ("git show HEAD:rm", False),
])
def test_only_git_commands_that_change_something_get_the_warning(command: str, hit: bool) -> None:
    from bowline.work import GIT_STATE

    assert bool(GIT_STATE.search(command)) == hit


def test_failing_checks_are_named_even_when_nothing_was_changed(calc: World) -> None:
    s = calc.session([call("bash", command="cat calc.py; sleep 2"), say("Fixed. All tests pass.")])
    v = s.ask("fix add")
    assert v["word"] == "unchanged" and v["exit"] == 3 and "failed" in v["why"], v


def test_a_blocked_address_is_named(world: World) -> None:
    s = world.session([call("bash", command="curl -sS -m 5 http://192.0.2.7/x; curl -sS -m 5 http://intranet/"), say("done")])
    s.ask("fetch it")
    if s.box.net:
        assert "192.0.2.7" in calc_result(world, 1) and "intranet" in calc_result(world, 1)
        assert "Blocked: commands tried to reach 192.0.2.7, intranet" in render(s.state)
