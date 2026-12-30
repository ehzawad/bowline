"""What a command wants to change in the project, and how any version of a file gets back to its place.

A command does not work on the project itself. It works on a layer over it (`sandbox/bwrap.py`), and what it wrote is read
here, looked at, and only then carried over. Four things follow that no amount of watching afterwards could give:

* What changed is known exactly. An edit the user saved at the same moment is not in the layer, so it is never taken for the
  agent's work and undo never touches it.
* A refused change is one that does not happen, not one that is put back.
* Nothing is overwritten or deleted before its old version is safe, whether git ignores the file or not. The one exception
  is what a tool can make again (dependencies, build output, caches); results and reports name those folders.
* A command that is interrupted, or dies with bowline, has changed no file.

Commands, the edit tools and undo all go the same way: first a `Plan`, which is written to the log, then `carry_over`. For each
file that means "make it B, provided it is still A". If it is no longer A, the two are merged when it is text and the changes do
not touch each other; otherwise the file stays as it is and the other version is kept. Every path is on its own: one that cannot
be written is named, and the others go on.

Where commands cannot run on a layer, they work on the project, and `look` compares it with how it was before. That is weaker,
and results say so.
"""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from . import gitcode
from .disk import Disk, discard
from .known import CACHES, COPY_LIMIT, LAG, QUIET, Known, is_file
from .store import StoreError
from .versions import (
    FOLDER,
    LINK,
    STAND_IN,
    Change,
    Done,
    Entry,
    Folder,
    Key,
    Plan,
    Version,
    Want,
    entry,
    equal,
    from_entry,
    large,
    same,
)

__all__ = ["CACHES", "QUIET", "Files"]
_NONE = Version(0, "", 0)
WHOLE = 300  # a deleted folder with more ignored files than this is moved aside as one


class Files(Known):
    # -- what a command wants ----------------------------------------------------------------------

    def plan(self, upper: Path, since: int) -> Plan:
        """Read the layer of a command that was started at `since`. Nothing is changed here."""
        plan = Plan(since, upper)
        nested = set(self.rules.nested)
        self.meet(_folders(upper))
        for rel, st in _named(upper, ".gitignore"):  # whether the other new files are ignored depends on these
            self.rules.know(rel, Version(0o644, self.store.put((upper / rel).read_bytes()), 0) if stat.S_ISREG(st.st_mode) else None)
        for rel, st in _named(upper, ".git"):
            if stat.S_ISDIR(st.st_mode) and "/" in rel:
                nested.add(rel.rsplit("/", 1)[0])
        self.rules.repositories(nested)
        mine, now = stat.S_IMODE(upper.stat().st_mode), self.root.stat()
        if mine != stat.S_IMODE(now.st_mode) and now.st_ctime_ns < since:
            plan.folders.append((".", stat.S_IMODE(now.st_mode), mine))
        self._walk(plan, upper, "", True, False)
        self._read_new(plan)
        return plan

    def glance(self, upper: Path) -> list[str]:
        """Names of what a layer holds, without reading it. Build output and caches are left out."""
        out = []
        for at, folders, files in os.walk(upper):
            rel = os.path.relpath(at, upper)
            folders[:] = [f for f in folders if not self.is_built(os.path.normpath(os.path.join(rel, f))) and f != ".git"]
            out += [os.path.normpath(os.path.join(rel, f)) for f in files]
        return sorted(p for p in out if not p.endswith(".pyc"))

    def _walk(self, plan: Plan, upper: Path, rel: str, here: bool, replaced: bool) -> None:
        """`here`: the project has this folder too. `replaced`: not a changed folder but a new one in its place."""
        names = set()
        for e in sorted(os.scandir(upper / rel if rel else upper), key=lambda e: e.name):
            path, source, st = f"{rel}/{e.name}" if rel else e.name, Path(e.path), e.stat(follow_symlinks=False)
            names.add(e.name)
            below = self.disk.stat(path) if here else None
            if _whiteout(st):
                self._gone(plan, path)
            elif stat.S_ISDIR(st.st_mode):
                if st.st_mode & 0o700 != 0o700:
                    source.chmod(0o700)  # or nothing could be read or moved out of it; the plan has the real permissions
                both = below is not None and stat.S_ISDIR(below.st_mode)
                new = replaced or _opaque(source)
                if below and not both:
                    self._gone(plan, path)
                if e.name == ".git":
                    plan.repos.append((path, source, not both))
                elif self.is_built(path, source):
                    plan.built.append((path, source, new or not both))
                else:
                    mode, was = stat.S_IMODE(st.st_mode), stat.S_IMODE(below.st_mode) if both and below else None
                    if mode != was:
                        plan.folders.append((path, was, mode))
                    self._walk(plan, upper, path, both, both and new)
            elif is_file(st):
                if below and not is_file(below):
                    self._gone(plan, path)
                plan.wants.append(self._want(plan, path, Version(0, "", 0), source))
            else:
                plan.odd.append(path)
        if replaced and here:
            for name in self.disk.names(rel):
                if name not in names:
                    self._gone(plan, f"{rel}/{name}")

    def _gone(self, plan: Plan, path: str) -> None:
        st = self.disk.stat(path)
        if st is None:
            return
        if is_file(st):
            plan.wants.append(self._want(plan, path, None))
        elif not stat.S_ISDIR(st.st_mode):
            plan.trash.append(path)
        elif self.is_built(path):
            plan.built.append((path, None, True))
        elif path.endswith("/.git") or (self.movable and self._big_and_ignored(plan, path)):  # in one piece; half a repository is worth nothing
            whole = Version(FOLDER, f"{st.st_ino}-{time.time_ns()}", 0)
            plan.wants.append(Want(path, whole, None, whole, None))
        else:
            for name in self.disk.names(path):
                self._gone(plan, f"{path}/{name}")
            plan.emptied.append((path, stat.S_IMODE(st.st_mode)))

    def _big_and_ignored(self, plan: Plan, path: str) -> bool:
        return not self.has_own(path) and not self.holds_guarded(path) and sum(1 for _, _ in zip(self.disk.below(path), range(WHOLE + 1), strict=False)) > WHOLE and self._newest(path) < plan.since - LAG

    def _newest(self, folder: str) -> int:
        """When something in a folder was last changed."""
        return max((st.st_ctime_ns for f in self.disk.below(folder) if (st := self.disk.stat(f))), default=0)

    def _want(self, plan: Plan, path: str, after: Version | None, source: Path | None = None) -> Want:
        """The command started from the file as it was then. If it has changed since, that is not what is there now."""
        before, key = self.version(path)
        return Want(path, before, key, before if key and key[1] < plan.since - LAG else self._then(path, plan.since), after, source)

    def _read_new(self, plan: Plan) -> None:
        """Store the new contents, and drop what turns out to be no change."""
        todo = [w for w in plan.wants if w.source]
        stats = [os.lstat(w.source) for w in todo if w.source]
        small = [i for i, st in enumerate(stats) if stat.S_ISLNK(st.st_mode) or st.st_size <= self.max_file]
        ids = dict(zip(small, self.store.put_all([partial(_content, w.source) for i in small if (w := todo[i]).source]), strict=True))
        for i, (w, st) in enumerate(zip(todo, stats, strict=True)):
            sha = ids.get(i)
            w.after = Version(LINK if stat.S_ISLNK(st.st_mode) else st.st_mode & 0o777, sha, st.st_size) if sha else large(st)
            if equal(w.base, w.after) and w.after.mode != LINK and equal(w.before, w.after):
                plan.touched.append((w.path, w.key, st))
        plan.wants = [w for w in plan.wants if not equal(w.base, w.after)]  # what the command left as it found it, whatever is there now
        if not self.movable:
            plan.lose = [w for w in plan.wants if w.before and not w.before.stored and w.before.size > COPY_LIMIT]
            plan.wants = [w for w in plan.wants if w not in plan.lose]

    def edits(self, new: dict[str, tuple[Version | None, bytes]]) -> Plan:
        """Give files new contents, each made from the version named."""
        plan = Plan()
        for path, (base, data) in new.items():
            before, key = self.version(path)
            mode = before.mode if before and before.mode != LINK else 0o666 & ~_umask()
            plan.wants.append(Want(path, before, key, base, Version(mode, self.store.put(data), len(data))))
        return plan

    def accepted(self, changes: Iterable[Change]) -> Plan:
        """Do what was held back before."""
        return Plan(wants=[Want(c.path, now, key, c.before, c.after) for c in changes for now, key in [self.version(c.path)]])

    def undo(self, changes: Iterable[Change], folders: Iterable[Folder] = ()) -> Plan:
        """Every file gets back what it had before, provided it is still what the change made of it."""
        folders = list(folders)
        plan = Plan(folders=sorted((p, new, old) for p, old, new in folders if old is not None), emptied=[(p, new) for p, old, new in folders if old is None and new is not None])
        for c in changes:
            if c.before and c.before.mode == FOLDER:
                plan.wants.append(Want(c.path, None, None, None, c.before, self.aside / c.before.id))
            elif c.after and c.after.mode == FOLDER:
                plan.wants.append(Want(c.path, c.after, None, c.after, None))
            else:
                now, key = self.version(c.path)
                if not equal(now, c.before):
                    plan.wants.append(Want(c.path, now, key, c.after, c.before))
        return plan

    # -- changing the project ----------------------------------------------------------------------

    def carry_built(self, upper: Path, since: int) -> Done:
        """From the layer of a check, keep only build output and caches, so that the next run does not start from nothing. What
        the user's git would then show as new is not kept: it was not the user who ran this."""
        plan = Plan(since, upper)
        self._walk(plan, upper, "", True, False)
        fine = self.rules.users(f"{path}/x" for path, _, _ in plan.built)
        return self.carry_over(Plan(since, upper, built=[b for b in plan.built if f"{b[0]}/x" in fine]))

    def carry_over(self, plan: Plan, done: Done | None = None) -> Done:
        """Make the project what the plan says. `done` is filled in as things happen, so that it is true at any moment."""
        done = Done() if done is None else done
        self.arrive(plan)
        own, layer = {w.path for w in plan.wants if w.path in self.known}, Disk(plan.upper)
        for path, _, _ in plan.repos:
            done.left_out |= gitcode.tame(layer, gitcode.in_repository(layer, path), root=self.root)
        for path, source, _ in plan.built:
            done.left_out |= gitcode.tame(layer, gitcode.in_folder(layer, path, self.disk), root=self.root) if source else {}
        if plan.again:
            self._take_stock(plan, done)
        self._clear(plan, done)
        self._fill(plan, done)
        self.sort_in()
        done.unwritten = [Change(w.path, w.before, w.after) for w in plan.wants if w.path in done.trouble and (w.after is None or w.after.stored)]
        if plan.built:
            self._built = time.time_ns()
        done.changes.sort(key=lambda c: c.path)
        done.kept_back.sort(key=lambda c: c.path)
        done.ignored = sorted(c.path for c in done.changes if c.path not in own and c.path not in self.known and (c.before or c.after or _NONE).mode != FOLDER)
        self.drop()
        return done

    def _take_stock(self, plan: Plan, done: Done) -> None:
        """What had been done before a crash and leaves no other trace."""
        for folder in {w.path.rpartition("/")[0] for w in plan.wants}:
            self._try(done, folder, partial(self.disk.sweep, folder))
        for path in plan.placed:
            if path.rsplit("/", 1)[-1] == ".git":
                self._made_repository(path, done)
            elif path.rsplit("/", 1)[-1] not in QUIET:
                done.built[path] = sum(1 for _ in self.disk.below(path)) or 1

    def _clear(self, plan: Plan, done: Done) -> None:
        """Whatever goes, goes first, because something new may come in its place."""
        for w in plan.wants:
            if w.after is None:
                self._try(done, w.path, partial(self._put, plan, w, done))
        for path, source, whole in plan.built:
            if source is None:
                self._try(done, path, partial(self._build, plan, path, None, whole, done))
        for path in plan.trash:
            self._try(done, path, partial(self.disk.remove, path))
        for path, mode in sorted(plan.emptied, key=lambda p: -p[0].count("/")):
            self._try(done, path, partial(self._empty, plan, path, mode, done))

    def _fill(self, plan: Plan, done: Done) -> None:
        for path, old, new in plan.folders:
            if old is None and new is not None:
                self._try(done, path, partial(self._folder, plan, path, new, done))
        for path, source, whole in plan.built:
            if source is not None:
                self._try(done, path, partial(self._build, plan, path, source, whole, done))
        coming = [(os.lstat(w.source).st_mtime_ns if w.source and os.path.lexists(w.source) else 0, i, w) for i, w in enumerate(plan.wants) if w.after is not None]
        for *_, w in sorted(coming, key=lambda x: x[:2]):  # in the order they were written in, so that what was made from what can still be told
            self._try(done, w.path, partial(self._put, plan, w, done))
        for path, folder, made in plan.repos:
            self._try(done, path, partial(self._repository, path, folder, made, done))
        for path, old, new in reversed(plan.folders):
            if new is not None and (old is not None or new & 0o700 != 0o700):
                self._try(done, path, partial(self._permissions, path, old, new, done))
        for path, key, st in plan.touched:
            self._try(done, path, partial(self._touch, plan, path, key, st))

    _built = 0  # when we last brought in build output

    def drop(self) -> None:
        """Done with a plan, carried over or not. The rules are again those of the project."""
        self.rules.repositories(self.nested)
        for path in list(self.rules.have):
            hit = self.known.get(path) or self.extra.get(path)
            self.rules.know(path, hit[1] if hit else None)

    def _try(self, done: Done, path: str, what: Callable[[], None]) -> None:
        """One path at a time. What goes wrong with one is no reason to lose the others."""
        for last in (False, True):
            try:
                if last:
                    with self._opened(path):
                        what()
                else:
                    what()
                return
            except PermissionError as err:
                if last:
                    done.trouble[path] = err.strerror or str(err)
            except (OSError, StoreError, ValueError) as err:
                done.trouble[path] = (err.strerror if isinstance(err, OSError) else None) or str(err)
                return

    @contextmanager
    def _opened(self, path: str) -> Iterator[None]:
        """A command can open a folder, work in it and close it again. So can we."""
        closed = []
        parts = path.split("/")
        for i in range(1, len(parts)):
            folder = "/".join(parts[:i])
            st = self.disk.stat(folder)
            if st and stat.S_ISDIR(st.st_mode) and st.st_mode & 0o300 != 0o300 and st.st_uid == os.geteuid():
                self.disk.mode(folder, stat.S_IMODE(st.st_mode) | 0o700)
                closed.append((folder, stat.S_IMODE(st.st_mode)))
        try:
            yield
        finally:
            for folder, mode in reversed(closed):
                if self.disk.is_folder(folder):
                    self.disk.mode(folder, mode)

    # -- single files -----------------------------------------------------------------------------------

    def _put(self, plan: Plan, w: Want, done: Done) -> None:
        """Make it `after`, provided it is still `base`."""
        if (w.before and w.before.mode == FOLDER) or (w.after and w.after.mode == FOLDER):
            self._put_folder(plan, w, done)
            return
        for _ in range(5):
            now, key = self.version(w.path)
            after, source, merged = w.after, w.source, False
            if equal(now, after) or (plan.again and now and after and _alike(now, after)):
                if plan.again:  # it was done before the crash
                    self.learn(w.path, now)
                    done.changes.append(Change(w.path, w.before, now))
                return
            if plan.again and now is None and w.before and not w.before.stored and (self.aside / w.before.id).exists():
                done.changes.append(Change(w.path, w.before, self._place(w.path, w.before, after, source, w.lose)))  # half of it was done
                return
            if not same(now, w.base) and not (now and w.base and not self.movable and _alike(now, w.base)):
                after, source, merged = self.merged(now, w.base, after), None, True
                if after is None:
                    break
                if equal(now, after):
                    return  # what it did is there already
            if after and now is None and self.disk.is_folder(w.path) and not self.disk.remove_empty(w.path):
                if not self.is_built(w.path):
                    break  # someone keeps a folder there now
                self._put_built(w.path, None, True)
            if after and now is None and not self._parents(w.path, done):
                break  # someone has a file there now
            if self.version(w.path)[1] != key:
                continue  # someone saved it in this very moment
            done.changes.append(Change(w.path, now, self._place(w.path, now, after, source, w.lose)))
            done.merged += [w.path] if merged else []
            return
        done.kept_back.append(Change(w.path, self.version(w.path)[0], w.after))

    def merged(self, mine: Version | None, base: Version | None, other: Version | None) -> Version | None:
        """Three-way merge. None if both changed the same lines, or if it is not text."""
        if not (mine and base and other) or LINK in (mine.mode, base.mode, other.mode) or not (mine.stored and base.stored and other.stored):
            return None
        data = self.store.merge(self.store.get(mine.id), self.store.get(base.id), self.store.get(other.id))
        return None if data is None else Version(other.mode if other.mode != base.mode else mine.mode, self.store.put(data), len(data))

    def _place(self, path: str, before: Version | None, after: Version | None, source: Path | None, lose: bool) -> Version | None:
        """Returns the version that is there now: a large one has a new name if it had to be copied."""
        old = self.disk.stat(path)
        aside = self.aside / before.id if old and before and not before.stored and not lose else None
        if aside:
            self.disk.send(path, aside)
        elif after is None and old:
            self.disk.remove(path)
        try:
            if after is None:
                pass
            elif source is not None and os.path.lexists(source):
                _unmark(source)
                self.disk.bring(source, path)
            elif not after.stored:
                if not (kept := self.aside / after.id).exists():
                    raise OSError(errno.ENOENT, "it was too large to be kept")
                self.disk.bring(kept, path)
            elif after.mode == LINK:
                self.disk.link(path, self.store.get(after.id))
            else:
                self.disk.write(path, self.store.get(after.id), after.mode)
        except BaseException:
            if aside and self.disk.stat(path) is None:
                self.disk.bring(aside, path)  # the old version is better than none
            raise
        if after and after.stored:
            self._tell_apart(path, old)
        elif after and (st := self.disk.stat(path)):
            after = large(st)
        self.learn(path, after)
        return after

    def _parents(self, path: str, done: Done) -> bool:
        """Someone may have removed the folder that a file goes to. False if there is something else in its place."""
        above = path.split("/")[:-1]
        for i in range(1, len(above) + 1):
            st = self.disk.stat(folder := "/".join(above[:i]))
            if st is None and self.disk.folder(folder, mode := 0o777 & ~_umask()):
                done.folders.append((folder, None, mode))
            elif st and not stat.S_ISDIR(st.st_mode):
                return False
        return True

    def _tell_apart(self, path: str, old: os.stat_result | None) -> None:
        """Python and other tools take a file for unchanged if it has the same size and was written in the same second. A quick
        second edit would then be tested in its first version. So a new version is always at least a second younger."""
        new = self.disk.stat(path) if old else None
        if old and new and stat.S_ISREG(new.st_mode) and 0 <= (behind := old.st_mtime_ns // 10**9 - new.st_mtime_ns // 10**9) < 60:
            self.disk.touch(path, new, later=behind + 1)

    def _arrives_late(self, plan: Plan, written: int) -> bool:
        """Build tools compare time stamps. A file that a command wrote a while ago gets into the project only now, and may be
        older than something built in the meantime from the version before it; it would then never be built. So it gets the
        time of its arrival, unless the command chose the time itself, or built something from the file."""
        return written >= plan.since > 0 and (not plan.built or written <= self._built)

    def arrive(self, plan: Plan) -> None:
        """Set those times. A large file is known by its time, so this comes before the plan is written down."""
        if plan.dated or plan.again:
            return
        plan.dated, now = True, time.time_ns()
        late = [(st.st_mtime_ns, i, w) for i, w in enumerate(plan.wants) if w.source and self._arrives_late(plan, (st := os.lstat(w.source)).st_mtime_ns)]
        for n, (written, _, w) in enumerate(sorted(late, key=lambda x: x[:2])):
            assert w.source
            os.utime(w.source, ns=(written, now + 1000 * n), follow_symlinks=False)
            if w.after and not w.after.stored:
                w.after = large(os.lstat(w.source))

    def _touch(self, plan: Plan, path: str, key: Key | None, st: os.stat_result) -> None:
        v, now = self.version(path)
        if v and now == key:
            self.disk.touch(path, st, at=time.time_ns() if self._arrives_late(plan, st.st_mtime_ns) else 0)
            self.learn(path, v)

    # -- folders ------------------------------------------------------------------------------------------

    def _empty(self, plan: Plan, path: str, mode: int, done: Done) -> None:
        if self.disk.remove_empty(path) or (plan.again and self.disk.stat(path) is None):
            done.folders.append((path, mode, None))
        elif self.disk.is_folder(path) and not self.disk.names(path):
            raise PermissionError(errno.EACCES, "it could not be removed")

    def _folder(self, plan: Plan, path: str, mode: int, done: Done) -> None:
        if self.disk.folder(path, mode | 0o700) or plan.again:
            done.folders.append((path, None, mode))

    def _permissions(self, path: str, old: int | None, mode: int, done: Done) -> None:
        if path == ".":
            os.chmod(self.root, mode)
        elif self.disk.is_folder(path):
            self.disk.mode(path, mode)
        if old is not None:
            done.folders.append((path, old, mode))

    def _put_folder(self, plan: Plan, w: Want, done: Done) -> None:
        """A folder with very many ignored files, or a repository, is moved in one piece, out of the project or back."""
        if w.before:
            kept, there = self.aside / w.before.id, self.disk.stat(w.path)
            if there is None:
                if plan.again and kept.exists():
                    done.changes.append(Change(w.path, w.before, None))
                return
            since = int(w.before.id.split("-")[1])
            if self._worked_in(w.path, since) if w.path.rsplit("/", 1)[-1] == ".git" else self._newest(w.path) > since:
                done.kept_back.append(Change(w.path, w.before, None))  # someone has worked there since
                return
            self.disk.send(w.path, kept)
            done.changes.append(Change(w.path, w.before, None))
        elif w.after:
            kept = self.aside / w.after.id
            if not kept.is_dir():
                if not (plan.again and self.disk.is_folder(w.path)):
                    raise OSError(errno.ENOENT, "it is not kept any more")
            elif self.disk.stat(w.path) is None or self.disk.remove_empty(w.path):
                self.disk.bring(kept, w.path)
            elif w.path.rsplit("/", 1)[-1] == ".git":  # there is another repository now, and half of each is worth nothing
                done.kept_back.append(Change(w.path, None, w.after))
                return
            else:  # someone has made a new folder in its place: put back what that does not have
                left = 0
                for f in list(Disk(kept.parent).below(kept.name)):
                    rel = f"{w.path}/{f.split('/', 1)[1]}"
                    if self.disk.stat(rel):
                        left += 1
                    else:
                        self.disk.bring(kept.parent / f, rel)
                if left:
                    done.trouble[w.path] = f"there is a new folder of that name. {left} files that it has too were not put back; they are in {kept}"
            done.changes.append(Change(w.path, None, w.after))
            if kept.is_dir() and w.path not in done.trouble:
                discard(kept)  # it had to be copied

    def _worked_in(self, repo: str, since: int) -> bool:
        """Has a repository got commits since then? By the times that a copy keeps."""
        return any((st := self.disk.stat(f"{repo}/{name}")) and st.st_mtime_ns > since for name in ("logs/HEAD", "packed-refs", "refs/heads"))

    def _repository(self, path: str, source: Path, new: bool, done: Done) -> None:
        if new and self.disk.stat(path):
            raise OSError(errno.EEXIST, "someone else has made a repository there")
        self._put_built(path, source, new)
        if new:
            self._made_repository(path, done)

    def _made_repository(self, path: str, done: Done) -> None:
        if st := self.disk.stat(path):
            done.changes.append(Change(path, None, Version(FOLDER, f"{st.st_ino}-{time.time_ns()}", 0)))

    # Build output is replaced and not kept. Whole folders are moved, so a hundred thousand files take no longer than one.

    def _build(self, plan: Plan, path: str, source: Path | None, whole: bool, done: Done) -> None:
        quiet = path.rsplit("/", 1)[-1] in QUIET
        if source and not whole and not plan.again and self._in_use(path, source, plan.since):
            done.dropped += [] if quiet else [path]
            return
        if source is None and plan.again and self._newest(path) > plan.since:
            return  # it was removed before the crash, and somebody has built it again
        count = self._put_built(path, source, whole)
        if not quiet:
            done.built[path] = count

    def _put_built(self, path: str, source: Path | None, whole: bool) -> int:
        count, old = 0, self.disk.stat(path)
        folder = source is not None and source.is_dir() and not source.is_symlink()
        if old and (whole or not folder or not stat.S_ISDIR(old.st_mode)):
            if self.movable:
                self.disk.send(path, bin_ := self.aside / f"old-{time.monotonic_ns()}")
                discard(bin_) if stat.S_ISDIR(old.st_mode) else bin_.unlink()
            else:
                self.disk.remove_folder(path) if stat.S_ISDIR(old.st_mode) else self.disk.remove(path)
        if source is None:
            return 0
        if whole or not folder:
            count = 0 if folder else 1
            _unmark(source)
            for at, folders, files in os.walk(source):
                for name in (*folders, *files):
                    inner = Path(at, name)
                    if _whiteout(os.lstat(inner)):
                        inner.unlink()  # a mark for a file that is not there any more
                    else:
                        _unmark(inner)
                        count += name in files
            self.disk.bring(source, path)
            self._tell_apart(path, old)
            return count
        for e in os.scandir(source):
            inner_path, here, st = f"{path}/{e.name}", self.disk.stat(f"{path}/{e.name}"), e.stat(follow_symlinks=False)
            if _whiteout(st):
                self._put_built(inner_path, None, True)
                count += 1
            elif not (stat.S_ISSOCK(st.st_mode) or stat.S_ISFIFO(st.st_mode)):
                count += self._put_built(inner_path, Path(e.path), here is None or not stat.S_ISDIR(here.st_mode) or _opaque(Path(e.path)))
        return count

    def _in_use(self, path: str, source: Path, since: int) -> bool:
        """Has someone else written to this build output since the command started? Two builds mixed together are worse than
        either of them."""
        for at, _, files in os.walk(source):
            for f in files:
                st = self.disk.stat(os.path.join(path, os.path.relpath(os.path.join(at, f), source)))
                if st and st.st_ctime_ns >= since:
                    return True
        return False

    # -- other versions of the tree ----------------------------------------------------------------

    def since(self, tree: str, ours: Iterable[Change] = ()) -> list[Change]:
        """What others have changed since the project was in this state, while nobody was looking. `ours`: what we have
        changed ourselves since then."""
        mine, out = {c.path: c for c in ours}, []
        for path, (a, b) in sorted(self.differing(tree, self.tree).items()):
            if c := mine.get(path):
                if a != (entry(self.store, c.before) if c.before else None):
                    out.append(Change(path, from_entry(self.store, a), c.before))  # then we merged the two
            elif b or not self.disk.stat(path):
                out.append(Change(path, from_entry(self.store, a), from_entry(self.store, b)))
        return out

    def differing(self, a: str, b: str) -> dict[str, tuple[Entry | None, Entry | None]]:
        """Files that differ between two trees, with what each has."""
        out: dict[str, tuple[Entry | None, Entry | None]] = {}
        if a != b:
            raw = self.store.git("diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", a, b).split(b"\0")
            for i in range(0, len(raw) - 1, 2):
                m1, m2, s1, s2, _ = raw[i].decode().lstrip(":").split()
                out[os.fsdecode(raw[i + 1])] = (m1, s1) if int(m1) else None, (m2, s2) if int(m2) else None
        return out

    def lay_out(self, versions: dict[str, Entry | None], into: Path) -> list[str] | None:
        """Write versions of files into an empty folder. Returns the ones that are absent in that version, or None if one was
        too large to be kept."""
        disk = Disk(into)
        for path, e in versions.items():
            if e:
                data = self.store.get(e[1])
                if data.startswith(STAND_IN.encode()):
                    return None
                if e[0] == "120000":
                    disk.link(path, data)
                else:
                    disk.write(path, data, 0o755 if e[0] == "100755" else 0o644)
        return [p for p, e in versions.items() if e is None]


def _alike(a: Version, b: Version) -> bool:
    """The same large file, although it had to be copied to its place."""
    return not a.stored and not b.stored and a.mode == b.mode and a.id.rsplit("-", 1)[0] == b.id.rsplit("-", 1)[0]


def _content(p: Path) -> bytes:
    return os.fsencode(os.readlink(p)) if p.is_symlink() else p.read_bytes()


def _whiteout(st: os.stat_result) -> bool:
    """The mark overlayfs leaves for something that was deleted."""
    return stat.S_ISCHR(st.st_mode) and st.st_rdev == 0


def _opaque(folder: Path) -> bool:
    """The mark overlayfs puts on a folder that replaces the one below it."""
    try:
        return os.getxattr(folder, "user.overlay.opaque", follow_symlinks=False) == b"y"
    except OSError:
        return False


def _unmark(path: Path) -> None:
    """Remove the marks of overlayfs, which mean nothing outside a layer, and any right to run as the file's owner."""
    st = os.lstat(path)
    if stat.S_ISREG(st.st_mode) and st.st_mode & 0o6000:
        os.chmod(path, st.st_mode & 0o777)
    try:
        marks = [name for name in os.listxattr(path, follow_symlinks=False) if name.startswith("user.overlay.")]
    except OSError:
        return  # a file system without such marks
    if marks:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        if not mode & 0o200:
            os.chmod(path, mode | 0o200)  # marks can only be removed from what may be written
        for name in marks:
            os.removexattr(path, name, follow_symlinks=False)
        if not mode & 0o200:
            os.chmod(path, mode)


def _named(top: Path, name: str) -> Iterator[tuple[str, os.stat_result]]:
    """Everything called `name`, outside dependencies."""
    for folder in _folders(top):
        path = f"{folder}/{name}" if folder else name
        if os.path.lexists(top / path):
            yield path, os.lstat(top / path)


def _folders(top: Path) -> Iterator[str]:
    """The folders of a layer, outside dependencies; "" for the uppermost."""
    for d, folders, _ in os.walk(top):
        yield "" if d == str(top) else os.path.relpath(d, top)
        folders[:] = [f for f in folders if f not in CACHES and f != ".git"]


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask
