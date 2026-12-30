"""Between a command and the project: what it wrote is looked at, decided on, and carried over.

Decisions are made on the change itself. For a file that other programs run by themselves, the question shows the new
content, and that very content is what is written if the answer is yes. A change that is not agreed to does not happen; it
is held, so the user can still accept it later.

Everything that changes the project, a command, an edit, an undo or an accepted change, goes through `carry_over` here. The
whole plan is in the log before its first step. The event that reports the result names that record; if none does, bowline
was closed in between, and whoever opens the session next finishes the plan as it was written.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import gitcode
from .config import state_dir
from .files import QUIET
from .policy import Need
from .tools import one_line, printable, some
from .versions import FOLDER, LINK, Change, Done, Plan, Want, trees_for

if TYPE_CHECKING:
    from .sandbox import Layer
    from .session import Session


def land(s: Session, layer: Layer, since: int, title: str, **who: Any) -> tuple[dict[str, Any], list[str]]:
    """Returns facts for the log and sentences for the model."""
    try:
        plan = s.files.plan(layer.upper, since)
        facts: list[str] = []
        held = decide(s, plan, title, facts)
        rest = {"held": held} if held else {}
        if plan.empty:
            return rest, facts
        dependencies = [path for path, _, _ in plan.built if path.rsplit("/", 1)[-1] not in QUIET]
        if plan.wants or plan.repos or dependencies:
            s.before_first_change(dependencies=bool(dependencies))
        done = carry_over(s, plan, **who)
        return {**record_of(s, done), **rest}, [*describe(done, plan.odd), *left_out(s, done), *facts]
    finally:
        s.files.drop()


def carry_over(s: Session, plan: Plan, **who: Any) -> Done:
    """The only way anything gets into the project."""
    s.files.arrive(plan)
    done = Done(plan=s.record("harness", "files.applying", **plan.record(), **who).n)
    try:
        s.files.carry_over(plan, done)
    except Exception as err:
        if not s.forgiving:
            raise
        done.trouble["(the rest)"] = f"error inside bowline: {err!r}"  # what has been done is recorded all the same
    return done


def finish(s: Session, applying: dict[str, Any]) -> tuple[Done, list[str]]:
    """bowline was closed while it carried something over: do what is left of it."""
    done = Done(plan=applying["n"])
    s.files.carry_over(Plan.of(applying), done)
    return done, [*describe(done, []), *left_out(s, done)]


def record_of(s: Session, done: Done) -> dict[str, Any]:
    out: dict[str, Any] = {"tree": s.files.tree, "rows": [c.row() for c in done.changes], "applied": done.plan}
    for name in ("kept_back", "unwritten"):
        if changes := getattr(done, name):
            out[name] = [c.row() for c in changes]
    for name in ("folders", "ignored", "merged", "dropped", "built", "trouble"):
        if value := getattr(done, name):
            out[name] = value
    return out


# -- deciding ----------------------------------------------------------------------------------------


def decide(s: Session, plan: Plan, title: str, facts: list[str]) -> list[str]:
    """Take out of the plan what may not happen. Returns the paths that are held."""
    ours = os.path.realpath(state_dir())
    if away := [w for w in plan.wants if w.after and w.after.mode == LINK and gitcode.leads_into(ours, s.workspace / w.path, content(s, w, link=True))]:
        plan.wants = [w for w in plan.wants if w not in away]
        facts.append(f"Left out: {some([w.path for w in away])}. It leads into bowline's own folder.")
    held: list[Want] = []
    if own := [w for w in plan.wants if s.protected(w.path)]:
        hold(plan, own, held)
        facts.append(f"Not changed: {some([w.path for w in own])}. The user's settings protect it.")
    auto = acting(s, plan.wants)
    if auto and (refusal := s.grant([need_for(s, auto)], title)):
        hold(plan, auto, held)
        facts.append(f"Not changed: {some([w.path for w in auto])}. Other programs run or obey such files by themselves, outside the sandbox. {refusal} "
                     "The rest of this command's changes were made. The content is kept, and the user can still accept it.")
    if plan.lose:
        names = some([w.path for w in plan.lose])
        need = Need("lose", names, "it is too large to keep a copy of, so this cannot be undone")
        if refusal := s.grant([need], title):
            facts.append(f"Not changed: {names}. It is too large to keep a copy of. {refusal}")
        else:
            for w in plan.lose:
                w.lose = True
            plan.wants += plan.lose
        plan.lose = []
    if held:
        s.record("harness", "change.held", rows=[Change(w.path, w.before, w.after).row() for w in held])
        prune(s, plan)
    return [w.path for w in held]


def acting(s: Session, wants: list[Want]) -> list[Want]:
    """The files that other programs run or obey by themselves, except those the user has agreed to."""
    risky = gitcode.risky(wants, s.files.disk, lambda w: content(s, w))
    return [w for w in wants if w.after and f"autorun:{w.path}" not in s.state.granted and (w.path in risky or s.runs_by_itself(w.path))]


def leave_out(s: Session, left: dict[str, bytes]) -> str:
    """What was in it stays in the store, in case it was the user's."""
    s.record("harness", "git.tamed", rows=[[name, s.files.store.put(data)] for name, data in left.items()])
    return f"Left out: {some(list(left))}. Git runs or obeys this by itself, outside the sandbox, so it cannot be set from here."


def left_out(s: Session, done: Done) -> list[str]:
    return [leave_out(s, done.left_out)] if done.left_out else []


def keep_built(s: Session, layer: Layer, since: int) -> None:
    """After one of our own checks. Only what a tool can make again, so it needs no record."""
    left_out(s, s.files.carry_built(layer.upper, since))


def need_for(s: Session, wants: list[Want], why: str = "") -> Need:
    shown = [preview(s, w) for w in wants[:4]]
    if len(wants) > 4:
        shown.append(f"... and {len(wants) - 4} more files whose content is not shown here: {some([w.path for w in wants[4:]], 12)}. If you say no, `bowline held` shows all of it.")
    return Need("autorun", some([w.path for w in wants], 8), why or "other programs run or obey such files by themselves, outside the sandbox and as you", "\n".join(shown), tuple(w.path for w in wants))


def preview(s: Session, w: Want) -> str:
    before, after = trees_for(s.files.store, [Change(w.path, w.before if w.before and w.before.stored else None, w.after)])
    lines = printable(s.files.store.diff(before, after)).rstrip("\n").split("\n")
    body = lines[next((i for i, x in enumerate(lines) if x.startswith("@@")), 0):] or ["(empty)"]
    return "\n".join([w.path, *(one_line(x, 200) for x in body[:30]), *([f"... {len(body) - 30} more lines"] if len(body) > 30 else [])])


def content(s: Session, w: Want, *, link: bool = False) -> bytes:
    return s.files.store.get(w.after.id) if w.after and w.after.stored and w.after.mode != FOLDER and (link or w.after.mode != LINK) else b""


def hold(plan: Plan, wants: list[Want], held: list[Want]) -> None:
    gone = {id(w) for w in wants}
    plan.wants = [w for w in plan.wants if id(w) not in gone]
    held += [w for w in wants if w.after is None or w.after.stored]


def prune(s: Session, plan: Plan) -> None:
    """Do not make folders that were only meant for files which are held."""
    needed = {p for path in (*(w.path for w in plan.wants), *(b for b, _, _ in plan.built), *(r for r, _, _ in plan.repos)) for p in parents(path)}
    plan.folders = [(p, old, new) for p, old, new in plan.folders if old is not None or p in needed]


def parents(path: str) -> Iterable[str]:
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


# -- telling -----------------------------------------------------------------------------------------


def describe(done: Done, odd: list[str]) -> list[str]:
    """What happened to the files, in one or two sentences the model can rely on."""
    out = []
    kinds: dict[str, list[str]] = {"changed": [], "new": [], "deleted": []}
    for c in done.changes:
        note = " (ignored by git)" if c.path in done.ignored else " (as a whole)" if (c.before or c.after) and (c.after or c.before).mode == FOLDER else ""  # type: ignore[union-attr]
        kinds["new" if c.before is None else "deleted" if c.after is None else "changed"].append(c.path + note)
    if done.changes:
        out.append("Files " + "; ".join(f"{k}: {some(v, 10)}" for k, v in kinds.items() if v) + ".")
    if modes := [f"{p} to {new:o}" for p, old, new in done.folders if old is not None and new is not None]:
        out.append(f"Folder permissions changed: {some(modes)}.")
    if done.built:
        out.append("Build output and dependencies, which undo does not cover: " + ", ".join(f"{p} ({n} files)" if n else f"{p} (removed)" for p, n in list(done.built.items())[:6]) + ".")
    if done.merged:
        out.append(f"Changed by someone else at the same time, and merged: {some(done.merged)}. Read it again before you rely on its content.")
    if done.kept_back:
        out.append(f"Not changed, because it has been changed in the meantime: {some([c.path for c in done.kept_back])}. Read it and do that part again.")
    if done.trouble:
        out.append(f"Could not be written: {in_words(done)}. That is not in the project." + (f" What was to be in {some([c.path for c in done.unwritten])} is kept, and the user can have it written later with `bowline accept`." if done.unwritten else ""))
    if done.dropped:
        out.append(f"Build output not kept, because something else wrote to {some(done.dropped)} at the same time.")
    if odd:
        out.append(f"Not kept, because only files, folders and links are: {some(odd)}.")
    return out


def in_words(done: Done) -> str:
    return some([f"{p} ({why})" for p, why in done.trouble.items()])


# -- where commands work on the project itself -------------------------------------------------------


def land_live(s: Session, title: str, guard: gitcode.Guard | None) -> tuple[dict[str, Any], list[str]]:
    """No layers here: the command has already changed the project. Find out what, and put back what may not be."""
    facts: list[str] = []
    changes, held = check_live(s, s.files.look(ignored=True), title, [guard], facts)
    ignored = sorted(c.path for c in changes if c.path in s.files.extra)
    out: dict[str, Any] = {"tree": s.files.tree, "rows": [c.row() for c in changes], "ignored": ignored, "sure": False}
    return {**out, **({"held": held} if held else {})}, [*describe(Done(changes=changes, ignored=ignored), []), *facts]


def check_live(s: Session, changes: list[Change], title: str, guards: list[gitcode.Guard | None], facts: list[str]) -> tuple[list[Change], list[str]]:
    """Take away new files that run by themselves, unless a person agrees. What was there before the command could not be
    changed by it, because it was mounted read-only, so if that is different now, somebody else did it and it stays. The same
    goes for a command without a sandbox: it could have done all of that directly, and there is nothing left to protect."""
    if None in guards:
        return changes, []
    wants = [Want(c.path, c.before, None, c.before, c.after) for c in changes if c.after and not all(g and g.covers(s.workspace / c.path) for g in guards)]
    auto = acting(s, wants)
    auto += [w for w in wants if s.protected(w.path) and w not in auto and f"autorun:{w.path}" not in s.state.granted]
    if not auto:
        return changes, []
    refusal = s.grant([need_for(s, auto, "it appeared while this ran, made by it or by you, and other programs run or obey such files by themselves, outside the sandbox")], title)
    if not refusal:
        return changes, []
    names = [w.path for w in auto]
    gone = [Change(w.path, w.before, w.after) for w in auto]
    s.record("harness", "change.held", rows=[c.row() for c in gone])
    done = carry_over(s, s.files.undo(gone), back=names)
    s.record("harness", "files.put_back", applied=done.plan, paths=names)
    facts.append(f"Taken out again: {some(names)}. Other programs run or obey such files by themselves, outside the sandbox. {refusal} The content is kept, and the user can still accept it.")
    return [c for c in changes if c.path not in names], names


def put_back(s: Session, guard: gitcode.Guard | None) -> list[str]:
    """After a command that wrote to the project itself, or to git's folder with the user's agreement."""
    left = guard.put_back() if guard else {}
    return [leave_out(s, left)] if left else []


def acting_places(s: Session) -> Iterable[Path]:
    """Files that other programs run by themselves, or the whole folder where everything in it is of that kind."""
    for path in (*s.files.known, *s.files.extra):
        if s.runs_by_itself(path) and f"autorun:{path}" not in s.state.granted:
            yield s.workspace / next((p for p in reversed([*parents(path)]) if s.runs_by_itself(f"{p}/x")), path)
