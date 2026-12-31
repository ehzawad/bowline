"""Looking back at a session: the same views for the command line and for commands typed in a conversation."""

from __future__ import annotations

import difflib
import re
import time
from pathlib import Path
from typing import Any

from . import report
from .landing import in_words
from .log import Event, Log
from .session import Session
from .state import State
from .store import Store
from .tools import one_line, printable, shorten, some
from .versions import Change, Done, trees_for

COMMANDS = ("diff", "undo", "held", "accept", "output", "log", "show", "cost", "help", "exit", "quit")


def command(text: str) -> tuple[str, list[str]] | None:
    """`/undo 9`, and `bowline undo 9` too, because that is what the reports for the shell say. A path is not a command."""
    if m := re.fullmatch(r"\s*/([a-z]+)((?:[ \t]+[^\n]*)?)\s*", text):
        return m.group(1), m.group(2).split()
    if (m := re.fullmatch(r"\s*bowline ([a-z]+)((?:[ \t]+[^\n]*)?)\s*", text)) and m.group(1) in COMMANDS:
        return m.group(1), m.group(2).split()
    return ("exit", []) if text.strip() in ("exit", "quit") else None


def result(st: State, store: Store, paint: report.Paint = report.plain, *, inside: bool = False) -> str:
    v = st.verdict
    return report.render(st, store.diff(v["before"], v["after"]) if v else "", paint, inside=inside)


def diff(store: Store, changes: list[Change], paths: list[str] | None = None) -> str:
    wanted = [c for c in changes if not paths or any(c.path == p or c.path.startswith(p.rstrip("/") + "/") for p in paths)]
    return store.diff(*trees_for(store, wanted))


def coloured(text: str, paint: report.Paint) -> str:
    style = {"+": "added", "-": "removed", "@": "dim", "d": "bold"}
    return "\n".join(paint(x, style[x[0]]) if x and x[0] in style else x for x in printable(text).split("\n"))


def output(folder: Path, name: str) -> Path:
    path = folder / f"{name.removesuffix('.txt')}.txt"
    if "/" in name or not path.is_file():
        near = difflib.get_close_matches(name, [p.stem for p in folder.glob("*.txt")], 3, 0.3)
        raise FileNotFoundError(f"there is no output {name!r} in this session" + (f"; there is {some(near)}" if near else ""))
    return path


def look(name: str, args: list[str], st: State, store: Store, outputs: Path, paint: report.Paint) -> str:
    """One of the commands that only look."""
    match name:
        case "diff":
            whole = args[:1] == ["all"]
            return coloured(diff(store, st.changed(whole_session=whole), args[1:] if whole else args), paint).rstrip("\n") or "no changes"
        case "held":
            return coloured(diff(store, list(st.held.values())), paint).rstrip("\n") or "nothing is waiting for you"
        case "show":
            return result(st, store, paint, inside=True)
        case "cost":
            return report.spending(st)
        case "log":
            return "\n".join(rows(Log(outputs.parent.parent, writer=False).events())[-60:])
        case "output":
            try:
                return shorten(printable(output(outputs, args[0]).read_text(errors="replace")), 20_000, str(outputs / args[0])) if args else f"say which, for example /output {next(iter(sorted((p.stem for p in outputs.glob('*.txt')), reverse=True)), 'check-1')}"
            except FileNotFoundError as err:
                return str(err)
    raise AssertionError(name)


def rows(events: Any) -> list[str]:
    return [line for e in events if (line := row(e))]


def row(e: Event) -> str | None:
    text = report.row(e)
    if e.kind in ("message.arrived", "message.sent"):
        text = f"{'< from' if e.kind == 'message.arrived' else '> to'} session {e.data['name']}: {printable(e.data['text'])}"
    if e.kind == "model.replied" and e.data["purpose"] == "work":  # on the screen this is there already
        said = one_line("\n".join(b["text"] for b in e.data["content"] if b["type"] == "text").strip(), 1000)
        text = "\n".join(filter(None, [f"agent: {said}" if said else "", text]))
    return f"{e.n:5}  {time.strftime('%H:%M:%S', time.localtime(e.t))}  " + text.replace("\n", "\n                 ") if text else None


def unsure(st: State, step: int | None) -> str:
    """A question before undo, where commands worked on the project itself."""
    steps = [x for x in st.steps if x.n == step] if step is not None else st.undoable()
    paths = sorted({c.path for x in steps if not x.sure for c in x.changes})
    return f"These files changed while commands ran directly on the project, so some of this may be your own work: {some(paths, 20)}. Take them back?" if paths else ""


def undone(done: Done, git: list[str]) -> str:
    out = []
    if done.changes:
        out.append("Taken back: " + some(sorted({c.path for c in done.changes}), 20))
    if done.merged:
        out.append("Edited since, and merged so that your edits stay: " + some(sorted(set(done.merged)), 20))
    if lost := sorted({c.path for c in done.kept_back if c.after and not c.after.stored}):
        out.append("Cannot be brought back, because they were too large to be kept: " + some(lost, 20))
    if left := sorted({c.path for c in done.kept_back if c.path not in lost}):
        out.append("Left as they are, because they were changed again in the same places: " + some(left, 20))
    if done.trouble:
        out.append("Could not be put back: " + in_words(done))
    if git:
        out.append("Git is not covered: " + "; ".join(git))
    return "\n".join(out) or "There is nothing to take back."


def accepted(s: Session, paths: list[str]) -> str:
    if unknown := [p for p in paths if p not in s.state.held]:
        return f"not waiting for you: {some(unknown)}"
    if not s.state.held:
        return "nothing is waiting for you"
    done = s.accept(paths)
    out = ["Carried over: " + some([c.path for c in done.changes], 20)] if done.changes else []
    out += ["Left alone, because it was changed since: " + some([c.path for c in done.kept_back], 20)] if done.kept_back else []
    out += ["Could not be written: " + in_words(done)] if done.trouble else []
    return "\n".join(out)


def headline(st: State) -> str:
    """For the list of sessions: the last result that was about a change, because "thanks" is not the point of a session."""
    if not st.results:
        return "unfinished"
    word, taken_back = next(((w, t) for w, t in reversed(st.results) if w not in ("unchanged", "answered")), st.results[-1])
    return "taken back" if taken_back else report.HEAD[word].lower()


def begun(st: State, limit: int = 70) -> str:
    return one_line(st.human[0][1] if st.human else f"a message from session {st.messages[0]['name']}: {st.messages[0]['text']}" if st.messages else "(no request)", limit)
