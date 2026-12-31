"""One session: the loop that lets the model work and keeps the record.

The loop makes no decisions about the work. It asks the model, carries out what it asks for, and when the model stops, finds
out what is true (settle.py). There is one function that calls the model for the conversation and one for side questions, and
both log purpose, tokens and cost, so no request can go unrecorded.
"""

from __future__ import annotations

import base64
import json
import os
import platform
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from . import __version__, checks, epochs, landing, peers, policy, prompt, settle, work
from .config import Config, config_dir, explain, state_dir
from .context import digest, text_of
from .disk import FULL, write_durably
from .files import Files
from .gitcode import Guard, told_to_use, users_git
from .log import Blobs, Event, Log, Origin, clean
from .measure import Baseline, in_words
from .models import (
    Block,
    Cancelled,
    Message,
    Model,
    NotAllowed,
    Purpose,
    Rejected,
    Reply,
    Request,
    Unavailable,
)
from .sandbox import READ_ONLY, Access, Layer, Ran, Running, Sandbox
from .sandbox.choose import choose
from .sandbox.unboxed import Unboxed
from .state import VERSION, State
from .store import Store, git_env
from .tools import one_line, shorten, some, title
from .versions import Change, Done, trees_for


class UI(Protocol):
    attended: bool  # is there a person who can answer?

    def event(self, e: Event) -> None: ...
    def live(self, kind: str, text: str) -> None: ...
    def approve(self, need: policy.Need, title: str) -> tuple[str, str, str]:
        """Return ("yes" or "no", "once" or "session", what they added)."""
        ...
    def question(self, text: str, options: list[str], default: str | None) -> str | None: ...


class Quiet:
    """Nobody is there and nothing is shown."""

    attended = False

    def event(self, e: Event) -> None: ...
    def live(self, kind: str, text: str) -> None: ...
    def approve(self, need: policy.Need, title: str) -> tuple[str, str, str]:
        raise AssertionError("nobody to ask")
    def question(self, text: str, options: list[str], default: str | None) -> str | None:
        raise AssertionError("nobody to ask")


@dataclass
class Proc:
    running: Running
    out: Path
    title: str
    layer: Layer | None  # set for a command that took longer than its time limit; it still works on its layer
    throw_away: bool = False
    git: bool = False  # it can change git's state, which is not on the layer
    guard: Guard | None = None  # for one that can write to the project itself, or to git's folder


class WrongPlace(Exception):
    """The folder is not one an agent should be let loose in."""


# Errors that have to do with what was sent, as opposed to the account, the model or the service.
ABOUT_CONTENT = re.compile(r"messages|thinking|signature|content|image|document|tool_use|tool_result|too (long|large|many)|roles?\b|token", re.I)
LOW_DISK = 200_000_000
MAX_FILE = 50_000_000


class Session:
    finished = False  # changes were completed that a crash had cut short
    forgiving = True  # an error inside bowline becomes a result the model can react to; tests turn this off

    def __init__(self, directory: Path, log: Log, state: State, config: Config, model: Model, ui: UI) -> None:
        self.dir, self.log, self.state, self.config, self.model, self.ui = directory, log, state, config, model, ui
        self.blobs = Blobs(directory / "blobs")
        self.shared_dir = directory / "shared"
        self.processes: dict[str, Proc] = {}
        self.confined = False
        self.stop = threading.Event()
        self.rounds = 0  # times the model was sent back in this request because a check failed
        self.told: set[str] = set()  # what the model has been told once in this request
        self.last_refused = ("", "")
        self.baseline: Baseline
        self._allowance = config.max_cost
        self._said: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._started = time.monotonic()
        self._last_reply = 0.0
        self._outs: dict[str, int] = {}
        self._opened: dict[int, int] = {}  # ports of the agent's servers -> ports on the user's machine
        self._reported: set[str] = set()  # files a process changes over and over; reported once
        self._given: set[str] = set()  # folders whose instructions the model has
        self._looked: dict[str, None] = {}  # folders in which we looked for checks
        self.times: dict[str, float] = {}  # how many seconds the checks of this project took last time
        self.workspace = Path()
        self.cwd = ""
        self.files: Files
        self.box: Sandbox

    # -- starting and resuming ---------------------------------------------------------------------

    @classmethod
    def create(cls, folder: Path, config: Config, model: Model, ui: UI, *, readonly: bool = False, name: str = "") -> Session:
        workspace, cwd = locate(folder)
        sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        directory = state_dir() / "sessions" / sid
        s = cls(directory, Log(directory), State(), config, model, ui)
        try:
            findings = s._equip(workspace, cwd)
            found = s._named_checks()
            if not found and config.detect_checks and not readonly:
                found = s.detect(s.part) or (s.detect() if s.part else {})
            s.record("harness", "session.opened", v=VERSION, id=sid, name=name, version=__version__, workspace=str(workspace), cwd=cwd, tree=s.files.tree, files=len(s.files.known),
                     uncovered=s.files.uncovered(s.box.layers), max_file=s.files.max_file, readonly=readonly, checks=found, confined=s.confined, layers=s.box.layers, free=s.free, network=s.box.net is not None, sandbox=s.box.name,
                     findings=[asdict(f) for f in findings], told=prompt.current()[2], model=model.name, config=explain(config), attended=ui.attended,
                     platform=f"{platform.system()} {platform.machine()}", date=time.strftime("%Y-%m-%d"), git=s._describe_git())
            epochs.open_next(s, "start")
            s.record("harness", "harness.noted", text=prompt.surroundings(s.state.header, s._limits()))
            s._give_instructions()
        except BaseException:
            s.close()
            raise
        return s

    @classmethod
    def resume(cls, sid: str, config: Config, model: Model, ui: UI, *, moved_to: Path | None = None) -> Session:
        directory = state_dir() / "sessions" / sid
        if not (directory / "log.jsonl").is_file():
            raise FileNotFoundError(f"there is no session {sid}")
        log = Log(directory)
        s = cls(directory, log, State.of(log.events()), config, model, ui)
        try:
            h = s.state.header
            if moved_to:
                Store(project_dir(moved_to) / "trees").adopt(project_dir(Path(h["workspace"])) / "trees")  # or nothing from before could be undone
                s.record("human", "session.moved", workspace=str(moved_to), cwd=str(moved_to))
                h["workspace"] = h["cwd"] = str(moved_to)
            if not Path(h["workspace"]).is_dir():
                raise WrongPlace(f"the project folder of this session is gone: {h['workspace']}. If it was moved, go to its new place and add --moved")
            s._equip(Path(h["workspace"]), h["cwd"])
            if (named := s._named_checks()) and named != {c: src for c, src in s.state.checks.items() if src != "agent"}:
                s.record("harness", "checks.found", checks=named, instead=True)
                s.record("harness", "harness.noted", text="Checks bowline will run from now on when you finish: " + "; ".join(f"`{c}`" for c in named))
            s.record("harness", "session.resumed", version=__version__, model=model.name, confined=s.confined, layers=s.box.layers, attended=ui.attended)
            was = s.state.tree
            ours = s._finish_applying()
            for p in s.state.running:
                s.record("harness", "process.ended", id=p["id"], exit=None, why="bowline was closed")
                s.record("harness", "harness.noted", text=f"Process {p['id']} ({p['title']}) is no longer running, because bowline was closed." + (" What it wrote was not kept." if p.get("layered") else ""))
            missed = s.files.since(was, ours)
            s._close_cut_off_calls(missed)
            if missed:
                s._report_change(missed, "someone else", [])
            sent = s.state.context.params
            if s.state.context.replies and (model.name != sent.get("model") or config.effort != sent.get("effort")):
                epochs.open_next(s, f"the model changed to {model.name}" if model.name != sent.get("model") else f"the effort changed to {config.effort}", summarise=False)
        except BaseException:
            s.close()
            raise
        return s

    @classmethod
    def for_undo(cls, sid: str) -> Session:
        """Just enough of a session to change files: no sandbox and no model."""
        log = Log(state_dir() / "sessions" / sid)
        s = cls(log.dir, log, State.of(log.events()), Config(), None, Quiet())  # type: ignore[arg-type]
        h = s.state.header
        s.workspace, s.cwd = Path(h["workspace"]), h["cwd"]
        try:
            if not s.workspace.is_dir():
                raise WrongPlace(f"the project folder of this session is gone: {s.workspace}")
            s.box = Unboxed(s.workspace, s.dir, s.dir, s.shared_dir, layers=h["layers"])
            s.files = s._files(project_dir(s.workspace), h.get("max_file", MAX_FILE), users_git(s.workspace).ignore)
            s.files.look(ignored=not h["layers"])
            s.baseline = Baseline(s)
            was = s.state.tree
            s.finished = s.state.applying is not None
            ours = s._finish_applying()
            if missed := s.files.since(was, ours):
                s._report_change(missed, "someone else", [])
        except BaseException:
            s.close()
            raise
        return s

    def _files(self, project: Path, max_file: int, ignore: str) -> Files:
        return Files(self.workspace, Store(project / "trees"), self.dir, max_file=max_file, ignore=ignore, index=project / "index.json", guarded=self.protected if self.config.protect else None)

    def _equip(self, workspace: Path, cwd: str) -> list[Any]:
        self.workspace, self.cwd = workspace, cwd
        may = allowed(workspace)
        self.config = replace(self.config, hosts=tuple(dict.fromkeys((*self.config.hosts, *may.get("host", ())))), ports=tuple(dict.fromkeys((*self.config.ports, *may.get("port", ())))), git=self.config.git or bool(may.get("git")), talk=tuple(dict.fromkeys((*(os.path.realpath(os.path.expanduser(d)) for d in self.config.talk), *may.get("talk", ())))))
        (self.shared_dir / "out").mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.dir / "inbox").mkdir(exist_ok=True)
        project = project_dir(workspace)
        try:
            self.times = json.loads((project / "times.json").read_text())
        except (OSError, ValueError):
            self.times = {}
        self.git = users_git(workspace)
        self.files = self._files(project, self.config.max_file_mb * 1_000_000, self.git.ignore)
        self.files.look()
        self.box, findings = choose(workspace, project, self.dir, self.config, self.files.nested, self.files.foreign, self.git)
        self.confined = self.box.confined
        if not self.box.layers:
            self.files.look(ignored=True)
        self.git_uses = told_to_use(workspace)
        self.baseline = Baseline(self)
        return findings

    def _finish_applying(self) -> list[Change]:
        """bowline was closed while changes were on their way into the project. What is left of them is done as it was
        planned. Returns all of these changes."""
        d = self.state.applying
        done, facts = landing.finish(self, d) if d else (Done(), [])
        if d:
            begun = self.state.started.get(d.get("call", ""))
            data = landing.record_of(self, done)
            if "undo" in d:
                self._undone(d["undo"], done)
            elif "accept" in d:
                self._accepted(d["accept"], done)
            elif "back" in d:
                self.record("harness", "files.put_back", applied=done.plan, paths=d["back"])
            elif "process" in d:
                self.record("harness", "process.ended", id=d["process"], exit=None, why="bowline was closed while its changes were being carried over; that has been completed", **data)
            elif begun:
                what = "It was done, and bowline was closed" if begun["name"] in ("edit", "write") else "It ended, and bowline was closed before you got the result. Its output is in /run/bowline/out."
                self._finish_call(d["call"], begun["name"], begun["title"], work.say(True, "\n".join([what, *facts]), **data))
            else:
                self.record("harness", "tree.moved", who="a command whose changes were being carried over when bowline was closed", **data)
        for left in (self.dir / "layers").glob("*"):
            Layer(left).remove()
        return done.changes

    def _give_instructions(self) -> None:
        """AGENTS.md is the shared convention; CLAUDE.md is read when there is no AGENTS.md. The user's own come first."""
        own = config_dir() / "AGENTS.md"
        if own.is_file() and (text := own.read_text(errors="replace").strip()):
            self.record("human", "file.given", path=str(own), text=clean(shorten(text, 24_000, str(own))), own=True)
        for folder in dict.fromkeys((".", os.path.relpath(self.cwd, self.workspace))):
            if found := self._instructions(folder):
                self.record("tool", "file.given", path=found[0], text=found[1])
                self._given.add(folder)

    def _instructions(self, folder: str) -> tuple[str, str] | None:
        for name in ("AGENTS.md", "CLAUDE.md"):
            rel = os.path.normpath(os.path.join(folder, name))
            if self.files.disk.stat(rel) and not self.files.disk.is_folder(rel):
                text = self._with_imports(rel, 0)
                if text.strip():
                    return rel, clean(shorten(text, 24_000, rel))
        return None

    def _with_imports(self, rel: str, depth: int) -> str:
        """`@path` on a line of its own takes in another file of the project, as other agents do."""
        try:
            text = self.files.disk.read(rel).decode("utf-8", "replace")
        except OSError:
            return ""

        def take(m: re.Match[str]) -> str:
            other = os.path.normpath(os.path.join(os.path.dirname(rel), m.group(1)))
            inside = not other.startswith(("..", "/")) and self.files.disk.stat(other) and not self.files.disk.is_folder(other) and not self.hidden(other)
            return self._with_imports(other, depth + 1) if inside and depth < 3 else m.group(0)

        return re.sub(r"^@([\w./-]+)\s*$", take, text, flags=re.M)

    def instructions_for(self, rel: str) -> str:
        """Instructions of a folder further down, the first time the model reads something there."""
        folder, new = os.path.dirname(rel), []
        while folder and folder not in self._given:
            self._given.add(folder)
            if (found := self._instructions(folder)) and found[0] != rel:
                new.append(f"{found[0]} (a file in the repository) applies to this folder:\n{found[1]}")
            folder = os.path.dirname(folder)
        return "\n\n".join(reversed(new))

    def _describe_git(self) -> str:
        if not (self.workspace / ".git").exists():
            return "Not a git repository."
        code, text = self._quick("git status --porcelain=v1 -b 2>/dev/null | head -200")
        lines = text.strip().split("\n")
        if code or not lines[0].startswith("##"):
            return "A git repository."
        dirty = len(lines) - 1
        branch = "".join(c for c in lines[0][3:].split("...")[0] if c.isalnum() or c in "-_/. ")[:100]
        return f"Git branch {branch}, " + (f"{dirty} files with uncommitted changes." if dirty else "no uncommitted changes.")

    def _quick(self, command: str) -> tuple[int, str]:
        """A short read-only question to the machine, asked inside the sandbox like everything else."""
        if not self.confined and not self.free:
            return 1, ""
        out = self.dir / f"quick-{secrets.token_hex(3)}"
        ran = self.box.start(command, READ_ONLY if self.confined else Access(unconfined=True), out).wait(20)
        text = work.slurp(out)
        out.unlink(missing_ok=True)
        return ran.exit, text

    # -- checks --------------------------------------------------------------------------------------

    @property
    def part(self) -> str:
        """The part of the project the user stands in; empty if it is all of it."""
        rel = os.path.relpath(self.cwd, self.workspace)
        return "" if rel == "." else rel

    def _named_checks(self) -> dict[str, str]:
        """Those the user has named. On the command line they mean the folder they are in; in bowline.toml, the one it is in."""
        by = self.config.sources.get("checks", "")
        go = f"cd {shlex.quote(self.part)} && " if self.part and "command line" in by else ""
        return {go + c: "project" if "bowline.toml" in by else "you" for c in self.config.checks}

    def detect(self, folder: str = "") -> dict[str, str]:
        def works(command: str) -> bool:
            if self.confined or self.free:
                return self._quick(command)[0] == 0
            word = command.split("&& ")[-1].removeprefix("command -v ").split()[0]  # without a sandbox nothing is tried before the user has agreed
            return shutil.which(word) is not None or (self.workspace / folder / word).exists()

        self._looked[folder or "the project's top folder"] = None
        return checks.detect(self.workspace, works, folder)

    def where_looked(self) -> str:
        return f" in {some(list(self._looked))}" if self._looked else ""

    def remember_time(self, command: str, seconds: float) -> None:
        """How long the checks of this project take decides whether anyone waits for them."""
        self.times[command] = round(seconds, 1)
        write_durably(project_dir(self.workspace) / "times.json", json.dumps(self.times).encode())

    # -- what no file of the project shows -------------------------------------------------------------

    def _git(self, *args: str) -> str:
        """The user's repository, read without running anything it or its settings name."""
        p = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "log.showSignature=false", "-C", str(self.workspace), *args], capture_output=True, env=git_env(None), check=False)
        return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else ""

    def _refs(self) -> dict[str, str]:
        if not (self.workspace / ".git").exists():
            return {}
        rows = dict(line.split(" ", 1) for line in self._git("for-each-ref", "--format=%(refname) %(objectname)").splitlines())
        return {**rows, "HEAD": self._git("symbolic-ref", "-q", "HEAD").strip() or self._git("rev-parse", "HEAD").strip()}

    def git_moves(self) -> list[str]:
        """Commits, branches and tags that are new since the request. Undo does not cover them."""
        if not self.state.refs or not (self.config.git or self.state.reached.get("git")):
            return []
        old, new, out = json.loads(self.files.store.get(self.state.refs)), self._refs(), []
        begun = old.get(old.get("HEAD", ""), old.get("HEAD", ""))
        for ref, sha in new.items():
            was, name = old.get(ref), ref.split("/", 2)[-1]
            if ref == "HEAD":
                out += [f"switched to {name}"] if was != sha else []
            elif was == sha:
                continue
            elif not ref.startswith("refs/heads/"):
                out.append(f"{'new' if was is None else 'changed'} {'tag' if ref.startswith('refs/tags/') else 'stash' if ref == 'refs/stash' else 'reference'} {name}")
            else:
                start = was or begun
                commits = [c for c in self._git("log", "-n", "20", "--format=%h %s", f"{start}..{sha}" if start else sha).splitlines() if c]
                for c in reversed(commits[:5]):
                    files = [f for f in self._git("show", "--name-only", "--format=", c.split(" ")[0]).splitlines() if f]
                    out.append(f"commit {one_line(c, 100)} on {name} ({some(files, 6)})")
                out += [f"and {len(commits) - 5} more commits on {name}"] if len(commits) > 5 else []
                out += [f"new branch {name}"] if was is None and begun else [f"{name} was moved to {sha[:7]}, which does not contain {was[:7]}"] if was and self._git("merge-base", was, sha).strip() != was else []
        return out + [f"deleted {ref.split('/', 2)[-1]}" for ref in old if ref != "HEAD" and ref not in new]

    def elsewhere(self) -> list[str]:
        """What the agent did or may have done that no changed file of the project shows."""
        reached = self.state.reached
        out = [f"Git: {x}" for x in self.git_moves()]
        out += [f"It could write to {some(sorted(reached['dirs']))}"] if reached.get("dirs") else []
        out += [f"It could use the service at port {some(sorted(reached['ports']))} of this machine"] if reached.get("ports") else []
        out += [f"It wrote to session {some(to)}"] if (to := list(dict.fromkeys(m["name"] + ("" if m["open"] else " (closed; it gets this when you go on with it)") for m in self.state.sent if m["n"] > self.state.since))) else []
        return out

    def worked(self) -> bool:
        """Did this request change anything a check could notice?"""
        return bool(self.changes() or self.state.either() or self.state.built())

    def _limits(self) -> str:
        c = self.config
        limits = [f"${c.max_cost:.2f}"] * self.model.priced + [f"{c.max_minutes:.0f} minutes"] * bool(c.max_minutes)
        return f"This session stops at {' or '.join(limits)}; what is on disk then is what the user gets." if limits else ""

    @property
    def readonly(self) -> bool:
        """A session for questions. Enforced where commands run, not by asking the model to behave."""
        return bool(self.state.header.get("readonly"))

    @property
    def free(self) -> bool:
        """The user said that this machine is disposable: no sandbox and no questions about its absence."""
        return self.config.sandbox == "none"

    # -- the record --------------------------------------------------------------------------------

    def record(self, by: Origin, kind: str, /, **data: Any) -> Event:
        with self._lock:
            e = self.log.append(by, kind, **data)
            self.state.apply(e)
        self.ui.event(e)
        return e

    def notice(self, text: str) -> None:
        """Something the final report has to mention."""
        self.record("harness", "notice", text=text)

    # -- the user's side ---------------------------------------------------------------------------

    def ask(self, text: str) -> dict[str, Any]:
        """Take a request and work on it until the model stops. If nobody is watching, that includes finding out whether it is
        done; otherwise the caller shows the answer first and then calls `check`."""
        facts = self._before_request()
        self.record("human", "human.said", text=clean(text), how="prompt", request=True, **facts)
        return self._work_on_it()

    def ask_from_elsewhere(self) -> dict[str, Any]:
        """The user has written from another terminal while nobody was working here, so that is the next request."""
        facts, files = self._before_request(), self.letters()
        if text := "\n\n".join(t for f in files if (t := f.read_text(errors="replace")).strip()):
            self.record("human", "human.said", text=clean(text), how=ELSEWHERE, request=True, **facts)
        for f in files:  # not before it is in the log: killed in between, bowline would lose the user's words
            f.unlink()
        return self._work_on_it() if text else {"word": "unchanged", "why": ""}

    def wake(self) -> dict[str, Any]:
        """Nobody has asked for anything, but the agent of another session has written. What comes of it can be looked at and
        taken back by itself, like a request."""
        facts = self._before_request()
        return self._work_on_it() if peers.take(self, request=facts) else {"word": "unchanged", "why": ""}

    def _before_request(self) -> dict[str, str]:
        self.stop.clear()
        self.look(force=True)
        self._remind()
        refs = self._refs()
        return {"refs": self.files.store.put(json.dumps(refs).encode())} if refs else {}

    def _work_on_it(self) -> dict[str, Any]:
        self.rounds, self.told = 0, set()
        self.baseline.start()
        return self.run()

    def asleep(self) -> str:
        """Why a message from another session does not wake this one now, if it does not."""
        if not self.config.wake:
            return "the setting wake is off"
        if self.state.verdict and self.state.verdict["word"] == "interrupted":
            return "you stopped the agent"
        return f"messages have started the agent {peers.WAKES} times since you last wrote something" if self.state.unprompted.get("woken", 0) >= peers.WAKES else ""

    def _remind(self) -> None:
        """The user may refer to the report ("do the second thing it lists"), so the model has to know what was in it."""
        v = self.state.verdict
        if v and self.state.context.replies:
            from .report import HEAD
            self.record("harness", "harness.noted", text=f"After your last message the user was shown this result: {HEAD[v['word']]}. {clean(one_line(v['why'], 600))}")

    def steer(self, text: str) -> None:
        """Something the user types while work is going on. It is delivered before the next request to the model."""
        self._said.put(text)

    @property
    def has_unsent(self) -> bool:
        return not self._said.empty()

    def unsent(self) -> str:
        """What the user typed in the moment the agent was finishing, too late for this run."""
        texts = []
        while not self._said.empty():
            texts.append(self._said.get())
        return "\n".join(texts)

    def cancelled(self) -> bool:
        return self.stop.is_set()

    def sleep(self, seconds: float) -> None:
        self.stop.wait(seconds)

    def _incoming(self) -> bool:
        """Move everything that was sent meanwhile into the log: by the user, and by the agents of other sessions. The latter
        waits until the open calls are done, because one of them may be waiting for just that."""
        came = False
        while not self._said.empty():
            came |= self._heard(self._said.get(), "while working")
        for f in self.letters():
            came |= self._heard(f.read_text(errors="replace"), ELSEWHERE)
            f.unlink()
        return bool(not self.state.context.unanswered and peers.take(self)) or came

    def _heard(self, text: str, how: str) -> bool:
        if text.strip():
            self.record("human", "human.said", text=clean(text), how=how, request=False)
        return bool(text.strip())

    def letters(self) -> list[Path]:
        """What the user has sent with `bowline say` from another terminal."""
        return sorted((self.dir / "inbox").glob("*.txt"))

    def user_wrote(self) -> bool:
        return self.has_unsent or bool(self.letters())

    # -- the loop ----------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        self.stop.clear()
        self._started = time.monotonic()
        try:
            word, why = self._run()
        finally:
            self.baseline.drop()
        if word != "ended":
            return settle.finish(self, word, why)
        return self.state.verdict or {}

    def check(self) -> dict[str, Any]:
        """Someone is watching and has the answer: find out whether it holds."""
        said = next((text_of(m["content"]) for m in reversed(self.state.context.settled) if m["role"] == "assistant"), "")
        return settle.measured(self, said)

    def send_back(self) -> dict[str, Any]:
        """The user wants the agent to deal with a failing check."""
        self.stop.clear()
        return self.run() if settle.send_back(self) else self.state.verdict or {}

    def _run(self) -> tuple[str, str]:
        empty = cut = rejected = 0
        while True:
            self._incoming()
            self._reap()
            self.look()
            self.baseline.poll()
            if self.stop.is_set():
                self._drop_open_calls("the user stopped the run before it started")
                return "interrupted", "you stopped it"
            if self.state.context.unanswered:
                try:
                    self._carry_out(self.state.context.unanswered)
                except work.Interrupted as stop:
                    self._drop_open_calls("the user stopped here without an answer")
                    return "interrupted", str(stop)
                continue
            if why := self._over_limit():
                return "capped", why
            if why := epochs.due(self):
                if self._going_in_circles():
                    return "capped", "the context filled up three times without any progress in between"
                epochs.open_next(self, why)
            try:
                reply = self._converse()
                rejected = 0
            except Cancelled:
                continue
            except Rejected as err:
                rejected += 1
                if self.state.context.images_pending:
                    self.record("harness", "content.withdrawn", why=one_line(str(err), 200))
                    self.notice(f"An image could not be processed and was left out: {one_line(str(err), 200)}")
                elif rejected == 1 and self.state.context.replies and ABOUT_CONTENT.search(str(err)):
                    self.notice(f"The provider rejected the conversation, so bowline went on in a fresh context. It said: {err}")
                    epochs.open_next(self, f"the provider rejected the conversation: {err}", summarise=False)
                else:
                    return "error", f"the provider rejects this request: {err}"
                continue
            except (Unavailable, NotAllowed) as err:
                return "error", str(err)
            if reply.stop == "refusal":
                detail = reply.notes.get("refusal") or {}
                return "refused", "the provider's safety system stopped the reply" + (f" (category: {detail['category']})" if detail.get("category") else "")
            if reply.stop in ("max_tokens", "model_context_window_exceeded"):
                cut += 1
                for c in self.state.context.unanswered:
                    self._finish_call(c["id"], c["name"], c["name"], work.say(False, "Not run: your reply reached its length limit before this call was complete. "
                                                                                      "Send it again, in smaller pieces if it is large."))
                if cut > 3:
                    return "error", "the model's replies kept running into the length limit"
                if not self.state.context.calls:
                    self.record("harness", "harness.noted", text="Your last reply was cut off at the length limit. Go on from where it stopped.")
                if reply.stop != "max_tokens":
                    epochs.open_next(self, "the conversation filled the model's context", summarise=False)
                continue
            if reply.stop == "tool_use" and self.state.context.unanswered:
                continue
            said = text_of(reply.content)
            if not said.strip():
                empty += 1
                if empty > 2:
                    return "error", "the model kept sending empty replies"
                self.record("harness", "harness.noted", text="Your last reply was empty. If the work is finished, say so in a short summary; otherwise go on.")
                continue
            if "<invoke name=" in said or "<tool_call>" in said:
                self.record("harness", "harness.noted", text="Your last reply contained a tool call written as text. It was not run. Make the call through the tool interface.")
                empty += 1
                if empty <= 2:
                    continue
            if self._incoming():
                continue
            self.look(force=True)
            if self.ui.attended or settle.settled(self, said):
                return "ended", ""

    def _over_limit(self) -> str | None:
        c, st = self.config, self.state
        minutes = (time.monotonic() - self._started) / 60
        if st.cost >= self._allowance:
            if not self.ui.attended or self.grant([policy.Need("limit", f"${st.cost:.2f} spent", f"you set a limit of ${c.max_cost:.2f} per session; yes allows as much again")], "the session"):
                return f"it reached the cost limit of ${self._allowance:.2f}"
            self._allowance += c.max_cost
        if c.max_minutes and minutes >= c.max_minutes:
            return f"it reached the time limit of {c.max_minutes:g} minutes"
        if st.turns >= c.max_turns:
            return f"it reached the limit of {c.max_turns} model replies"
        near = st.cost >= 0.8 * self._allowance or (c.max_minutes and minutes >= 0.8 * c.max_minutes)
        if near and not self.ui.attended and "near" not in self.told:
            self.told.add("near")
            self.record("harness", "harness.noted", text=f"Most of what this session may use is spent (${st.cost:.2f} of ${self._allowance:.2f}). Finish the most important part first and leave the files in a working state.")
        return None

    def seconds_left(self) -> float:
        return max(1.0, self.config.max_minutes * 60 - (time.monotonic() - self._started)) if self.config.max_minutes else float("inf")

    def _going_in_circles(self) -> bool:
        recent = self.state.epochs[-2:]
        return len(recent) == 2 and recent[0]["n"] > 1 and recent[0]["tree"] == recent[1]["tree"] == self.state.tree

    # -- talking to the model ----------------------------------------------------------------------

    def _request(self, messages: list[Message], purpose: Purpose) -> Request:
        ctx = self.state.context
        return Request(self.model.name, ctx.system, ctx.tools, self._with_images(messages), self.model.max_output, ctx.params.get("effort"), purpose)

    def _with_images(self, messages: list[Message]) -> list[Message]:
        """The log holds images by reference. Put the bytes in, on a copy."""
        def fill(b: Block) -> Block:
            if b.get("type") == "image" and b["source"].get("type") == "blob":
                data = base64.b64encode(self.blobs.get(b["source"]["ref"])).decode()
                return {"type": "image", "source": {"type": "base64", "media_type": b["source"]["media_type"], "data": data}}
            if b.get("type") == "tool_result":
                return {**b, "content": [fill(x) for x in b["content"]]}
            return b
        return [{**m, "content": [fill(b) for b in m["content"]]} for m in messages]

    def _converse(self) -> Reply:
        messages = self.state.context.messages()
        self.record("harness", "model.asked", purpose="work", messages=len(messages), digest=digest(messages))
        started = time.monotonic()
        try:
            reply = self.model.send(self._request(messages, "work"), self.ui.live, self.cancelled)
        except (Cancelled, Rejected, Unavailable, NotAllowed) as err:
            self.record("harness", "model.failed", purpose="work", why=type(err).__name__.lower(), detail=str(err)[:500])
            raise
        said = bool(text_of(reply.content).strip())
        kept = reply.stop != "refusal" and (said or any(b["type"] == "tool_use" for b in reply.content))
        self._log_reply(reply, "work", kept, started)
        self.state.context.mark_sent()
        return reply

    def aside(self, question: str, purpose: Purpose) -> Reply:
        """Ask something on the side. The conversation does not change, and its cached prefix is reused."""
        self.record("harness", "model.asked", purpose=purpose, messages=0, digest="")
        started = time.monotonic()
        try:
            reply = self.model.send(self._request(self.state.context.messages(question), purpose), lambda k, t: self.ui.live("alive", ""), self.cancelled)
        except (Cancelled, Rejected, Unavailable, NotAllowed) as err:
            self.record("harness", "model.failed", purpose=purpose, why=type(err).__name__.lower(), detail=str(err)[:500])
            raise
        self._log_reply(reply, purpose, False, started)
        return reply

    def _log_reply(self, reply: Reply, purpose: Purpose, kept: bool, started: float) -> None:
        price = self.model.price(reply.usage)
        cost = round(price.of(reply.usage), 6) if price else None
        missed = None
        idle = started - self._last_reply if self._last_reply else 0.0
        if purpose == "work" and self.state.context.replies and price:
            # What the provider had cached is the previous prompt; whatever of it was not read back was paid for twice.
            lost = min(self.state.prompt, reply.usage.prompt) - reply.usage.cache_read
            if lost > 2048:
                write = price.cache_write_1h if self.model.cache_seconds > 300 else price.cache_write
                missed = {"tokens": lost, "cost": round(lost * (write - price.cache_read) / 1e6, 4), "idle_seconds": round(idle),
                          "reason": reply.notes.get("cache_miss_reason") or ("the pause was longer than the cache lives" if idle > self.model.cache_seconds - 10 else "unknown")}
        if purpose == "work":
            self._last_reply = time.monotonic()
        self.record("model", "model.replied", purpose=purpose, kept=kept, content=reply.content, stop=reply.stop, usage=reply.usage.as_dict(), cost=cost,
                    model=reply.model, id=reply.id, seconds=round(time.monotonic() - started, 2), notes=reply.notes, missed=missed)
        if served := reply.notes.get("served_by"):
            self.notice(f"Part of this was answered by {served} instead of {self.model.name}.")

    # -- carrying out calls ------------------------------------------------------------------------

    def _carry_out(self, calls: list[Block]) -> None:
        i = 0
        while i < len(calls):
            group = [calls[i]]
            while work.side_by_side(self, group[0]) and i + len(group) < len(calls) and len(group) < 8 and work.side_by_side(self, calls[i + len(group)]):
                group.append(calls[i + len(group)])
            i += len(group)
            if self.stop.is_set():
                return  # the loop answers what is left
            if len(group) == 1:
                self._one(group[0])
            else:
                with ThreadPoolExecutor(len(group)) as pool:  # each call succeeds or fails on its own
                    list(pool.map(self._one, group))

    def _one(self, call: Block) -> None:
        label = title(call["name"], call["input"] if isinstance(call["input"], dict) else {})
        try:
            free = os.statvfs(self.dir)
            if free.f_bavail * free.f_frsize < LOW_DISK:
                result = work.say(False, "Not run: this machine's disk is almost full, and bowline does not change anything it cannot keep the old version of. Tell the user.")
            else:
                result = work.carry_out(self, call)
        except work.Interrupted:
            raise
        except Exception as err:  # a bug here must not cost the session; the model is told the truth about it
            if not self.forgiving:
                raise
            if isinstance(err, OSError) and err.errno in FULL and self.box.layers and self.state.applying is None:
                result = work.say(False, "The disk is full. Nothing from this call was carried into the project, because bowline does not change anything it cannot keep the old version of. Tell the user.")
                self.notice(f"The disk is full, so nothing of this was carried over: {label}")
            else:
                result = work.say(False, f"bowline itself failed while handling this call ({type(err).__name__}: {err}). It may or may not have taken effect; check before repeating it.")
                self.notice(f"An internal error happened during `{label}`: {type(err).__name__}: {err}")
        self._finish_call(call["id"], call["name"], label, result)

    def _finish_call(self, cid: str, name: str, title: str, result: work.Result) -> None:
        shown = [{**b, "text": clean(b["text"]) or "(empty)"} if b["type"] == "text" else b for b in result.shown]
        self.record("tool", "call.finished", id=cid, name=name, title=title, ok=result.ok, shown=shown, **result.data)

    def _drop_open_calls(self, why: str) -> None:
        for c in self.state.context.unanswered:
            self._finish_call(c["id"], c["name"], c["name"], work.say(False, f"Not run: {why}."))

    def _close_cut_off_calls(self, missed: list[Change]) -> None:
        """After a crash: a call that was begun and has no result is never repeated."""
        for c in self.state.context.unanswered:
            begun = self.state.started.get(c["id"])
            if begun is None:
                text = "Not run: bowline was closed before this call started. Repeat it if it is still needed."
            elif c["name"] == "ask":
                text = "The user has not answered this question."
            elif c["name"] == "message":
                text = peers.cut_off(self, c["id"])
            elif self.box.layers and not c["input"].get("background"):
                text = ("Cut off: bowline was closed while this was running. Nothing it wrote in the project was kept. What it did elsewhere, for example over the network or to git, "
                        "is not known. It was not repeated.")
            else:
                changed = [x.path for x in missed]
                text = ("Cut off: bowline was closed while this was running, so its outcome is unknown. It was not repeated. "
                        + (f"Files that changed since, by it or by someone else: {some(changed, 20)}." if changed else "No file changed since it began.") + " Check the state before deciding what to do.")
            self._finish_call(c["id"], c["name"], begun["title"] if begun else c["name"], work.say(False, text))

    # -- what tools need ---------------------------------------------------------------------------

    def begin(self, call: Block, title: str) -> None:
        """Written before anything happens, so that a crash cannot hide that it started."""
        self.record("harness", "call.started", id=call["id"], name=call["name"], title=title, input=call["input"])

    def before_first_change(self, *, dependencies: bool = False) -> None:
        """The checks on the untouched files need them untouched."""
        self.baseline.before_first_change(dependencies=dependencies)

    def before_in_words(self) -> str:
        known = [r for c in self.state.checks if (r := self.state.run_on(c, self.state.base))]
        if not known or "before" in self.told:
            return ""
        self.told.add("before")
        return " " + in_words(known[0])

    def look(self, *, force: bool = False, ignored: bool = False, ended: tuple[str, Guard | None] | None = None) -> None:
        """Notice what others changed, and tell the model about it. Without layers, commands of the agent count as others here,
        so there this is only called between them. `ended`: something of the agent's that worked on the project itself."""
        if not force and time.monotonic() - self.files.looked < max(1.0, 20 * self.files.took):
            return
        live = [(i, p.guard) for i, p in self.processes.items() if p.layer is None] + ([ended] if ended else [])
        with self._lock:
            changes = self.files.look(ignored=bool(live) or ignored or not self.box.layers)
        guards = [p.guard for p in self.processes.values()] + ([ended[1]] if ended else [])
        facts = [f for g in guards for f in landing.put_back(self, g)] if force else []
        busy = some([name for name, _ in live])
        if changes and live:
            changes, _ = landing.check_live(self, changes, f"{busy}, running in the background", [g for _, g in live], facts)
        if changes or facts:
            self._report_change(changes, f"{busy} or someone else" if live else "someone else", facts, busy=bool(live))
        elif self.files.tree != self.state.tree and self.state.header:  # only the ignore rules are different
            self.record("harness", "tree.moved", who="", tree=self.files.tree)

    def _report_change(self, changes: list[Change], who: str, facts: list[str], *, busy: bool = False) -> None:
        self.record("harness", "tree.moved", who=who, tree=self.files.tree, rows=[c.row() for c in changes], ignored=[c.path for c in changes if c.path in self.files.extra], sure=False, busy=busy)
        new = [c for c in changes if c.path not in self._reported]
        if who != "someone else":
            self._reported |= {c.path for c in changes}
        if self.state.context.replies and (new or facts):
            lines = self.files.store.lines(*trees_for(self.files.store, new[:12]))
            rows = ", ".join(f"{one_line(x.path)} ({'deleted' if x.status == 'D' else 'new' if x.status == 'A' else f'+{x.added} -{x.removed}'})" for x in lines)
            more = f" and {len(new) - 12} more" if len(new) > 12 else ""
            text = [f"These files were changed by {who}{', probably the user' if who == 'someone else' else ''}{'' if busy or who != 'someone else' else ', not by you'}: {rows}{more}. Keep those changes; read a file again before you rely on its content."] if new else []
            self.record("harness", "harness.noted", text=" ".join([*text, *facts]))

    def changes(self) -> list[Change]:
        return self.state.changed()

    def runs_by_itself(self, path: str) -> bool:
        return policy.runs_by_itself(path, direnv=self.files.disk.stat(".envrc") is not None, told=self.git_uses)

    def protected(self, path: str) -> bool:
        return policy.matches(path, self.config.protect)

    def hidden(self, path: str) -> bool:
        return any(path == h or path.startswith(h.rstrip("/") + "/") for h in self.config.hide)

    def open_hosts(self) -> frozenset[str]:
        return self.config.open_hosts | {k.removeprefix("host:") for k in self.state.granted if k.startswith("host:")}

    def open_ports(self) -> tuple[int, ...]:
        return tuple(sorted({*map(int, self.config.ports), *(int(k.removeprefix("port:")) for k in self.state.granted if k.startswith("port:"))}))

    def grant(self, needs: list[policy.Need], title: str) -> str | None:
        """Get a person's agreement. Returns None, or the text that tells the model it did not get it."""
        for need in policy.missing(needs, self.state.granted):
            facts = {"key": need.key, "kind": need.kind, "what": need.what, "title": title, "paths": list(need.paths)}
            self.record("harness", "need.asked", why=need.why, show=need.show, **facts)
            self.last_refused = (need.kind, need.what)
            if not self.ui.attended:
                self.record("harness", "need.answered", answer="nobody", scope="once", text="", **facts)
                return "Nobody is watching this run, so nobody could agree. The user will see that it was needed. Go on without it if the task allows, and say in your last message what is missing."
            answer, scope, added = self.ui.approve(need, title)
            self.record("human", "need.answered", answer=answer, scope=scope, text=clean(added), **facts)
            if answer != "yes":
                return "The user does not agree." + (f" They said: {clean(added)}" if added else "") + " Do not try to get the same effect another way."
            if scope == "project":
                self._allow(need)
            if need.kind == "dir" and scope == "session":
                self.box.dirs = (*self.box.dirs, need.what)  # type: ignore[attr-defined]
        return None

    def _allow(self, need: policy.Need) -> None:
        """For this project, from now on. Kept where only bowline writes, not in the project."""
        file = project_dir(self.workspace) / ALLOWED
        have = allowed(self.workspace)
        have[need.kind] = sorted({*have.get(need.kind, []), need.what})
        write_durably(file, json.dumps(have, indent=1).encode())

    def next_output(self, kind: str = "") -> tuple[str, Path]:
        """A file for the output of a command: 1, 2, 3 for those of the agent, check-1 and so on for our own."""
        with self._lock:
            if kind not in self._outs:
                found = [p.stem.removeprefix(kind) for p in (self.shared_dir / "out").glob(f"{kind}*.txt")]
                self._outs[kind] = max((int(n) for n in found if n.isdigit()), default=0)
            self._outs[kind] += 1
            name = f"{kind}{self._outs[kind]}"
            path = self.shared_dir / "out" / f"{name}.txt"
            path.touch(mode=0o600)
            return name, path

    def shared(self, path: Path) -> str:
        """The name under which commands see a file of ours."""
        return f"/run/bowline/{path.relative_to(self.shared_dir)}" if self.confined and self.box.name == "bubblewrap" else str(path)

    # -- background processes ----------------------------------------------------------------------

    def adopt(self, running: Running, title: str, out: str, layer: Layer | None, guard: Guard | None, *, throw_away: bool = False, git: bool = False) -> str:
        with self._lock:
            pid = f"p{len(self.state.processes) + 1}"
            self.processes[pid] = Proc(running, self.shared_dir / "out" / f"{out}.txt", title, layer, throw_away, git, guard)
            self.record("harness", "process.started", id=pid, title=title, out=out, layered=layer is not None)
            return pid

    def process_ended(self, pid: str, ran: Ran) -> tuple[dict[str, Any], list[str]]:
        """Returns facts for the log, and for the model."""
        p = self.processes[pid]
        if p.layer is None:
            self.look(force=True)  # while it still counts as running, or what it did last would be taken for the user's
        del self.processes[pid]
        data, facts = work.collect(self, p.running, ran, p.layer, p.title, p.guard, throw_away=p.throw_away, git=p.git, process=pid) if p.layer else ({}, [])
        self.record("harness", "process.ended", id=pid, exit=ran.exit, why=ran.ended, **data)
        return {}, facts

    def allow_changes(self) -> None:
        """A session that was begun with a question goes on with work."""
        self.record("human", "session.unlocked")
        self.record("harness", "harness.noted", text="From now on the user wants work done in this session: what you change is carried over into the project.")

    def attend(self) -> None:
        """Between two requests: take in what has ended, and open what has begun to listen."""
        self.stop.clear()
        self._reap()

    @contextmanager
    def reading(self) -> Iterator[None]:
        """For another thread that looks at the state while work goes on."""
        with self._lock:
            yield

    def _reap(self) -> None:
        for pid, p in list(self.processes.items()):
            if not p.running.alive:
                ran = p.running.wait(1)
                _, facts = self.process_ended(pid, ran)
                self.record("harness", "harness.noted", text=" ".join([f"{pid} (`{one_line(p.title, 100)}`) ended with exit {ran.exit} after {ran.seconds:.0f} s. Its output is in {self.shared(p.out)}.", *facts]))
        if self.processes:
            for port, actual in self.open_to_user():
                self.record("harness", "port.opened", port=port, actual=actual)

    def open_to_user(self) -> list[tuple[int, int]]:
        """Servers of the agent listen in a network of their own. Let the user open them."""
        new = []
        if self.box.net and self.ui.attended:
            for port in sorted(self.box.net.listening() - set(self._opened)):
                try:
                    self._opened[port] = self.box.net.expose(port)
                except OSError:
                    continue
                new.append((port, self._opened[port]))
        return new

    def stop_processes(self) -> None:
        for pid, p in list(self.processes.items()):
            if not p.running.alive:
                self.process_ended(pid, p.running.wait(1))  # it was through with its work
                continue
            ran = p.running.stop()
            if p.layer and not p.git:
                p.layer.remove()
                p.layer = None
                if not p.throw_away:
                    self.notice(f"Stopped before it was done: {p.title}. What it wrote was not kept.")
            self.process_ended(pid, ran)

    # -- undo --------------------------------------------------------------------------------------

    def undo(self, step: int | None = None) -> Done:
        """Take back one step, or everything the agent did for the last request that changed something. What others changed
        since stays; where that is not possible, the file is left alone and named."""
        self.look(force=True)
        steps = [x for x in self.state.steps if x.n == step] if step is not None else self.state.undoable()
        total = Done()
        for x in reversed(steps):
            done = landing.carry_over(self, self.files.undo([c for c in x.changes if not x.left or c.path in x.left], x.folders), undo=x.n)
            self._undone(x.n, done)
            total.changes += done.changes
            total.merged += done.merged
            total.kept_back += done.kept_back
            total.trouble |= done.trouble
        if steps:
            back, left = sorted({c.path for c in total.changes}), sorted({c.path for c in total.kept_back})
            self.record("harness", "harness.noted", text=f"The user undid {'step ' + str(step) if step is not None else 'what you did for the last request that changed something'}. "
                        + (f"What you did in these files is no longer in the project, and earlier results about it no longer hold: {some(back, 15)}. " if back else "")
                        + (f"Your changes are still in these, because someone has worked on the same lines since: {some(left, 15)}. " if left else "")
                        + (f"These could not be written: {landing.in_words(total)}." if total.trouble else ""))
        return total

    def _undone(self, step: int, done: Done) -> None:
        what = next((x.what for x in self.state.steps if x.n == step), "")
        self.record("human", "undo.applied", step=step, what=f"undo of step {step}: {what}", left=sorted({c.path for c in done.kept_back} | done.trouble.keys()), **landing.record_of(self, done))

    def accept(self, paths: list[str]) -> Done:
        """Carry over changes that were held back."""
        self.look(force=True)
        held = [self.state.held[p] for p in paths or list(self.state.held)]
        done = landing.carry_over(self, self.files.accepted(held), accept=[c.path for c in held])
        self._accepted([c.path for c in held], done)
        return done

    def _accepted(self, paths: list[str], done: Done) -> None:
        open_ = {c.path for c in done.kept_back} | done.trouble.keys()
        self.record("human", "change.accepted", accepted=[p for p in paths if p not in open_], **landing.record_of(self, done))
        if done.changes:
            self.record("harness", "harness.noted", text=f"The user accepted changes that were held back: {some([c.path for c in done.changes], 15)}.")

    def close(self) -> None:
        try:
            if hasattr(self, "box"):
                steps = len(self.state.steps)
                self.stop_processes()
                if self.state.verdict and (late := [c.path for x in self.state.steps[steps:] for c in x.changes]):
                    self.notice(f"Changed when its background processes were stopped, after the result above: {some(late)}")
                self.box.close()
            if hasattr(self, "files"):
                self.files.remember()
                self.files.store.close()
        finally:
            self.log.close()


ALLOWED = "allowed.json"


def allowed(workspace: Path) -> dict[str, list[str]]:
    """What the user has allowed for this project once and for all."""
    try:
        return {str(k): [str(x) for x in v] for k, v in json.loads((project_dir(workspace) / ALLOWED).read_text()).items()}
    except (OSError, ValueError, AttributeError):
        return {}


ELSEWHERE = "from another terminal"


def project_dir(workspace: Path) -> Path:
    return state_dir() / "projects" / f"{workspace.name}-{digest(str(workspace))[:10]}"


def locate(folder: Path) -> tuple[Path, str]:
    """The project is the enclosing git repository, or the folder itself. Commands start where the user is."""
    here = folder.resolve()
    if not here.is_dir():
        raise WrongPlace(f"{folder} is not a folder")
    p = subprocess.run(["git", "-C", str(here), "-c", "core.fsmonitor=false", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    top = Path(p.stdout.strip()).resolve() if p.returncode == 0 and p.stdout.strip() else here
    home = Path.home().resolve()
    if top == Path("/") or home.is_relative_to(top):
        if here != top and not home.is_relative_to(here):
            top = here  # a home folder kept in git; the project is where the user stands
        else:
            raise WrongPlace(f"{top} contains your home folder. Start bowline inside a project folder.")
    if state_dir().resolve().is_relative_to(top):
        raise WrongPlace(f"bowline keeps its records in {state_dir()}, which is inside {top}. An agent must not be able to change them.")
    return top, str(here)


def deliver(sid: str, text: str) -> None:
    """Hand a message to a session that is running in another process."""
    inbox = state_dir() / "sessions" / sid / "inbox"
    if not inbox.is_dir():
        raise FileNotFoundError(f"there is no session {sid}")
    if not peers.is_open(sid):
        raise FileNotFoundError(f"nobody is working in session {sid}. Go on with it: bowline resume --session {sid} \"...\"")
    tmp = inbox / f".{secrets.token_hex(4)}"
    tmp.write_text(text)
    os.replace(tmp, inbox / f"{time.time_ns()}.txt")
