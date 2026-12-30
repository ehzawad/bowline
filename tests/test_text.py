"""Edits, test summaries and images: the small pure functions other promises stand on."""

from __future__ import annotations

import random
import struct
import time
import zlib

import pytest

from bowline import media
from bowline.edits import Edit, EditError, Text, apply, changed_lines
from bowline.tally import junit, tally


def test_edit_replaces_exactly_one_place() -> None:
    assert apply("a = 1\nb = 2\n", [Edit("b = 2", "b = 3")]) == "a = 1\nb = 3\n"


def test_edits_in_a_batch_see_the_original_and_apply_together() -> None:
    assert apply("one two three", [Edit("three", "one"), Edit("one", "three")]) == "three two one"
    with pytest.raises(EditError, match="edit 2 of 2"):
        apply("one two", [Edit("one", "1"), Edit("nope", "2")])
    with pytest.raises(EditError, match="overlap"):
        apply("abcdef", [Edit("bcd", "x"), Edit("def", "y")])


def test_ambiguous_match_lists_lines() -> None:
    with pytest.raises(EditError, match=r"3 places \(lines 1, 2, 4\)"):
        apply("x\nx\ny\nx\n", [Edit("x", "z")])
    assert apply("x\nx\n", [Edit("x", "z", all=True)]) == "z\nz\n"


def test_whitespace_mismatch_shows_what_the_file_has_and_changes_nothing() -> None:
    """Issue 11447: files indented with tabs could not be edited."""
    with pytest.raises(EditError) as err:
        apply("def f():\n\treturn 1\n", [Edit("def f():\n    return 1", "x")])
    assert "only in whitespace (the file uses tabs)" in str(err.value) and "\treturn 1" in str(err.value)


def test_near_miss_shows_the_closest_text() -> None:
    with pytest.raises(EditError, match="closest text starts at line 2"):
        apply("import os\ndef compute_total(items):\n    pass\n", [Edit("def compute_totals(item):", "x")])


@pytest.mark.parametrize("seed", range(40))
def test_untouched_bytes_survive_any_mix_of_line_endings(seed: int) -> None:
    rng = random.Random(seed)
    lines = [f"line{i}{rng.choice(['', ' ', chr(9), 'é', '“q”', '²'])}" for i in range(30)]
    ends = [rng.choice(["\n", "\r\n"] if seed % 2 else ["\r\n"]) for _ in lines]
    raw = "".join(a + b for a, b in zip(lines, ends, strict=True)).encode()
    t = Text.decode(raw)
    k = rng.randrange(1, 28)
    out = t.encode(apply(t.value, [Edit(lines[k] + "\n" + lines[k + 1], "NEW1\nNEW2")]))
    head = "".join(a + b for a, b in zip(lines[:k], ends[:k], strict=True)).encode()
    tail = (ends[k + 1] + "".join(a + b for a, b in zip(lines[k + 2:], ends[k + 2:], strict=True))).encode()
    assert out == head + b"NEW1" + ends[k].encode() + b"NEW2" + tail


def test_bom_and_legacy_encodings_round_trip() -> None:
    for raw in (b"\xef\xbb\xbfa\r\nb", "naïve".encode("latin-1") + b"\xff", "a\nb".encode("utf-16")):
        t = Text.decode(raw)
        assert t.encode(t.value) == raw
    t = Text.decode(b"caf\xe9")
    with pytest.raises(EditError, match="not UTF-8"):
        t.encode(apply(t.value, [Edit("caf", "日本")]))


def test_changed_lines() -> None:
    assert changed_lines("a\nb\nc\nd\n", "a\nX\nY\nc\nD\n") == "2-3, 5"


@pytest.mark.parametrize("out,expect", [
    ("..F.s\nFAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed, 3 passed, 1 skipped in 0.12s", (3, 1, 1, ("tests/test_a.py::test_x",))),
    ("\x1b[32m======== \x1b[1m5 passed\x1b[0m, 2 warnings in 1.0s ========\x1b[0m", (5, 0, 0, ())),
    ("2 skipped in 0.01s", (0, 0, 2, ())),
    ("no tests ran in 0.00s", (0, 0, 0, ())),
    ("ERROR tests/test_b.py\n1 error in 0.10s", (0, 1, 0, ("tests/test_b.py",))),
    ("FAIL: test_a (m.T.test_a)\nRan 4 tests in 0.001s\n\nFAILED (failures=1, skipped=1)", (2, 1, 1, ("m.T.test_a",))),
    ("Tests:       1 failed, 2 skipped, 5 passed, 8 total\n  ● math › adds", (5, 1, 2, ("math › adds",))),
    ("      Tests  1 failed | 5 passed (6)\n FAIL  src/a.test.ts > math > adds", (5, 1, 0, ("src/a.test.ts > math > adds",))),
    ("  5 passing (12ms)\n  1 failing\n\n  1) math adds:\n", (5, 1, 0, ("math adds",))),
    ("✖ adds (1.2ms)\nℹ tests 3\nℹ pass 2\nℹ fail 1\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0", (2, 1, 0, ("adds",))),
    ("--- FAIL: TestAdd (0.00s)\nFAIL\nFAIL\texample.com/m\t0.002s\nok  \texample.com/n\t0.001s", (1, 1, 0, ("example.com/m.TestAdd",))),
    ("ok  \texample.com/n\t0.001s [no tests to run]\n?   \texample.com/k\t[no test files]", (0, 0, 2, ())),
    ("test a::b ... FAILED\ntest result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured\ntest result: ok. 3 passed; 0 failed; 2 ignored", (4, 1, 2, ("a::b",))),
    ("10 examples, 1 failure, 2 pending\nrspec ./spec/a_spec.rb:3 # adds", (7, 1, 2, ("adds",))),
    ("OK (5 tests, 10 assertions)", (5, 0, 0, ())),
    ("[INFO] Tests run: 5, Failures: 1, Errors: 0, Skipped: 1", (3, 1, 1, ())),
    ("Passed!  - Failed:     0, Passed:     5, Skipped:     1, Total:     6, Duration: 3 ms", (5, 0, 1, ())),
    ("  1 passing (6ms)\n  1 failing\n\n  1) Cart\n       adds an item:\n\n      AssertionError: 1 == 2:\n", (1, 1, 0, ("Cart › adds an item",))),
    ("FAIL ./cart.test.js\n  ● Test suite failed to run\n\n    SyntaxError\n\nTests:       0 total", (0, 1, 0, ("./cart.test.js",))),
    ("0 examples, 0 failures, 1 error occurred outside of examples\nAn error occurred while loading ./spec/a_spec.rb.", (0, 1, 0, ("./spec/a_spec.rb",))),
    ("import finished: rows=3, errors=2\n..\nRan 2 tests in 0.0s\n\nOK", (2, 0, 0, ())),
    ("FAILED t.py::test_a[total - tax] - assert 1 == [2]\n1 failed in 0.1s", (0, 1, 0, ("t.py::test_a[total - tax]",))),
    ("..F.\n=== short test summary info ===\nFAILED t.py::test_a - assert 0", (3, 1, 0, ("t.py::test_a",))),
    ("TAP version 13\n1..3\nok 1 - one\nnot ok 2 - two\nok 3 - three # SKIP no", (1, 1, 1, ("two",))),
    ("3 runs, 3 assertions, 1 failures, 0 errors, 0 skips", (2, 1, 0, ())),
    ("--- SKIP: TestDb (0.00s)\nok  \texample.com/n\t0.001s", (0, 0, 1, ())),
    (" 5 pass\n 1 fail\n(fail) math > adds [0.1ms]", (5, 1, 0, ("math > adds",))),
])
def test_runner_summaries(out: str, expect: tuple[object, ...]) -> None:
    t = tally(out)
    assert t is not None and (t.passed, t.failed, t.skipped, t.failing) == expect


@pytest.mark.parametrize("out", ["", "Build succeeded in 3.2s", "5 files passed review", "all good", "error: 3 failed attempts in log", "ok\nok 1 file copied", "ok build done"])
def test_output_without_a_summary_is_unknown_not_zero(out: str) -> None:
    assert tally(out) is None


@pytest.mark.parametrize("out,passing", [
    ("=== RUN   TestA\n--- PASS: TestA (0.00s)\n    --- PASS: TestA/x_y (0.00s)\nok  \tx/a\t0.003s\n--- PASS: TestA (0.00s)\nok  \tx/b\t(cached)", ("x/a.TestA", "x/a.TestA/x_y", "x/b.TestA")),
    ("     Running unittests src/lib.rs (target/debug/deps/shop-75f4a7feefd0e86c)\ntest tests::a ... ok\ntest result: ok. 1 passed; 0 failed; 0 ignored\n     Running tests/api.rs (target/debug/deps/api-15f4a7feefd0e86c)\ntest a ... ok\ntest result: ok. 1 passed; 0 failed; 0 ignored", ("shop::tests::a", "api::a")),
    ("▶ outer\n  ✔ one (0.5ms)\n  ﹣ two (0.1ms) # SKIP\n✔ outer (1ms)\n✔ top (0.2ms)\nℹ pass 2\nℹ fail 0\nℹ skipped 1", ("outer > one", "outer", "top")),
    ("test_a (m.T.test_a) ... ok\ntest_b (m.T.test_b)\nIt has a docstring. ... ok\nRan 2 tests in 0.0s\n\nOK", ("m.T.test_a", "m.T.test_b")),
    ("  Cart\n    ✔ is empty\n    sums\n      ✔ adds (3ms)\n\n  2 passing (5ms)\n", ("Cart › is empty", "Cart › sums › adds"))])
def test_tests_that_passed_are_known_by_name(out: str, passing: tuple[str, ...]) -> None:
    t = tally(out)
    assert t and t.passing == passing and (t.names_passes or "SKIP" in out)


def test_junit_files() -> None:
    pytest_file = b'''<testsuites><testsuite><testcase classname="" name="test_broken" file="tests/test_broken.py"><error message="collection failure"/></testcase>
      <testcase classname="tests.test_r.TestC" name="test_p[a - b]" file="tests/test_r.py"><failure/></testcase><testcase classname="tests.test_r" name="test_ok" file="tests/test_r.py"/>
      <testcase classname="tests.test_r" name="test_xf" file="tests/test_r.py"><skipped type="pytest.xfail"/></testcase></testsuite></testsuites>'''
    t = junit([pytest_file])
    assert t and (t.passed, t.failed, t.expected) == (1, 2, 1) and t.failing == ("tests/test_broken.py", "tests/test_r.py::TestC::test_p[a - b]") and t.passing == ("tests/test_r.py::test_ok",)
    t = junit([b'<testsuite><testcase classname="CartTest" name="adds"/></testsuite>', b"<broken"])
    assert t and t.passing == ("CartTest.adds",) and junit([b"<broken"]) is None


def test_long_output_is_read_in_linear_time() -> None:
    began = time.monotonic()
    for out in ("\n" * 40_000, (" " * 100 + "\n") * 5_000, "x" * 2_000_000):
        assert tally(out) is None
    assert time.monotonic() - began < 5


def png(w: int, h: int) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0" * 4)) + chunk(b"IEND", b"")


def test_images_are_judged_by_their_bytes() -> None:
    assert media.check(png(3, 3)) == "image/png"
    for bad, why in ((b"<!DOCTYPE html>", "not a PNG"), (png(9000, 10), "9000x10"), (png(3, 3)[:40], "truncated"), (png(3, 3)[:46] + b"!" + png(3, 3)[47:], "damaged"), (b"\xff\xd8\xff\xe0", "damaged")):
        with pytest.raises(media.MediaError, match=why):
            media.check(bad)
