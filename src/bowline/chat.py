"""A conversation at the terminal.

One loop owns the screen and the keyboard. One other thread does everything that touches the session: working on a request,
running the checks, looking after background processes. So a question always gets the next line that is typed, /diff never has
to wait, and what finishes while you are away is there when you come back.
"""

from __future__ import annotations

import queue
import signal
import threading
import time
from collections.abc import Callable
from typing import Any

from . import peers, report, views
from .session import Session
from .terminal import Terminal
from .tools import one_line, printable, some

HELP = """\
/diff [path]    what the last request changed; `/diff all` for the whole session
/undo [step]    take that back; your own edits stay
/held           changes that wait for your agreement        /accept [path]  carry them over
/output NAME    the full output of a command or check       /log            what happened, line by line
/show           the last result again                       /cost           every model call by purpose
/exit           leave; `bowline resume` goes on from here

Anything else is a request. What you type while the agent works is passed on to it. Escape or Ctrl-C stops it.
Ctrl-J starts a new line, the arrow keys bring back earlier messages, and pasted text is not sent until you press Enter."""
LOOKING = ("diff", "held", "output", "log", "show", "cost", "help")
STOPPABLE = ("ask", "check", "change")  # for "change" that is only the question before it
OFFER = ("failing", "unclear", "as-before", "shaky")


class Chat:
    def __init__(self, ui: Terminal, s: Session) -> None:
        self.ui, self.s = ui, s
        self.job = ""  # "ask", "check" or "attend" while the other thread is busy
        self.jobs: queue.SimpleQueue[tuple[str, Callable[[], Any]]] = queue.SimpleQueue()
        self.later: list[str] = []  # lines that have to wait until the thread is free
        self.offer = False  # does Enter alone send the agent back to work?
        self.leaving = False
        self._warned = self._told = self._stumbled = False
        self._pressed = 0.0
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        while True:
            name, job = self.jobs.get()
            try:
                result = job()
            except Exception as err:  # noqa: BLE001 - a bug here must not end the session
                result = err
            self.ui.events.put(("done", (name, result)))

    def _start(self, name: str, job: Callable[[], Any], doing: str = "") -> None:
        self.job = name
        self.offer &= name == "attend"  # looking after processes changes nothing about the result that is on the screen
        self._told &= name != "ask"
        if doing:
            self.ui.busy(True, doing)
        self.jobs.put((name, job))

    # -- the loop ----------------------------------------------------------------------------------

    def run(self, text: str) -> int:
        signal.signal(signal.SIGINT, self._interrupt)
        if text:
            self.ui.echo(text)
            self._ask(text)
        while not (self.leaving and not self.job):
            try:
                kind, data = self.ui.events.get(timeout=0.5)
            except queue.Empty:
                if not self.job:
                    self._idle()
                continue
            if kind == "done":
                self._done(*data)
            elif kind == "line":
                self._line(data)
            elif kind == "end":
                self.leaving = True
                self.s.stop.set()
            elif kind == "leave" or (kind == "pressed" and self._leave_now()):
                self.leaving = True
            elif kind == "escape" and self.job in STOPPABLE:
                self.s.stop.set()
        return 0

    def _idle(self) -> None:
        """Nobody has typed anything, but something may have come from elsewhere."""
        s, ui = self.s, self.ui
        if (said := s.letters()) or peers.waiting(s):
            why = "bowline stumbled over it" if self._stumbled else "" if said else s.asleep() or ("the result above needs your decision" if self.offer else "you are typing" if ui.editor.text else "")
            if not why:
                self._start("ask", s.ask_from_elsewhere if said else s.wake, "thinking")
                return
            if not self._told:
                ui.line(ui.paint(f"  A message {'of yours from another terminal' if said else 'from another session'} is waiting, because {why}. The agent gets it with your next message.", "warn"))
            self._told = True
        if s.processes and not self._stumbled:
            self._start("attend", s.attend)

    def _interrupt(self, signum: int, frame: Any) -> None:
        if self.job in STOPPABLE:
            self.s.stop.set()
        self.ui.events.put(("pressed", None))

    def _leave_now(self) -> bool:
        """Ctrl-C stops the work, or empties the line. Twice in a row, it is the way out."""
        again, self._pressed = time.monotonic() - self._pressed < 2, time.monotonic()
        if again:
            return True
        if not self.job and not self.ui.take_draft():
            self.ui.line(self.ui.paint("  Ctrl-C again to leave, or type /exit", "dim"))
        return False

    def _done(self, name: str, result: Any) -> None:
        self.job = ""
        self.ui.busy(False)
        s, ui = self.s, self.ui
        if isinstance(result, Exception):
            self._stumbled = True  # so what it does by itself is not tried again and again
            ui.line(ui.paint(f"  bowline stumbled: {type(result).__name__}: {one_line(str(result), 500)}. The session is intact; its log is in {s.dir}", "bad"))
        elif name == "ask" and not result and not self.leaving:
            self._start("check", s.check, "checking")  # the answer is on the screen; now find out whether it holds
        elif name in ("ask", "check") and result:
            self._result(result)
        waiting, self.later = [*self.later, *([late] if (late := s.unsent()) else [])], []
        for line in waiting:
            self._line(line, echo=False)

    def _result(self, v: dict[str, Any]) -> None:
        ui = self.ui
        if v["word"] == "unchanged":
            ui.line(ui.paint("  (nothing in the project was changed)", "dim"))
        elif v["word"] != "answered" or v["why"]:
            ui.line()
            ui.line(views.result(self.s.state, self.s.files.store, ui.paint, inside=True))
            self.offer = v["word"] in OFFER
            if self.offer:
                ui.line(ui.paint("Enter alone has the agent deal with that. Or type something else.", "bold"))

    # -- what is typed -----------------------------------------------------------------------------

    def _line(self, line: str, *, echo: bool = True) -> None:
        text = line.strip("\n")
        self._stumbled = False
        if echo and (text.strip() or self.offer):
            self.ui.echo(text)
        if (command := views.command(text)) is not None:
            self._command(*command)
        elif self.job == "ask":
            if text.strip():
                self.s.steer(text)
                self.ui.line(self.ui.paint("  (the agent gets this before its next step)", "dim"))
        elif self.job:
            if text.strip():
                self.later.append(text)
                self.s.stop.set()  # whoever types something new does not have to wait for the checks
        elif text.strip():
            self._ask(text)
        elif self.offer:
            self._start("ask", self.s.send_back, "thinking")

    def _ask(self, text: str) -> None:
        self._start("ask", lambda: self.s.ask(text), "thinking")

    def _command(self, name: str, args: list[str]) -> None:
        s, ui = self.s, self.ui
        if name in ("exit", "quit"):
            alive = [p.title for p in s.processes.values() if p.layer and p.running.alive and not p.throw_away]
            if alive and not self._warned:
                self._warned = True
                ui.line(f"Still running, and what it has written is lost if you leave now: {some(alive)}. Type /exit again to leave anyway.")
                return
            self.leaving = True
            s.stop.set()
        elif name in LOOKING:
            with s.reading():
                ui.line(HELP if name == "help" else views.look(name, args, s.state, s.files.store, s.shared_dir / "out", ui.paint))
        elif name not in ("undo", "accept"):
            ui.line(f"There is no command /{one_line(name, 40)}. /help lists them.")
        elif self.job == "ask":
            self.later.append(f"/{' '.join([name, *args])}")
            ui.line(ui.paint("  (when the agent has stopped; Escape stops it now)", "dim"))
        elif self.job:
            self.later.append(f"/{' '.join([name, *args])}")
            s.stop.set()
        else:
            self._start("change", lambda: self._change(name, args))

    def _change(self, name: str, args: list[str]) -> None:
        s, ui = self.s, self.ui
        s.stop.clear()
        if name == "accept":
            ui.line(views.accepted(s, args))
        elif args and not args[0].isdigit():
            ui.line(f"/undo takes the number of a step, as /log shows them, not {one_line(printable(args[0]), 60)}.")
        else:
            step = int(args[0]) if args else None
            if (question := views.unsure(s.state, step)) and not ui.confirm(question):
                ui.line("Nothing was changed.")
            else:
                ui.line(views.undone(s.undo(step), s.git_moves()))


def welcome(ui: Terminal, s: Session, resumed: bool) -> None:
    from . import __version__

    h = s.state.header
    box = "sandboxed" if s.confined else "no sandbox, as you asked" if s.free else "NO SANDBOX, so you are asked before every command (see: bowline doctor)" if ui.attended else \
        "NO SANDBOX, so every command will be refused. If this machine is disposable, add --no-sandbox"
    limit = f"stops at ${s.config.max_cost:.2f}" if s.model.priced else "price not known, so there is no cost limit"
    ui.line(ui.paint(f"bowline {__version__}  ·  {s.model.name}  ·  {box}  ·  {limit}" + ("  ·  read-only: it answers and changes nothing" if s.readonly else "") + f"  ·  session {peers.called(s.dir.name, h)}", "dim"))
    if s.confined and not s.box.layers:
        why = next((f["detail"] for f in h["findings"] if not f["ok"]), "")
        ui.line(ui.paint(f"commands work directly on the project here, because {one_line(why, 200)}. Undo works, but cannot always tell your edits from the agent's", "warn"))
    if s.state.checks:
        ui.line(ui.paint(f"checks: {'; '.join(s.state.checks)}", "dim"))
    elif not s.readonly:
        ui.line(ui.paint(f"no checks found{s.where_looked()}, so results cannot be checked. Name one with --check", "dim"))
    if given := [f["path"] for f in s.state.files_given]:
        ui.line(ui.paint(f"instructions: {some(given)}" + ("" if any("CLAUDE" in g for g in given) or not (s.workspace / "CLAUDE.md").is_file() else " (CLAUDE.md is not read when there is an AGENTS.md)"), "dim"))
    if s.log.damage or s.state.repaired:
        ui.line(ui.paint("the log of this session was damaged; it goes on from the last good event", "warn"))
    if resumed and (s.state.human or s.state.messages):
        first, last = views.begun(s.state, 200), next((report.last_words(m) for m in reversed(s.state.context.settled) if m["role"] == "assistant"), "")
        ui.line(ui.paint(f"\nsession {h['id']}, begun with: {first}", "dim"))
        if last:
            ui.line(ui.paint("the agent's last words:", "dim"))
            ui.line(last)
        if s.state.verdict:
            ui.line(ui.paint(f"the last result: {report.HEAD[s.state.verdict['word']]}. {one_line(s.state.verdict['why'], 300)}", "dim"))
