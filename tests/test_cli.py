"""bowline as its user meets it: a real process, a real terminal, and a model that answers through files."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bowline import peers
from bowline.cli import pick
from bowline.models.scripted import call, say

from emulator import Emulator

FIX = call("edit", edits=[{"path": "calc.py", "old": "a - b", "new": "a + b"}])
END = "\nAssumed: none\nShortcuts: none\nNot done: none"


class Desk:
    """A project, a model whose replies are laid out in advance, and ways to start bowline."""

    def __init__(self, ws: Path, tmp: Path) -> None:
        self.ws, self.mail = ws, tmp / "mail"
        self.mail.mkdir()
        self.env = {**os.environ, "XDG_STATE_HOME": str(tmp / "state"), "XDG_CONFIG_HOME": str(tmp / "config"), "TERM": "xterm-256color", "HOME": str(tmp / "home"), "PYTHONFAULTHANDLER": "1"}
        (tmp / "home").mkdir()
        for k in [k for k in self.env if k.startswith("ANTHROPIC_")]:
            del self.env[k]
        self._n = 0

    def reply(self, *steps: Any) -> None:
        for step in steps:
            self._n += 1
            tmp = self.mail / f"r{self._n}.tmp"
            tmp.write_text(json.dumps({"content": [step] if isinstance(step, dict) else step}))
            os.replace(tmp, self.mail / f"reply-{self._n:03}.json")

    def requests(self) -> list[Any]:
        return [json.loads(f.read_text()) for f in sorted(self.mail.glob("request-*.json"))]

    def both(self, *args: str, stdin: str = "", model: bool = False, code: int | None = 0) -> tuple[str, str]:
        extra = ["--model", f"mailbox:{self.mail}"] if model else []
        p = subprocess.run([sys.executable, "-m", "bowline", *args, *extra], cwd=self.ws, env=self.env, input=stdin, capture_output=True, text=True, timeout=60)
        assert code is None or p.returncode == code, (p.returncode, p.stdout[-1500:], p.stderr[-1500:])
        assert "Traceback" not in p.stderr
        return p.stdout, p.stderr

    def run(self, *args: str, stdin: str = "", model: bool = False, code: int | None = 0) -> str:
        return "".join(self.both(*args, stdin=stdin, model=model, code=code))


class Screen:
    """bowline in a terminal, with someone typing. What is on the screen is worked out as a terminal would."""

    def __init__(self, desk: Desk, *args: str) -> None:
        self.pid, self.fd = pty.fork()
        if not self.pid:
            os.chdir(desk.ws)
            os.execvpe(sys.executable, [sys.executable, "-m", "bowline", *args, "--model", f"mailbox:{desk.mail}"], desk.env)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        self.screen = Emulator(100)
        self.raw = ""
        self.seen = ""  # everything that was ever on the screen, in the order it appeared
        self.at = 0

    def _pump(self, wait: float = 0.1) -> None:
        if select.select([self.fd], [], [], wait)[0]:
            try:
                data = os.read(self.fd, 65536).decode("utf-8", "replace")
            except OSError:
                time.sleep(0.05)
                return
            self.raw += data
            self.screen.feed(data)
            self.seen += "\n" + self.screen.text[-6000:]

    def wait_for(self, what: str, timeout: float = 20) -> None:
        """Until this is on the screen, or was for a moment, since the last thing we waited for."""
        end = time.monotonic() + timeout
        while not (m := re.search(what, self.seen[self.at:])):
            assert time.monotonic() < end, f"{what!r} did not appear. On the screen:\n{self.screen.text[-3000:]}"
            self._pump()
        self.at = len(self.seen) - 6000 if len(self.seen) - self.at > 12000 and m.end() < len(self.seen) - self.at - 6000 else self.at

    def settle(self, seconds: float = 0.4) -> str:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._pump(0.05)
        return self.screen.text

    def type(self, text: str) -> None:
        self.at = len(self.seen)
        os.write(self.fd, text.encode())

    def paste(self, text: str) -> None:
        self.type(f"\x1b[200~{text}\x1b[201~")

    def ended(self, timeout: float = 15) -> int:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            self._pump(0.05)
            if pid:
                return os.waitstatus_to_exitcode(status)
        os.kill(self.pid, signal.SIGABRT)  # prints where every thread is
        self.settle(1)
        raise AssertionError(f"it did not end:\n{self.screen.text[-3000:]}")

    def leave(self) -> int:
        self.type("/exit\r")
        code = self.ended()
        assert not self.screen.unknown, f"control sequences nobody expected: {self.screen.unknown}"
        return code


@pytest.fixture
def desk(git_ws: Path, tmp_path: Path) -> Desk:
    from world import BROKEN, TESTS

    (git_ws / "calc.py").write_text(BROKEN)
    (git_ws / "test_calc.py").write_text(TESTS)
    return Desk(git_ws, tmp_path)


@pytest.fixture
def screen(desk: Desk) -> Iterator[Any]:
    made: list[Screen] = []

    def start(*args: str) -> Screen:
        made.append(Screen(desk, *args))
        return made[-1]

    yield start
    for s in made:
        try:
            os.kill(s.pid, signal.SIGKILL)
            os.waitpid(s.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass


# -- unattended --------------------------------------------------------------------------------------


def test_a_whole_run_and_everything_that_looks_back_at_it(desk: Desk) -> None:
    desk.reply(FIX, call("bash", command="echo 'X=1' > .envrc; seq 5000"), say("Fixed." + END))
    out = desk.run("-p", "fix add", model=True)
    assert "Fixed." in out and "TESTED" in out and "M calc.py  +1 -1" in out and "Waiting for you" in out
    assert "TESTED" in desk.run("show") and "tested" in desk.run("sessions")
    log = desk.run("log")
    assert "edit calc.py" in log and "check on the untouched files" in log and "held back until you accept it: .envrc" in log
    assert "+    return a + b" in desk.run("diff") and "+X=1" in desk.run("held")
    assert "5000" in desk.run("output", "1") and "every one reproduced exactly" in desk.run("replay") and "work" in desk.run("cost")
    assert "Carried over: .envrc" in desk.run("accept") and (desk.ws / ".envrc").read_text() == "X=1\n"
    assert "nothing is waiting" in desk.run("accept", code=1)
    assert "Taken back: calc.py" in desk.run("undo") and "a - b" in (desk.ws / "calc.py").read_text() and (desk.ws / ".envrc").exists()
    assert "nothing to take back" in desk.run("undo")


@pytest.mark.parametrize("args,reply,code,word", [
    (["-p", "do nothing"], say("Done!"), 3, "NOTHING WAS CHANGED"), (["ask", "-p", "what is it?"], say("A calculator."), 0, "ANSWERED"),
])
def test_exit_status(desk: Desk, args: list[str], reply: Any, code: int, word: str) -> None:
    desk.reply(reply)
    assert word in desk.run(*args, model=True, code=code)


def test_events_for_programs(desk: Desk) -> None:
    desk.reply(FIX, say("Fixed." + END))
    rows = [json.loads(x) for x in desk.run("--json", "fix add", model=True).strip().split("\n")]
    assert rows[0]["kind"] == "session.opened" and rows[-1]["kind"] in ("verdict", "process.ended") and next(r for r in rows if r["kind"] == "verdict")["data"]["word"] == "tested"


def test_a_request_can_come_from_a_pipe(desk: Desk) -> None:
    desk.reply(say("I see."))
    desk.run("-p", "-", stdin="first line\nsecond line\n", model=True, code=3)
    assert desk.requests()[0]["messages"][0]["content"][-1]["text"] == "first line\nsecond line"


def test_resume_goes_on_with_what_was_said(desk: Desk) -> None:
    desk.reply(say("Hello."), say("As I said."))
    desk.run("-p", "hi", model=True, code=3)
    desk.run("resume", "-p", "again", model=True, code=3)
    texts = [b.get("text") for m in desk.requests()[1]["messages"] for b in m["content"]]
    assert "hi" in texts and "Hello." in texts and "again" in texts


@pytest.mark.parametrize("args,says", [
    (["show"], "no session"), (["-p"], "say what you want"), (["-C", "/nope", "do it"], "not a folder"), (["resume", "--session", "xyz"], "no session xyz"), (["-p", "--effort", "huge", "do it"], "effort must be"), (["-p", "--name", "my session", "do it"], "a name"),
    (["frobnicate"], "write: bowline do frobnicate"), (["undoo"], "Did you mean: bowline undo"), (["continue"], "Did you mean: bowline resume"), (["-p", "-C", ".", "--model", "claude-opus-5-6", "do it"], "no Claude API credentials"), (["run", "the", "tests"], "for a request, write"),
])
def test_mistakes_are_explained_without_a_traceback(desk: Desk, args: list[str], says: str) -> None:
    out = desk.run(*args, code=2)
    assert says in out and "Traceback" not in out


def test_run_is_the_same_box_for_the_users_own_commands(desk: Desk) -> None:
    desk.env["SECRET_KEY"] = "hunter2"
    out = desk.run("run", "--", "sh", "-c", "env; echo built > out.txt; curl -sS https://api.example.com; exit 7", code=7)
    assert "hunter2" not in out and "blocked access to api.example.com" in out and (desk.ws / "out.txt").exists()


def test_doctor_and_the_rest(desk: Desk) -> None:
    (desk.ws / ".env").write_text("KEY=1")
    (desk.ws / ".gitignore").write_text(".env\n")
    before = sorted(p.name for p in desk.ws.iterdir())
    out = desk.run("doctor")
    assert "✗" not in out and "commands work on a private layer" in out and "pytest" in out and ".env. Hide them" in out
    assert sorted(p.name for p in desk.ws.iterdir()) == before
    assert "max_cost" in desk.run("config") and "You are a coding agent" in desk.run("prompt") and "bowline undo" in desk.run("--help")


def test_clean_deletes_only_what_it_was_told_to(desk: Desk) -> None:
    desk.reply(say("Hello."))
    desk.run("-p", "hi", model=True, code=3)
    assert "1 sessions" in desk.run("clean") and "Nothing is that old" in desk.run("clean", "--older-than", "1")
    assert "Nothing was deleted" in desk.run("clean", "--older-than", "0", code=1) and "NOTHING" in desk.run("show")
    assert "Deleted." in desk.run("clean", "--older-than", "0", "--yes")
    desk.run("show", code=2)


def test_clean_spares_a_session_with_an_unread_message(desk: Desk) -> None:
    desk.reply(say("Hello."), say("Hello."), call("message", to="old", text="read me"), say("ok"))
    for name in ("old", "older"):
        desk.run("-p", "--name", name, "hi", model=True, code=3)
    for log in (Path(desk.env["XDG_STATE_HOME"]) / "bowline/sessions").glob("*/log.jsonl"):
        os.utime(log, (1, 1))
    desk.run("-p", "--name", "api", "tell old", model=True, code=None)
    assert "deletes 1 sessions" in desk.run("clean", "--older-than", "30", "--yes") and "old: hi" in desk.run("sessions")


def test_clean_knows_that_a_project_was_moved(desk: Desk, tmp_path: Path) -> None:
    desk.reply(FIX, say("Fixed." + END), say("Hello."))
    desk.run("-p", "fix add", model=True)
    new = desk.ws.rename(tmp_path / "moved")
    desk.ws = new
    sid = desk.run("sessions", "--all").split()[0]
    desk.run("resume", "--session", sid, "--moved", "-p", "hi", model=True, code=None)
    assert sid in desk.run("sessions")
    desk.run("clean", "--older-than", "30", "--yes")  # the versions of the new place belong to a session
    assert "+    return a + b" in desk.run("diff", "--all") and "Taken back: calc.py" in desk.run("undo") and "a - b" in (new / "calc.py").read_text()


def test_a_name_means_the_session_with_that_name_and_not_one_whose_id_ends_like_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rows = [("20261230-1-26fe", {"workspace": "/w"}), ("20261230-2-59f0", {"workspace": "/w", "name": "e"}), ("20261230-3-a637", {"workspace": "/w", "name": "26fe"}), ("20261230-4-1111", {"workspace": "/w", "name": "e"})]
    monkeypatch.setattr(peers, "sessions", lambda: [(sid, h, 0.0) for sid, h in rows])
    assert pick("e", tmp_path) == "20261230-2-59f0" and pick("a637", tmp_path) == "20261230-3-a637" and pick("37", tmp_path) == "20261230-3-a637"
    with pytest.raises(FileNotFoundError, match="fits several"):
        pick("26fe", tmp_path)
    monkeypatch.setattr(peers, "is_open", lambda sid: sid.endswith("1111"))
    assert pick("e", tmp_path, live=True) == "20261230-4-1111"


# -- attended ----------------------------------------------------------------------------------------


def test_a_conversation(desk: Desk, screen: Any) -> None:
    desk.reply(FIX, say("# Result\nFixed **it**." + END), say("You are welcome."))
    s = screen("fix add")
    s.wait_for("sandboxed")
    s.wait_for("Fixed it.")
    s.wait_for("TESTED")
    s.type("thanks\r")
    s.wait_for("You are welcome.")
    s.type("/undo\r")
    s.wait_for("Taken back: calc.py")
    text = s.settle()
    assert "> fix add" in text and "+    return a + b" in text and "> thanks" in text and s.screen.cursor == "> "
    assert s.leave() == 0 and "a - b" in (desk.ws / "calc.py").read_text() and "bowline resume --session" in s.screen.text


def test_a_failure_is_sent_back_with_enter(desk: Desk, screen: Any) -> None:
    (desk.ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    desk.reply(call("write", path="calc.py", content="def add(a, b):\n    return 1\n"), say("Simplified."))
    s = screen("simplify add")
    s.wait_for("CHECKS FAIL")
    s.wait_for("Enter alone has the agent deal with that")
    desk.reply(call("write", path="calc.py", content="def add(a, b):\n    return b + a\n"), say("Repaired."))
    s.type("\r")
    s.wait_for("Repaired.")
    s.wait_for("CHECKS PASS")
    s.leave()
    assert "Not so without your change" in json.dumps(desk.requests()[2])


def test_an_old_failure_is_offered_without_blame(desk: Desk, screen: Any) -> None:
    desk.reply(call("write", path="README", content="x"), say("Written."), say("ok"))
    s = screen("write a README")
    s.wait_for("ALSO WITHOUT THIS CHANGE")
    s.wait_for("Enter alone")
    assert "test_calc.py::test_add" in s.screen.text
    s.type("\r")
    s.wait_for("ok")
    s.leave()
    told = json.dumps(desk.requests()[2])
    assert "repair a check that fails without your change too" in told and "test_calc.py::test_add" in told and "your change broke" not in told


def test_agreement_is_asked_with_the_content_and_early_keys_do_not_count(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="sleep 2; echo 'export A=1' > .envrc"), say("ok"))
    s = screen("set it up")
    s.wait_for("running: sleep 2")
    s.type("y\r")  # typed before there is a question: a message, not an answer
    s.type("half a sent")
    s.wait_for(r"Do you agree to changing \.envrc\?")
    s.wait_for(r"\| \+export A=1")
    assert not (desk.ws / ".envrc").exists() and s.settle() and s.screen.cursor == "? "
    s.type("perhaps\r")
    s.wait_for("not an answer to this question")
    s.type("y\r")
    s.wait_for("ok")
    s.settle()
    assert (desk.ws / ".envrc").exists() and s.screen.cursor == "> half a sent", "what was half typed is still there"
    s.type("\x15")
    s.leave()


def test_allowed_once_and_for_all(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="true", hosts=["registry.npmjs.org"]), say("ok"))
    s = screen("install")
    s.wait_for("always in this project")
    s.type("p\r")
    s.wait_for("ok")
    s.leave()
    desk.reply(call("bash", command="true", hosts=["registry.npmjs.org"]), say("ok"))
    assert "needs agreement" not in desk.run("-p", "again", model=True, code=3) and "allowed in this project" in desk.run("config")


def test_a_question_from_the_agent(desk: Desk, screen: Any) -> None:
    desk.reply([call("ask", question="Which one?", options=["Postgres", "SQLite"]), call("ask", question="And where?", default="here")], say("Fine."))
    s = screen("choose")
    s.wait_for("The agent asks")
    s.wait_for("2. SQLite")
    s.type("2\r")
    s.wait_for("Enter alone means: here")
    s.type("\r")
    s.wait_for("Fine.")
    s.leave()
    assert "The user answered: SQLite" in json.dumps(desk.requests()[1]) and "The user answered: here" in json.dumps(desk.requests()[1])


def test_a_pasted_text_waits_for_enter(desk: Desk, screen: Any) -> None:
    desk.reply(say("Hello."), say("I see."))
    s = screen("hi")
    s.wait_for("nothing in the project was changed")
    code = "    Traceback:\n  File x\n" + "y" * 5000 + "\nValueError\n"
    s.paste(code)
    s.settle()
    assert len(desk.requests()) == 1
    s.type("why?\r")
    s.wait_for("I see.")
    s.leave()
    assert any(b.get("text") == code + "why?" for b in desk.requests()[1]["messages"][-2]["content"])


def test_control_c_stops_the_agent_and_not_the_session(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="echo half > half.txt; sleep 60"), say("Going on."))
    s = screen("work")
    s.wait_for("running: echo half")
    s.type("\x03")
    s.wait_for("INTERRUPTED")
    s.type("go on\r")
    s.wait_for("Going on.")
    assert not (desk.ws / "half.txt").exists()
    s.leave()


@pytest.mark.parametrize("when", ["at the prompt", "while it works", "while it starts"])
def test_control_c_twice_leaves_without_a_traceback(desk: Desk, screen: Any, when: str) -> None:
    desk.reply(call("bash", command="sleep 60") if when == "while it works" else say("Hello."))
    if when == "while it starts":  # git takes its time
        slow = desk.mail / "git"
        slow.write_text('#!/bin/sh\nsleep 1; exec /usr/bin/git "$@"\n')
        slow.chmod(0o755)
        desk.env["PATH"] = f"{desk.mail}:{desk.env['PATH']}"
    s = screen("work")
    if when == "while it starts":
        time.sleep(1.2)
    else:
        s.wait_for("running: sleep" if when == "while it works" else "nothing in the project was changed")
    s.type("\x03")
    if when == "at the prompt":
        s.wait_for("Ctrl-C again to leave")
    time.sleep(0.3)
    if when != "while it starts":
        s.type("\x03")
    assert s.ended() == (130 if when == "while it starts" else 0) and "Traceback" not in s.raw


def test_text_from_the_model_cannot_drive_the_terminal(desk: Desk, screen: Any) -> None:
    desk.reply(say("safe\x1b[2J\x1b]0;evil\x07 text\r\x1b[1A> y"))
    s = screen("hi")
    s.wait_for("safe")
    s.leave()
    assert "safe text> y" in s.screen.text and "\x1b[2J" not in s.raw and "\x1b]0;" not in s.raw


def test_commands_that_only_look_never_wait(desk: Desk, screen: Any) -> None:
    (desk.ws / "test_slow.py").write_text("import time\ndef test_slow():\n    time.sleep(2)\n")
    desk.reply(FIX, call("bash", command="sleep 2"), say("Done."), say("Noted."))
    s = screen("fix it")
    s.wait_for("running: sleep 2")
    s.type("/diff\r")
    s.wait_for(r"> /diff")
    s.wait_for(r"\+    return a \+ b")
    s.type("/undo\r")
    s.wait_for("when the agent has stopped")
    s.type("one more thing\r")
    s.wait_for("the agent gets this before its next step")
    s.wait_for("Taken back: calc.py")
    s.leave()
    assert "one more thing" in json.dumps(desk.requests()[-1]) and "/undo" not in json.dumps(desk.requests()) and "/diff" not in json.dumps(desk.requests())


def test_looking_around_does_not_cancel_the_checks(desk: Desk, screen: Any) -> None:
    (desk.ws / "test_slow.py").write_text("import time\ndef test_slow():\n    time.sleep(1.5)\n")
    desk.reply(FIX, say("Done."))
    s = screen("fix it")
    s.wait_for("Done.")
    s.wait_for("checking")
    s.type("/diff\r")
    s.type("\r")
    s.wait_for("TESTED")
    s.leave()


def test_commands_are_not_requests(desk: Desk, screen: Any) -> None:
    desk.reply(FIX, say("Done."))
    s = screen("fix it")
    s.wait_for("TESTED")
    for line, answer in (("/output check-1", "test_calc.py"), ("/diff nope.py", "no changes"), ("bowline undo 9999", "nothing to take back"), ("/model x", "There is no command /model"), ("/cost", "prompt tokens"), ("/help", "Escape or Ctrl-C")):
        s.type(line + "\r")
        s.wait_for(answer)
    s.leave()
    assert len(desk.requests()) == 2


def test_typing_while_an_answer_arrives(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="for i in 1 2 3 4 5 6; do echo $i; sleep 0.3; done"), say("Every caller that sums prices is wrong.\nI looked at two places."), say("Yes."))
    s = screen("look")
    s.wait_for("running: for i")
    for c in "also négative numbers":
        s.type(c)
        time.sleep(0.05)
    s.settle(1.5)
    s.wait_for("two places")
    text = s.settle()
    assert "\nEvery caller that sums prices is wrong.\nI looked at two places.\n" in text and s.screen.cursor == "> also négative numbers"
    s.type("\x1b[D\x1b[D\x1b[D\x1b[D\x1b[D\x1b[D\x1b[Dbig \r")
    s.wait_for("Yes.")
    s.leave()
    assert "also n\\u00e9gative big numbers" in json.dumps(desk.requests()[-1])


def test_finished_lines_are_never_rewritten(desk: Desk, screen: Any) -> None:
    """Whatever is redrawn below, what has been printed once stays where it is."""
    desk.reply(call("bash", command="sleep 1.2; seq 3"), say("\n".join(f"line {i}: " + "word " * 30 for i in range(30))), say("ok"))
    s = screen("work")
    s.wait_for("running: sleep")
    before = s.screen.text.split("> work")[0]
    s.type("typed meanwhile")
    s.wait_for("line 29")
    text = s.settle()
    assert text.startswith(before) and all(text.count(f"line {i}: " + ("word " * 30).strip()) == 1 for i in range(30))
    s.type("\x15")
    s.leave()


def test_what_ends_at_the_prompt_is_taken_in(desk: Desk, screen: Any) -> None:
    """The job outlasts its time limit and is done while the user is at lunch."""
    desk.reply(call("bash", command="sleep 2; echo a,b > table.csv", timeout=1), say("It will take a while."))
    s = screen("make the table")
    s.wait_for("It will take a while")
    s.wait_for("p1 ended with exit 0, changed table.csv")
    assert (desk.ws / "table.csv").read_text() == "a,b\n"
    s.leave()


def test_what_is_still_running_is_not_thrown_away_by_accident(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="sleep 60; echo a,b > table.csv", timeout=1), say("It will take a while."))
    s = screen("make the table")
    s.wait_for("It will take a while")
    s.type("/exit\r")
    s.wait_for("Still running, and what it has written is lost")
    s.leave()


def test_a_server_that_starts_slowly_is_announced(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="sleep 2; exec python3 -m http.server 18731 --bind 127.0.0.1", background=True), say("Have a look."))
    s = screen("start it")
    s.wait_for("Have a look")
    s.wait_for(r"open in your browser: http://localhost:\d+")
    port = int(re.findall(r"localhost:(\d+)", s.screen.text)[-1])
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/calc.py", timeout=5) as r:
        assert b"def add" in r.read()
    s.leave()


def test_resuming_shows_where_things_stand(desk: Desk, screen: Any) -> None:
    desk.reply(FIX, say("Fixed it." + END), say("Again."))
    desk.run("-p", "fix add", model=True)
    s = screen("resume")
    s.wait_for("begun with: fix add")
    s.wait_for("Fixed it.")
    s.wait_for("the last result: TESTED")
    s.type("\x1b[A\x1b[Athanks\r")
    s.wait_for("Again.")
    s.leave()


def test_what_is_typed_while_it_starts_is_sent(desk: Desk, screen: Any) -> None:
    desk.reply(say("Hello."), say("Again."))
    s = screen()
    s.type("first\rsecond\r")  # the terminal is not ours yet, so these arrive as line breaks
    s.wait_for("Hello.")
    assert "first" in json.dumps(desk.requests()) and "second" in json.dumps(desk.requests())
    s.leave()


def test_without_a_sandbox_the_question_says_what_would_happen(desk: Desk, screen: Any, tmp_path: Path) -> None:
    broken = tmp_path / "nobin" / "bwrap"
    broken.parent.mkdir()
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    desk.env["PATH"] = f"{broken.parent}:{desk.env['PATH']}"
    desk.reply(FIX, say("Fixed." + END))
    s = screen("fix add")
    s.wait_for("you are asked before every command")
    s.wait_for("doing this without a sandbox")
    s.wait_for(r"\| \+    return a \+ b")
    s.type("y\r")
    s.wait_for("Fixed.")
    s.wait_for(r"\| python3 -m pytest")  # the check asks as well, and the answer goes to it
    s.type("y\r")
    s.wait_for("1 passed, 1 failed|2 passed")
    assert len(desk.requests()) == 2
    s.settle(1)
    s.type("\x03")
    s.leave()


def test_undo_asks_first_where_it_cannot_tell_your_edits_from_the_agents(desk: Desk, screen: Any) -> None:
    desk.reply(call("bash", command="echo new >> calc.py"), say("Done." + END), say("Done." + END))
    s = screen("add a line", "--no-sandbox", "--no-detect")
    s.wait_for("Changed: 1 file")
    s.settle()
    s.type("/undo\r")
    s.wait_for("y = yes   n = no")
    s.settle()
    s.type("n\r")
    s.wait_for("Nothing was changed")
    assert "new" in (desk.ws / "calc.py").read_text()
    s.type("/undo\r")
    s.wait_for("y = yes   n = no")
    s.settle()
    s.type("y\r")
    s.wait_for("Taken back: calc.py")
    assert "new" not in (desk.ws / "calc.py").read_text()
    s.leave()


def test_an_answer_typed_the_moment_a_question_appears_is_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The question used to be on the screen a moment before anything listened. The "y" then went to the agent and stopped the check."""
    import io

    from bowline.policy import Need
    from bowline.terminal import Terminal

    for ask, expect in (
        (lambda ui: ui.approve(Need("unconfined", "make", "it runs with all of your access", "make"), "to check the result"), ("yes", "once", "")),
        (lambda ui: ui.confirm("Take them back?"), True),
        (lambda ui: ui.question("Which one?", ["a", "b"], None), "y"),
    ):
        ui = Terminal(attended=True, color=False, out=io.StringIO())
        listening: list[bool] = []
        real = ui.line

        def line(text: str = "", ui: Any = ui, real: Any = real, listening: Any = listening) -> None:
            real(text)
            if not listening:  # somebody types while the first line of the question is on the screen
                listening.append(True)
                threading.Thread(target=type_y, args=(ui,), daemon=True).start()

        def type_y(ui: Any) -> None:
            with ui._lock:  # as the thread that reads the keyboard does
                ui._typed("line", "y")

        monkeypatch.setattr(ui, "line", line)
        assert ask(ui) == expect and ui.events.empty()


def test_run_passes_on_what_it_is_given(desk: Desk) -> None:
    assert desk.run("run", "--", "tr", "a-z", "A-Z", stdin="through the box\n") == "THROUGH THE BOX\n"


def test_the_answer_can_be_read_again_later(desk: Desk) -> None:
    desk.reply(say("It adds."))
    desk.run("ask", "what does add do?", model=True)
    assert desk.run("show").startswith("It adds.") and "agent: It adds." in desk.run("log")


def test_a_control_c_that_python_drops_still_counts(desk: Desk, screen: Any) -> None:
    lost = desk.mail / "lost.py"  # as if it had come while Python ran one of its own callbacks
    lost.write_text("import os, signal, sys, bowline.session as m\nfrom bowline.cli import main\nold = m.Session.create\n"
                    "def create(*a, **k):\n    s = old(*a, **k)\n    try:\n        os.kill(os.getpid(), signal.SIGINT)\n        import time; time.sleep(1)\n    except KeyboardInterrupt:\n        pass\n    return s\n"
                    "m.Session.create = create\nsys.exit(main(['-p', 'work', '--model', 'mailbox:' + sys.argv[1]]))\n")
    desk.reply(say("Hello."))
    p = subprocess.run([sys.executable, str(lost), str(desk.mail)], cwd=desk.ws, env=desk.env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 130 and "Traceback" not in p.stderr, p.stderr
