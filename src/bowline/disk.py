"""Files below one folder, reached without ever passing through a symbolic link.

bowline has all of the user's rights; the commands it runs do not. A command can replace a folder of the project by a link
to ~/.claude, and a program that later writes "folder/settings.json" by name then writes there, on the command's behalf and
outside its box. So every part of a path is opened relative to the part before it, and a link on the way is refused.

Writes go to a new file next to the old one, which is then renamed over it. A crash leaves the old file or the new one.
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
AWAY = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)  # nothing there, or a link or file where a folder should be


class Missing(Exception):
    """There is no such file."""


FULL = (errno.ENOSPC, errno.EDQUOT)


class Disk:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextmanager
    def _at(self, rel: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
        """The folder that holds `rel`, open, and the last part of the name."""
        *folders, name = rel.split("/")
        if any(p in ("", ".", "..") for p in (*folders, name)):
            raise ValueError(f"not a path inside the project: {rel!r}")
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for part in folders:
                if create:
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                inner = os.open(part, FOLDER, dir_fd=fd)
                os.close(fd)
                fd = inner
            yield fd, name
        finally:
            os.close(fd)

    # -- looking -----------------------------------------------------------------------------------

    def stat(self, rel: str) -> os.stat_result | None:
        """None when it is not there. A path that leads through a link is not there either."""
        try:
            with self._at(rel) as (fd, name):
                return os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as err:
            if err.errno in AWAY:
                return None
            raise

    def is_folder(self, rel: str) -> bool:
        st = self.stat(rel)
        return st is not None and stat.S_ISDIR(st.st_mode)

    def read(self, rel: str) -> bytes:
        """Content of a regular file, or where a link points."""
        with self._at(rel) as (fd, name):
            try:
                f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
            except OSError as err:
                if err.errno == errno.ELOOP:
                    return os.fsencode(os.readlink(name, dir_fd=fd))
                raise
            with os.fdopen(f, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise OSError(errno.EINVAL, "not a regular file", rel)
                return file.read()

    def below(self, rel: str) -> Iterator[str]:
        """Everything in a folder that is not itself a folder, however deep."""
        try:
            with self._at(f"{rel}/x") as (fd, _):
                entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in os.scandir(fd)]
        except OSError as err:
            if err.errno in (*AWAY, errno.EACCES):
                return  # a database of a container, for example: neither we nor a command can look into it
            raise
        for name, folder in sorted(entries):
            if folder:
                yield from self.below(f"{rel}/{name}")
            else:
                yield f"{rel}/{name}"

    def names(self, rel: str) -> list[str]:
        """What is in a folder; nothing if it is not one."""
        try:
            with self._at(f"{rel}/x" if rel else "x") as (fd, _):
                return sorted(os.listdir(fd))
        except OSError as err:
            if err.errno in (*AWAY, errno.EACCES):
                return []
            raise

    def inside(self, path: str) -> str | None:
        """The path of a file relative to the project, links resolved; None when it is somewhere else."""
        real = os.path.realpath(path)
        root = os.path.realpath(self.root)
        return os.path.relpath(real, root) if real.startswith(root + os.sep) else None

    # -- changing ----------------------------------------------------------------------------------

    def write(self, rel: str, data: bytes, mode: int) -> None:
        with self._at(rel, create=True) as (fd, name):
            tmp = _beside(name)
            try:
                with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd), "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fchmod(f.fileno(), mode)
                os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            except BaseException:
                _forget(tmp, fd)
                raise

    def link(self, rel: str, target: bytes) -> None:
        with self._at(rel, create=True) as (fd, name):
            tmp = _beside(name)
            os.symlink(os.fsdecode(target), tmp, dir_fd=fd)
            try:
                os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            except BaseException:
                _forget(tmp, fd)
                raise

    def bring(self, source: Path, rel: str) -> None:
        """Move a finished file or folder from elsewhere to its place. The place must not hold a folder."""
        with self._at(rel, create=True) as (fd, name):
            st = os.lstat(source)
            closed = stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o200  # to move a folder is to write to it
            if closed:
                os.chmod(source, stat.S_IMODE(st.st_mode) | 0o200)
            try:
                os.rename(source, name, dst_dir_fd=fd)
                if closed:
                    _chmod(name, stat.S_IMODE(st.st_mode), fd)
                return
            except OSError as err:
                if err.errno != errno.EXDEV:
                    raise
            tmp = _beside(name)
            try:
                _copy(source, tmp, fd)
                os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            except BaseException:
                _forget(tmp, fd)
                raise

    def send(self, rel: str, dest: Path) -> None:
        """Move a file or folder out of the project, to keep it. Never over something that is kept already."""
        if os.path.lexists(dest):
            raise FileExistsError(errno.EEXIST, "something is kept under this name already", str(dest))
        with self._at(rel) as (fd, name):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            closed = stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o200  # to move a folder is to write to it
            try:
                if closed:
                    self.mode(rel, stat.S_IMODE(st.st_mode) | 0o700)
                os.rename(name, dest, src_dir_fd=fd)
            except OSError as err:
                if err.errno != errno.EXDEV:
                    raise
                outside = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    _copy(self.root / rel, dest.name, outside)
                finally:
                    os.close(outside)
                shutil.rmtree(name, dir_fd=fd) if stat.S_ISDIR(st.st_mode) else os.unlink(name, dir_fd=fd)
            if closed:
                os.chmod(dest, stat.S_IMODE(st.st_mode))

    def mode(self, rel: str, mode: int) -> None:
        """Set permissions, also of what we may not open."""
        with self._at(rel) as (fd, name):
            _chmod(name, mode, fd)

    def folder(self, rel: str, mode: int) -> bool:
        """Make sure a folder is there and has these permissions. True if it is new. A file or link in its place stays."""
        new = self.stat(rel) is None
        try:
            with self._at(f"{rel}/x", create=True) as (fd, _):
                if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
                    os.fchmod(fd, mode)
        except OSError as err:
            if err.errno in (*AWAY, errno.EACCES, errno.EPERM):
                return False
            raise
        return new

    def touch(self, rel: str, st: os.stat_result, *, later: int = 0, at: int = 0) -> None:
        """Take over permissions and times from another copy with the same content, or make it some seconds younger, or give it
        the time `at`."""
        with self._at(rel) as (fd, name):
            _chmod(name, stat.S_IMODE(st.st_mode), fd)
            os.utime(name, ns=(st.st_atime_ns, at or st.st_mtime_ns + later * 10**9), dir_fd=fd, follow_symlinks=False)

    def sweep(self, folder: str) -> None:
        """Remove what a crash has left half written next to the files of a folder."""
        for name in self.names(folder):
            if TEMPORARY.fullmatch(name):
                self.remove(f"{folder}/{name}" if folder else name)

    def remove(self, rel: str) -> None:
        with self._at(rel) as (fd, name):
            os.unlink(name, dir_fd=fd)

    def remove_empty(self, rel: str) -> bool:
        try:
            with self._at(rel) as (fd, name):
                os.rmdir(name, dir_fd=fd)
            return True
        except OSError:
            return False

    def remove_folder(self, rel: str) -> None:
        with self._at(rel) as (fd, name):
            shutil.rmtree(name, dir_fd=fd)


TEMPORARY = re.compile(r"\.bowline-[0-9a-f]{12}")


def _beside(name: str) -> str:
    return f".bowline-{secrets.token_hex(6)}"


def _chmod(name: str, mode: int, fd: int) -> None:
    """Never through a link. A file without read permission cannot be opened for this, but Linux has a name for one that is
    only held."""
    if os.chmod in os.supports_follow_symlinks:
        os.chmod(name, mode, dir_fd=fd, follow_symlinks=False)
        return
    f = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        if not stat.S_ISLNK(os.fstat(f).st_mode):
            os.chmod(f"/proc/self/fd/{f}", mode)
    finally:
        os.close(f)


def _forget(name: str, fd: int) -> None:
    try:
        os.unlink(name, dir_fd=fd)
    except OSError:
        shutil.rmtree(name, ignore_errors=True, dir_fd=fd)


def _copy(source: Path, name: str, fd: int) -> None:
    """Copy to a place given by an open folder. On Linux the open folder has a path of its own."""
    st = os.lstat(source)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(source), name, dir_fd=fd)
    elif stat.S_ISDIR(st.st_mode):
        os.mkdir(name, 0o700, dir_fd=fd)
        inner = os.open(name, FOLDER, dir_fd=fd)
        try:
            for child in os.scandir(source):
                _copy(Path(child.path), child.name, inner)
            os.fchmod(inner, stat.S_IMODE(st.st_mode))
            os.utime(inner, ns=(st.st_atime_ns, st.st_mtime_ns))
        finally:
            os.close(inner)
    elif stat.S_ISREG(st.st_mode):
        with open(source, "rb") as f, os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=fd), "wb") as out:
            shutil.copyfileobj(f, out, 1 << 20)
            out.flush()  # or the last part, written on closing, would give it a new time
            os.fchmod(out.fileno(), stat.S_IMODE(st.st_mode))
            os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))


def discard(path: Path) -> None:
    """Delete a folder of our own that nobody needs any more. Erasing a large one takes seconds, so that goes on by itself; if
    bowline ends before it is done, `leftovers` finds the rest."""
    count = 0
    for _, folders, files in os.walk(path):
        count += len(folders) + len(files)
        if count > 1000:
            break
    else:
        shutil.rmtree(path, ignore_errors=True)
        return
    gone = path.with_name(f"gone-{secrets.token_hex(6)}")
    os.rename(path, gone)
    threading.Thread(target=subprocess.run, args=(["rm", "-rf", "--", str(gone)],), kwargs={"stderr": subprocess.DEVNULL}, daemon=True).start()


def leftovers(folder: Path) -> None:
    for left in folder.glob("gone-*"):
        discard(left)


def sync_folder(path: Path) -> None:
    """Make a rename or a new file in this folder survive a power cut."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_durably(path: Path, data: bytes) -> None:
    """Whole and on the disk, or not there at all."""
    tmp = path.with_name(f".{path.name[:80]}.{os.getpid()}.{secrets.token_hex(3)}")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            _fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # on a full disk it would take up what little there is
        raise
    sync_folder(path.parent)


def _fsync(fd: int) -> None:
    if sys.platform == "darwin":  # there, fsync leaves the data in the drive's own memory
        import fcntl

        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    else:
        os.fsync(fd)
