"""Running the checks: on the files the user has, and on versions of them that say what the result means.

Before the agent changes anything, the checks run once on the untouched files, so that it knows what was broken already.
Afterwards they run on the final files, and that result is compared with others:

* without the change: the user's files as they are now, with only the agent's changes taken back. Is a failure the agent's?
* without the change to the code: only its tests stay. Does any test notice what it did?
* with the tests as they were: its tests are taken back, its code stays. Did it bend the tests to its code?

All runs of one comparison have the same conditions, and they are those of the user's machine: an empty /tmp, a home folder
with nothing in it but download caches, only the hosts and ports the user has allowed, and none of the agent's servers. Every
run is on a layer that is thrown away, except for build output.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import checks, landing, policy
from .checks import Finding, Outcome
from .disk import discard
from .sandbox import Access, Layer, Running, Sandbox
from .state import CheckRun
from .tally import Tally
from .tools import some
from .versions import FOLDER, Change, Entry, entry, equal
from .work import guarded, slurp

if TYPE_CHECKING:
    from .session import Session

AGAIN = 120.0  # seconds; a failing check that takes longer is not repeated to see whether it is flaky
SLOW = 180.0  # a check that takes longer is not run on other versions for comparison
QUICK = 20.0  # a check that takes less is repeated several times to see whether a flaky test is flaky without the change too
PATIENCE = 8.0  # how long the first change waits for the checks on the untouched files; later they can be made up for
DEPENDENCIES = 120.0  # the same for a change of dependencies, of which no old version is kept
MISLEADING = {"dist", "build", "out", ".output", ".next", ".nuxt"}  # build output that tests may use instead of the source
REPORT = ".bowline-pytest.xml"


@dataclass
class Going:
    running: Running
    layer: Layer
    box: Sandbox
    number: str
    tree: str
    began: float


class Baseline:
    """The checks on the files as they were before the agent changed anything."""

    def __init__(self, s: Session) -> None:
        self.s = s
        self.going: dict[str, Going] = {}

    def start(self) -> None:
        s = self.s
        self.drop()
        if not s.box.layers or s.readonly:
            return
        for command, source in s.state.checks.items():
            if source == "agent" or s.state.run_on(command, s.state.tree) or (s.ui.attended and s.times.get(command, 0) > 60):
                continue
            number, out = s.next_output("check-")
            layer, box = Layer.new(s.dir / "layers" / number), s.box.apart(s.dir / "apart" / number)
            running = box.start(script(command, report=f"{box.tmp_seen}/{REPORT}"), access(s), out, layer=layer)
            self.going[command] = Going(running, layer, box, number, s.state.tree, time.monotonic())

    def poll(self, wait: float = 0.0) -> None:
        """Take in what has finished."""
        s, until = self.s, time.monotonic() + wait
        for command, g in list(self.going.items()):
            ran = g.running.watch(max(0.0, until - time.monotonic()), cancelled=s.cancelled) if g.running.alive else g.running.wait(1)
            if ran is None:
                continue
            del self.going[command]
            s.look(force=True)
            if ran.ended == "exit" and s.files.tree == g.tree:
                landing.keep_built(s, g.layer, g.running.since)
                run = record(s, command, s.state.checks.get(command, "project"), g.tree, "before", checks.judge(ran, slurp(g.running.output), reports(g.box, g.layer)), ran.seconds, g.number)
                s.record("harness", "harness.noted", text=in_words(run) + (" You did not cause these failures." if run.outcome == "failed" else ""))
                s.told.add("before")
            leave(s, g.box, g.layer)

    def before_first_change(self, *, dependencies: bool = False) -> None:
        """Wait for them, unless they would take too long: the untouched files can be put together again later."""
        patience = DEPENDENCIES if dependencies else PATIENCE
        for command, g in list(self.going.items()):
            if self.s.times.get(command, 0) - (time.monotonic() - g.began) > patience:
                self._stop(self.going.pop(command))
        if self.going:
            self.s.ui.live("checking", "the untouched files first")
            self.poll(patience)
            self.drop()

    def drop(self) -> None:
        for g in self.going.values():
            self._stop(g)
        self.going.clear()

    def _stop(self, g: Going) -> None:
        g.running.stop("interrupted", grace=0.5)
        leave(self.s, g.box, g.layer)


def leave(s: Session, box: Sandbox, layer: Layer | None) -> None:
    if layer:
        layer.remove()
    if box is not s.box:
        box.close()
        discard(box.home.parent)


def in_words(run: CheckRun) -> str:
    """For the model. Counts and names only: what a test prints must not reach it with bowline's authority."""
    names = [quoted(n) for n in (run.tally or {}).get("failing", ())]
    return f"On the files as they were before you changed anything, {checks.quoted(run.command)}: {run.why} ({run.seconds:.0f} s)." + (f" Failing: {some(names, 20)}." if names else "")


def quoted(name: str) -> str:
    """The name of a test for the model: on one line, in quotes and not long, so that it cannot pass for a sentence of ours."""
    return json.dumps(" ".join("".join(c if c.isprintable() else " " for c in name).split())[:160], ensure_ascii=False)


def script(command: str, changed: Iterable[str] = (), *, report: str = "") -> str:
    """`pipefail`, so that `pytest | tail` cannot pass. No stale bytecode: Python trusts a compiled file whose source has the
    same size and the same second, so a quick edit could be tested in its previous version. And runners are asked to name
    every test, in the file `report` where they can, and not to stop at the first failure."""
    stale = [f"rm -f -- {shlex.quote(str(Path(p).parent / '__pycache__' / Path(p).stem))}.*.pyc" for p in changed if p.endswith(".py")]
    names = [f'export PYTEST_ADDOPTS="--junitxml={shlex.quote(report)} -o junit_family=xunit1 --continue-on-collection-errors --maxfail=0 ${{PYTEST_ADDOPTS-}}"',
             'export GOFLAGS="-v ${GOFLAGS-}"'] if report else []
    return "\n".join([*stale[:500], *names, "set -o pipefail", command])


def access(s: Session) -> Access:
    return Access(hosts=s.open_hosts(), ports=s.open_ports(), unconfined=not s.confined)


def reports(box: Sandbox, layer: Layer | None) -> Iterator[bytes]:
    """The JUnit files a run has written."""
    if (f := box.tmp / REPORT).is_file() and not f.is_symlink():
        yield f.read_bytes()
        f.unlink()
    if layer:
        for f in layer.upper.rglob("TEST-*.xml"):
            if f.is_file() and not f.is_symlink() and f.stat().st_size < 50_000_000:
                yield f.read_bytes()


def record(s: Session, command: str, source: str, tree: str, view: str, o: Outcome, seconds: float, out: str, flaky: Iterable[str] = ()) -> CheckRun:
    t = o.tally
    counts = {"runner": t.runner, "passed": t.passed, "failed": t.failed, "skipped": t.skipped, "expected": t.expected, "unit": t.unit, "failing": list(t.failing[:200]),
              "names": s.files.store.put(json.dumps([t.failing, t.passing]).encode())} if t else None
    s.record("harness", "check.ran", command=command, source=source, tree=tree, view=view, outcome=o.result, why=o.why, seconds=seconds, out=out, flaky=list(flaky), tally=counts, gist=o.gist,
             hosts=sorted(s.open_hosts()), ports=list(s.open_ports()))
    if o.result in ("passed", "failed"):
        s.remember_time(command, seconds)
    return s.state.runs[-1]


def outcome(s: Session, run: CheckRun) -> Outcome:
    t = run.tally
    if t is None:
        return Outcome(run.outcome, run.why, None, run.gist)
    failing, passing = json.loads(s.files.store.get(t["names"]))
    return Outcome(run.outcome, run.why, Tally(t["runner"], t["passed"], t["failed"], t["skipped"], tuple(failing), tuple(passing), t["expected"], t["unit"]), run.gist)


# -- which checks ----------------------------------------------------------------------------------------


def plan(s: Session, changes: list[Change]) -> dict[str, str]:
    """The checks we know, and those that belong to the changed files. The agent may have added the project's first tests, or
    worked in a part of the project that has tests of its own."""
    have = [c for c, source in s.state.checks.items() if source != "agent"]
    if s.config.detect_checks and not any(s.state.checks.get(c) == "you" for c in have):
        found = {} if have else s.detect()
        for folder in checks.folders(s.workspace, [c.path for c in changes], [*have, *found])[:3]:
            found |= s.detect(folder)
        if new := {c: source for c, source in found.items() if c not in s.state.checks}:
            s.record("harness", "checks.found", checks=new)
    out = dict(s.state.checks)
    if not any(source != "agent" for source in out.values()):
        for command in reversed(s.state.observed[-3:]):  # nothing better is known, so repeat the test commands the agent used
            out.setdefault(command, "agent")
    return out


# -- the final files -------------------------------------------------------------------------------------


def measure(s: Session, changes: list[Change]) -> list[Finding]:
    out = []
    for command, source in plan(s, changes).items():
        if s.stop.is_set():
            break
        run = final(s, command, source, [c.path for c in changes if c.after])
        if run.outcome == "interrupted":
            break
        now = outcome(s, run)
        f = Finding(command, source, run.outcome, run.why, run.seconds, run.out, counted=bool(now.tally and now.tally.executed), flaky=tuple(run.flaky))
        Comparison(s, f, now, changes).go()
        out.append(f)
    return out


def final(s: Session, command: str, source: str, changed: list[str]) -> CheckRun:
    """A result that is about exactly the files the user has now. A failure is never taken from memory, and never believed at once."""
    limit = min(s.config.check_minutes * 60.0, max(60.0, 10 * s.times[command] + 30)) if command in s.times else 0.0  # so that a hang shows before long
    seen: list[Outcome] = []
    for _ in range(3):
        tree = s.files.tree
        if (known := s.state.run_on(command, tree)) and known.outcome == "passed" and same_conditions(s, known):
            return known
        o, seconds, number = run_once(s, command, "", changed, limit=limit)
        seen.append(o)
        steps = len(s.state.steps)
        s.look(force=True)
        if s.files.tree == tree or o.result == "interrupted" or (not s.box.layers and all(c.before is None for x in s.state.steps[steps:] for c in x.changes)):  # without layers, reports it wrote do not count
            break
    else:
        if len({(x.result, x.why) for x in seen}) > 1:
            return record(s, command, source, s.files.tree, "final", Outcome("inconclusive", "the files kept changing while it ran, and so did the result"), seconds, number)
    flaky: tuple[str, ...] = ()
    if o.result == "failed" and seconds < AGAIN and not s.stop.is_set():
        again, seconds2, number2 = run_once(s, command, "again", changed, limit=limit)
        if again.result == "passed":
            flaky = o.tally.failing if o.tally and o.tally.failing else ("one run out of two",)
            o, seconds, number = again, seconds2, number2
    return record(s, command, source, s.files.tree, "final", o, seconds, number, flaky)


def same_conditions(s: Session, run: CheckRun) -> bool:
    return set(run.hosts) == set(s.open_hosts()) and set(run.ports) == set(s.open_ports())


def run_once(s: Session, command: str, label: str, changed: Iterable[str] = (), versions: dict[str, Entry | None] | None = None, limit: float = 0, *, ask: bool = True) -> tuple[Outcome, float, str]:
    """Run a check on the files as they are, or with some of them in another version."""
    if not s.confined and not s.free and s.grant([policy.Need("unconfined", command, "there is no working sandbox here, so it runs with all of your access", command)], "to check the result"):
        return Outcome("inconclusive", "you did not agree to run it without a sandbox"), 0.0, ""
    number, out = s.next_output("check-")
    s.ui.live("checking", command + (f"  ({label})" if label else ""))
    layer = Layer.new(s.dir / "layers" / number) if s.box.layers else None
    box = s.box.apart(s.dir / "apart" / number)
    try:
        if versions is not None:
            assert layer
            absent = s.files.lay_out(versions, layer.upper)
            if absent is None:
                return Outcome("inconclusive", "a file is too large to be compared"), 0.0, number
            layer = Layer(layer.folder, tuple(absent))
        tree = s.files.tree
        may, guard = guarded(s, access(s), live=layer is None)
        running = box.start(script(command, changed, report=f"{box.tmp_seen}/{REPORT}" if ask else ""), may, out, layer=layer)
        ran = running.wait(limit or s.config.check_minutes * 60, cancelled=s.cancelled)
        landing.put_back(s, guard)
        if layer and versions is None:
            s.look(force=True)
            if s.files.tree == tree:  # or it would pass for the result of what someone has written since
                landing.keep_built(s, layer, running.since)
        text = slurp(out)
        if ask and ran.exit and "unrecognized arguments: --junitxml" in text:  # a project that has switched that part of pytest off
            return run_once(s, command, label, changed, versions, limit, ask=False)
        return checks.judge(ran, text, reports(box, layer)), ran.seconds, number
    finally:
        leave(s, box, layer)


# -- what the result means ------------------------------------------------------------------------------


class Comparison:
    """One check, with and without the agent's changes."""

    def __init__(self, s: Session, f: Finding, now: Outcome, changes: list[Change]) -> None:
        self.s, self.f, self.now, self.changes = s, f, now, changes
        either = [c for c in s.state.either() if c.path not in {x.path for x in changes}]
        called = checks.called(f.command, self._read)
        roles = {c.path: checks.role(c.path, self._data(c.before), self._data(c.after), called) for c in (*changes, *either)}
        self.code = [c for c in changes if roles[c.path] in ("", "both")]
        self.tests = [c for c in (*changes, *either) if roles[c.path] in ("test", "steers")]  # a test that somebody else has changed bends as well
        self.both = [c for c in changes if roles[c.path] == "both"]
        self.steers = {p for p, r in roles.items() if r == "steers"}
        self.own = [c.path for c in self.tests if c.after and checks.is_test(c.path)]

    def _read(self, path: str) -> str:
        disk = self.s.files.disk
        try:
            st = disk.stat(path)
            return disk.read(path).decode("utf-8", "replace") if st and st.st_size < 1_000_000 and not disk.is_folder(path) else ""
        except (OSError, ValueError):
            return ""

    def _data(self, v: Any) -> bytes | None:
        return self.s.files.store.get(v.id) if v and v.stored else None if v is None else b""

    def go(self) -> None:
        f, now = self.f, self.now
        early = self._early()
        if f.outcome != "passed":
            checks.blame(f, now, early or self._without(), self.own)
            first = next((r for r in self.s.state.runs if r.command == f.command and r.view in ("final", "before") and r.outcome in ("passed", "failed")), None)
            f.earlier = tuple(n for n in f.still if first and n not in (first.tally or {}).get("failing", ()))
            return
        if f.flaky:
            self._steady()
        self._stale_build()
        if f.source == "agent":
            return
        if early and early.result == "passed" and not self.tests and not self.both:
            f.without, f.without_why, f.noticed = early.result, early.why, False  # the same tests, so they notice nothing
            checks.missing(f, now, early)
            return
        if reason := self._too_much():
            if early and not self.tests:
                checks.credit(f, now, early)
                checks.missing(f, now, early)
            elif touched := self._touched(True):
                f.touched, f.original = touched, f"not tried: {reason}"
            return
        without = self._on("without the change to the code", self.code) if self.code else None
        if without:
            checks.credit(f, now, without, self.own)
            if without.result == "passed" and self._built(MISLEADING):
                f.noticed = None  # they may have tested the build of the new code
        else:
            f.noticed = False if not self.s.state.built() else None
        reference = early or (without if not self.tests else self._without())
        if reference:
            f.without, f.without_why = reference.result, reference.why
        if seen := reference or without:
            checks.missing(f, now, seen)
        self._old_tests(reference)

    def _early(self) -> Outcome | None:
        """The run before anything was changed, if it is still what the files would do without the agent."""
        run = self.s.state.before(self.f.command)
        return outcome(self.s, run) if run and same_conditions(self.s, run) and not self.s.state.others() and not self.s.state.either() else None

    def _built(self, names: set[str]) -> list[str]:
        return [p for p in self.s.state.built() if p.rsplit("/", 1)[-1] in names]

    def _too_much(self) -> str:
        s, f = self.s, self.f
        if not s.box.layers:
            return "this machine cannot run commands on another version of the files"
        return f"it takes {f.seconds:.0f} s" if f.seconds > SLOW else "you stopped it" if s.stop.is_set() else ""

    def _without(self) -> Outcome | None:
        """The user's files without the agent's changes."""
        built = [p for p in self.s.state.built() if p.rsplit("/", 1)[-1] not in ("target", "obj", "coverage", "htmlcov")]
        if reason := self._too_much() or (f"{some(built)} changed too, and no old version of it is kept" if built else ""):
            self.f.without_why = reason
            return None
        return self._on("without the change", self.changes)

    def _on(self, view: str, back: list[Change]) -> Outcome | None:
        s, f = self.s, self.f
        if not back:
            return self.now
        if (known := s.state.run_on(f.command, s.files.tree, view=view)) and same_conditions(s, known):
            return outcome(s, known)
        versions = taken_back(s, back)
        if versions is None:
            f.without_why = "the old version of a file is not kept, or somebody else has changed the same lines"
            return None
        o, seconds, number = run_once(s, f.command, view, versions, versions, max(60.0, f.seconds * 4))
        if o.result != "interrupted":
            record(s, f.command, f.source, s.files.tree, view, o, seconds, number)
        return o if o.result != "interrupted" else None

    def _touched(self, there_were_tests: bool) -> tuple[str, ...]:
        """What was there before, and what steers the tests. A new test file of its own cannot weaken the others."""
        return tuple(c.path for c in self.tests if c.before is not None or (there_were_tests and c.path in self.steers)) + tuple(c.path for c in self.both)

    def _old_tests(self, reference: Outcome | None) -> None:
        f, now = self.f, self.now
        there_were = not (reference and (reference.empty or (reference.tally is None and reference.result == "inconclusive")))
        f.touched = self._touched(there_were)
        repaired = (f.fixed and not f.own) or (reference is not None and reference.result == "failed")  # by the code, or by what came with it?
        if not there_were or not (f.touched or (self.tests and repaired)):
            f.touched = f.touched if there_were else ()
            return
        old = self._on("with the tests as they were", self.tests) if self.tests else None
        if old is None or old.result == "inconclusive" or (self.both and old.result == "passed"):
            f.original = "not tried: " + (f"{self.both[0].path} holds both code and tests" if self.both else old.why if old else f.without_why or "it was interrupted") if f.touched else ""
        elif old.result == "failed":
            f.original, f.touched = f"failed: {old.why}", f.touched or tuple(c.path for c in self.tests)
        else:
            f.original = "passed"
            if old.tally and now.tally:
                f.gone = tuple(n for n in f.gone if not checks.covers(n, old.tally.passing))

    def _stale_build(self) -> None:
        """Tests that use a build see the code as it was when that was made."""
        root = self.s.workspace
        code = [(root / c.path).stat().st_mtime for c in self.code if c.after and (root / c.path).is_file()]
        tops = {root, *(root / Path(c.path).parts[0] for c in self.code if "/" in c.path), *((root / m.group(1),) if (m := re.match(r"cd (\S+) && ", self.f.command)) else ())}
        for folder in sorted({top / name for top in tops for name in MISLEADING}):
            rel = str(folder.relative_to(root))
            if code and folder.is_dir() and not folder.is_symlink() and self.s.files.rules.users([f"{rel}/x"]):
                newest = max((f.stat().st_mtime for f, _ in zip((x for x in folder.rglob("*") if x.is_file() and not x.is_symlink()), range(2000), strict=False)), default=0.0)
                if 0 < newest < min(code):
                    self.f.notes.append(f"{rel}/ was built before the change and not since. Tests that use it have not seen the change.")

    def _steady(self) -> None:
        """Something failed once and passed when it was repeated. Did it do that before?"""
        s, f = self.s, self.f
        f.shaky = "unknown"
        versions = taken_back(s, self.changes) if f.seconds <= QUICK and not self._too_much() else None
        if versions is None:
            return
        runs = 5 if f.seconds < 4 else 3
        for i in range(runs):
            o, _, _ = run_once(s, f.command, f"without the change, {i + 1} of {runs}", versions, versions, max(60.0, f.seconds * 4))
            if o.result == "interrupted":
                return
            if o.result == "failed" and (not o.tally or not o.tally.failing or set(o.tally.failing) & set(f.flaky)):
                f.shaky = "old"
                return
        f.shaky = "new"
        f.notes.append(f"It failed in 1 of 2 runs with the change and in 0 of {runs} without it.")


def taken_back(s: Session, changes: Iterable[Change]) -> dict[str, Entry | None] | None:
    """The files as they are now, with these changes taken back and everything else left as it is. None if that cannot be done."""
    out: dict[str, Entry | None] = {}
    for c in changes:
        if c.after and c.after.mode == FOLDER:
            continue  # a new repository; nothing to test in it
        if c.before and (c.before.mode == FOLDER or not c.before.stored):
            return None
        now, _ = s.files.version(c.path)
        v = c.before
        if not equal(now, c.after):  # somebody has worked on it since
            if now is None or c.after is None:
                continue
            v = s.files.merged(now, c.after, c.before) if c.before else None
            if c.before and v is None:
                return None
        out[c.path] = entry(s.files.store, v) if v else None
    return out
