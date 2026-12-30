"""What git runs or obeys by itself, and how none of it gets in unseen.

Any folder with the right files in it is a repository to git, and many shells and editors run git as soon as someone enters
or opens a folder. A setting in it can then start a program, as the user and outside the sandbox. So whatever a command
leaves behind has no hooks, no settings but harmless ones, and no pointer to settings elsewhere.

Harmless settings are listed and everything else is left out, because git gets new settings with every version.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import state_dir
from .disk import Disk
from .store import git_env
from .versions import LINK, Want

PARTS = frozenset(["config", "config.worktree", "commondir", "hooks"])
PLAIN = b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n\tlogallrefupdates = true\n"
HARMLESS = re.compile(r"""
    core\.(repositoryformatversion | filemode | bare | logallrefupdates | ignorecase | precomposeunicode | symlinks | autocrlf | eol | safecrlf | abbrev | quotepath
         | longpaths | compression | sharedrepository | sparsecheckout | sparsecheckoutcone | splitindex | untrackedcache | commitgraph | multipackindex | whitespace)
  | (user | author | committer)\.(name | email)
  | branch\..+
  | remote\.(pushdefault | .+\.(url | pushurl | fetch | push | tagopt | prune | prunetags | mirror | promisor | partialclonefilter | followremotehead | gh-resolved))
  | submodule\.(.+\.)?(url | active | branch | ignore | recurse | shallow | fetchrecursesubmodules | fetchjobs | alternatelocation | alternateerrorstrategy)
  | extensions\.(objectformat | compatobjectformat | refstorage | partialclone | worktreeconfig | relativeworktrees | preciousobjects | noop)
  | pull\.(rebase | ff) | push\.(default | autosetupremote | followtags) | fetch\.(prune | prunetags | parallel | writecommitgraph)
  | rebase\.(autosquash | autostash | updaterefs) | merge\.(ff | conflictstyle | renames | renamelimit) | commit\.(gpgsign | verbose) | tag\.(gpgsign | sort)
  | diff\.(algorithm | renames | renamelimit | colormoved | context | mnemonicprefix | noprefix | submodule | ignoresubmodules)
  | gc\.(auto | autodetach | pruneexpire) | index\.(version | threads | sparse | skiphash) | feature\.(manyfiles | experimental)
  | init\.defaultbranch | log\.date | rerere\.enabled | lfs\.repositoryformatversion | lfs\.https?://.+\.(access | locksverify)
""", re.X | re.I)

Pair = tuple[str, str | None]
Part = tuple[str, int, bytes]  # "hook", "config", "commondir" or "pointer"; permissions or LINK; content


# -- settings ----------------------------------------------------------------------------------------


def settings(data: bytes) -> list[Pair] | None:
    """What git reads in this file, or None if it cannot read it."""
    if len(data) > 1_000_000:
        return None
    p = subprocess.run(["git", "config", "-z", "--file", "-", "--list"], input=data, capture_output=True, env=git_env(None), cwd="/", check=False)
    if p.returncode:
        return None
    rows = [os.fsdecode(x).partition("\n") for x in p.stdout.split(b"\0")[:-1]]
    return [(key, value if newline else None) for key, newline, value in rows]


def harmless(pair: Pair, at: str) -> bool:
    """`at` is the git folder the setting is in, relative to the project."""
    key, value = pair
    if key == "core.worktree":  # submodules have one; it says which files belong to the repository
        return bool(value) and not os.path.normpath(os.path.join(at, value or "")).startswith(("..", "/"))
    if re.fullmatch(r"submodule\..+\.update", key):
        return not (value or "").lstrip().startswith("!")
    return HARMLESS.fullmatch(key) is not None


def as_text(pairs: Iterable[Pair]) -> bytes:
    def quoted(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'

    out = []
    for key, value in pairs:
        section, _, rest = key.partition(".")
        sub, _, name = rest.rpartition(".")
        out.append(f"[{section} {quoted(sub)}]" if sub else f"[{section}]")
        out.append(f"\t{name}" if value is None else f"\t{name} = {quoted(value)}")
    return os.fsencode("\n".join([*out, ""]))


# -- what there is -----------------------------------------------------------------------------------


def _join(at: str, name: str) -> str:
    return f"{at}/{name}" if at else name


def _part(disk: Disk, kind: str, path: str) -> Part | None:
    st = disk.stat(path)
    if st is None or not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
        return None  # among others, the mark for a deleted file in a layer
    return kind, LINK if stat.S_ISLNK(st.st_mode) else st.st_mode & 0o777, disk.read(path)


def _directly(disk: Disk, at: str) -> dict[str, Part]:
    """What git runs or obeys in one git folder."""
    found: list[tuple[str, str]] = []
    for name in disk.names(at):
        path, low = _join(at, name), name.lower()
        if disk.is_folder(path):
            if low == "hooks" and (disk.stat(_join(at, "HEAD")) or not disk.stat(f"{path}/HEAD")):  # it may be a submodule of that name
                found += [("hook", f"{path}/{n}") for n in disk.names(path) if not n.lower().endswith(".sample")]
        elif low in PARTS:
            found.append(({"hooks": "hook", "commondir": "commondir"}.get(low, "config"), path))
    return {path: part for kind, path in found if (part := _part(disk, kind, path))}


def in_repository(disk: Disk, top: str) -> dict[str, Part]:
    """The same for a git folder with its worktrees and submodules, which lie in it."""
    out = _directly(disk, top)
    for n in disk.names(_join(top, "worktrees")):
        out |= _directly(disk, _join(top, f"worktrees/{n}"))
    todo = [_join(top, "modules")]
    while todo:
        at = todo.pop()
        for n in disk.names(at):
            if disk.stat(f"{at}/{n}/HEAD"):
                out |= in_repository(disk, f"{at}/{n}")
            elif disk.is_folder(f"{at}/{n}"):
                out |= _directly(disk, f"{at}/{n}")  # not a repository yet
                todo.append(f"{at}/{n}")
    return out


def in_folder(disk: Disk, top: str, below: Disk | None = None) -> dict[str, Part]:
    """The same for everything in an ordinary folder: repositories, files and links called `.git`, which point to one,
    folders that are a repository themselves, and links that lead to where commands can write outside the project. `below` is
    the project, if `disk` is a layer over it."""
    out: dict[str, Part] = {}
    todo, root, away = [top], (below or disk).root, os.path.realpath(state_dir())
    while todo:
        at = todo.pop()
        try:
            entries = {e.name: "d" if e.is_dir(follow_symlinks=False) else "l" if e.is_symlink() else "f" for e in os.scandir(disk.root / at)}
        except OSError:
            continue
        for name, kind in entries.items():
            path = _join(at, name)
            if name.lower() == ".git" or (kind == "l" and leads_into(away, root / path, disk.read(path))):
                out |= in_repository(disk, path) if kind == "d" else {path: part} if (part := _part(disk, "pointer", path)) else {}
            elif kind == "d":
                todo.append(path)
        low = {n.lower() for n, kind in entries.items() if kind != "d" or n.lower() == "hooks"}
        if "head" in low:
            out |= in_repository(disk, at)
            if below and any(_bad(part, path, root) for path, part in _directly(below, at).items()) and (part := _part(disk, "pointer", _join(at, "HEAD"))):
                out[_join(at, "HEAD")] = part  # the rest is there already, and with this it becomes a repository
        elif low & PARTS and below and below.stat(_join(at, "HEAD")):
            out |= _directly(disk, at)
    return out


# -- what may stay -----------------------------------------------------------------------------------


def leads_into(place: str, link: Path, target: bytes) -> bool:
    """Does a link end up in `place`? Commands can write to some of bowline's own folders, so a link to there would bring in
    what nobody has looked at."""
    real = os.path.realpath(os.path.join(link.parent, os.fsdecode(target)))
    return real == place or real.startswith(place + os.sep)


def _bad(part: Part, path: str, root: Path) -> list[Pair] | bool:
    """False, or what is wrong: single settings, or all of it. `root` is where the project is."""
    kind, mode, data = part
    at = os.path.dirname(path)
    if kind == "pointer" and mode != LINK and data.startswith(b"gitdir: "):  # a submodule or worktree of the project itself; its own folder is looked at too
        return not os.path.normpath(os.path.join(root, at, os.fsdecode(data[8:]).strip())).startswith(f"{root}/.git/") or (root / ".git").is_symlink()
    if kind == "commondir":
        return not (os.path.basename(os.path.dirname(at)) == "worktrees" and mode != LINK and data.strip() == b"../..")  # a worktree lies in its repository
    if kind != "config" or mode == LINK or (pairs := settings(data)) is None:
        return True
    return [p for p in pairs if not harmless(p, at)] or False


def tame(disk: Disk, now: dict[str, Part], before: dict[str, Part] | None = None, root: Path | None = None) -> dict[str, bytes]:
    """Take out what git would run or obey. What was there `before` is the user's, and stays or comes back. Returns what was
    left out, in words, with the content it had. `root`: where the project is, if `disk` is a layer over it."""
    had: dict[str, Part] = before or {}
    out: dict[str, bytes] = {}
    for path, part in now.items():
        old = had.get(path)
        if part == old or not (bad := _bad(part, path, root or disk.root)):
            continue
        kind, mode, data = part
        if isinstance(bad, list):
            own = (settings(old[2]) if old and old[1] != LINK else None) or []
            if bad := [p for p in bad if p not in own]:
                disk.write(path, as_text(p for p in settings(data) or [] if p not in bad), mode)
                out[f"{path} ({', '.join(dict.fromkeys(k for k, _ in bad))})"] = data
            continue
        disk.remove(path)
        if old:
            _put(disk, path, old)
        elif kind == "config" and path.rpartition("/")[2].lower() == "config":
            disk.write(path, PLAIN, 0o644)
        out[path] = data
    for path in had.keys() - now.keys():
        at = os.path.dirname(os.path.dirname(path) if had[path][0] == "hook" else path)
        if had[path][0] != "pointer" and disk.stat(_join(at, "HEAD")):  # the repository is still there
            _put(disk, path, had[path])
            out[path] = b""
    return out


def _put(disk: Disk, path: str, part: Part) -> None:
    disk.link(path, part[2]) if part[1] == LINK else disk.write(path, part[2], part[1])


def git_dirs(root: Path) -> list[Path]:
    """The git folder of a repository. A worktree and a submodule have a `.git` file that points to theirs."""
    dot = root / ".git"
    if dot.is_symlink() or not dot.exists():
        return []
    if dot.is_dir():
        return [dot]
    p = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
                       capture_output=True, text=True, check=False, timeout=10)
    return [Path(x) for x in dict.fromkeys(p.stdout.split("\n")) if x] if p.returncode == 0 else []


def kept(folder: Path, writable: bool) -> list[Path]:
    """What of a git folder stays read-only for commands: all of it, or, if they may use git, what git runs or obeys."""
    if not writable:
        return [folder]
    if not os.path.lexists(folder / "hooks"):
        (folder / "hooks").mkdir()  # what is not there cannot be protected, and every new repository has one
    modules = sorted((folder / "modules").glob("**/hooks")) if (folder / "modules").is_dir() else []
    return [p for p in (*(folder / name for name in ("config", "config.worktree", "hooks", "info/attributes")), *modules, *(m.with_name("config") for m in modules)) if os.path.lexists(p)]


class Guard:
    """For a command that writes to the project itself or to git's folder, and not to a layer of its own.

    What is there when it starts and is run or obeyed by other programs is mounted read-only for it. So if that is different
    afterwards, somebody else did it, and it stays. What has appeared since is looked at. The same goes for what could not be
    mounted reliably: links, and files in a folder that the command can move away together with them."""

    def __init__(self, places: Callable[[], Iterable[tuple[Path, str]]], fixed: Iterable[Path], solid: Iterable[Path]) -> None:
        """`places`: folders, each with the name of a git folder in it, or "" for all that is in it. Asked again afterwards,
        because a command can make new ones. `solid`: folders the command cannot replace."""
        self._places = places
        self._held = {p: self._parts(*p) for p in places()}
        found = [folder / (os.path.dirname(path) if kind == "hook" and os.path.basename(path).lower() != "hooks" else path)
                 for (folder, _), parts in self._held.items() for path, (kind, _, _) in parts.items()]
        real = sorted({p for p in (*fixed, *found) if os.path.lexists(p) and not p.is_symlink()})
        self.fixed = [p for p in real if not any(q in p.parents for q in real)]
        self._sure = {p for p in self.fixed if p.parent in set(solid)}

    @staticmethod
    def _parts(folder: Path, name: str) -> dict[str, Part]:
        disk = Disk(folder)
        return in_repository(disk, name) if name else in_folder(disk, "")

    def covers(self, path: Path) -> bool:
        """The command cannot have changed this."""
        return path in self._sure or not self._sure.isdisjoint(path.parents)

    def put_back(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for place in dict.fromkeys([*self._held, *self._places()]):
            now, had = ({p: part for p, part in parts.items() if not self.covers(place[0] / p)} for parts in (self._parts(*place), self._held.get(place, {})))
            out |= tame(Disk(place[0]), now, had)
        return out


# -- ordinary files ----------------------------------------------------------------------------------


def risky(wants: Iterable[Want], disk: Disk, content: Callable[[Want], bytes]) -> set[str]:
    """Which of these files would, together with the others and with what is there, make a repository in which git runs or
    obeys something."""
    new = {w.path.lower(): w for w in wants}
    folders: dict[str, list[Want]] = {}
    out: set[str] = set()
    for w in new.values():
        folder, _, name = w.path.rpartition("/")
        if w.after and name.lower() == ".git":
            out |= {w.path} if _bad(("pointer", w.after.mode, content(w)), w.path, disk.root) else set()
        elif w.after and name.lower() in PARTS | {"head"}:
            folders.setdefault(folder, []).append(w)
        elif w.after and folder.rpartition("/")[2].lower() == "hooks" and not name.lower().endswith(".sample"):
            folders.setdefault(folder.rpartition("/")[0], []).append(w)
    for at, mine in folders.items():
        head = new.get(_join(at, "HEAD").lower())
        if not (head.after if head else disk.stat(_join(at, "HEAD")) and not disk.is_folder(_join(at, "HEAD"))):
            continue
        parts = {p: part for p, part in _directly(disk, at).items() if p.lower() not in new}
        for w in mine:
            name = w.path.rpartition("/")[2].lower()
            if w is not head and w.after:
                kind = "hook" if name == "hooks" or os.path.dirname(w.path) != at else "commondir" if name == "commondir" else "config"
                parts[w.path] = (kind, w.after.mode, content(w))
        if any(_bad(part, path, disk.root) for path, part in parts.items()):
            out |= {w.path for w in mine}
    return out


# -- the user's own git ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsersGit:
    """What commands get of the user's git set-up. Without it, a commit would hold what the user's own ignore file keeps out,
    pass over the user's hooks, and carry no name."""

    config: bytes = b""  # for a ~/.gitconfig: harmless settings only
    ignore: str = ""  # the user's rules for every project
    hooks: str = ""  # a folder with hooks for every project. They run in the box
    signs: bool = False  # commits are usually signed; keys are not available to commands


def users_git(root: Path) -> UsersGit:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def ask(*args: str) -> str:
        p = subprocess.run(["git", "-C", str(root), "config", *args], capture_output=True, env=env, check=False)
        return os.fsdecode(p.stdout).rstrip("\n") if p.returncode == 0 else ""

    rows = [x.partition("\n") for x in ask("--global", "--includes", "-z", "--list").split("\0") if x]
    pairs: list[Pair] = [(k, v if n else None) for k, n, v in rows if harmless((k, v), "") and not k.startswith(("core.worktree", "commit.gpgsign", "tag.gpgsign", "extensions."))]
    pairs += [(f"user.{k}", v) for k in ("name", "email") if (v := ask(f"user.{k}"))]  # may depend on the folder
    file = Path(ask("--path", "core.excludesFile") or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git" / "ignore")
    hooks = ask("--global", "--includes", "--path", "core.hooksPath")
    if hooks and os.path.isabs(hooks) and os.path.isdir(hooks):
        pairs.append(("core.hookspath", hooks))
    else:
        hooks = ""
    return UsersGit(as_text(pairs), file.read_text(errors="replace")[:200_000] if file.is_file() else "", hooks, ask("--type=bool", "commit.gpgsign") == "true")


# -- what the user has told git to use ---------------------------------------------------------------


def told_to_use(root: Path) -> tuple[str, ...]:
    """Files and folders of the project that git runs or reads because the user's settings name them, for example a
    `core.hooksPath` or the program of a filter."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    p = subprocess.run(["git", "config", "-z", "--show-origin", "--list"], cwd=root, capture_output=True, env=env, check=False)
    if p.returncode or not (root / ".git").exists():
        return ()
    fields = [os.fsdecode(x) for x in p.stdout.split(b"\0")[:-1]]
    names = []
    for origin, item in zip(fields[::2], fields[1::2], strict=False):
        key, _, value = item.partition("\n")
        names.append(origin.removeprefix("file:"))
        if not harmless((key, value), ".git"):
            names += [value, *re.split(r"[\s'\"=;|&()]+", value)]
    top, out = os.path.realpath(root), set()
    for name in names:
        real = os.path.realpath(os.path.join(top, name)) if name else top
        if real.startswith(top + os.sep) and os.path.exists(real) and not (rel := os.path.relpath(real, top)).startswith(".git" + os.sep) and rel != ".git":
            out.add(rel)
    return tuple(sorted(out))
