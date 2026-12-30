"""Exact text replacement.

A batch is matched against the original text, must match exactly and unambiguously, and is applied all or nothing.
There is no fuzzy fallback: tools that "normalise and retry" have rewritten neighbouring lines and matched the middle of
words. When a match fails, the forgiving comparison is used only to write a better error message.

Bytes the edit does not touch are never rewritten, so mixed line endings, a BOM or a legacy encoding survive.
"""

from __future__ import annotations

import codecs
import difflib
import re
from dataclasses import dataclass


class EditError(Exception):
    """Shown to the model as is, so it says what to do next."""


@dataclass(frozen=True, slots=True)
class Edit:
    old: str
    new: str
    all: bool = False


@dataclass(frozen=True, slots=True)
class Text:
    """Decoded file content that encodes back to the same bytes."""

    value: str
    encoding: str

    @staticmethod
    def decode(data: bytes) -> Text:
        for bom, name in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
            if data.startswith(bom):
                return Text(data.decode(name, "surrogatepass"), name)
        try:
            return Text(data.decode("utf-8"), "utf-8")
        except UnicodeDecodeError:
            return Text(data.decode("latin-1"), "latin-1")

    def encode(self, value: str) -> bytes:
        try:
            return value.encode(self.encoding, "surrogatepass" if self.encoding.startswith("utf-16") else "strict")
        except UnicodeEncodeError as err:
            raise EditError(f"this file is not UTF-8 (treated as {self.encoding}), and the new text contains {value[err.start]!r}, "
                            "which that encoding cannot represent. Use only characters it has, or convert the file first.") from err


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192] and not data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))


def apply(text: str, edits: list[Edit]) -> str:
    """Return `text` with every edit applied, or raise EditError and change nothing."""
    crlf = "\r\n" in text
    flat = text.replace("\r\n", "\n") if crlf else text
    spans: list[tuple[int, int, str, int]] = []
    for i, e in enumerate(edits, 1):
        label = f"edit {i} of {len(edits)}: " if len(edits) > 1 else ""
        old, new = e.old.replace("\r\n", "\n"), e.new.replace("\r\n", "\n")
        if not old:
            raise EditError(f"{label}`old` is empty. Quote the text to replace; to create a file or replace all of it, use write.")
        if old == new:
            raise EditError(f"{label}`old` and `new` are the same, so there is nothing to change.")
        at = [m.start() for m in re.finditer(re.escape(old), flat)]
        if not at:
            raise EditError(label + _explain_miss(flat, old))
        if len(at) > 1 and not e.all:
            lines = ", ".join(str(flat.count("\n", 0, a) + 1) for a in at[:8])
            raise EditError(f"{label}`old` matches {len(at)} places (lines {lines}{', ...' if len(at) > 8 else ''}). Include more "
                            "surrounding text so it matches one, or set all to true to change every one.")
        spans += [(a, a + len(old), new, i) for a in at]
    spans.sort()
    for a, b in zip(spans, spans[1:], strict=False):
        if b[0] < a[1]:
            raise EditError(f"edits {a[3]} and {b[3]} overlap. Combine them into one.")
    if not crlf:
        return _splice(text, spans)
    return _splice(text, _to_original(text, spans))


def _splice(text: str, spans: list[tuple[int, int, str, int]]) -> str:
    out, pos = [], 0
    for start, end, new, _ in spans:
        out += [text[pos:start], new]
        pos = end
    return "".join([*out, text[pos:]])


def _to_original(text: str, spans: list[tuple[int, int, str, int]]) -> list[tuple[int, int, str, int]]:
    """Map offsets in the LF view back to the file, and give inserted lines the ending their neighbours use."""
    breaks = [m.start() for m in re.finditer("\r\n", text)]
    out, shift, k = [], 0, 0

    def original(offset: int) -> int:
        nonlocal shift, k
        while k < len(breaks) and breaks[k] - shift < offset:
            shift += 1
            k += 1
        return offset + shift

    mostly_crlf = len(breaks) * 2 >= text.count("\n")
    for start, end, new, i in spans:
        a, b = original(start), original(end)
        near = text[a:b]
        use_crlf = "\r\n" in near if "\n" in near else mostly_crlf
        out.append((a, b, new.replace("\n", "\r\n") if use_crlf else new, i))
    return out


def _explain_miss(text: str, old: str) -> str:
    """Say what is actually there. The model can copy it, instead of guessing again."""
    lines, want = text.split("\n"), old.split("\n")
    squash = [re.sub(r"\s+", " ", x).strip() for x in lines]
    target = [re.sub(r"\s+", " ", x).strip() for x in want]
    core = [t for t in target if t]
    if core:
        n = len(target)
        for i in range(len(lines) - n + 1):
            if squash[i : i + n] == target:
                return (f"`old` was not found, but lines {i + 1}-{i + n} differ from it only in whitespace"
                        f"{' (the file uses tabs)' if any(chr(9) in x for x in lines[i:i + n]) else ''}. The file has exactly:\n"
                        + _show(lines, i, n))
        anchor = max(core, key=len)
        offset = target.index(anchor)
        close = difflib.get_close_matches(anchor, set(squash[:20000]), n=1, cutoff=0.6)
        if close:
            i = max(0, squash.index(close[0]) - offset)
            return f"`old` was not found. The closest text starts at line {i + 1}:\n" + _show(lines, i, n)
    return "`old` was not found, and nothing in the file resembles it. Read the file again; it may be a different file or already changed."


def _show(lines: list[str], start: int, count: int) -> str:
    shown = lines[start : start + min(count, 40)]
    more = f"\n[{count - 40} more lines]" if count > 40 else ""
    return "<<<\n" + "\n".join(shown) + "\n>>>" + more


def changed_lines(before: str, after: str) -> str:
    """Compact description of where a file changed, e.g. "12-14, 80"."""
    ops = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False).get_opcodes() \
        if before.count("\n") + after.count("\n") < 8000 else []
    ranges = [(b1 + 1, max(b1 + 1, b2)) for tag, _, _, b1, b2 in ops if tag != "equal"]
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges[:12]) + (", ..." if len(ranges) > 12 else "")
