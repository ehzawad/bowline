"""Everything the harness knows, computed from the log.

`State.apply` is the only place state changes. Rebuilding it from the log after a crash gives the same object, so resuming
is not a special case. There is no other store to fall out of step with.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .context import Context
from .log import Event
from .tools import some
from .versions import Change, Folder, net

VERSION = 3


@dataclass(slots=True)
class Step:
    """One change to the project, whoever made it."""

    n: int  # event number; also how the user names it when undoing
    by: str  # "agent", "undo", "you", "someone else", or "either" for what changed while a background process of the agent ran
    request: int  # event number of the request it belongs to
    what: str
    changes: list[Change]
    folders: list[Folder]
    built: dict[str, int]
    ignored: list[str]
    sure: bool  # false where commands work on the project itself: someone else may have made some of these changes
    left: tuple[str, ...] = ()  # files an undo could not take back; it can be tried again
    loosens: bool = False  # it touched something that is not in the tree: ignored files, dependencies or build output
    undone: bool = False


@dataclass(slots=True)
class CheckRun:
    n: int
    command: str
    source: str  # "you", "project" or "agent"
    tree: str
    view: str  # "final", "before" (on the files as they were), "old code" or "old tests"
    outcome: str  # "passed", "failed" or "inconclusive"
    why: str
    seconds: float
    tally: dict[str, Any] | None
    out: str
    flaky: list[str]
    hosts: list[str]  # what it was allowed to reach
    ports: list[int]
    gist: str


@dataclass
class State:
    header: dict[str, Any] = field(default_factory=dict)
    context: Context = field(default_factory=Context)
    n: int = 0
    base: str = ""  # tree when the current request arrived
    tree: str = ""  # tree after the last thing we saw happen
    start: str = ""  # tree when the session began
    since: int = 0  # event number of the current request
    refs: str = ""  # where branches and tags pointed when it arrived
    human: list[tuple[int, str]] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    started: dict[str, dict[str, Any]] = field(default_factory=dict)  # calls begun and not finished
    applying: dict[str, Any] | None = None  # a plan that was begun, and no event says how it ended
    calls: list[dict[str, Any]] = field(default_factory=list)  # finished calls, one short record each
    seen: dict[str, str] = field(default_factory=dict)  # path -> version last shown to or written by the model
    granted: set[str] = field(default_factory=set)
    refused: list[dict[str, Any]] = field(default_factory=list)
    undone: dict[int, int] = field(default_factory=dict)  # event number of an undo -> the step it took back
    held: dict[str, Change] = field(default_factory=dict)  # changes that wait for the user
    questions: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, str] = field(default_factory=dict)  # command -> source
    observed: list[str] = field(default_factory=list)  # commands of the agent whose output was a test summary
    runs: list[CheckRun] = field(default_factory=list)
    processes: dict[str, dict[str, Any]] = field(default_factory=dict)
    reached: dict[str, set[str]] = field(default_factory=dict)  # folders, ports and hosts outside the project used for this request
    spend: dict[str, dict[str, float]] = field(default_factory=dict)
    cost: float = 0.0
    unpriced: int = 0  # replies whose cost is not known
    turns: int = 0
    prompt: int = 0  # size of the last prompt in tokens
    misses: list[dict[str, Any]] = field(default_factory=list)
    epochs: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)  # from the agents of other sessions
    sent: list[dict[str, Any]] = field(default_factory=list)  # to them
    unprompted: dict[str, int] = field(default_factory=dict)  # messages sent, and times it was woken by one, since the user last wrote something
    review: dict[str, Any] | None = None
    verdict: dict[str, Any] | None = None
    said: str = ""  # the last message of the agent that said something
    results: list[tuple[str, bool]] = field(default_factory=list)  # every result of the session, and whether it was taken back
    files_given: list[dict[str, Any]] = field(default_factory=list)  # instructions the model has read
    repaired: bool = False  # the log was damaged once
    bent: dict[str, list[str]] = field(default_factory=dict)  # command -> tests that were changed so that it passes
    notices: list[str] = field(default_factory=list)  # things the final report must mention

    @staticmethod
    def of(events: Iterable[Event]) -> State:
        s = State()
        for e in events:
            s.apply(e)
        return s

    def apply(self, e: Event) -> None:
        self.context.apply(e)
        self.n = e.n
        if self.applying and e.data.get("applied") == self.applying["n"]:
            self.applying = None
        handler = getattr(self, "_" + e.kind.replace(".", "_"), None)
        if handler:
            handler(e, e.data)

    # Each handler is named after its event. Events without one only matter to the context or the reader.

    def _session_opened(self, e: Event, d: dict[str, Any]) -> None:
        if d["v"] > VERSION:
            raise ValueError(f"this session was written by a newer bowline (format {d['v']}); this one reads up to {VERSION}")
        self.header = d
        self.start = self.base = self.tree = d["tree"]
        self.checks = dict(d["checks"])

    def _human_said(self, e: Event, d: dict[str, Any]) -> None:
        self.human.append((e.n, d["text"]))
        self.unprompted = {}
        if d.get("request"):  # a new request, as opposed to steering the current one
            self._begin(e, d)

    def _begin(self, e: Event, d: dict[str, Any]) -> None:
        self.base, self.since, self.refs = self.tree, e.n, d.get("refs", "")
        self.reached = {}
        self.review = self.verdict = None
        self.checks = {c: src for c, src in self.checks.items() if src != "agent"}
        self.observed = []
        self.notices, self.refused = [], []

    def _message_arrived(self, e: Event, d: dict[str, Any]) -> None:
        self.messages.append({"n": e.n, **d})
        if d.get("request"):  # nobody was working, and it is what the agent works on now
            self._begin(e, d)
            self.unprompted["woken"] = self.unprompted.get("woken", 0) + 1

    def _message_sent(self, e: Event, d: dict[str, Any]) -> None:
        self.sent.append({"n": e.n, **d})
        self.unprompted["sent"] = self.unprompted.get("sent", 0) + 1

    def _harness_noted(self, e: Event, d: dict[str, Any]) -> None:
        if d.get("sent_back"):
            self.verdict = None  # work goes on; the old result is about files that are going to change

    def _epoch_opened(self, e: Event, d: dict[str, Any]) -> None:
        self.epochs.append({"n": d["n"], "reason": d["reason"], "at": e.n, "tree": self.tree})
        if d.get("summary"):
            self.summaries.append(d["summary"])
        self.seen = {}

    def _model_replied(self, e: Event, d: dict[str, Any]) -> None:
        row = self.spend.setdefault(d["purpose"], {"calls": 0, "cost": 0.0, "prompt": 0, "cached": 0, "output": 0})
        u = d["usage"]
        prompt = u["fresh"] + u["cache_read"] + u["cache_write"] + u["cache_write_1h"]
        row["calls"] += 1
        row["prompt"] += prompt
        row["cached"] += u["cache_read"]
        row["output"] += u["output"]
        if d["cost"] is None:
            self.unpriced += 1
        else:
            row["cost"] += d["cost"]
            self.cost += d["cost"]
        if d["purpose"] == "work":
            self.turns += 1
            self.prompt = prompt + u["output"]
            self.said = "\n".join(b["text"] for b in d["content"] if b["type"] == "text").strip() or self.said
        if d.get("missed"):
            self.misses.append({"at": e.n, **d["missed"]})

    def _session_unlocked(self, e: Event, d: dict[str, Any]) -> None:
        self.header = {**self.header, "readonly": False}

    def _file_given(self, e: Event, d: dict[str, Any]) -> None:
        self.files_given.append({"path": d["path"]})

    def _log_repaired(self, e: Event, d: dict[str, Any]) -> None:
        self.repaired = True

    def _session_moved(self, e: Event, d: dict[str, Any]) -> None:
        self.header = {**self.header, "workspace": d["workspace"], "cwd": d["cwd"]}

    # -- what happened to the files ----------------------------------------------------------------

    def _step(self, e: Event, by: str, what: str, d: dict[str, Any]) -> None:
        self.tree = d.get("tree", self.tree)
        changes = [Change.of(r) for r in d.get("rows", ())]
        ignored = [p for p in d.get("ignored", []) if by != "undo" or any(c.path == p for c in changes)]
        folders = [(str(p), old, new) for p, old, new in d.get("folders", ())]
        if by == "agent":
            for c in changes:
                self.held.pop(c.path, None)  # there is something newer
        if by in ("agent", "someone else"):
            self.held |= {r[0]: Change.of(r) for r in d.get("unwritten", ())}
        if changes or folders or d.get("built"):
            self.steps.append(Step(e.n, by, self.since, what, changes, folders, d.get("built", {}), ignored, d.get("sure", True), loosens=bool(ignored or d.get("built"))))

    def _call_started(self, e: Event, d: dict[str, Any]) -> None:
        self.started[d["id"]] = {**d, "n": e.n}
        for kind in ("dirs", "ports"):
            self.reached.setdefault(kind, set()).update(str(x) for x in d["input"].get(kind) or ())

    def _files_applying(self, e: Event, d: dict[str, Any]) -> None:
        self.applying = {**d, "n": e.n}

    def _call_finished(self, e: Event, d: dict[str, Any]) -> None:
        self.started.pop(d["id"], None)
        self.calls.append({"n": e.n, "name": d["name"], "title": d["title"], "ok": d["ok"], "out": d.get("out")})
        self.seen |= d.get("saw", {})
        self.reached.setdefault("hosts", set()).update(host for host, _, allowed, why in d.get("network", ()) if allowed and not why)
        self.reached.setdefault("blocked", set()).update(host for host, _, allowed, _ in d.get("network", ()) if not allowed)
        if d.get("git"):
            self.reached.setdefault("git", set()).add("yes")
        self._step(e, "agent", d["title"], d)
        if d.get("check"):
            if d["check"] not in {c.removeprefix("CI=1 ") for c in self.checks}:  # bowline adds that to some, to stop them from waiting for changes
                self.checks.setdefault(d["check"], "agent")
        elif d.get("tested"):
            self.observed = [c for c in self.observed if c != d["tested"]] + [d["tested"]]

    def _process_started(self, e: Event, d: dict[str, Any]) -> None:
        self.processes[d["id"]] = {**d, "ended": None}

    def _process_ended(self, e: Event, d: dict[str, Any]) -> None:
        if d["id"] in self.processes:
            self.processes[d["id"]]["ended"] = d
            self._step(e, "agent", self.processes[d["id"]]["title"], d)

    def _tree_moved(self, e: Event, d: dict[str, Any]) -> None:
        self._step(e, "either" if d.get("busy") else "someone else", f"changed by {d['who']}", d)

    def _undo_applied(self, e: Event, d: dict[str, Any]) -> None:
        self._step(e, "undo", d["what"], d)
        if self.verdict and any(s.n == d["step"] and s.request == self.since for s in self.steps):
            self.verdict = {**self.verdict, "taken_back": True}
            self.results[-1] = (self.results[-1][0], True)
        self.undone[e.n] = d["step"]
        for s in self.steps:
            if s.n == d["step"]:
                s.left = tuple(d.get("left", ()))
                s.undone = not s.left
                again = self.undone.get(s.n)  # the undo of an undo: the step it took back counts again
                for other in self.steps:
                    other.undone = other.undone and other.n != again

    def _change_held(self, e: Event, d: dict[str, Any]) -> None:
        self.held |= {r[0]: Change.of(r) for r in d["rows"]}

    def _git_tamed(self, e: Event, d: dict[str, Any]) -> None:
        self.notices.append(f"Left out, because git would run or obey it by itself, outside the sandbox: {some([r[0] for r in d['rows']])}")

    def _change_accepted(self, e: Event, d: dict[str, Any]) -> None:
        self._step(e, "you", "accepted", d)
        for path in d["accepted"]:
            self.held.pop(path, None)

    # -- people --------------------------------------------------------------------------------------

    def _need_answered(self, e: Event, d: dict[str, Any]) -> None:
        if d["answer"] == "yes" and e.by == "human" and d["scope"] in ("session", "project"):
            self.granted |= {d["key"], *(f"{d['kind']}:{p}" for p in d.get("paths", ()))}
        elif d["answer"] != "yes":
            self.refused.append(d)

    def _question_asked(self, e: Event, d: dict[str, Any]) -> None:
        self.questions.append({"n": e.n, **d, "answer": None, "by": None})

    def _question_answered(self, e: Event, d: dict[str, Any]) -> None:
        for q in self.questions:
            if q["n"] == d["question"]:
                q["answer"], q["by"] = d["text"], e.by

    # -- results ---------------------------------------------------------------------------------------

    def _check_ran(self, e: Event, d: dict[str, Any]) -> None:
        self.runs.append(CheckRun(e.n, d["command"], d["source"], d["tree"], d["view"], d["outcome"], d["why"], d["seconds"], d["tally"], d["out"], d.get("flaky", []), d.get("hosts", []), d.get("ports", []), d.get("gist", "")))

    def _checks_found(self, e: Event, d: dict[str, Any]) -> None:
        self.checks = {**{c: src for c, src in self.checks.items() if not d.get("instead") or src == "agent"}, **d["checks"]}

    def _notice(self, e: Event, d: dict[str, Any]) -> None:
        if d["text"] not in self.notices:
            self.notices.append(d["text"])

    def _review(self, e: Event, d: dict[str, Any]) -> None:
        self.review = d

    def _verdict(self, e: Event, d: dict[str, Any]) -> None:
        self.verdict = d
        self.results.append((d["word"], False))
        self.bent |= {f["command"]: list(f["touched"]) for f in d["findings"] if str(f.get("original", "")).startswith("failed")}

    # -- questions the harness asks of it ----------------------------------------------------------

    def run_on(self, command: str, tree: str, *, view: str = "", until: int = 0) -> CheckRun | None:
        """The last run of a check that still says something about these files. The tree does not name ignored files and
        dependencies, so a run counts only until one of those is touched. `until`: as things were at that event."""
        for r in reversed(self.runs):
            if r.command == command and r.tree == tree and r.outcome != "interrupted" and (r.view == view if view else r.view in ("final", "before")) and (not until or r.n < until):
                return None if any(r.n < s.n and (not until or s.n < until) and s.loosens for s in self.steps) else r
        return None

    def last_run(self, command: str) -> CheckRun | None:
        return next((r for r in reversed(self.runs) if r.command == command and r.view == "final" and r.outcome != "interrupted"), None)

    def before(self, command: str) -> CheckRun | None:
        """The last run before anything was changed for this request."""
        first = next((s.n for s in self.steps if s.n > self.since), 0)
        return self.run_on(command, self.base, until=first or self.n + 1)

    @property
    def running(self) -> list[dict[str, Any]]:
        return [p for p in self.processes.values() if p["ended"] is None]

    @property
    def open_questions(self) -> list[dict[str, Any]]:
        return [q for q in self.questions if q["answer"] is None and q["n"] > self.since]

    def changed(self, *, whole_session: bool = False) -> list[Change]:
        """What the agent changed in this request, all steps taken together. Changes by others are not in it."""
        return net(s.changes for s in self.steps if s.by in ("agent", "undo") and (whole_session or s.n > self.since) and (s.by == "agent" or whole_session or self.undone.get(s.n, 0) > self.since))

    def others(self) -> list[Change]:
        """What somebody else changed since the request."""
        return net(s.changes for s in self.steps if s.by == "someone else" and s.n > self.since)

    def either(self) -> list[Change]:
        """What changed while a background process of the agent was running: by that or by somebody else."""
        return net(s.changes for s in self.steps if s.by == "either" and s.n > self.since)

    def ignored(self) -> set[str]:
        return {p for s in self.steps for p in s.ignored}

    def built(self) -> dict[str, int]:
        """Build output and dependencies the agent touched in this request."""
        return {p: n for s in self.steps if s.by == "agent" and s.n > self.since for p, n in s.built.items()}

    def undoable(self) -> list[Step]:
        """The steps `undo` takes back if not told which: those of the last request that changed something."""
        mine = [s for s in self.steps if s.by in ("agent", "either") and not s.undone and (s.changes or s.folders)]
        return [s for s in mine if s.request == mine[-1].request] if mine else []
