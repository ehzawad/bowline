"""The terminal. Finished lines are printed once and never touched again, which is what keeps scrolling, copying and searching
working. Below them is a small area that is redrawn: the line being written, what is going on, and what you are typing.

One thread reads the keyboard, always. A line belongs to the question on screen if there is one, and goes to the loop in
chat.py otherwise. What was half typed when a question appeared comes back afterwards.
"""

from __future__ import annotations

import json
import os
import queue
import re
import select
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from . import policy, report
from .editor import Editor, columns, wrap
from .log import Event
from .policy import Need
from .tools import one_line, printable

STYLES = {"good": "1;32", "bad": "1;31", "warn": "1;33", "dim": "2", "bold": "1", "added": "32", "removed": "31"}
ONCE_ONLY = ("unconfined", "lose", "limit")
LASTING = ("host", "port", "git", "talk")  # what can be allowed for a project once and for all


class Terminal:
    def __init__(self, *, attended: bool, color: bool | None = None, out: Any = None, history: list[str] | None = None) -> None:
        self.attended = attended
        self.out = out or (sys.stdout if attended else sys.stderr)
        self.tty = self.out.isatty() and os.environ.get("TERM") != "dumb"
        self.color = color if color is not None else self.tty and "NO_COLOR" not in os.environ
        self.events: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()  # "line", "escape", "end", and whatever chat.py adds
        self.stopped: Callable[[], bool] = lambda: False
        self.diff: Callable[[list[Any]], str] = lambda rows: ""
        self.editor = Editor(history)
        self.said = ""  # the last message of the agent, when nobody is watching
        self.ended = False  # there is nobody at the keyboard any more
        self._answers: queue.Queue[str] | None = None
        self._lock = threading.RLock()
        self._partial = ""  # the line the agent is writing
        self._fence = False
        self._below = 0  # rows between the top of the area and the cursor
        self._shown = False
        self._doing, self._since, self._busy = "starting", time.monotonic(), False
        self._saved: Any = None
        if self.tty:
            threading.Thread(target=self._tick, daemon=True).start()

    def paint(self, text: str, style: str) -> str:
        return f"\x1b[{STYLES[style]}m{text}\x1b[0m" if self.color else text

    # -- the keyboard ------------------------------------------------------------------------------

    def open(self) -> None:
        """Take over the keyboard from the terminal, which would echo keys into whatever is being printed."""
        import termios

        fd = sys.stdin.fileno()
        self._saved = self._saved or termios.tcgetattr(fd)
        mode = termios.tcgetattr(fd)
        mode[0] &= ~(termios.ICRNL | termios.IXON | termios.INLCR)
        mode[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
        early = b""  # typed while bowline was starting. The terminal still made a line break of each Enter then
        while select.select([fd], [], [], 0)[0] and (data := os.read(fd, 65536)):
            early += data
        self.out.write("\x1b[?2004h")
        for kind, text in self.editor.feed(early.replace(b"\n", b"\r")):
            self._typed(kind, text)
        threading.Thread(target=self._read, daemon=True).start()
        signal.signal(signal.SIGTSTP, self._suspend)
        self._draw()

    def close(self) -> None:
        with self._lock:
            if self._saved is None:
                return
            import termios

            self._busy, self._partial = False, ""
            self.out.write(self._erase() + "\x1b[?2004l")
            self.out.flush()
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._saved)
            self._saved = None

    def _suspend(self, signum: int, frame: Any) -> None:
        """Ctrl-Z: give the terminal back, stop, and take it again afterwards."""
        import termios

        fd, ours = sys.stdin.fileno(), termios.tcgetattr(sys.stdin.fileno())
        with self._lock:
            self.out.write(self._erase() + "\x1b[?2004l")
            self.out.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, self._saved)
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTSTP)
            signal.signal(signal.SIGTSTP, self._suspend)
            termios.tcsetattr(fd, termios.TCSADRAIN, ours)
            self.out.write("\x1b[?2004h")
        self._draw()

    def _read(self) -> None:
        fd = sys.stdin.fileno()
        while True:
            try:
                if not select.select([fd], [], [], 0.05 if self.editor.unsettled else 60)[0]:
                    if self.editor.settle():
                        self.events.put(("escape", None))
                    continue
                data = os.read(fd, 65536)
            except (OSError, ValueError):
                data = b""
            if not data:
                break
            with self._lock:
                for kind, text in self.editor.feed(data):
                    self._typed(kind, text)
            self._draw()
        self.ended = True
        self.events.put(("end", None))

    def _typed(self, kind: str, text: str) -> None:
        if kind == "line" and self._answers is not None:
            self._echo(text)
            self._answers.put(text)
        else:
            self.events.put((kind, text))

    def take_draft(self) -> bool:
        """Empty the line. False if it was empty."""
        with self._lock:
            had = bool(self.editor.text)
            self.editor.take()
        self._draw()
        return had

    def _echo(self, text: str) -> None:
        rows = printable(text).split("\n")
        more = [f"  ... {len(rows) - 12} more lines"] if len(rows) > 14 else []
        self._draw("\n".join(self.paint("> " if i == 0 else "  ", "bold") + r for i, r in enumerate(rows[:12] if more else rows)) + "".join(f"\n{m}" for m in more) + "\n")

    def echo(self, text: str) -> None:
        """Show what the user sent, in its place among everything else."""
        with self._lock:
            self._echo(text)

    # -- drawing -----------------------------------------------------------------------------------

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.out.fileno())
        except (OSError, ValueError):
            return 80, 24
        return max(20, size.columns or 80), max(8, size.lines or 24)

    def _erase(self) -> str:
        if not self._shown:
            return ""
        up, self._shown, self._below = f"\x1b[{self._below}A" if self._below else "", False, 0
        return f"\r{up}\x1b[J"

    def _draw(self, text: str = "") -> None:
        """Print `text`, which ends with a line break, for good, and the area below it. In one piece, so that nothing flickers."""
        with self._lock:
            out = self._erase() + text
            if self.tty:
                wide, high = self._size()
                rows = wrap(self._partial, wide - 1)[-max(2, high // 4):] if self._partial else []
                if self._busy:
                    rows.append(self.paint(f"{self._doing}  {time.monotonic() - self._since:.0f} s"[: wide - 1], "dim"))
                at = (len(rows) - 1, columns(rows[-1])) if rows else (0, 0)
                if self._saved is not None:
                    typed, before = wrap(self.editor.text, wide - 3), wrap(self.editor.text[: self.editor.at], wide - 3)
                    room, row = max(3, high // 3), len(before) - 1
                    first = max(0, min(row - room // 2, len(typed) - room))
                    at = (len(rows) + row - first, 2 + columns(before[-1]))
                    mark = "? " if self._answers is not None else "> "
                    rows += [self.paint(mark if i == 0 else "… " if i == first else "  ", "bold") + r for i, r in enumerate(typed) if first <= i < first + room]
                if rows:
                    up = len(rows) - 1 - at[0]
                    out += "\n".join(rows) + (f"\x1b[{up}A" if up else "") + "\r" + (f"\x1b[{at[1]}C" if at[1] else "")
                    self._shown, self._below = True, at[0]
                out = f"\x1b[?2026h\x1b[?25l{out}\x1b[?25h\x1b[?2026l"
            self.out.write(out)
            self.out.flush()

    def line(self, text: str = "") -> None:
        with self._lock:
            self._finish()
            self._draw(text + "\n")

    def _finish(self) -> None:
        """The line being written is over, whatever comes next."""
        if self._partial:
            text, self._partial = self._partial, ""
            self._draw(self._styled(text) + "\n")

    def _styled(self, line: str) -> str:
        """As much of Markdown as a line can show by itself."""
        if line.lstrip().startswith("```"):
            self._fence = not self._fence
        elif self.color and not self._fence:
            if re.match(r"#{1,6} ", line):
                return self.paint(line, "bold")
            return re.sub(r"\*\*(\S(?:[^*]*\S)?)\*\*", lambda m: self.paint(m.group(1), "bold"), line)
        return line

    def _tick(self) -> None:
        while True:
            time.sleep(0.5)
            if self._busy and time.monotonic() - self._since > 1:
                self._draw()

    def busy(self, on: bool, doing: str = "") -> None:
        with self._lock:
            self._busy, self._since, self._doing = on, time.monotonic(), doing or self._doing
            self._finish()
        self._draw()

    # -- what the session tells us -----------------------------------------------------------------

    def live(self, kind: str, text: str) -> None:
        if kind == "checking":
            self._doing, self._since = f"checking: {one_line(text, 80)}", time.monotonic()
        elif kind != "alive" and self.attended:
            safe = printable(text).replace("\ufffd", "")
            with self._lock:
                *done, self._partial = (self._partial + safe).split("\n")
                self._since = time.monotonic()
                self._draw("".join((self.paint(x, "dim") if kind == "note" else self._styled(x)) + "\n" for x in done))

    def event(self, e: Event) -> None:
        self._since = time.monotonic()
        if e.kind == "model.asked":
            self._doing = {"work": "thinking", "summary": "writing down what matters before a fresh context", "review": "reviewing"}.get(e["purpose"], "thinking")
        elif e.kind == "call.started":
            self._doing = f"running: {one_line(e['title'], 100)}"
        elif e.kind == "model.replied" and e["purpose"] == "work" and not self.attended:
            if self.said:
                self.line(self.paint(f"  before that it said: {one_line(self.said, 200)}", "dim"))  # it was not the last one; the log has all of it
            self.said = printable("\n".join(b["text"] for b in e["content"] if b["type"] == "text")).strip()
            if self.said and any(b["type"] == "tool_use" for b in e["content"]):  # so it is not the last one
                self.line(self.said)
                self.said = ""
        elif e.kind == "model.replied":
            with self._lock:
                self._finish()
        if e.kind == "human.said" and e["how"] == "from another terminal":
            self.line(f"> {printable(e['text'])}" + self.paint("  (from another terminal)", "dim"))
        if e.kind in ("human.said", "verdict") or (e.kind in ("need.asked", "question.asked", "need.answered", "question.answered") and self.attended):
            return  # shown where they are typed, or in the report
        if text := report.row(e):
            self.line("  " + self.paint(text, "bad" if text[0] in "✗!" else "dim"))
            if self.attended and e.kind == "call.finished" and e.data.get("rows"):
                self._change(e.data["rows"])

    def _change(self, rows: list[Any], room: int = 14) -> None:
        """What a step changed, if it is little enough to read in passing."""
        lines = [x for x in self.diff(rows).split("\n") if x and not x.startswith(("diff ", "index ", "--- ", "+++ ", "new file", "deleted file", "old mode", "new mode", "similarity", "rename "))] if len(rows) <= 3 else []
        for x in lines[:room]:
            self.line("    " + self.paint(one_line(x, 160) if x.strip() else x, "added" if x[0] == "+" else "removed" if x[0] == "-" else "dim"))
        if len(lines) > room:
            self.line(self.paint(f"    ... {len(lines) - room} more lines; /diff shows all of it", "dim"))

    # -- questions ---------------------------------------------------------------------------------

    def _answer(self, *question: str) -> str | None:
        """Show this and return the next line typed. None if there is nobody left to type, or if the user stops everything. The
        question appears together with the place for the answer: one typed in between would go to the agent as a message."""
        answers: queue.Queue[str] = queue.Queue()
        with self._lock:
            for text in question:
                self.line(text)
            draft, self._answers = (self.editor.text, self.editor.at), answers
            self.editor.text, self.editor.at = "", 0
            was, self._busy = self._busy, False
            self._draw()
        try:
            while not self.ended and not self.stopped():
                try:
                    return answers.get(timeout=0.1)
                except queue.Empty:
                    continue
            return None
        finally:
            with self._lock:
                self._answers, self._busy, self._since = None, was, time.monotonic()
                self.editor.text, self.editor.at = draft
            self._draw()

    def approve(self, need: Need, title: str) -> tuple[str, str, str]:
        ask = ["", self.paint(f"Do you agree to {one_line(policy.in_words(need.kind, need.what), 400)}?", "warn")]
        if title and need.kind != "limit":
            ask.append(f"  for:      {one_line(title, 1000)}")
        ask.append(f"  consider: {one_line(need.why, 400)}")
        shown = need.show.split("\n") if need.show else []
        if need.kind == "talk":  # it is nowhere else to be seen
            ask += [self.paint(f"  | {text}", "dim") for text in shown]
        else:
            ask += [self.paint(f"  | {one_line(text, 400)}", "dim") for text in shown[:100]]
            if len(shown) > 100 or any(len(text) > 400 for text in shown):
                ask.append(self.paint("  | This is not all of it. To see the rest, answer n and type /held", "warn"))
        session, always = need.kind not in ONCE_ONLY, need.kind in LASTING
        ask.append(self.paint("  y = yes, this once" + ("   s = yes, for this session" if session else "") + ("   p = yes, always in this project" if always else "") + "   n = no (you can add why)", "dim"))
        while (answer := self._answer(*ask)) is not None:
            first, _, rest = answer.strip().partition(" ")
            match first.lower():
                case "y" | "yes" if not rest:
                    return "yes", "once", ""
                case "s" if not rest and session:
                    return "yes", "session", ""
                case "p" if not rest and always:
                    return "yes", "project", ""
                case "n" | "no":
                    return "no", "once", rest
            ask = [self.paint("  That is not an answer to this question. Type y, " + ("s, " if session else "") + ("p " if always else "") + "or n.", "dim")]
        return "no", "once", ""

    def confirm(self, text: str) -> bool:
        ask = [self.paint(text, "warn"), self.paint("  y = yes   n = no", "dim")]
        while (answer := self._answer(*ask)) is not None:
            if answer.strip().lower() in ("y", "yes", "n", "no"):
                return answer.strip().lower() in ("y", "yes")
            ask = [self.paint("  Type y or n.", "dim")]
        return False

    def question(self, text: str, options: list[str], default: str | None) -> str | None:
        ask = ["", self.paint("The agent asks", "warn"), *(f"  {part}" for part in printable(text).split("\n"))]
        ask += [f"  {i}. {one_line(option, 300)}" for i, option in enumerate(options, 1)]
        if default:
            ask.append(self.paint(f"  Enter alone means: {one_line(default, 300)}", "dim"))
        while (answer := self._answer(*ask)) is not None:
            if answer.strip().isdigit() and 0 < int(answer) <= len(options):
                return options[int(answer) - 1]
            if answer.strip() or default:
                return answer.strip() or default
            ask = [self.paint("  Type an answer" + (", or the number of an option" if options else "") + ".", "dim")]
        return None


class Lines:
    """Events as JSON lines on standard output, for programs. Any other interface can be built on this or on the log."""

    attended = False

    def event(self, e: Event) -> None:
        print(json.dumps({"n": e.n, "t": e.t, "by": e.by, "kind": e.kind, "data": e.data}), flush=True)

    def live(self, kind: str, text: str) -> None: ...

    def approve(self, need: Need, title: str) -> tuple[str, str, str]:
        raise AssertionError("nobody to ask")

    def question(self, text: str, options: list[str], default: str | None) -> str | None:
        raise AssertionError("nobody to ask")
