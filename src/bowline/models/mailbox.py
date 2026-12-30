"""A model on the other side of a directory: each request becomes a file, and the reply is read from another.

Used to put any agent, person or program in the model's seat, for example to try the prompt and tools without an API key.
A reply is JSON: {"content": [{"type": "text", ...} or {"type": "tool_use", "name": ..., "input": {...}}]}.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

from . import Cancelled, Price, Reply, Request, Unavailable, Usage


class Mailbox:
    window = 1_000_000
    max_output = 128_000
    system_notes = True
    cache_seconds = 300

    def __init__(self, directory: Path, *, patience: float = 1800) -> None:
        self.name = f"mailbox:{directory}"
        self.dir, self.patience = directory, patience
        directory.mkdir(parents=True, exist_ok=True)
        self._n = len(list(directory.glob("request-*.json")))

    def send(self, request: Request, on_text: Callable[[str, str], None], cancelled: Callable[[], bool]) -> Reply:
        self._n += 1
        out, back = (self.dir / f"{kind}-{self._n:03}.json" for kind in ("request", "reply"))
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps({"purpose": request.purpose, "system": request.system, "tools": request.tools,
                                   "messages": request.messages}, indent=1))
        os.replace(tmp, out)
        deadline = time.monotonic() + self.patience
        while not back.exists():
            if cancelled():
                raise Cancelled
            if time.monotonic() > deadline:
                raise Unavailable(f"no reply appeared at {back}")
            time.sleep(0.1)
        time.sleep(0.05)
        content = json.loads(back.read_text())["content"]
        for i, b in enumerate(content):
            if b["type"] == "tool_use":
                b.setdefault("id", f"call_{self._n:03}_{i}")
            elif b["type"] == "text":
                on_text("text", b["text"])
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        size = len(json.dumps(request.messages)) // 4
        return Reply(content, stop, Usage(fresh=size, output=len(json.dumps(content)) // 4), self.name, f"mail_{self._n:03}")

    priced = False

    def price(self, usage: Usage) -> Price | None:
        return None
