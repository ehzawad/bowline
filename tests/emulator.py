"""As much of a terminal as bowline uses, so that tests see what a person would see."""

from __future__ import annotations

import re

from bowline.editor import cells

CSI = re.compile(r"\x1b\[(\??[0-9;]*)([A-Za-z])")


class Emulator:
    """Lines that have scrolled out of the area bowline redraws are finished. `touched` records any attempt to change one."""

    def __init__(self, columns: int = 100) -> None:
        self.columns = columns
        self.rows: list[list[str]] = [[]]
        self.wrapped: set[int] = set()  # rows that go on from the one above
        self.y = self.x = 0
        self.rest = ""
        self.unknown: set[str] = set()

    def feed(self, data: str) -> None:
        text, self.rest, i = self.rest + data, "", 0
        while i < len(text):
            c = text[i]
            if c == "\x1b":
                m = CSI.match(text, i)
                if not m:
                    if len(text) - i < 12:
                        self.rest = text[i:]
                        return
                    self.unknown.add(repr(text[i:i + 8]))
                    i += 1
                    continue
                self._do(m.group(1), m.group(2))
                i = m.end()
                continue
            i += 1
            if c == "\n":
                self.y += 1
                while len(self.rows) <= self.y:
                    self.rows.append([])
            elif c == "\r":
                self.x = 0
            elif c >= " ":
                self._put(c)
            else:
                self.unknown.add(repr(c))

    def _put(self, c: str) -> None:
        if self.x >= self.columns:
            self.y, self.x = self.y + 1, 0
            while len(self.rows) <= self.y:
                self.rows.append([])
            self.wrapped.add(self.y)
        row = self.rows[self.y]
        row += [" "] * (self.x - len(row))
        if not cells(c) and row:
            row[self.x - 1] += c
            return
        row[self.x : self.x + 1] = [c]
        self.x += cells(c)

    def _do(self, args: str, what: str) -> None:
        n = int(args) if args.isdigit() else 1
        if what == "A":
            self.y = max(0, self.y - n)
        elif what == "C":
            self.x += n
        elif what == "J":
            self.rows[self.y] = self.rows[self.y][: self.x]
            for gone in range(self.y + 1, len(self.rows)):
                self.wrapped.discard(gone)
            del self.rows[self.y + 1:]
        elif what not in ("m", "h", "l"):
            self.unknown.add(f"{args}{what}")

    @property
    def text(self) -> str:
        """What is on the screen and above it, with wrapped lines joined again."""
        out = ""
        for i, row in enumerate(self.rows):
            out += ("" if i in self.wrapped or not i else "\n") + "".join(row)
        return "\n".join(line.rstrip() for line in out.split("\n"))

    @property
    def cursor(self) -> str:
        """The line with the cursor, up to the cursor."""
        return "".join(self.rows[self.y])[: self.x]
