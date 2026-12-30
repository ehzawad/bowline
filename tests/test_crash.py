"""`kill -9` just before any single change to the file system, then `bowline resume`, then undo.

Every point is a fresh project and a real process that ends itself. What must hold at each of them: afterwards the project is
as if the command had been carried over completely or not at all, everything that is different is in the record as the agent's
work, and undo leads back to the start, large files and all."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bowline.config import Config
from bowline.models.scripted import Scripted, call, say
from bowline.session import Session
from bowline.versions import net

from test_files import tree
from world import DONE, Person, World

CHILD = """
import os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from bowline import landing, work
from bowline.config import Config
from bowline.models.scripted import Scripted, call
from bowline.session import Quiet, Session
ws, script, at, kind = Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), sys.argv[5]
seen, on = 0, False
def counted(real):
    def f(*a, **k):
        global seen
        seen += on
        if on and seen == at:
            os.kill(os.getpid(), 9)
        return real(*a, **k)
    return f
for name in ("rename", "replace", "unlink", "rmdir", "mkdir", "symlink", "chmod", "utime", "pwrite", "removexattr", "fsync"):
    setattr(os, name, counted(getattr(os, name)))
def switch(real, to):
    def f(*a, **k):
        global on
        if to:
            on = True
        try:
            return real(*a, **k)
        finally:
            on = on and to
    return f
step = call("bash", command=script) if kind == "bash" else call("edit", edits=[{"path": p, "old": "old", "new": "new"} for p in script.split()])
Session.forgiving = False
if kind == "undo":
    s = Session.for_undo(script)
    on = True
    s.undo()
else:
    landing.carry_over = switch(landing.carry_over, True)
    Session._finish_call = switch(Session._finish_call, False)
    s = Session.create(ws, Config(detect_checks=False, max_file_mb=1), Scripted([step]), Quiet())
    print(s.dir.name, flush=True)
    try:
        s.ask("go")
    except AssertionError:
        pass  # the script of the model has ended
on = False
s.close()
"""
MAKE = "mkdir -p src old/deep empty; for f in a b c; do echo $f > src/$f; done; echo o > old/deep/o; chmod 600 src/a; echo secret > .env; echo .env > .gitignore; yes | head -c 1200000 > big; touch -d '1 hour ago' big; yes n | head -c 1200000 > gone; "
CASES = {
    "a bit of everything": (MAKE, "echo 2 >> src/a; rm src/b; mv src/c src/z; rm -rf old empty; mkdir -p new/in; echo n > new/in/n; ln -s src link; echo x >> .env; echo end > zz"),
    "large files": (MAKE, "echo x >> big; mv gone moved; echo end > zz"),
    "a folder replaced": (MAKE + "echo data/ > .gitignore; mkdir data; for i in $(seq 310); do echo $i > data/$i; done", "rm -rf src data; mkdir src; echo new > src/a; echo new > src/new"),
}


def die(ws: Path, script: str, at: int, kind: str) -> tuple[int, str]:
    p = subprocess.run([sys.executable, "-c", CHILD, str(Path(__file__).parent), str(ws), script, str(at), kind], capture_output=True, text=True, env=os.environ, timeout=60)
    assert p.returncode in (0, -9), p.stderr
    return p.returncode, p.stdout.strip()


def resumed(world: World, sid: str) -> Session:
    s = Session.resume(sid, Config(detect_checks=False, max_file_mb=1), Scripted([say(DONE)]), Person())
    world.sessions.append(s)
    return s


def fresh(world: World, make: str, n: int) -> tuple[World, dict[str, Any]]:
    w = World(world.ws.parent / f"p{n}")
    w.ws.mkdir()
    w.sessions = world.sessions
    subprocess.run(["bash", "-ec", "git init -q; " + make], cwd=w.ws, check=True)
    return w, tree(w.ws)


@pytest.mark.parametrize("first", [1, 2, 3])
@pytest.mark.parametrize("name", CASES)
def test_killed_at_any_moment(world: World, name: str, first: int) -> None:
    make, script = CASES[name]
    twin, start = fresh(world, make, 0)
    subprocess.run(["bash", "-ec", script], cwd=twin.ws, check=True)
    end = tree(twin.ws)
    for n in range(first, 200, 7):  # together, three of every seven points
        w, start = fresh(world, make, n)
        code, sid = die(w.ws, script, n, "bash")
        s = resumed(world, sid)
        now = tree(w.ws)
        assert now in (start, end), f"half done, killed at {n}"
        assert not [x for x in s.state.steps if x.by != "agent"], f"the agent's work is called someone else's, killed at {n}"
        assert bool(net(x.changes for x in s.state.steps)) == (now == end)
        s.undo()
        assert tree(w.ws) == start, f"undo does not lead back, killed at {n}"
        if code == 0:
            return
    raise AssertionError("it never got to the end")


def test_killed_during_undo(world: World) -> None:
    make, script = CASES["a bit of everything"]
    for n in range(2, 200, 6):
        w, start = fresh(world, make, n)
        _, sid = die(w.ws, script, 10**6, "bash")
        end = tree(w.ws)
        code, _ = die(w.ws, sid, n, "undo")
        s = Session.for_undo(sid)
        world.sessions.append(s)
        assert tree(w.ws) in (start, end), f"half done, killed at {n}"
        if tree(w.ws) == end:
            s.undo()
        assert tree(w.ws) == start, f"killed at {n}"
        if code == 0:
            return
    raise AssertionError("it never got to the end")


def test_killed_during_an_edit_of_several_files(world: World) -> None:
    for n in range(1, 60, 4):
        w, start = fresh(world, "echo old > a; echo old > b; echo old > c", n)
        code, sid = die(w.ws, "a b c", n, "edit")
        s = resumed(world, sid)
        assert len({(w.ws / f).read_text() for f in "abc"}) == 1 and [x.by for x in s.state.steps] in ([], ["agent"]), f"killed at {n}"
        s.undo()
        assert tree(w.ws) == start
        if code == 0:
            return
    raise AssertionError("it never got to the end")


def test_what_you_do_between_the_crash_and_the_next_start_stays(world: World) -> None:
    """The plan is finished from the record. It used to be made again, and then your new file passed for one the command had deleted."""
    for n in range(8, 40, 3):
        w, _ = fresh(world, "echo a > a; echo b > b; echo c > c", n)
        _, sid = die(w.ws, "echo 2 > a; rm b; echo 2 > c; echo d > d", n, "bash")
        w.write("c", "yours, written after the crash\n")
        w.write("b", "yours too\n")
        s = resumed(world, sid)
        assert (w.ws / "c").read_text() == "yours, written after the crash\n" and (w.ws / "b").read_text() == "yours too\n", f"killed at {n}"
        s.undo()
        assert (w.ws / "c").read_text() == "yours, written after the crash\n" and (w.ws / "b").read_text() == "yours too\n" and (w.ws / "a").read_text() == "a\n"


def test_a_plan_can_be_read_back_from_the_log(world: World) -> None:
    from bowline.versions import Plan

    world.write("a", "1")
    s = world.session([call("bash", command="echo 2 > a; mkdir d; echo n > d/n"), say(DONE)], detect_checks=False)
    s.ask("go")
    record = next(e.data for e in s.log.events() if e.kind == "files.applying")
    plan = Plan.of(record)
    assert plan.again and json.loads(json.dumps(plan.record())) == {k: record[k] for k in plan.record()} and s.state.applying is None


def test_the_command_line_says_that_it_completed_a_change_first(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from bowline.cli import main

    said = 0
    for n in range(6, 40, 4):
        w, start = fresh(world, "echo a > a; echo b > b", n)
        die(w.ws, "echo 2 > a; rm b; echo d > d", n, "bash")
        monkeypatch.chdir(w.ws)
        main(["undo"])
        said += "closed in the middle of changing the project. That change has been completed first." in capsys.readouterr().out
        assert tree(w.ws) == start, f"killed at {n}"
    assert said >= 2
