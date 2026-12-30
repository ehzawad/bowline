"""What is in the project: every file with its version, and what others have changed since we last looked.

Three things are remembered besides the versions themselves:

* When we learned of a change, and what was there before it. A command that takes an hour started from the files of an hour
  ago; without that, what the user has written since would pass for what the command started from.
* The stamps of every file, between sessions as well, so that a large project is not read again at every start.
* Which folders with a name like "build" hold files of the user's own.
"""

from __future__ import annotations

import bisect
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Container, Iterable, Iterator
from functools import partial
from pathlib import Path

from .disk import TEMPORARY, Disk, leftovers
from .store import EMPTY_TREE, Store, StoreError, Tree, git_env
from .versions import FOLDER, LINK, Change, Key, Version, entry, equal, key_of, large

LAG = 10_000_000  # nanoseconds; the clock behind time stamps can be this much behind the real one
RACY, COARSE = 50_000_000, 2_000_000_000  # a file this young can change again without its stamps showing it; COARSE where they count whole seconds
CACHES = frozenset(["node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".gradle", ".next", ".nuxt", ".turbo", ".parcel-cache", ".svelte-kit", ".angular", ".eggs",
                    ".hypothesis", ".ipynb_checkpoints", ".terraform", ".dart_tool", ".stack-work", "dist-newstyle", "zig-cache", ".zig-cache", "bower_components"])
BUILT = frozenset(["target", "dist", "build", "obj", "coverage", "htmlcov", "Pods", "DerivedData", "_build", ".output", "cmake-build-debug", "cmake-build-release"])  # if git ignores them
QUIET = frozenset(["__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".gradle", ".turbo", ".parcel-cache", ".eggs", ".hypothesis", ".ipynb_checkpoints"])  # not worth a word
VENV = re.compile(r"\.?(venv|env|virtualenv)([-_.].*)?")  # and only with a pyvenv.cfg in it
EXCLUDES = "node_modules/\n__pycache__/\n.venv/\n.tox/\n*.pyc\n.bowline-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]\n"
COPY_LIMIT = 200_000_000  # bytes; an old version larger than this is only kept if it can be moved instead of copied

Fact = tuple[Key, Version, bool]  # stamps, version, and whether the file is old enough to trust the stamps


class Rules:
    """What git ignores, answered from copies of the .gitignore files. So the rules a command has just written can be asked
    about before they are in the project."""

    def __init__(self, store: Store, folder: Path, own: str) -> None:
        self.store, self.folder, self.own = store, folder, own
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        (store.path / "info" / "exclude").write_text(EXCLUDES + own)
        self.have: dict[str, str] = {}
        self.nested: set[str] = set()  # repositories inside the project; there, only their own rules count
        self._answers: dict[str, bool] = {}

    def know(self, path: str, v: Version | None) -> None:
        want = v.id if v and v.stored and v.mode != LINK else ""
        if self.have.get(path, "") != want:
            self.have[path] = want
            self._answers.clear()
            disk = Disk(self.folder)
            if want:
                disk.write(path, self.store.get(want), 0o600)
            elif disk.stat(path):
                disk.remove(path)

    def repositories(self, nested: Iterable[str]) -> None:
        if self.nested != set(nested):
            self.nested = set(nested)
            self._answers.clear()

    def _ask(self, paths: Iterable[str], *how: str) -> Iterator[tuple[str, list[bytes]]]:
        """Asked as "./name", because a name that begins with a colon means something else to git."""
        groups: dict[str, list[str]] = {}
        for p in paths:
            top = max((n for n in self.nested if p.startswith(n + "/")), key=len, default="")
            groups.setdefault(top, []).append(p[len(top) + 1:] if top else p)
        for top, names in groups.items():
            (self.folder / top).mkdir(parents=True, exist_ok=True)
            out = self.store.git("check-ignore", *how, "-z", "--stdin", "--no-index", stdin=b"".join(b"./" + os.fsencode(p) + b"\0" for p in names), ok=(0, 1),
                                 env={"GIT_WORK_TREE": str(self.folder / top), "GIT_INDEX_FILE": str(self.store.path / "no-such-index")})
            yield top + "/" if top else "", out.split(b"\0")

    def ignored(self, paths: Iterable[str]) -> set[str]:
        paths = list(paths)
        if ask := [p for p in paths if p not in self._answers]:
            yes = {top + os.fsdecode(p[2:]) for top, out in self._ask(ask) for p in out if p}
            self._answers |= {p: p in yes for p in ask}
        return {p for p in paths if self._answers[p]}

    def users(self, paths: Iterable[str]) -> set[str]:
        """Which of these the project's or the user's own rules ignore, as opposed to ours."""
        ours, yes = EXCLUDES.count("\n"), set()
        for top, out in self._ask(paths, "-v"):
            for source, line, _, path in zip(out[::4], out[1::4], out[2::4], out[3::4], strict=False):
                if not (source.endswith(b"info/exclude") and int(line) <= ours):
                    yes.add(top + os.fsdecode(path[2:]))
        return yes


class Known:
    def __init__(self, root: Path, store: Store, own: Path, *, max_file: int = 50_000_000, ignore: str = "", index: Path | None = None, guarded: Callable[[str], bool] | None = None) -> None:
        """`own` is a folder for this object alone, if possible on the same file system as the project. `ignore`: the user's
        rules for every project. `guarded`: files that must never be treated as part of a folder nobody looks into."""
        self.root, self.store, self.max_file, self.guarded = root, store, max_file, guarded or _nothing
        self.disk = Disk(root)
        self.aside = own / "aside"
        self.aside.mkdir(parents=True, exist_ok=True, mode=0o700)
        leftovers(self.aside)
        self.movable = _one_mount(self.aside, root)
        exclude = root / ".git" / "info" / "exclude"
        self.rules = Rules(store, own / "rules", ignore + "\n" + (exclude.read_text(errors="replace") if exclude.is_file() and not exclude.is_symlink() else ""))
        self.known: dict[str, Fact] = {}  # the project's own files
        self.extra: dict[str, Fact] = {}  # files git ignores, as far as we have had to do with them
        self.nested: tuple[str, ...] = ()  # repositories inside the project
        self.tracked: set[str] = set()  # files git tracks although a rule ignores them, among others
        self.foreign = ""  # a file that belongs to someone else although we may write it
        self.tree = EMPTY_TREE  # names the content of all of the project's own files
        self.looked = 0.0  # when, and how long it took
        self.took = 0.0
        self._last = 0  # the same as a time stamp
        self._whole = False  # did the last look include ignored files?
        self._rules: tuple[dict[str, Version], set[str]] = {}, set()  # the .gitignore files and the repositories it found
        self._index = Tree()
        self._sorted: list[str] | None = None
        self._was: dict[str, list[tuple[int, Version | None]]] = {}  # path -> when it changed, and what was there until then
        self._file = index
        self._cache, self._never_built = self._recall()  # folders with a name like "build" that hold the project's own files

    # -- between sessions --------------------------------------------------------------------------

    def _recall(self) -> tuple[dict[str, list[int | str]], set[str]]:
        """What it says about contents is believed only if the store has them: the store may have been cleaned, or a power cut
        may have come between the two. Otherwise a version would count as kept that is not there."""
        try:
            data = json.loads(self._file.read_bytes()) if self._file else {}
            files: dict[str, list[int | str]] = {str(p): [*map(int, f[:6]), str(f[6]), int(f[7])] for p, f in data["files"].items()}
            absent = self.store.absent({name for f in files.values() if "-" not in (name := str(f[6]))})
            return {p: f for p, f in files.items() if f[6] not in absent}, set(map(str, data["never_built"]))
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, StoreError):
            return {}, set()

    def remember(self) -> None:
        """Only a help for the next start: if it is missing or old, files are read again."""
        if self._file and self._last:
            facts = {p: [*key, *v] for known in (self.known, self.extra) for p, (key, v, sure) in known.items() if sure}
            tmp = self._file.with_name(f"{self._file.name}.{os.getpid()}")
            try:
                self._never_built |= set(json.loads(self._file.read_bytes())["never_built"])  # another session may have found some
            except (OSError, ValueError, KeyError, TypeError):
                pass
            try:
                tmp.write_text(json.dumps({"files": facts, "never_built": sorted(self._never_built)}, separators=(",", ":")))
                os.replace(tmp, self._file)
            except (OSError, UnicodeError):
                tmp.unlink(missing_ok=True)

    # -- looking for changes made by others --------------------------------------------------------

    def _listing(self) -> tuple[set[str], tuple[str, ...]]:
        """The project's own files, that is, what git does not ignore, and the repositories found inside."""
        nested: list[str] = []

        def files(sub: str) -> Iterator[str]:
            out = self.store.git("ls-files", "-z", "--others", "--exclude-standard",
                                 env={"GIT_WORK_TREE": os.path.join(self.root, sub), "GIT_INDEX_FILE": str(self.store.path / "no-such-index")})
            for raw in out.split(b"\0"):
                name = os.fsdecode(raw)
                if name.endswith("/"):
                    nested.append(sub + name[:-1])
                    yield from files(sub + name)
                elif name:
                    yield sub + name

        for attempt in range(4):
            try:
                nested.clear()
                listed = set(files(""))
                self.tracked = self._tracked()
                return listed | {f for f in self.tracked - listed if is_file(self.disk.stat(f))}, tuple(sorted(nested))
            except StoreError:
                if attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))  # a folder vanished while git was reading it
        raise AssertionError("unreachable")

    def _tracked(self) -> set[str]:
        if not (self.root / ".git").exists():
            return set()
        p = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(self.root), "ls-files", "-z", "--cached"], capture_output=True, env=git_env(None), check=False)
        return {os.fsdecode(x) for x in p.stdout.split(b"\0") if x} if p.returncode == 0 else set()

    def _small_ignored(self) -> Iterator[str]:
        """Files like .env and a development database, but not dependencies and build output."""
        out = self.store.git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
                             env={"GIT_WORK_TREE": str(self.root), "GIT_INDEX_FILE": str(self.store.path / "no-such-index")})
        left = 2000
        for raw in out.split(b"\0"):
            name = os.fsdecode(raw)
            if not name or name.startswith(".git/") or (name.endswith("/") and self.is_built(name[:-1])):
                continue
            for f in self.disk.below(name[:-1]) if name.endswith("/") else (name,):
                if not (CACHES | {".git"}) & set(f.split("/")) and not f.endswith(".pyc") and not TEMPORARY.fullmatch(f.rsplit("/", 1)[-1]) and left:
                    left -= 1
                    yield f

    def look(self, *, ignored: bool = False) -> list[Change]:
        """Bring what we know up to date with the disk. Returns what changed since the last look, other than through us."""
        began, now = time.monotonic(), time.time_ns()
        listed, self.nested = self._listing()
        self.rules.repositories(self.nested)
        small = set(self._small_ignored()) - listed if ignored else set()
        unknown = {p for p in (*listed, *small) if p not in self.known and p not in self.extra}
        self.meet({"", *(os.path.dirname(p) for p in listed)}, listed)
        for path in [p for p in self.extra if p in listed]:  # the rules have changed, and the file is the same one
            self._move(path, self.extra, self.known)
        for path in [p for p in self.known if p not in listed and is_file(self.disk.stat(p))]:
            self._move(path, self.known, self.extra)
        changes = self._compare({p for p in listed if p.rsplit("/", 1)[-1] == ".gitignore"}, self.known, now, complete=False)
        hidden = {p for p in self.extra if p.rsplit("/", 1)[-1] == ".gitignore"}
        changes += self._compare(hidden, self.extra, now, complete=False)
        for path in hidden:
            if not is_file(self.disk.stat(path)):
                changes.append(Change(path, self.extra[path][1], None))
                self._set(self.extra, path, None)
        rules = {p: fact[1] for known in (self.known, self.extra) for p, fact in known.items() if self.rules.have.get(p)}, set(self.nested)
        steady = {p: v.id for p, v in rules[0].items()} == {p: v.id for p, v in self._rules[0].items()} and rules[1] == self._rules[1]
        new = set() if not self._last else unknown - small if steady else unknown - self._ignored_then(unknown)
        if self._last and self._whole:  # then ignored files were seen too, all but build output
            new |= unknown if steady else {p for p in unknown if not _in_built(p)}
        self._rules = rules
        changes += [Change(p, None, fact[1]) for p in new if p.rsplit("/", 1)[-1] == ".gitignore" and (fact := self.known.get(p) or self.extra.get(p)) and p not in {c.path for c in changes}]
        changes += self._compare(listed, self.known, now, new=new)
        if ignored:
            changes += self._compare(small, self.extra, now, new=new)
        self.tree = self._index.write(self.store)
        first = not self._last
        self._last, self._whole, self.looked, self.took = now, ignored, time.monotonic(), time.monotonic() - began
        if first and len(self.known) > len(self._cache) + 100:
            self.remember()
        return sorted(changes, key=lambda c: c.path)

    def _ignored_then(self, paths: set[str]) -> set[str]:
        """Which of these were ignored at the last look. The others would have been seen, so they are new."""
        then = Rules(self.store, self.rules.folder.with_name("rules-then"), self.rules.own)
        for path, v in self._rules[0].items():
            then.know(path, v)
        then.repositories(self._rules[1])
        return then.ignored(paths)

    def _compare(self, listed: set[str], known: dict[str, Fact], now: int, *, new: Container[str] = (), complete: bool = True) -> list[Change]:
        """`new`: these were not there before. For others we do not know, their stamps decide, because perhaps only the rules
        changed. `complete`: what is not listed is gone."""
        changes, todo, me, group = [], [], os.geteuid(), os.getegid()
        for path in listed:
            try:
                st = os.lstat(os.path.join(self.root, path))
            except (FileNotFoundError, NotADirectoryError):
                continue
            if (st.st_uid != me or st.st_gid != group) and not self.foreign and os.access(os.path.join(self.root, path), os.W_OK, follow_symlinks=False):
                self.foreign = path
            hit = known.get(path)
            if is_file(st) and not (hit and hit[2] and hit[0] == key_of(st)):
                todo.append((path, st))
        for (path, st), v in zip(todo, self._versions(todo), strict=True):
            hit = known.get(path)
            if v is None:
                continue  # it vanished between listing and reading
            self._set(known, path, (key_of(st), v, trusted(st, now)), at=st.st_ctime_ns + LAG)
            before = hit[1] if hit else None
            if not equal(before, v) and (hit or path in new or (self._last and st.st_ctime_ns >= self._last - LAG and not _in_built(path))):
                changes.append(Change(path, before, v))
        for path in [p for p in known if p not in listed] if complete else ():
            before = known[path][1]
            self._set(known, path, None)
            if not is_file(self.disk.stat(path)):
                changes.append(Change(path, before, None))
        return changes

    def meet(self, folders: Iterable[str], listed: Container[str] = ()) -> None:
        """A .gitignore that ignores itself, as tools put into their own folders, is not among the project's own files. It
        counts all the same."""
        for folder in folders:
            path = f"{folder}/.gitignore" if folder else ".gitignore"
            if path not in self.known and path not in self.extra and path not in listed and is_file(st := self.disk.stat(path)):
                assert st
                v, key = self.version(path)
                if v and key:
                    self._set(self.extra, path, (key, v, trusted(st, time.time_ns())), note=False)

    def before_command(self) -> None:
        """Ignored files are not looked at every time. Forget what is no longer so, or a file the user has deleted would pass
        for one that is deleted while the command runs."""
        for path, (key, _, _) in list(self.extra.items()):
            st = self.disk.stat(path)
            if st is None or key_of(st) != key:
                self._set(self.extra, path, None)
                if path.rsplit("/", 1)[-1] == ".gitignore":
                    self.meet([os.path.dirname(path)])

    # -- keeping track ---------------------------------------------------------------------------------

    def _move(self, path: str, source: dict[str, Fact], target: dict[str, Fact]) -> None:
        """From one table to the other. The file has not changed."""
        fact = source[path]
        self._set(source, path, None, note=False)
        self._set(target, path, fact, note=False)

    def _set(self, known: dict[str, Fact], path: str, fact: Fact | None, *, at: int = 0, note: bool = True) -> None:
        old = known.get(path)
        if note and self._last and not equal(old[1] if old else None, fact[1] if fact else None):
            self._was.setdefault(path, []).append((at or time.time_ns(), old[1] if old else None))
        if fact is None:
            known.pop(path, None)
        else:
            known[path] = fact
        if path.rsplit("/", 1)[-1] == ".gitignore":
            self.rules.know(path, fact[1] if fact else None)
        if known is self.known:
            self._sorted = None
            self._index.set(path, entry(self.store, fact[1]) if fact else None)
            parts = path.split("/")
            for i, part in enumerate(parts[:-1]):
                if fact and (part in CACHES or part in BUILT or VENV.fullmatch(part)):
                    self._never_built.add("/".join(parts[: i + 1]))

    def _then(self, path: str, since: int) -> Version | None:
        """What was there at a point in time."""
        for when, old in self._was.get(path, ()):
            if when > since:
                return old
        hit = self.known.get(path) or self.extra.get(path)
        return hit[1] if hit else None

    def _versions(self, todo: list[tuple[str, os.stat_result]]) -> list[Version | None]:
        out: list[Version | None] = []
        read = []
        for i, (path, st) in enumerate(todo):
            seen = self._cache.get(path)
            if seen and tuple(seen[:5]) == key_of(st):
                out.append(Version(*seen[5:]))  # type: ignore[arg-type]
            else:
                out.append(None)
                if stat.S_ISLNK(st.st_mode) or st.st_size <= self.max_file:
                    read.append(i)
                else:
                    out[i] = large(st)
        for i, sha in zip(read, self.store.put_all([partial(self.disk.read, todo[i][0]) for i in read]), strict=True):
            path, st = todo[i]
            if sha:
                out[i] = Version(LINK if stat.S_ISLNK(st.st_mode) else stat.S_IMODE(st.st_mode), sha, st.st_size)
            else:
                out[i] = large(st) if self.disk.stat(path) else None  # not readable, or gone
        return out

    def version(self, path: str) -> tuple[Version | None, Key | None]:
        """What is on the disk now. Its content is in the store afterwards, or it can only be moved."""
        st = self.disk.stat(path)
        if st is None or not is_file(st):
            return None, None
        key = key_of(st)
        hit = self.known.get(path) or self.extra.get(path)
        if hit and hit[2] and hit[0] == key:
            return hit[1], key
        return self._versions([(path, st)])[0], key

    def learn(self, path: str, v: Version | None) -> None:
        """Remember what we did ourselves, so that nobody takes it for someone else's change."""
        st = self.disk.stat(path)
        fact = (key_of(st), v, False) if v and st and v.mode != FOLDER else None
        self._set(self.known if path in self.known else self.extra, path, fact)

    def sort_in(self) -> None:
        """A file that is new is the project's own unless the rules ignore it."""
        ignored = self.rules.ignored(self.extra) - self.tracked
        for path in [p for p in self.extra if p not in ignored]:
            self._move(path, self.extra, self.known)
        self.tree = self._index.write(self.store)

    # -- which kind of file ------------------------------------------------------------------------

    def uncovered(self, layers: bool) -> list[str]:
        """Files whose old versions cannot be kept: large ones, where they cannot be moved aside before they change."""
        if self.movable and layers:
            return []
        return sorted(p for p, (_, v, _) in self.known.items() if not v.stored and (not layers or v.size > COPY_LIMIT))

    def small_ignored(self) -> list[str]:
        return [*self._small_ignored()]

    def is_built(self, path: str, source: Path | None = None) -> bool:
        """Dependencies, build output and caches: what a tool can make again, so no old versions are kept and nobody looks at
        single files. Judged by the name, because a command chooses what it puts into a folder."""
        name = path.rsplit("/", 1)[-1]
        if path in self._never_built or self.has_own(path):
            return False  # whatever the rules say now, the project's own files are or were in there
        if name in CACHES:
            built = True
        elif VENV.fullmatch(name):
            built = bool(self.disk.stat(f"{path}/pyvenv.cfg")) or (source is not None and (source / "pyvenv.cfg").is_file())
        else:
            built = name in BUILT and bool(self.rules.ignored([f"{path}/x"]))
        return built and not self.holds_guarded(path)

    def holds_guarded(self, folder: str) -> bool:
        return self.guarded(f"{folder}/x") or self.guarded(folder) or (self.guarded is not _nothing and any(self.guarded(f) for f in self.disk.below(folder)))

    def has_own(self, folder: str) -> bool:
        if self._sorted is None:
            self._sorted = sorted(self.known)
        i = bisect.bisect_left(self._sorted, folder + "/")
        return i < len(self._sorted) and self._sorted[i].startswith(folder + "/")


def _in_built(path: str) -> bool:
    """Below a folder that may have been build output, which nobody looked into."""
    return any(part in BUILT or part in CACHES or VENV.fullmatch(part) for part in path.split("/")[:-1])


def _nothing(path: str) -> bool:
    return False


def is_file(st: os.stat_result | None) -> bool:
    """A regular file or a link, as opposed to nothing, a folder or a pipe."""
    return st is not None and (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode))


def trusted(st: os.stat_result, now: int) -> bool:
    """Could the file change again without its stamps showing it?"""
    coarse = st.st_mtime_ns % 10**9 == 0 and st.st_ctime_ns % 10**9 == 0
    return now - max(st.st_mtime_ns, st.st_ctime_ns) > (COARSE if coarse else RACY)


def _one_mount(a: Path, b: Path) -> bool:
    """Can a file be moved between the two without copying it?"""
    if os.stat(a).st_dev != os.stat(b).st_dev:
        return False
    if not os.path.isdir("/proc/self/fdinfo"):
        return True

    def mount(p: Path) -> str:
        fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return next((x for x in Path(f"/proc/self/fdinfo/{fd}").read_text().split("\n") if x.startswith("mnt_id")), "")
        finally:
            os.close(fd)

    return mount(a) == mount(b)
