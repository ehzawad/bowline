"""Contents and trees, kept in git's own format in a private folder outside the project.

Git's format gives three things for free: the same content is stored once, a whole tree has one short name that changes when
any byte in it does, and `git diff` can show the difference between any two. The objects are written here and not by calling
git, because an object has to be on the disk before the log mentions it: after a power cut, a log that names contents which
were never written is worse than no log.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .disk import write_durably

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
FEW = 12  # up to this many objects become single files; more go into one pack


class StoreError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Line:
    """One row of a difference between two trees."""

    status: str  # A, D, M, T
    path: str
    added: int | None  # None for binary files
    removed: int | None


def git_env(store: Path | None) -> dict[str, str]:
    """Git without the user's settings, the project's settings or anything a variable could redirect."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    return {**env, "GIT_DIR": str(store)} if store else env


class Store:
    def adopt(self, other: Path) -> None:
        """Take in everything another store has: the project is somewhere else now. Objects never change, so links will do."""
        for f in (other / "objects").glob("*/*"):
            here = self.path / f.relative_to(other)
            if not here.exists():
                here.parent.mkdir(exist_ok=True)
                try:
                    os.link(f, here)
                except OSError:
                    shutil.copy2(f, here)

    def __init__(self, path: Path) -> None:
        self.path = path
        self._cat: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        head = path / "HEAD"
        if not head.is_file() or not head.stat().st_size:  # an empty HEAD is what a power cut during creation leaves
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.git("init", "-q", "--bare", str(path))
            for f in (path / "config", head):
                write_durably(f, f.read_bytes())
        for d in ("info", "objects/pack"):
            (path / d).mkdir(parents=True, exist_ok=True)
        for left in (path / "objects" / "pack").glob("tmp_*"):  # of a bowline that was killed while it wrote
            if time.time() - left.stat().st_mtime > 3600:
                left.unlink(missing_ok=True)

    def git(self, *args: str, stdin: bytes | None = None, ok: tuple[int, ...] = (0,), env: dict[str, str] | None = None) -> bytes:
        p = subprocess.run(["git", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", *args], input=stdin, capture_output=True,
                           env={**git_env(self.path), **(env or {})}, check=False)
        if p.returncode not in ok:
            raise StoreError(f"git {args[0]}: {p.stderr.decode(errors='replace').strip()[:400]}")
        return p.stdout

    # -- writing -----------------------------------------------------------------------------------

    def _loose(self, sha: str) -> Path:
        return self.path / "objects" / sha[:2] / sha[2:]

    def put(self, data: bytes, kind: str = "blob") -> str:
        sha = name_of(data, kind)
        path = self._loose(sha)
        if not path.exists() or not path.stat().st_size:
            path.parent.mkdir(exist_ok=True)
            write_durably(path, zlib.compress(b"%s %d\0" % (kind.encode(), len(data)) + data, 1))
        return sha

    def put_all(self, sources: Sequence[Callable[[], bytes]], kind: str = "blob") -> list[str | None]:
        """Store many contents at once. None stands for one that could not be read."""
        def one(source: Callable[[], bytes]) -> bytes | None:
            try:
                return source()
            except OSError:
                return None

        if len(sources) <= FEW:
            return [None if (data := one(s)) is None else self.put(data, kind) for s in sources]

        # One after the other: for small files, handing them to threads takes longer than reading them.
        return self._pack(self._new(None if (d := one(s)) is None else (name_of(d, kind), d) for s in sources), kind)

    def absent(self, names: Iterable[str]) -> set[str]:
        """Which of these contents the store does not have."""
        asked = "\n".join(names).encode()
        out = self.git("cat-file", "--batch-check=%(objectname)", "--buffer", stdin=asked + b"\n") if asked else b""
        return {line.split()[0].decode() for line in out.splitlines() if line.endswith(b" missing")}

    def _new(self, contents: Iterable[tuple[str, bytes] | None]) -> Iterator[tuple[str, bytes | None] | None]:
        """The same, with the content left out where the store has it already."""
        def known(batch: list[tuple[str, bytes] | None]) -> Iterator[tuple[str, bytes | None] | None]:
            absent = self.absent(x[0] for x in batch if x)
            yield from (x and (x[0], x[1] if x[0] in absent else None) for x in batch)

        batch: list[tuple[str, bytes] | None] = []
        size = 0
        for item in contents:
            batch.append(item)
            size += len(item[1]) if item else 0
            if len(batch) >= 5000 or size > 64_000_000:
                yield from known(batch)
                batch, size = [], 0
        yield from known(batch)

    def _pack(self, entries: Iterable[tuple[str, bytes | None] | None], kind: str) -> list[str | None]:
        """One file for many objects: git's pack format, without deltas."""
        names: list[str | None] = []
        where: dict[str, tuple[int, int]] = {}  # name -> offset, checksum
        folder = self.path / "objects" / "pack"
        tmp = folder / f"tmp_{secrets.token_hex(6)}"
        try:
            with tmp.open("w+b") as f:
                f.write(b"\0" * 12)
                for item in entries:
                    names.append(item[0] if item else None)
                    if item and item[1] is not None and item[0] not in where:
                        packed = _entry(item[1], kind)
                        where[item[0]] = f.tell(), zlib.crc32(packed)
                        f.write(packed)
                if not where:
                    return names
                f.seek(0)
                f.write(struct.pack(">4sII", b"PACK", 2, len(where)))
                f.seek(0)
                total = hashlib.sha1(usedforsecurity=False)
                while chunk := f.read(1 << 20):
                    total.update(chunk)
                f.write(total.digest())
                f.flush()
                os.fsync(f.fileno())
            final = folder / f"pack-{total.hexdigest()}"
            os.replace(tmp, final.with_suffix(".pack"))
            write_durably(final.with_suffix(".idx"), _index(where, total.digest()))
            return names
        finally:
            tmp.unlink(missing_ok=True)

    # -- reading -----------------------------------------------------------------------------------

    def get(self, sha: str) -> bytes:
        try:
            return zlib.decompress(self._loose(sha).read_bytes()).split(b"\0", 1)[1]
        except (OSError, zlib.error, IndexError):
            return self._from_git(sha)

    def _from_git(self, sha: str) -> bytes:
        with self._lock:
            for _ in range(2):
                if self._cat is None or self._cat.poll() is not None:
                    self._cat = subprocess.Popen(["git", "cat-file", "--batch"], env=git_env(self.path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.DEVNULL)
                assert self._cat.stdin and self._cat.stdout
                self._cat.stdin.write(sha.encode() + b"\n")
                self._cat.stdin.flush()
                head = self._cat.stdout.readline().split()
                if len(head) == 3:
                    data = self._cat.stdout.read(int(head[2]))
                    self._cat.stdout.read(1)
                    return data
                self._close_cat()  # it may have started before the object was written; ask a new one
            raise StoreError(f"content {sha} is missing from the store")

    def _close_cat(self) -> None:
        if self._cat:
            for pipe in (self._cat.stdin, self._cat.stdout):
                if pipe:
                    pipe.close()
            self._cat.wait()
            self._cat = None

    def close(self) -> None:
        with self._lock:
            self._close_cat()

    # -- trees -------------------------------------------------------------------------------------

    def diff(self, a: str, b: str, paths: Iterable[str] = ()) -> str:
        spec = [f":(literal){p}" for p in paths]
        out = self.git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", a, b, "--", *spec)
        return out.decode("utf-8", "replace")

    def lines(self, a: str, b: str) -> list[Line]:
        """What differs, with the number of lines."""
        if a == b:
            return []
        raw = self.git("diff-tree", "-r", "-z", "--raw", "--no-renames", a, b).split(b"\0")
        status = {os.fsdecode(raw[i + 1]): raw[i].decode().split()[-1][0] for i in range(0, len(raw) - 1, 2)}
        counts: dict[str, tuple[int | None, int | None]] = {}
        for row in self.git("diff-tree", "-r", "-z", "--numstat", "--no-renames", a, b).split(b"\0"):
            if row:
                add, rem, path = row.split(b"\t", 2)
                counts[os.fsdecode(path)] = (None, None) if add == b"-" else (int(add), int(rem))
        return [Line(s, p, *counts.get(p, (None, None))) for p, s in sorted(status.items())]

    def listing(self, tree: str) -> dict[str, tuple[str, str]]:
        """path -> (git mode, name of the content)"""
        out = {}
        for row in self.git("ls-tree", "-r", "-z", tree).split(b"\0"):
            if row:
                meta, path = row.split(b"\t", 1)
                mode, _, sha = meta.decode().split()
                out[os.fsdecode(path)] = mode, sha
        return out

    def merge(self, mine: bytes, base: bytes, other: bytes) -> bytes | None:
        """Three-way merge of a text file. None when both sides changed the same place, or when it is not text."""
        if any(b"\0" in x[:8000] for x in (mine, base, other)):
            return None
        with tempfile.TemporaryDirectory(prefix="merge-", dir=self.path) as d:
            files = [Path(d) / n for n in ("mine", "base", "other")]
            for f, data in zip(files, (mine, base, other), strict=True):
                f.write_bytes(data)
            p = subprocess.run(["git", "merge-file", "-p", "-q", *map(str, files)], capture_output=True, env=git_env(None), check=False)
            return p.stdout if p.returncode == 0 else None


class Tree:
    """A tree that is changed one path at a time. Only the folders on the way to a change are named anew."""

    def __init__(self) -> None:
        self._root = _Folder()

    def set(self, path: str, entry: tuple[str, str] | None) -> None:
        *folders, name = path.split("/")
        at, way = self._root, [self._root]
        for part in folders:
            inner = at.items.get(part)
            if not isinstance(inner, _Folder):
                if entry is None:
                    return
                inner = at.items[part] = _Folder()
            at = inner
            way.append(at)
        if entry is None:
            at.items.pop(name, None)
        else:
            at.items[name] = entry
        for i in range(len(way) - 1, 0, -1):  # git knows no empty folders
            if not way[i].items:
                way[i - 1].items.pop(folders[i - 1], None)
        for f in way:
            f.sha = None

    def write(self, store: Store) -> str:
        new: dict[str, bytes] = {}
        sha = self._root.name(new)
        store.put_all([partial(bytes, d) for d in new.values()], "tree")
        return sha


class _Folder:
    __slots__ = ("items", "sha")

    def __init__(self) -> None:
        self.items: dict[str, _Folder | tuple[str, str]] = {}
        self.sha: str | None = None

    def name(self, new: dict[str, bytes]) -> str:
        if self.sha is None:
            rows = []
            for name, item in self.items.items():
                raw = os.fsencode(name)
                if isinstance(item, _Folder):
                    rows.append((raw + b"/", b"40000 " + raw + b"\0" + bytes.fromhex(item.name(new))))
                else:
                    rows.append((raw, item[0].encode() + b" " + raw + b"\0" + bytes.fromhex(item[1])))
            data = b"".join(r for _, r in sorted(rows))
            self.sha = name_of(data, "tree")
            new[self.sha] = data
        return self.sha


def tree_of(store: Store, entries: Iterable[tuple[str, tuple[str, str]]]) -> str:
    t = Tree()
    for path, entry in entries:
        t.set(path, entry)
    return t.write(store)


def name_of(data: bytes, kind: str = "blob") -> str:
    return hashlib.sha1(b"%s %d\0" % (kind.encode(), len(data)) + data, usedforsecurity=False).hexdigest()


def _entry(data: bytes, kind: str) -> bytes:
    size, first = len(data), {"tree": 2, "blob": 3}[kind] << 4
    head = bytearray([first | (size & 15)])
    size >>= 4
    while size:
        head[-1] |= 0x80
        head.append(size & 0x7F)
        size >>= 7
    return bytes(head) + zlib.compress(data, 1 if len(data) < 4_000_000 else 0)  # large files are mostly compressed already


def _index(where: dict[str, tuple[int, int]], pack: bytes) -> bytes:
    names = sorted(where)
    fan, k = [], 0
    for first in range(256):
        while k < len(names) and int(names[k][:2], 16) <= first:
            k += 1
        fan.append(k)
    big: list[int] = []

    def offsets() -> Iterator[int]:
        for n in names:
            at = where[n][0]
            if at < 1 << 31:
                yield at
            else:
                big.append(at)
                yield 1 << 31 | len(big) - 1

    small = list(offsets())
    body = b"".join((b"\xfftOc", struct.pack(">I", 2), struct.pack(">256I", *fan), b"".join(bytes.fromhex(n) for n in names),
                     struct.pack(f">{len(names)}I", *(where[n][1] for n in names)), struct.pack(f">{len(small)}I", *small),
                     struct.pack(f">{len(big)}Q", *big), pack))
    return body + hashlib.sha1(body, usedforsecurity=False).digest()

