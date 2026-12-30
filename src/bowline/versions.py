"""Versions of files, and changes from one to another. Plain data: what is written to the log and read back from it."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .store import Store, Tree

LINK, FOLDER = 0o120000, 0o040000  # `Version.mode` of a symbolic link, and of a whole folder moved aside
STAND_IN = "bowline does not copy files this large; this line stands for one of "

Key = tuple[int, int, int, int, int]
Entry = tuple[str, str]  # mode and name of the content, as git writes them


class Version(NamedTuple):
    mode: int  # permission bits, or LINK, or FOLDER
    id: str  # name of the content in the store; with a "-" in it for something that is moved aside instead
    size: int

    @property
    def stored(self) -> bool:
        return "-" not in self.id


@dataclass(frozen=True, slots=True)
class Change:
    path: str
    before: Version | None  # None: it was not there
    after: Version | None  # None: it is gone

    def row(self) -> list[object]:
        return [self.path, *(list(v) if v else None for v in (self.before, self.after))]

    @staticmethod
    def of(row: list[object]) -> Change:
        path, before, after = row
        return Change(str(path), *(Version(*v) if v else None for v in (before, after)))  # type: ignore[misc]


Folder = tuple[str, int | None, int | None]  # path, permissions before and after; None: it was not or is not there


@dataclass(slots=True)
class Want:
    """A file is to become `after`, which was made from `base`. `before` is what is on the disk."""

    path: str
    before: Version | None
    key: Key | None  # the file's stamps when `before` was read
    base: Version | None
    after: Version | None
    source: Path | None = None  # a finished file to move into place; otherwise the content comes from the store
    lose: bool = False  # the user agreed that the old version is lost


@dataclass(slots=True)
class Plan:
    """Everything a command, an edit or an undo is about to change. It is written to the log before anything happens, and a
    crash is finished from that record: planning again would take what has already moved for something the command deleted,
    and what the user did since for something it started from."""

    since: int = 0
    upper: Path = Path()  # the layer it was read from
    wants: list[Want] = field(default_factory=list)
    lose: list[Want] = field(default_factory=list)  # wants whose old version cannot be kept here
    folders: list[Folder] = field(default_factory=list)  # new ones, and those with other permissions
    emptied: list[tuple[str, int]] = field(default_factory=list)  # folders to remove, with their permissions
    built: list[tuple[str, Path | None, bool]] = field(default_factory=list)  # build output: path, new content, whether that is all of it
    repos: list[tuple[str, Path, bool]] = field(default_factory=list)  # git folders the command worked on; the last says if it made it
    trash: list[str] = field(default_factory=list)  # sockets and pipes to remove
    touched: list[tuple[str, Key | None, os.stat_result]] = field(default_factory=list)  # only the time stamp is new
    odd: list[str] = field(default_factory=list)  # not carried over: sockets, devices and the like
    again: bool = False  # it was begun before a crash
    placed: list[str] = field(default_factory=list)  # and these folders had been moved to their place
    dated: bool = False  # the new files have the time stamps they are to have in the project

    @property
    def empty(self) -> bool:
        return not (self.wants or self.lose or self.folders or self.emptied or self.built or self.repos or self.trash or self.touched)

    def record(self) -> dict[str, Any]:
        return {"since": self.since, "layer": str(self.upper), "rows": [[*Change(w.path, w.before, w.after).row(), list(w.base) if w.base else None, w.lose] for w in self.wants],
                "folders": self.folders, "emptied": self.emptied, "built": [[p, source is not None, whole] for p, source, whole in self.built], "repos": [[p, new] for p, _, new in self.repos], "trash": self.trash}

    @staticmethod
    def of(d: dict[str, Any]) -> Plan:
        """What is still to be done of a recorded plan is found out while carrying it out."""
        upper = Path(d["layer"])

        def there(path: str) -> Path | None:
            return upper / path if d["layer"] != "." and os.path.lexists(upper / path) else None

        wants = []
        for path, before, after, base, lose in d["rows"]:
            c = Change.of([path, before, after])
            wants.append(Want(path, c.before, None, Version(*base) if base else None, c.after, there(path) if c.after else None, lose))
        return Plan(d["since"], upper, wants, folders=[(p, a, b) for p, a, b in d["folders"]], emptied=[(p, m) for p, m in d["emptied"]],
                    built=[(p, there(p) if new else None, w) for p, new, w in d["built"] if not new or there(p)], repos=[(p, upper / p, new) for p, new in d["repos"] if there(p)], trash=d["trash"], again=True,
                    placed=[p for p, new, _ in d["built"] if new and not there(p)] + [p for p, new in d["repos"] if new and not there(p)])


@dataclass(slots=True)
class Done:
    """What was carried over."""

    changes: list[Change] = field(default_factory=list)
    folders: list[Folder] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)  # someone else changed the file meanwhile, and both changes fit
    kept_back: list[Change] = field(default_factory=list)  # someone else changed it and they do not fit; the file was left alone
    ignored: list[str] = field(default_factory=list)  # which of the changes are to files git ignores
    built: dict[str, int] = field(default_factory=dict)  # build output: folder -> number of files
    left_out: dict[str, bytes] = field(default_factory=dict)  # what git would have run, and its content
    trouble: dict[str, str] = field(default_factory=dict)  # what could not be written, and why
    unwritten: list[Change] = field(default_factory=list)  # the files among them. Their content is kept, so it can be tried again
    dropped: list[str] = field(default_factory=list)  # build output not carried over, because someone else wrote there meanwhile
    plan: int = 0  # event number of the record of the plan


def same(a: Version | None, b: Version | None) -> bool:
    """The same content. Permission bits do not matter here."""
    if a is None or b is None:
        return a is b
    return a.id == b.id and (a.mode == LINK) == (b.mode == LINK)


def equal(a: Version | None, b: Version | None) -> bool:
    return same(a, b) and (a is None or b is None or a.mode == b.mode)


def key_of(st: os.stat_result) -> Key:
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino, st.st_mode


def net(steps: Iterable[Iterable[Change]]) -> list[Change]:
    """Several changes to the same files as one."""
    first: dict[str, Version | None] = {}
    last: dict[str, Version | None] = {}
    for changes in steps:
        for c in changes:
            first.setdefault(c.path, c.before)
            last[c.path] = c.after
    return [Change(p, first[p], last[p]) for p in sorted(first) if not equal(first[p], last[p])]


def large(st: os.stat_result) -> Version:
    """Known by its size, time and inode, which it keeps when it is moved. Two files from one archive differ only in the last."""
    return Version(st.st_mode & 0o777, f"{st.st_size}-{st.st_mtime_ns}-{st.st_ino}", st.st_size)


def entry(store: Store, v: Version) -> Entry:
    """How a version stands in a git tree. A line of text stands in for a file too large to keep there."""
    if not v.stored:
        return "100644", store.put(f"{STAND_IN}{v.size} bytes, version {v.id}\n".encode())
    return "120000" if v.mode == LINK else "100755" if v.mode & 0o100 else "100644", v.id


def from_entry(store: Store, e: Entry | None) -> Version | None:
    """The other way round. Permissions are only as exact as git keeps them."""
    if e is None:
        return None
    data = store.get(e[1])
    if data.startswith(STAND_IN.encode()):
        name = data.decode().split("version ")[1].strip()
        return Version(0o644, name, int(name.split("-")[0]))
    return Version(LINK if e[0] == "120000" else 0o755 if e[0] == "100755" else 0o644, e[1], len(data))


def trees_for(store: Store, changes: Iterable[Change]) -> tuple[str, str]:
    """Two trees that hold only the changed files, before and after, to show the difference with git."""
    sides = (Tree(), Tree())
    for c in changes:
        for side, v in zip(sides, (c.before, c.after), strict=True):
            if v and v.mode != FOLDER:
                side.set(c.path, entry(store, v))
    return sides[0].write(store), sides[1].write(store)
