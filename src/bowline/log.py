"""The event log. One append-only file is the session; everything else is computed from it.

Four rules, each of which exists because its absence breaks sessions in practice:

* The log is not the API request. It records what happened; `context.py` builds requests from it.
  A harness that replays its transcript verbatim lets one bad block fail every later turn.
* An event is on disk before its consequences are visible. A crash can lose the last instant, never
  a command that already ran.
* Every event names who it came from (`by`), set by the harness and never inferred from text. Only
  `by == "human"` can grant anything.
* Damage is cut off, kept and reported, and the session goes on from the last good event. A log that
  refuses to open is no use to anyone.

Each line carries a checksum, which detects damage. It does not detect forgery: whoever can write this file can write a
valid one. Commands cannot; it is outside everything they can reach.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .disk import write_durably

Origin = Literal["human", "model", "harness", "tool", "peer"]  # "peer": the agent of another session


class SessionBusy(Exception):
    """Another process holds this session. Two writers would interleave histories, so there is one."""


@dataclass(frozen=True, slots=True)
class Event:
    n: int
    t: float
    by: Origin
    kind: str
    data: dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return self.data[key]


def clean(text: str) -> str:
    """Make text safe to store and to send. A lone surrogate is valid in a Python string and invalid in
    UTF-8, so one slipped into history makes every later request fail."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "\ufffd")


HEAD = 34  # length of `{"sum":"0123456789abcdef","event":`


def _line(n: int, t: float, by: str, kind: str, data: dict[str, Any]) -> bytes:
    body = json.dumps({"n": n, "t": t, "by": by, "kind": kind, "data": data}, separators=(",", ":"))
    return f'{{"sum":"{_sum(body)}","event":{body}}}\n'.encode()


def _sum(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _parse(line: bytes, expect: int) -> Event | None:
    try:
        text = line.decode()
        head, body = text[:HEAD], text[HEAD:].rstrip("\n").removesuffix("}")
        e = json.loads(body)
        good = head == f'{{"sum":"{_sum(body)}","event":' and e["n"] == expect
        return Event(e["n"], e["t"], e["by"], e["kind"], e["data"]) if good else None
    except (ValueError, KeyError, TypeError):
        return None


class Blobs:
    """Content-addressed storage for anything too large to keep in the log line itself."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, data: bytes) -> str:
        ref = hashlib.sha256(data).hexdigest()
        path = self.root / ref[:2] / ref
        if not path.exists() or path.stat().st_size != len(data):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_durably(path, data)
        return ref

    def get(self, ref: str) -> bytes:
        return (self.root / ref[:2] / ref).read_bytes()


class Log:
    """Single-writer JSON lines."""

    def __init__(self, directory: Path, *, writer: bool = True) -> None:
        self.dir = directory
        self.path = directory / "log.jsonl"
        self.damage = ""  # what was wrong when the file was last read
        self._fd = -1
        self._lock: Any = None
        self._n = 0
        self._good = 0  # length of the file up to and including the last event that is known to be whole
        if writer:
            self._open_for_writing()

    # -- writing -----------------------------------------------------------------------------------

    def _open_for_writing(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = open(self.dir / "lock", "a+")
        for left in range(5, -1, -1):  # another session may be looking whether this one is open, which takes no time
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if left:
                    time.sleep(0.02)
                    continue
                self._lock.close()
                self._lock = None
                raise SessionBusy(f"session {self.dir.name} is open in another process. Close it there, or type /undo, /accept or your message there") from None
        for _ in self.events():
            pass
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        rest = os.pread(self._fd, os.fstat(self._fd).st_size, self._good)
        if rest:
            name = f"damaged-{time.strftime('%Y%m%d-%H%M%S')}"
            write_durably(self.dir / name, rest)
            self.append("harness", "log.repaired", cut_bytes=len(rest), whole_events=rest.count(b"\n"), kept_in=name)

    def append(self, by: Origin, kind: str, /, **data: Any) -> Event:
        if self._fd < 0:
            raise OSError("the log is open for reading only")
        # Through JSON and back first: what is returned and hashed is what a reader will see, down to the type of a key.
        data = json.loads(json.dumps(data))
        t = round(time.time(), 3)
        line = _line(self._n, t, by, kind, data)
        if os.fstat(self._fd).st_size != self._good:
            os.ftruncate(self._fd, self._good)  # an earlier attempt was cut short, by a full disk or by Ctrl-C
        at = self._good
        while line:
            done = os.pwrite(self._fd, line, at)
            at, line = at + done, line[done:]
        os.fsync(self._fd)
        event = Event(self._n, t, by, kind, data)
        self._n, self._good = self._n + 1, at
        return event

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        if self._lock:
            self._lock.close()
            self._lock = None

    # -- reading -----------------------------------------------------------------------------------

    def events(self) -> Iterator[Event]:
        """Every event up to the first damaged one."""
        self.damage = ""
        n = good = 0
        if self.path.exists():
            with open(self.path, "rb") as f:
                for line in f:
                    if not line.endswith(b"\n"):
                        break  # being written right now, or cut short by a crash
                    event = _parse(line, n)
                    if event is None:
                        self.damage = f"event {n} of session {self.dir.name} is damaged; what follows it was left out"
                        break
                    yield event
                    n, good = n + 1, good + len(line)
        if self._fd < 0:
            self._n, self._good = n, good
