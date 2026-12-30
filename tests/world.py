"""A project, a scripted model and a person whose answers are decided in advance."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bowline.config import Config
from bowline.models.scripted import Scripted
from bowline.policy import Need
from bowline.session import Session

BROKEN = "def add(a, b):\n    return a - b\n"
TESTS = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n"
DONE = "It adds now; `pytest` shows it.\nAssumed: none\nShortcuts: none\nNot done: none"


class Person:
    """A user interface whose answers are decided in advance."""

    def __init__(self, attended: bool = False, approvals: Iterable[tuple[str, str, str]] = (), answers: Iterable[str | None] = ()) -> None:
        self.attended, self.approvals, self.answers = attended, list(approvals), list(answers)
        self.asked: list[Need] = []
        self.events: list[Any] = []

    def event(self, e: Any) -> None:
        self.events.append(e)

    def live(self, kind: str, text: str) -> None: ...

    def approve(self, need: Need, title: str) -> tuple[str, str, str]:
        self.asked.append(need)
        return self.approvals.pop(0)

    def question(self, text: str, options: list[str], default: str | None) -> str | None:
        return self.answers.pop(0)


class World:
    """A project, a scripted model and a place for sessions."""

    def __init__(self, ws: Path) -> None:
        self.ws = ws
        self.sessions: list[Session] = []

    def files(self, **files: str) -> World:
        for name, text in files.items():
            path = self.ws / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return self

    def write(self, name: str, text: str) -> None:
        (self.ws / name).parent.mkdir(parents=True, exist_ok=True)
        (self.ws / name).write_text(text)

    def session(self, steps: Iterable[Any], ui: Person | None = None, readonly: bool = False, **config: Any) -> Session:
        self.model = Scripted(steps)
        s = Session.create(self.ws, Config(**config), self.model, ui or Person(), readonly=readonly)
        self.sessions.append(s)
        return s

    def again(self, s: Session, steps: Iterable[Any], ui: Person | None = None, **config: Any) -> Session:
        if s in self.sessions:
            self.sessions.remove(s)
            s.close()
        self.model = Scripted(steps)
        r = Session.resume(s.dir.name, Config(**config), self.model, ui or Person())
        self.sessions.append(r)
        return r

    def told(self, i: int = -1) -> str:
        """Everything new the model was shown in its i-th request."""
        import json
        return json.dumps(self.model.requests[i].messages[-2:], ensure_ascii=False)
