"""Finding out what is true when the model says it is done, and saying it once.

The model's account and bowline's measurements are kept apart from start to end. If a check fails because of the change, the
model is told once per version of the files. If it then changes nothing, that is its answer: sending it back again would only
teach it to make the check pass by other means.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from . import checks, measure, peers, prompt, report
from .checks import Finding
from .tools import some
from .versions import FOLDER, trees_for

if TYPE_CHECKING:
    from .session import Session


def settled(s: Session, said: str) -> bool:
    """Nobody is watching, and the model has stopped. False means it was sent back with something new to read."""
    waiting = [i for i, p in s.processes.items() if p.layer and not p.throw_away]
    if waiting and note(s, f"wait {waiting}", f"{some(waiting)} is still running, and what it writes is not in the project yet. Wait for it with process, or stop it."):
        return False
    stopped = [f"{i} ({p.title})" for i, p in s.processes.items()]
    if alive := [p.title for p in s.processes.values() if p.running.alive]:
        s.notice(f"Stopped at the end, because nobody was watching: {some(alive)}")
    s.stop_processes()  # they would end with bowline anyway, and may still change files
    changes, worked = s.changes(), s.worked()
    closing = prompt.closing(said)
    if worked and closing is None and note(s, "closing", prompt.CLOSING):
        return False
    findings = measure.measure(s, changes) if worked else []
    if s.stop.is_set():
        record(s, "interrupted", "you stopped the checks", findings, said)
        return True
    bad, key = to_fix(findings), f"failed {s.files.tree}"
    told = key in s.told
    if bad and s.rounds < s.config.fix_rounds and note(s, key, what_failed(findings, stopped)):
        s.rounds += 1
        return False
    objections = review(s) if s.config.review and changes and not bad else None
    if objections and note(s, "review", objections):
        return False
    conclude(s, said, findings, told=bool(bad) and told)
    return True


def to_fix(findings: list[Finding]) -> list[Finding]:
    """What the agent should hear about: failures that are its own or may be."""
    return [f for f in findings if (f.outcome != "passed" and f.since in ("new", "unknown")) or f.shaky == "new"]


def note(s: Session, key: str, text: str) -> bool:
    """Tell the model something once. False if it has been told."""
    if key in s.told or s._over_limit() is not None:
        return False
    s.told.add(key)
    s.record("harness", "harness.noted", text=text, sent_back=True)
    return True


def review(s: Session) -> str | None:
    if s.state.review is not None:
        return None
    from .review import review as ask_reviewer

    return ask_reviewer(s)


def conclude(s: Session, said: str, findings: list[Finding], *, told: bool = False) -> None:
    closing = prompt.closing(said) or {}
    admitted = [f"Not done: {x}" for x in closing.get("not_done", ())] + [f"Shortcut: {x}" for x in closing.get("shortcuts", ())]
    elsewhere = s.elsewhere()
    if s.readonly:
        word, why = "answered", "; ".join(elsewhere)
    else:
        word, why = checks.verdict(s.worked(), findings, admitted=admitted, told=told, elsewhere=elsewhere, looked=s.where_looked())
    if word in ("unchanged", "elsewhere") and (bad := [r for c in s.state.checks if (r := s.state.run_on(c, s.files.tree)) and r.outcome == "failed"]):
        why = "; ".join([*elsewhere, *(f"{checks.quoted(r.command)}: {r.why}" for r in bad)])
    if peers.waiting(s) and not s.ui.attended:
        s.notice("A message from another session came too late for this run. The agent gets it when you go on with this session.")
    if s.state.open_questions and word != "failing":
        q = s.state.open_questions[0]["text"]
        word, why = "blocked", f"it asks: {q}" + (f"  So far: {why}" if why else "")
    record(s, word, why, findings, said, elsewhere)


def measured(s: Session, said: str) -> dict[str, Any]:
    """Someone is watching and has already seen the answer. Measure, and leave it to them what to do about a failure."""
    findings = measure.measure(s, s.changes()) if s.worked() else []
    if s.stop.is_set():
        return {}
    conclude(s, said, findings, told=f"failed {s.files.tree}" in s.told)
    return s.state.verdict or {}


def send_back(s: Session) -> bool:
    """The user wants the agent to deal with what failed. False if nothing did."""
    findings = [Finding(**f) for f in (s.state.verdict or {}).get("findings", ())]
    old = [f for f in findings if f.outcome == "failed" and f.since == "old"]
    if to_fix(findings):
        text = what_failed(findings, [])
        s.told.add(f"failed {s.files.tree}")
    elif old:
        text = "\n".join(["This is an automatic message, sent because the user pressed Enter: they want you to repair a check that fails without your change too.",
                          *(f"{checks.quoted(f.command)}: {f.why}. Failing: {names(f.still) or 'not known by name'}. Full output: /run/bowline/out/{f.out}.txt" for f in old)])
    else:
        return False
    s.rounds += 1
    s.record("harness", "harness.noted", text=text, sent_back=True)
    return True


def finish(s: Session, word: str, why: str) -> dict[str, Any]:
    """The run ended some other way. What is on disk still gets measured, because it is what the user has."""
    findings: list[Finding] = []
    if word in ("capped", "error") and s.changes() and not s.stop.is_set() and not s.ui.attended:
        s.stop_processes()
        findings = measure.measure(s, s.changes())
        state, detail = checks.verdict(True, findings)
        why += f". The files as they are now: {report.HEAD[state]}. {detail}"
    record(s, word, why, findings, "", s.elsewhere())
    return s.state.verdict or {}


def record(s: Session, word: str, why: str, findings: list[Finding], said: str, elsewhere: Sequence[str] = ()) -> None:
    changes = s.state.changed()
    ignored = s.state.ignored()
    before, after = trees_for(s.files.store, changes)
    rows = [{**asdict(line), "ignored": line.path in ignored} for line in s.files.store.lines(before, after)[:2000]]
    rows += [{"status": "D" if c.after is None else "A", "path": c.path + "/", "added": None, "removed": None, "ignored": True} for c in changes if (c.before or c.after).mode == FOLDER]  # type: ignore[union-attr]
    exit_ = checks.EXIT[word]
    if word in checks.WEAK.get(s.config.require, ()):
        exit_ = 3
    s.record("harness", "verdict", word=word, why=why, exit=exit_, tree=s.files.tree, base=s.state.base, before=before, after=after, changed=rows, moved=moved(s, before, after), built=s.state.built(),
             others=[c.path for c in s.state.others()], either=[c.path for c in s.state.either()], elsewhere=list(elsewhere), findings=[asdict(f) for f in findings], closing=prompt.closing(said), confined=s.confined)


def moved(s: Session, before: str, after: str) -> dict[str, str]:
    """New files that are, mostly, a file that is gone: where each was."""
    raw = [os.fsdecode(x) for x in s.files.store.git("diff-tree", "-r", "-z", "-M50%", "--diff-filter=R", "--name-status", before, after).split(b"\0")]
    return {raw[i + 2]: raw[i + 1] for i in range(0, len(raw) - 2, 3)}


def names(tests: Sequence[str]) -> str:
    return some([measure.quoted(n) for n in tests], 20) if tests else ""


def what_failed(findings: list[Finding], stopped: list[str]) -> str:
    """Names the failing tests: in one study that repaired 47% of misses in one round, a bare "it failed" 30%. What the tests
    printed is not repeated here, because it would then speak with bowline's authority; the model can read the file."""
    out = ["This is an automatic message; the user has not written anything. On your final files:"]
    for f in to_fix(findings):
        out.append(f"{checks.quoted(f.command)}: {f.why}. Full output: /run/bowline/out/{f.out}.txt")
        if f.shaky == "new":
            out.append(f"It failed once and passed when repeated: {names(f.flaky)}. {' '.join(f.notes)}")
        elif f.since == "new":
            out.append(f"Not so without your change: {names(f.failing)}" if f.failing else f"Without your change: {f.without_why}. {' '.join(f.notes)}".strip())
        elif f.hidden:
            out.append(f"These did not run without your change, and fail now: {names(f.hidden)}")
        else:
            out.append((f"Failing: {names(f.still)}. " if f.still else "") + "Whether that is so without your change is not known" + (f": {f.without_why}." if f.without_why else "."))
        if f.still and f.since == "new":
            out.append(f"These fail without your change too: {names(f.still)}")
    out.append("Checks run with an empty /tmp and home folder and without your background processes, because the user's machine does not have what you put there."
               + (f" Stopped before they ran: {some(stopped)}." if stopped else ""))
    out.append("Fix what your change broke. If a check contradicts the request, is wrong, or cannot work in this sandbox, change nothing and say which and why; you will not be "
               "asked again. Then write your whole last message again, because the user sees only the newest one.")
    return "\n".join(out)
