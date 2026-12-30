"""The line being typed. Bytes from the keyboard go in, finished messages come out; nothing here knows about a screen.

The terminal's own line editing is switched off, because it echoes keys into whatever is being printed, cuts a line at 4,095
characters and sends pasted text at its first line break. Here a paste arrives as one block and only Enter sends it.
"""

from __future__ import annotations

import codecs
import re
import unicodedata
from collections.abc import Iterator

SEQUENCE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|O.|[^\[O\x1b])")
PASTE, PASTED = "\x1b[200~", "\x1b[201~"
WORD = re.compile(r"\w+|[^\w\s]+")
LEFT, RIGHT = ("\x1b[1;5D", "\x1b[1;3D", "\x1bb"), ("\x1b[1;5C", "\x1b[1;3C", "\x1bf")  # by a word


class Editor:
    def __init__(self, history: list[str] | None = None) -> None:
        self.text = ""
        self.at = 0
        self.history = history or []
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self._rest = ""  # the beginning of a key or a paste that has not arrived in full
        self._pasting = False
        self._back = 0  # how far back in the history we are
        self._draft = ""

    def feed(self, data: bytes) -> Iterator[tuple[str, str]]:
        """Yields ("line", text) for Enter, ("escape", "") and ("end", "") for Ctrl-D on an empty line."""
        self._rest += self._decode(data)
        while self._rest:
            if self._pasting:
                body, end, after = self._rest.partition(PASTED)
                if not end:
                    keep = next((n for n in range(min(len(PASTED) - 1, len(body)), 0, -1) if body.endswith(PASTED[:n])), int(body.endswith("\r")))  # half of a line break
                    self._insert(body[: len(body) - keep])
                    self._rest = body[len(body) - keep:]
                    return
                self._insert(body)
                self._rest, self._pasting = after, False
                continue
            if self._rest[0] == "\x1b":
                m = SEQUENCE.match(self._rest)
                if not m:
                    return  # the rest of it is still to come, or it was the Escape key: see `settle`
                key, self._rest = m.group(0), self._rest[m.end():]
                self._pasting = key == PASTE
                self._key(key)
                continue
            char, self._rest = self._rest[0], self._rest[1:]
            if char == "\r":
                if self.text[: self.at].endswith("\\"):  # a line that goes on
                    self.text, self.at = self.text[: self.at - 1] + "\n" + self.text[self.at:], self.at
                else:
                    yield "line", self.take()
            elif char == "\x04" and not self.text:
                yield "end", ""
            elif char < " " or char == "\x7f":
                self._control(char)
            else:
                run = re.match(r"[^\x00-\x1f\x7f]*", self._rest)
                more = run.group(0) if run else ""
                self._rest = self._rest[len(more):]
                self._insert(char + more)

    def settle(self) -> bool:
        """Nothing has followed for a moment. True if what is left over was the Escape key."""
        lone, self._rest = self._rest == "\x1b", "" if self._rest == "\x1b" else self._rest
        return lone

    @property
    def unsettled(self) -> bool:
        return self._rest.startswith("\x1b") and not self._pasting

    def take(self) -> str:
        """The text, for good. The next one starts empty."""
        text = self.text
        if text.strip() and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self.text, self.at, self._back, self._draft = "", 0, 0, ""
        return text

    # -- keys --------------------------------------------------------------------------------------

    def _insert(self, text: str) -> None:
        text = "".join(c for c in text.replace("\r\n", "\n").replace("\r", "\n") if c in "\n\t" or not unicodedata.category(c).startswith("C") or c in "\u200d\u200c")
        self.text = self.text[: self.at] + text + self.text[self.at:]
        self.at += len(text)

    def _cut(self, start: int, end: int) -> None:
        self.text, self.at = self.text[:start] + self.text[end:], start

    def _before(self) -> int:
        """Where the character before the cursor begins, with all that is joined to it."""
        i = self.at - 1
        while i > 0 and (joined(self.text[i]) or self.text[i - 1] == "\u200d"):
            i -= 1
        return max(i, 0)

    def _after(self) -> int:
        i = self.at + 1
        while i < len(self.text) and (joined(self.text[i]) or self.text[i - 1] == "\u200d"):
            i += 1
        return min(i, len(self.text))

    def _line(self) -> tuple[int, int]:
        """Where the line with the cursor begins and ends."""
        end = self.text.find("\n", self.at)
        return self.text.rfind("\n", 0, self.at) + 1, len(self.text) if end < 0 else end

    def _word(self, direction: int) -> int:
        if direction < 0:
            return max((m.start() for m in WORD.finditer(self.text) if m.start() < self.at), default=0)
        return next((m.end() for m in WORD.finditer(self.text) if m.end() > self.at), len(self.text))

    def _key(self, key: str) -> None:
        if key in ("\x1b[D", "\x1bOD"):
            self.at = self._before() if self.at else 0
        elif key in ("\x1b[C", "\x1bOC"):
            self.at = self._after()
        elif key in ("\x1b[A", "\x1bOA"):
            self._up()
        elif key in ("\x1b[B", "\x1bOB"):
            self._down()
        elif key in ("\x1b[H", "\x1bOH", "\x1b[1~", "\x1b[7~"):
            self.at = self._line()[0]
        elif key in ("\x1b[F", "\x1bOF", "\x1b[4~", "\x1b[8~"):
            self.at = self._line()[1]
        elif key == "\x1b[3~" and self.at < len(self.text):
            self._cut(self.at, self._after())
        elif key in LEFT:
            self.at = self._word(-1)
        elif key in RIGHT:
            self.at = self._word(1)
        elif key in ("\x1b\r", "\x1b\n"):
            self._insert("\n")
        elif key in ("\x1b\x7f", "\x1b\x08"):
            self._cut(self._word(-1), self.at)

    def _control(self, char: str) -> None:
        start, end = self._line()
        if char in "\x7f\x08" and self.at:
            self._cut(self._before(), self.at)
        elif char == "\x04" and self.at < len(self.text):
            self._cut(self.at, self._after())
        elif char == "\n":
            self._insert("\n")
        elif char == "\x01":
            self.at = start
        elif char == "\x05":
            self.at = end
        elif char == "\x15":
            self._cut(start, self.at)
        elif char == "\x0b":
            self._cut(self.at, end)
        elif char == "\x17":
            self._cut(self._word(-1), self.at)
        elif char == "\x02":
            self.at = self._before() if self.at else 0
        elif char == "\x06":
            self.at = self._after()
        elif char == "\x10":
            self._up()
        elif char == "\x0e":
            self._down()

    def _up(self) -> None:
        start, _ = self._line()
        if start:  # there is a line above in the text itself
            above = self.text.rfind("\n", 0, start - 1) + 1
            self.at = min(above + self.at - start, start - 1)
        elif self._back < len(self.history):
            self._draft = self.text if not self._back else self._draft
            self._back += 1
            self.text = self.history[-self._back]
            self.at = len(self.text)

    def _down(self) -> None:
        start, end = self._line()
        if end < len(self.text):
            below = self.text.find("\n", end + 1)
            self.at = min(end + 1 + self.at - start, len(self.text) if below < 0 else below)
        elif self._back:
            self._back -= 1
            self.text = self.history[-self._back] if self._back else self._draft
            self.at = len(self.text)


# -- how it looks ------------------------------------------------------------------------------------


def joined(char: str) -> bool:
    """Belongs to the character before it."""
    return char in "\u200d\ufe0f" or unicodedata.category(char) in ("Mn", "Me") or "\U0001f3fb" <= char <= "\U0001f3ff"


def cells(char: str) -> int:
    """How many columns a character takes."""
    if joined(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def wrap(text: str, width: int) -> list[str]:
    """Rows of at most this many columns."""
    rows, row, used = [], "", 0
    for char in text:
        if char == "\n":
            rows.append(row)
            row, used = "", 0
            continue
        shown = "    " if char == "\t" else char
        need = 4 if char == "\t" else cells(char)
        if used + need > width:
            rows.append(row)
            row, used = "", 0
        row, used = row + shown, used + need
    return [*rows, row]


def columns(text: str) -> int:
    return sum(cells(c) for c in text)
