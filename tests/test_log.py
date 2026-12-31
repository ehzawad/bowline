"""The log opens again after anything that can happen to it."""

from __future__ import annotations

import fcntl
import os
import random
import threading
from pathlib import Path

import pytest

from bowline.log import Blobs, Log, SessionBusy, clean


def kinds(d: Path) -> list[str]:
    return [e.kind for e in Log(d, writer=False).events()]


def test_events_come_back_as_they_were_returned(tmp_path: Path) -> None:
    log = Log(tmp_path)
    written = [log.append("human", "a", text="ü\u2028\n", nested={"b": [1, None, 2.5]}), log.append("tool", "b", by_port={9000: 1, 10000: 2}, t=(1, 2))]
    assert list(Log(tmp_path, writer=False).events()) == written
    assert written[1].data == {"by_port": {"9000": 1, "10000": 2}, "t": [1, 2]}


def test_one_writer(tmp_path: Path) -> None:
    log = Log(tmp_path)
    with pytest.raises(SessionBusy):
        Log(tmp_path)
    log.close()
    Log(tmp_path).close()


def test_a_look_at_whether_it_is_open_does_not_keep_anyone_out(tmp_path: Path) -> None:
    Log(tmp_path).close()
    with (tmp_path / "lock").open() as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        threading.Timer(0.03, lambda: fcntl.flock(f, fcntl.LOCK_UN)).start()
        Log(tmp_path).close()


@pytest.mark.parametrize("fails", [OSError(28, "No space left on device"), KeyboardInterrupt()])
def test_a_write_cut_short_does_not_spoil_the_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: BaseException) -> None:
    log = Log(tmp_path)
    log.append("harness", "one")
    real_write, real_sync = os.pwrite, os.fsync

    def half(fd: int, data: bytes, at: int) -> int:
        real_write(fd, data[: len(data) // 2], at)
        raise fails

    def late(fd: int) -> None:
        raise fails

    for name, broken in (("pwrite", half), ("fsync", late)):
        monkeypatch.setattr(os, name, broken)
        with pytest.raises(type(fails)):
            log.append("harness", "lost", text="x" * 1000)
        monkeypatch.setattr(os, "pwrite", real_write)
        monkeypatch.setattr(os, "fsync", real_sync)
        log.append("harness", "after")
    log.close()
    assert kinds(tmp_path) == ["one", "after", "after"]


def test_a_torn_end_is_cut_off_and_kept(tmp_path: Path) -> None:
    log = Log(tmp_path)
    log.append("harness", "one")
    log.close()
    with (tmp_path / "log.jsonl").open("ab") as f:
        f.write(b'{"sum":"half a li')
    assert kinds(tmp_path) == ["one"]
    log = Log(tmp_path)
    log.append("harness", "two")
    events = list(Log(tmp_path, writer=False).events())
    assert [e.kind for e in events] == ["one", "log.repaired", "two"]
    assert (tmp_path / events[1]["kept_in"]).read_bytes() == b'{"sum":"half a li'


@pytest.mark.parametrize("how", ["bit", "gone", "twice", "nonsense"])
def test_damage_in_the_middle_costs_what_follows_and_not_the_session(tmp_path: Path, how: str) -> None:
    log = Log(tmp_path)
    for i in range(6):
        log.append("harness", f"e{i}", text="hello")
    log.close()
    path = tmp_path / "log.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    changed = {"bit": lines[3].replace(b"hello", b"hellp"), "gone": b"", "twice": lines[3] * 2, "nonsense": b"\xff\x00\n"}[how]
    path.write_bytes(b"".join([*lines[:3], changed, *lines[4:]]))
    reader = Log(tmp_path, writer=False)
    whole = 4 if how == "twice" else 3
    assert len(list(reader.events())) == whole and "damaged" in reader.damage
    log = Log(tmp_path)
    log.append("harness", "goes on")
    events = list(log.events())
    assert [e.kind for e in events][whole:] == ["log.repaired", "goes on"]
    assert b"e5" in (tmp_path / events[whole]["kept_in"]).read_bytes(), "nothing is thrown away"


def test_random_crashes(tmp_path: Path) -> None:
    """Cut the file anywhere: every event before the cut is there, and the session opens."""
    log = Log(tmp_path)
    for i in range(30):
        log.append("model", "e", i=i, text="x" * random.randrange(200))
    log.close()
    raw = (tmp_path / "log.jsonl").read_bytes()
    for _ in range(40):
        cut = random.randrange(len(raw))
        (tmp_path / "log.jsonl").write_bytes(raw[:cut])
        whole = raw[:cut].count(b"\n")
        log = Log(tmp_path)
        log.close()
        assert [e.data.get("i") for e in Log(tmp_path, writer=False).events()][:whole] == list(range(whole))


def test_contents_are_checked_for_size(tmp_path: Path) -> None:
    b = Blobs(tmp_path)
    ref = b.put(b"picture")
    (tmp_path / ref[:2] / ref).write_bytes(b"")  # what a power cut can leave
    assert b.put(b"picture") == ref and b.get(ref) == b"picture"


def test_clean() -> None:
    assert clean("a\ud800b\x00") == "a?b\ufffd"
