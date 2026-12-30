"""The line being typed."""

from __future__ import annotations

import pytest

from bowline.editor import Editor, cells, columns, wrap

UP, DOWN, LEFT, RIGHT = b"\x1b[A", b"\x1b[B", b"\x1b[D", b"\x1b[C"


def typed(*keys: bytes, history: list[str] | None = None) -> tuple[Editor, list[tuple[str, str]]]:
    e = Editor(history)
    return e, [out for k in keys for out in e.feed(k)]


@pytest.mark.parametrize("keys,text,at", [
    ((b"helo", LEFT, b"l"), "hello", 4), ((b"a b c", b"\x17"), "a b ", 4), ((b"abc", b"\x01", b"x", b"\x05", b"y"), "xabcy", 5), ((b"abc", LEFT, LEFT, b"\x0b"), "a", 1),
    ((b"abc", LEFT, b"\x15"), "c", 0), ((b"ab", b"\x7f"), "a", 1), ((b"\x7f",), "", 0), ((b"abc", b"\x01", b"\x1b[3~"), "bc", 0), ((b"one two", b"\x1b[1;5D", b"X"), "one Xtwo", 5),
    ((b"one two", b"\x1bb", b"\x1bb", b"\x1bf"), "one two", 3), ((b"a", b"\n", b"b"), "a\nb", 3), ((b"a\\", b"\r", b"b"), "a\nb", 3), ((b"a", b"\x1b\r", b"b"), "a\nb", 3),
    ((b"ab\ncd", UP, b"X"), "abX\ncd", 3), ((b"ab\ncd", UP, b"\x01", DOWN, b"X"), "ab\nXcd", 4), ((b"x\x07\x1b[99~y",), "xy", 2), ((b"\x1b[5n",), "", 0)])
def test_editing(keys: tuple[bytes, ...], text: str, at: int) -> None:
    e, out = typed(*keys)
    assert (e.text, e.at, out) == (text, at, [])


def test_enter_sends_and_starts_a_new_line() -> None:
    e, out = typed(b"one\rtwo\rthr")
    assert out == [("line", "one"), ("line", "two")] and e.text == "thr"
    assert typed(b"\x04")[1] == [("end", "")] and typed(b"a\x04")[1] == []


def test_a_paste_is_one_block_however_it_arrives() -> None:
    """The terminal would have sent it at its first line break, and cut it at 4,095 characters."""
    code = "    def f():\r\n        return 1\r\n" + "x" * 9000 + "\r\n"
    data = b"\x1b[200~" + code.encode() + b"\x1b[201~"
    for size in (1, 7, 4096, 100_000):
        e = Editor()
        out = [o for i in range(0, len(data), size) for o in e.feed(data[i:i + size])]
        assert out == [] and e.text == code.replace("\r\n", "\n")
    assert list(e.feed(b" why?\r")) == [("line", code.replace("\r\n", "\n") + " why?")]


def test_escape_sequences_in_a_paste_do_nothing() -> None:
    assert typed(b"\x1b[200~a\x1b[31mb\x03\x1b[201~")[0].text == "a[31mb"


def test_the_escape_key_is_told_from_the_beginning_of_an_arrow() -> None:
    e, out = typed(b"ab\x1b")
    assert out == [] and e.unsettled and e.settle() and not e.settle() and e.text == "ab"
    e, _ = typed(b"ab\x1b", b"[D", b"X")
    assert e.text == "aXb" and not e.unsettled


def test_earlier_messages_come_back_and_the_draft_is_kept() -> None:
    e, _ = typed(b"dra", history=["first", "second"])
    for key, text in ((UP, "second"), (UP, "first"), (UP, "first"), (DOWN, "second"), (DOWN, "dra"), (DOWN, "dra")):
        list(e.feed(key))
        assert e.text == text


def test_characters_of_several_parts_are_one_step() -> None:
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    for text in ("e\u0301", family, "\U0001f44d\U0001f3fd"):
        e, _ = typed(("a" + text).encode(), b"\x7f")
        assert e.text == "a", ascii(text)
    e, _ = typed("日本".encode()[:4], "日本".encode()[4:])
    assert e.text == "日本" and columns("日本e\u0301") == 5


def test_rows() -> None:
    assert wrap("abcdef", 4) == ["abcd", "ef"] and wrap("ab\ncd", 9) == ["ab", "cd"] and wrap("日本語", 5) == ["日本", "語"] and wrap("", 9) == [""]
    assert cells("\u0301") == 0 and all(columns(r) <= 7 for r in wrap("a日\tb" * 9, 7))
