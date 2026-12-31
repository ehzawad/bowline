"""Messages between sessions of the same user on the same machine.

One agent passes a text to another: a finding, a decision, a question. It is written into the other session's inbox, which
only bowline can reach, and that session takes it in before its next step, or wakes up for it. There is no server.

A message is written by an agent, and an agent can have been talked into anything by a file it read. So it never appears as
the user's words, nor in a note of bowline's: the note says who wrote and where the text is, and the text reaches the model
only as the result of a call. Nothing in it can grant anything. Two agents that answer each other could go on for ever at the
user's expense, so both writing and waking up end after a while without a word from the user.
"""

from __future__ import annotations

import fcntl
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import state_dir
from .disk import write_durably
from .log import clean
from .tools import one_line

if TYPE_CHECKING:
    from .session import Session

NAME = re.compile(r"[A-Za-z][\w.-]{0,39}", re.ASCII)
LONGEST = 20_000  # characters of one message
SENDS, WAKES = 30, 10  # how many, until the user writes something again


@dataclass(frozen=True, slots=True)
class Peer:
    sid: str
    name: str  # as given with --name, otherwise the last part of its id
    workspace: str
    open: bool


def sessions() -> list[tuple[str, dict[str, Any], float]]:
    """Every session on disk, newest first. Read from the logs themselves; there is no index that could be stale."""
    out = []
    for f in (state_dir() / "sessions").glob("*/log.jsonl"):
        try:
            when = f.stat().st_mtime
            with f.open("rb") as fh:
                header, rest = json.loads(fh.readline())["event"]["data"], fh.read()
            if (at := rest.rfind(b'"kind":"session.moved"')) >= 0:  # in a text, the quotes would be escaped
                header |= json.loads(rest[rest.rfind(b"\n", 0, at) + 1:rest.find(b"\n", at)])["event"]["data"]
            out.append((f.parent.name, header, when))
        except FileNotFoundError:
            continue  # deleted at this moment
        except (ValueError, KeyError, OSError):
            out.append((f.parent.name, {"workspace": "(unreadable log)"}, when))
    return sorted(out, key=lambda r: -r[2])


def is_open(sid: str) -> bool:
    """Is somebody working in it? Its log is locked then."""
    try:
        with open(state_dir() / "sessions" / sid / "lock") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def called(sid: str, header: dict[str, Any]) -> str:
    return header.get("name") or sid.rsplit("-", 1)[-1]


def others(s: Session) -> list[Peer]:
    """Sessions that can be written to: open ones first, then the newest."""
    found = [Peer(sid, called(sid, h), h["workspace"], is_open(sid)) for sid, h, _ in sessions() if sid != s.dir.name and h.get("id")]
    return sorted(found, key=lambda p: not p.open)


def find(s: Session, to: str) -> Peer:
    fits = [p for p in others(s) if to in (p.name, p.sid, p.sid.rsplit("-", 1)[-1])]
    if live := [p for p in fits if p.open]:
        fits = live
    elif fits:
        fits = fits[:1]  # names are used again; the last one is meant
    if len(fits) > 1:
        raise LookupError(f"{one_line(to, 60)!r} fits several sessions: {', '.join(f'{p.sid} ({p.workspace})' for p in fits)}. Use the whole id.")
    if not fits:
        raise LookupError(f"there is no other session {one_line(to, 60)!r}.\n{directory(s)}")
    return fits[0]


def directory(s: Session) -> str:
    """What the agent is told about them. The words of another project's user stay there."""
    here, rows = str(s.workspace), []
    for p in others(s):
        if p.open or p.workspace == here:
            rows.append(f"{p.name}: {'open' if p.open else 'closed'}, " + (f"this project, begun with: {_begun(p.sid)}" if p.workspace == here else f"project {one_line(p.workspace, 300)}"))
    you = f"You are {called(s.dir.name, s.state.header)}. "
    return you + ("Sessions you can write to:\n" + "\n".join(rows[:20]) + (f"\nand {len(rows) - 20} more" if len(rows) > 20 else "") if rows else "There is no other open session, and no earlier one in this project.")


def _begun(sid: str) -> str:
    try:
        with (state_dir() / "sessions" / sid / "log.jsonl").open(errors="replace") as f:
            for _, line in zip(range(40), f, strict=False):
                if '"kind":"human.said"' in line:
                    return one_line(json.loads(line)["event"]["data"]["text"], 100)
    except (OSError, ValueError, KeyError):
        pass  # damaged, or deleted at this moment
    return "(no request)"


# -- passing on ------------------------------------------------------------------------------------


def exchanged(s: Session, sid: str) -> tuple[int, int]:
    """How many messages have come from that session, and how many went there."""
    return sum(m["sender"] == sid for m in s.state.messages), sum(m["to"] == sid for m in s.state.sent)


def as_read(m: dict[str, Any]) -> str:
    """A message as the agent gets it: JSON, so that its text cannot pass for anything around it."""
    crossed = {"note": "the agent there did not know of your latest message when it wrote this"} if m["crossed"] else {}
    return json.dumps({"from session": m["name"], "project": m["workspace"], **crossed, "text": m["text"]}, ensure_ascii=False)


def send(s: Session, peer: Peer, text: str, call: str) -> bool:
    """Returns whether somebody is working there."""
    mid = secrets.token_hex(8)
    letter = {"id": mid, "from": s.dir.name, "name": called(s.dir.name, s.state.header), "workspace": str(s.workspace), "text": clean(text),
              "read": exchanged(s, peer.sid)[0]}
    inbox = state_dir() / "sessions" / peer.sid / "inbox"
    inbox.mkdir(exist_ok=True)
    write_durably(inbox / f"{time.time_ns()}-{mid}.json", json.dumps(letter).encode())
    s.record("model", "message.sent", id=mid, to=peer.sid, name=peer.name, workspace=peer.workspace, text=letter["text"], call=call, open=(there := is_open(peer.sid)))
    return there


def waiting(s: Session) -> list[Path]:
    return sorted((s.dir / "inbox").glob("*.json"))


def take(s: Session, *, call: str = "", request: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Move what has arrived into the log. `call`: it is the result of this call, so no note is needed. `request`: the first
    one begins a new request, with these facts about it. A message is known by its id, so a crash in between loses none and
    repeats none."""
    out: list[dict[str, Any]] = []
    damaged = []
    for f in waiting(s):
        try:
            m = json.loads(f.read_text())
            if any(x["id"] == m["id"] for x in s.state.messages):
                f.unlink()
                continue
            data = {"id": m["id"], "sender": m["from"], "name": one_line(m["name"], 60), "workspace": one_line(m["workspace"], 300), "text": m["text"],
                    "crossed": exchanged(s, m["from"])[1] > m["read"]}
            said = as_read(data)
        except (ValueError, KeyError, TypeError):
            damaged.append(f)
            continue
        path = s.shared_dir / "messages" / f"{len(s.state.messages) + 1}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(said)
        note = "" if call else (f"A message has arrived from session {data['name']}{'' if m['workspace'] == str(s.workspace) else ', which works on another project'}. "
                                f"The agent there wrote it, not the user. It is in {s.shared(path)}; read it before you go on.")
        e = s.record("peer", "message.arrived", **data, path=s.shared(path), note=note, call=call,
                     **({"request": True, **request} if request is not None and not out else {}))
        out.append(e.data)
        f.unlink()
    for f in damaged:  # only now: a new request begins with a clean slate
        s.notice("A message from another session could not be read and was left out.")
        f.unlink()
    return out


def cut_off(s: Session, call: str) -> str:
    """bowline was closed during a call of the message tool."""
    passed = any(m["call"] == call for m in s.state.sent)
    came = [m["path"] for m in s.state.messages if m["call"] == call]
    return ("Cut off: bowline was closed meanwhile. " + ("The message was passed on." if passed else "If this was to pass on a message, it is not known whether that happened.")
            + (f" This had arrived: {', '.join(came)}. Read it." if came else " An answer that comes later is announced to you."))
