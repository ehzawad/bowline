"""Starting over without forgetting.

When a conversation gets too long, or the provider rejects it, the harness opens a new epoch: a fresh conversation built from
the log. Kept in this order, each under the name of who said it:

  user       every message the user wrote, word for word
  system     facts from the harness: changed files, checks, what was refused, what is running
  assistant  the model's own notes, old ones as they were (a summary is never summarised again)
  user       results the model had asked for and not yet seen

The model's notes are never put in the user's mouth. In one study, summaries inserted as user messages let text from a
document pass as the user's instruction in 91% of cases.

Nothing here depends on a model call succeeding. If the notes cannot be written, for instance because the context is
already over the limit, the epoch opens without them. The whole history stays readable at /run/bowline/history.md.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from . import prompt
from .context import FROM_HARNESS, NO_USER_MESSAGE, text_of
from .models import Cancelled, Message, NotAllowed, Rejected, Unavailable
from .tools import one_line, shorten, some
from .versions import trees_for

if TYPE_CHECKING:
    from .session import Session

HUMAN_BUDGET = 60_000  # characters of user messages repeated in full; beyond it, long ones in the middle are shortened


def tokens(value: Any) -> int:
    """A deliberately high estimate, used only to decide whether something fits."""
    return len(json.dumps(value)) // 3


def due(s: Session) -> str | None:
    """Is it time? Judged on the size the provider reported for the main conversation, never on side requests."""
    ctx = s.state.context
    if not ctx.replies:
        return None
    size = s.state.prompt + tokens(ctx.messages()[len(ctx.settled):])
    if size > min(s.config.compact_at, int(s.model.window * 0.85)):
        return f"the conversation reached about {size // 1000}K tokens"
    return None


def open_next(s: Session, reason: str, *, summarise: bool = True) -> None:
    ctx = s.state.context
    system, definitions, _ = prompt.current()
    n = len(s.state.epochs) + 1
    if n == 1:
        _record(s, n, reason, system, definitions, [], None)
        return
    summary = _notes(s) if summarise else None
    unseen = _unseen(ctx.calls, ctx.results)
    write_history(s)
    _record(s, n, reason, system, definitions, opening(s, summary, unseen), summary)


def _record(s: Session, n: int, reason: str, system: str, definitions: list[dict[str, Any]], messages: list[Message], summary: str | None) -> None:
    s.record("harness", "epoch.opened", n=n, reason=reason, system=system, tools=definitions, opening=messages, summary=summary,
             params={"model": s.model.name, "effort": s.config.effort, "system_notes": s.model.system_notes})


def _notes(s: Session) -> str | None:
    try:
        reply = s.aside(prompt.SUMMARY, "summary")
    except (Rejected, Unavailable, NotAllowed, Cancelled):
        return None
    text = text_of(reply.content).strip()
    return text if reply.stop == "end_turn" and text else None


def opening(s: Session, summary: str | None, unseen: str) -> list[Message]:
    notes = [*s.state.summaries, *([summary] if summary else [])]
    out: list[Message] = [{"role": "user", "content": [{"type": "text", "text": t} for t in human_words(s) or [NO_USER_MESSAGE]]}]
    facts = FROM_HARNESS + facts_now(s, bool(notes))
    if s.model.system_notes:
        out.append({"role": "system", "content": [{"type": "text", "text": facts}]})
    else:
        out[0]["content"].append({"type": "text", "text": f"<harness>\n{facts}\n</harness>"})
    said = "\n\n".join(f"My notes, part {i} of {len(notes)}:\n{t}" for i, t in enumerate(notes, 1)) or "I will look at the current state of the files before going on."
    out.append({"role": "assistant", "content": [{"type": "text", "text": said}]})
    out.append({"role": "user", "content": [{"type": "text", "text": NO_USER_MESSAGE + unseen}]})
    return out


def human_words(s: Session) -> list[str]:
    """Everything the user wrote, in order. If it is very long, the first and the newest messages stay whole and others
    are shortened, saying so."""
    texts = [t for _, t in s.state.human]
    over = sum(map(len, texts)) - HUMAN_BUDGET
    for i in sorted(range(1, len(texts) - 1), key=lambda i: -len(texts[i])):
        if over <= 0:
            break
        short = shorten(texts[i], 2000, "/run/bowline/history.md")
        over -= len(texts[i]) - len(short)
        texts[i] = short
    if over > 0:
        texts = [shorten(t, HUMAN_BUDGET // max(len(texts), 1), "/run/bowline/history.md") for t in texts]
    return texts


def facts_now(s: Session, have_notes: bool) -> str:
    st = s.state
    woken = next((m for m in st.messages if m["n"] == st.since), None)
    lines = ["This conversation continues in a fresh context. The user's messages above are complete and in order; " + (
        f"what they wrote before the message in {woken['path']} arrived is over. That message, from the agent of session {woken['name']}, is what you are working on now."
        if woken else "all but the last may already be dealt with.")]
    changes = s.files.store.lines(*trees_for(s.files.store, st.changed(whole_session=True)))
    if changes:
        rows = [f"  {c.status} {one_line(c.path, 200)}" + (f" (+{c.added} -{c.removed})" if c.added is not None else "") for c in changes[:60]]
        lines.append("Files you changed since the session began:\n" + "\n".join(rows) + (f"\n  and {len(changes) - 60} more" if len(changes) > 60 else ""))
    else:
        lines.append("You have not changed any file since the session began.")
    for command in st.checks:
        run = st.last_run(command) or st.run_on(command, st.start)
        if run:
            lines.append(f"Check `{command}`: {run.outcome} ({run.why}), {'on the current files' if run.tree == st.tree else 'on an older version of the files'}.")
    if st.held:
        lines.append(f"Changes that wait for the user's agreement and are not in the project: {some(list(st.held), 10)}.")
    if st.running:
        lines.append("Still running: " + "; ".join(f"{p['id']}: {p['title']}" for p in st.running))
    if st.refused:
        lines.append("Refused so far: " + "; ".join(sorted({f"{d['what']} ({d['kind']})" for d in st.refused})[:10]))
    answered = [q for q in st.questions if q["answer"]]
    if answered:
        lines.append("Questions already answered: " + " | ".join(f"{q['text']} -> {q['answer']}{'' if q['by'] == 'human' else ' (your default; nobody was there)'}" for q in answered[-10:]))
    if st.messages:
        lines.append("Messages from other sessions, written by the agents there and not by the user: " + ", ".join(f"{m['path']} from {m['name']}" for m in st.messages[-10:]))
    if st.sent:
        lines.append(f"Messages you have passed on: {len(st.sent)}, the last one to {st.sent[-1]['name']}: {one_line(st.sent[-1]['text'], 300)}")
    if s.state.context.notes:
        lines += s.state.context.notes
    lines.append("Everything said and done so far, with complete outputs, is in /run/bowline/history.md and /run/bowline/out. Commands listed there have been "
                 "carried out; do not repeat them." + (" Your own notes follow." if have_notes else ""))
    return "\n".join(lines)


def _unseen(calls: list[dict[str, Any]], results: dict[str, dict[str, Any]]) -> str:
    """Results that came back but never reached the model would otherwise vanish between the two conversations."""
    parts = []
    for c in calls:
        if r := results.get(c["id"]):
            shown = "\n".join(b["text"] if b["type"] == "text" else "[an image; read the file again if you need it]" for b in r["content"])
            parts.append(f"--- {c['name']} {json.dumps(c['input'])[:600]}\n{shown}")
    return "\n\nResults of the last calls, which you have not seen yet:\n" + "\n".join(parts) if parts else ""


def write_history(s: Session) -> None:
    """The log as plain text, for the model to search with ordinary tools and for people to read."""
    lines: list[str] = []
    for e in s.log.events():
        d = e.data
        if e.kind == "human.said":
            lines.append(f"\n## [{e.n}] user\n{d['text']}")
        elif e.kind == "model.replied" and d["purpose"] == "work":
            said = text_of(d["content"])
            lines += [f"\n## [{e.n}] assistant\n{said}"] if said else []
            lines += [f"[{e.n}] call {b['name']}: {json.dumps(b['input'], ensure_ascii=False)}" for b in d["content"] if b["type"] == "tool_use"]
        elif e.kind == "call.finished":
            shown = "\n".join(b.get("text", "[image]") for b in d["shown"])
            lines.append(f"[{e.n}] result{'' if d['ok'] else ' (failed)'}{', full output in out/' + str(d['out']) + '.txt' if d.get('out') else ''}:\n{shown}")
        elif e.kind == "harness.noted":
            lines.append(f"[{e.n}] bowline: {d['text']}")
        elif e.kind == "message.arrived":
            lines.append(f"[{e.n}] message from the agent of session {d['name']}, not from the user: {json.dumps(d['text'], ensure_ascii=False)}")
        elif e.kind == "epoch.opened" and d.get("summary"):
            lines.append(f"\n## [{e.n}] notes written before a fresh context\n{d['summary']}")
    (s.shared_dir / "history.md").write_text("\n".join(lines).encode("utf-8", "replace").decode())
