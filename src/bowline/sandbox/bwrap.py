"""Linux: bubblewrap.

Mount order matters; later mounts win. Nothing under the home directory is visible unless listed, which hides
credentials we have never heard of, not only the ones on a list.
"""

from __future__ import annotations

import copy
import fcntl
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from ..disk import write_durably
from ..gitcode import UsersGit, git_dirs, kept
from . import PRELUDE, Access, FileRefused, Layer, Running, command_env
from .net import Attempt, Namespace

SYSTEM = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
OPTIONAL = ("/opt", "/nix", "/snap", "/etc/alternatives", "/sys/devices/system/cpu", "/sys/fs/cgroup", "/var/lib/dpkg")
# Tool installations that live in the home directory, minus the files next to them that hold tokens.
HOME_TOOLS = (".cargo/bin", ".cargo/env", ".rustup", ".nvm", ".pyenv", ".rbenv", ".asdf", ".volta", ".bun", ".deno", ".sdkman/candidates",
              ".local/bin", ".local/lib", ".local/share/uv", ".local/share/pipx", ".local/share/mise", ".local/share/fnm", ".local/share/pnpm",
              "go/bin", "miniconda3", "anaconda3", "miniforge3", ".ghcup", ".opam", ".elan", ".juliaup")
# What tools have downloaded. They have to write there too, so commands get a layer over it that is kept per project.
HOME_CACHES = (".cargo/registry", ".cargo/git", "go/pkg/mod", ".m2/repository", ".gradle/caches", ".gradle/wrapper", ".local/share/pnpm/store",
               ".nuget/packages", ".ivy2/cache", ".sbt/boot", ".pub-cache", ".composer/cache", ".stack", ".cabal/packages")
# What a check still finds of the private home: things tools download again if they are missing, and nothing else.
KEPT = (*HOME_CACHES, ".cache", ".npm", ".yarn", ".bun/install/cache", ".local/share/pnpm", ".local/share/uv", ".local/share/virtualenvs", ".hex", ".mix")


@dataclass
class Bubblewrap:
    workspace: Path
    home: Path  # a private home that persists per project, so caches survive but credentials never enter
    tmp: Path  # /tmp for this session
    shared: Path  # shown read-only at /run/bowline: full outputs and the session history
    readable: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    env_names: tuple[str, ...] = ()
    protect: tuple[str, ...] = ()  # further paths in the project that are never writable
    hide: tuple[str, ...] = ()  # paths in the project that commands see as empty
    nested_repos: tuple[str, ...] = ()
    dirs: tuple[str, ...] = ()  # folders outside the project that the user granted for the session
    name: str = "bubblewrap"
    confined: bool = True
    layers: bool = False
    net: Namespace | None = None
    git: UsersGit = field(default_factory=UsersGit)
    _masks: list[str] = field(default_factory=list)
    _caches: list[tuple[str, str]] = field(default_factory=list)  # where a layer over a download cache is, and where it belongs

    def __post_init__(self) -> None:
        found = shutil.which("bwrap")
        if not found:
            raise OSError("bubblewrap is not installed (package: bubblewrap)")
        self._bwrap = found
        self._real_home = Path.home()
        self._kept: list[tuple[Path, str]] = []
        self._masks = _private_etc()
        for d in (self.home, self.tmp, self.shared):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        furnish(self.home, self.git)
        self._prelude = self.shared.parent / "prelude"
        self._prelude.write_text(PRELUDE)
        self._hold: IO[str] | None = None
        try:
            self.net = Namespace()
        except OSError:
            self.net = None  # commands still run, each with no network and its own loopback

    @property
    def tmp_seen(self) -> str:
        return "/tmp"

    def apart(self, folder: Path) -> Bubblewrap:
        """An empty /tmp, a home folder with nothing in it but download caches, and a network of its own. So a check finds
        nothing there that the user's machine does not have, and no server of the agent answers for the code."""
        box = copy.copy(self)
        box.home, box.tmp, box._hold = folder / "home", folder / "tmp", None
        for d in (box.home, box.tmp):
            d.mkdir(parents=True, mode=0o700)
        furnish(box.home, self.git)
        for rel in KEPT:
            (self.home / rel).mkdir(parents=True, exist_ok=True)  # so that what this run downloads or compiles is there for the next
        box._kept = [(self.home / rel, rel) for rel in KEPT]
        if self.net:
            box.net = Namespace(self.net)
        return box

    def with_caches(self) -> None:
        """Let commands use what the user's tools have downloaded, without being able to change it. Two sessions of one project
        cannot share the layer that keeps new downloads, so the second one gets a passing one."""
        if self.net is None:
            return
        keep = self.home.parent / "caches"
        keep.mkdir(exist_ok=True)
        self._hold = (keep / "lock").open("a")
        try:
            fcntl.flock(self._hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            keep = self.shared.parent / "caches"
        for lower in _caches(self._real_home):
            try:
                self._caches.append((str(self.net.layer(lower, keep / lower.as_posix().strip("/").replace("/", "-"))), str(lower)))
            except OSError:
                return  # then tools download again, into the private home

    # -- the box -----------------------------------------------------------------------------------

    def _argv(self, access: Access, *, script: Path | None, view: Path | None = None) -> list[str]:
        a = [self._bwrap, "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
             "--unshare-cgroup-try", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
             "--uid", str(os.getuid()), "--gid", str(os.getgid())]
        if self.net is None:
            a.append("--unshare-net")
        a += ["--ro-bind", "/usr", "/usr"]
        for p in SYSTEM:
            if os.path.islink(p):
                a += ["--symlink", os.readlink(p), p]
            elif os.path.isdir(p):
                a += ["--ro-bind", p, p]
        a += ["--ro-bind", "/etc", "/etc", *self._masks]
        for p in OPTIONAL:
            a += ["--ro-bind-try", p, p]
        a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/var/tmp", "--bind", str(self.tmp), "/tmp"]
        for p in self.devices:
            a += ["--dev-bind-try", p, p]
        a += ["--bind", str(self.home), str(self._real_home)]
        for cache, rel in self._kept:
            a += ["--bind", str(cache), str(self._real_home / rel)]
        for rel in HOME_TOOLS:
            a += _ro_try(self._real_home / rel)
        for p in (*_tool_roots(self._real_home), *_cert_paths(), *self.readable, *([self.git.hooks] if self.git.hooks else [])):
            a += _ro_try(Path(p))
        for merged, place in self._caches:
            a += ["--bind", merged, place]
        ws = str(self.workspace)
        a += ["--bind" if access.write else "--ro-bind", str(view or ws), ws]
        for d in access.dirs:
            a += ["--bind", d, d]
        a += self._git_mounts(access)
        for fixed in (*(self.workspace / rel for rel in self.protect), *map(Path, access.fixed)):
            a += _ro_real(fixed)
        for rel in self.hide:
            a += _hidden(self.workspace / rel)
        a += ["--ro-bind", str(self.shared), "/run/bowline"]
        if script:
            a += ["--ro-bind", str(script), "/run/.bowline-command", "--ro-bind", str(self._prelude), "/run/.bowline-prelude"]
        return [*a, "--chdir", access.cwd or ws, "--", *_checked(a, (ws, *access.dirs))]

    def _git_mounts(self, access: Access) -> list[str]:
        """Git metadata is read-only unless granted. Hooks and config stay read-only even then: they are code
        that runs later, outside the box, with the user's authority."""
        out: list[str] = []
        nested = [p for n in self.nested_repos if os.path.realpath(p := self.workspace / n) == str(p)]  # and not a link that has taken its place
        for root in (self.workspace, *nested, *map(Path, access.dirs)):
            dot = root / ".git"
            for d in git_dirs(root):
                if access.git:
                    out += ["--bind", str(d), str(d)]  # a mount point cannot be renamed, so it cannot be swapped for another
                for p in kept(d, access.git):
                    out += _ro_real(p)
            if dot.is_file():
                out += _ro_real(dot)
        return out

    # -- running -----------------------------------------------------------------------------------

    def start(self, script: str, access: Access, output: Path, *, layer: Layer | None = None, stdin: int = subprocess.DEVNULL) -> Running:
        fd, name = tempfile.mkstemp(prefix="cmd-", dir=self.shared.parent)
        os.write(fd, script.encode("utf-8", "surrogateescape"))
        os.close(fd)
        file = Path(name)
        status = os.pipe()
        ours = {"BOWLINE_STATUS": str(status[1])}
        if access.unconfined:
            env = {**os.environ, **ours, "BASH_ENV": str(self._prelude)}
            return Running(["bash", str(file)], env, output, access.cwd or str(self.workspace), status, lambda: _unlink(file))
        env = command_env(self.env_names) | ours | {"HOME": str(self._real_home), "BASH_ENV": "/run/.bowline-prelude"}
        if self.git.signs:  # the keys are not here, so git would refuse to commit
            env |= {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_KEY_1": "tag.gpgsign", "GIT_CONFIG_VALUE_1": "false"}
        door = self.net.door(access.hosts) if self.net else None
        if door and self.net:
            env |= door.env()
            for port in access.ports:
                self.net.passage(port)
        prefix, view = self.net.enter() if self.net else [], None
        if layer:
            prefix, view = self._layered(prefix, layer)
        argv = [*prefix, *self._argv(access, script=file, view=view), "/bin/bash", "/run/.bowline-command"]

        def done() -> list[Attempt]:
            _unlink(file)
            return door.close() if door else []

        running = Running(argv, env, output, None, status, done, stdin=stdin)
        if self.net:
            self.net.guard(running.proc.pid)
        return running

    def _layered(self, prefix: list[str], layer: Layer) -> tuple[list[str], Path]:
        """Put the layer on the project in a mount namespace of its own, which goes away with the command."""
        if any(c in str(self.workspace) for c in ":,\\"):
            raise OSError("overlayfs cannot mount a path containing ':', ',' or a backslash")
        layer.upper.chmod(stat.S_IMODE(self.workspace.stat().st_mode))  # this is what the project's own folder looks like in there
        absent = layer.folder / "absent"
        absent.write_bytes(b"".join(os.fsencode(p) + b"\0" for p in layer.absent))
        mount = ('mount -t overlay overlay -o "lowerdir=$1,upperdir=$2/upper,workdir=$2/work,userxattr" "$2/merged" || exit 125; '
                 '(cd "$2/merged" && xargs -0 -r rm -f -- < "$2/absent"); shift 2; exec "$@"')
        inner = ["unshare", *([] if prefix or os.geteuid() == 0 else ["--user", "--map-root-user"]), "--mount", "--",
                 "sh", "-c", mount, "sh", str(self.workspace), str(layer.folder)]
        return [*prefix, *inner], layer.folder / "merged"

    # -- files outside the project: /tmp, full outputs, granted folders ----------------------------

    def _file(self, access: Access, argv: list[str], data: bytes | None = None) -> bytes:
        p = subprocess.run([*self._argv(access, script=None), *argv], input=data, capture_output=True, check=False,
                           env=command_env() | {"HOME": str(self._real_home)}, timeout=60)
        if p.returncode != 0:
            raise FileRefused(p.stderr.decode(errors="replace").strip().split("\n")[-1][:300] or f"exit {p.returncode}")
        return p.stdout

    def read(self, path: str, limit: int) -> bytes:
        return self._file(Access(write=False, dirs=self.dirs), ["/usr/bin/head", "-c", str(limit), "--", path])

    def write(self, path: str, data: bytes, mode: int = 0o644) -> None:
        script = ('f=$(readlink -f -- "$1" 2>/dev/null) || f=$1; mkdir -p -- "$(dirname -- "$f")" && '
                  't=$(mktemp -- "$(dirname -- "$f")/.bowline-XXXXXX") && cat > "$t" && chmod "$2" "$t" && mv -f -- "$t" "$f" '
                  '|| { rm -f -- "$t"; exit 1; }')
        self._file(Access(write=False, dirs=self.dirs), ["/bin/sh", "-c", script, "sh", path, f"{mode:o}"], data)

    def close(self) -> None:
        if self.net:
            self.net.close()
        if self._hold:
            self._hold.close()


def furnish(home: Path, git: UsersGit) -> None:
    """Git in the box knows the user's name and ignore rules, as it does outside."""
    for name, data in ((".gitconfig", git.config), (".config/git/ignore", git.ignore.encode())):
        if data:
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            write_durably(home / name, data)


# Between choosing what to mount and mounting it, a command that runs in the background can put a link in the place of a
# folder, and something else is mounted then. So the first thing that runs in the box compares what is mounted with what was
# meant, before anything of the agent's has run.
CHECK = """declare -A at; while read -r _ _ _ root point _; do at[$point]+=" $root "; done < /proc/self/mountinfo
n=$1; shift; while ((n-- > 0)); do
  if [[ -z ${at[$1]-} || ( $2 != - && ${at[$1]} != *" $2 "* ) ]]; then
    printf 'bowline: %b was replaced by something else at the moment this command was started. It was not run. Try again.\\n' "$1" >&2; exit 125
  fi; shift 2; done
exec "$@\""""


def _checked(argv: list[str], within: tuple[str, ...]) -> list[str]:
    """The start of a command line that runs the rest of it if every mount below these folders is the right one."""
    want: dict[str, str] = {}
    mounts = _mounts()
    for i, word in enumerate(argv):
        if word in ("--bind", "--ro-bind", "--tmpfs"):
            source, place = (argv[i + 1], argv[i + 2]) if word != "--tmpfs" else ("", argv[i + 1])
            if any(place.startswith(w + "/") for w in within):
                want[_escaped(place)] = _root_of(source, mounts) if source and source != os.devnull else "-"
    return ["/bin/bash", "-p", "-c", CHECK, "bash", str(len(want)), *(x for pair in want.items() for x in pair)] if want else []


def _escaped(path: str) -> str:
    """As the kernel writes a path in a list of mounts."""
    return path.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011").replace("\n", "\\012")


def _mounts() -> list[tuple[str, str]]:
    """Where something is mounted here, and which folder of its file system that is. The last one counts."""
    rows = [line.split(" ") for line in Path("/proc/self/mountinfo").read_text(errors="surrogateescape").splitlines()]
    return [(row[4], row[3]) for row in reversed(rows)]


def _root_of(source: str, mounts: list[tuple[str, str]]) -> str:
    path = _escaped(source)
    point, root = max(((p, r) for p, r in mounts if p == "/" or path == p or path.startswith(p + "/")), key=lambda m: len(m[0]))
    return root.rstrip("/") + (path if point == "/" else path[len(point):]) or "/"


def _unlink(p: Path) -> list[Attempt]:
    p.unlink(missing_ok=True)
    return []


def _ro_try(p: Path) -> list[str]:
    return ["--ro-bind", str(p), str(p)] if os.access(p, os.R_OK) else []


def _ro_real(p: Path) -> list[str]:
    """Bind only what is really there and is not a link. A sandboxed command could have replaced a protected path
    with a symlink, and mounting through one is how sandboxes have been made to write outside themselves. Nothing
    is created for paths that do not exist: placeholder files inside a repository confuse git and the model."""
    try:
        mode = os.lstat(p).st_mode
    except OSError:
        return []
    return ["--ro-bind", str(p), str(p)] if stat.S_ISREG(mode) or stat.S_ISDIR(mode) else []


def _hidden(p: Path) -> list[str]:
    st = os.lstat(p) if os.path.lexists(p) else None
    if st is None or stat.S_ISLNK(st.st_mode):
        return []
    return ["--tmpfs", str(p), "--remount-ro", str(p)] if stat.S_ISDIR(st.st_mode) else ["--ro-bind", "/dev/null", str(p)]


def _caches(home: Path) -> list[Path]:
    """Download caches that exist on this machine, wherever a variable may have put them."""
    env = os.environ
    places = [home / c for c in HOME_CACHES]
    if d := env.get("CARGO_HOME"):
        places += [Path(d, "registry"), Path(d, "git")]
    if d := env.get("GOMODCACHE"):
        places.append(Path(d))
    if d := env.get("GOPATH"):
        places.append(Path(d.split(":")[0], "pkg/mod"))
    return [p for p in dict.fromkeys(places) if p.is_absolute() and p.is_dir() and not any(c in str(p) for c in ":,\\")]


def _private_etc() -> list[str]:
    """Hide what an ordinary user could not read. Only matters when the harness itself runs as root."""
    if os.geteuid() != 0:
        return []
    out: list[str] = []
    for base in (Path("/etc"), *(p for p in Path("/etc").iterdir() if p.is_dir() and not p.is_symlink())):
        try:
            children: Iterable[Path] = list(base.iterdir())
        except OSError:
            continue
        for p in children:
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode) or st.st_mode & stat.S_IROTH:
                continue
            out += ["--tmpfs", str(p)] if stat.S_ISDIR(st.st_mode) else ["--ro-bind", "/dev/null", str(p)]
    return out


def _tool_roots(home: Path) -> list[str]:
    """Installations on PATH that the lists above do not cover. Only the standard parts of an install prefix are
    shown, never the prefix itself: `~/.cargo/bin` is on PATH, and `~/.cargo/credentials.toml` is next to it."""
    known = (Path("/usr"), Path("/bin"), Path("/sbin"), *(Path(p) for p in OPTIONAL), *(home / t for t in HOME_TOOLS))
    out = []
    for entry in os.environ.get("PATH", "").split(":"):
        p = Path(entry)
        if not p.is_absolute() or not p.is_dir() or home.is_relative_to(p) or any(p.is_relative_to(k) for k in known):
            continue
        out.append(str(p))
        if p.name in ("bin", "sbin"):
            out += [str(p.parent / part) for part in ("lib", "lib64", "libexec", "share", "include")]
    return out


def _cert_paths() -> list[str]:
    names = ("SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "PIP_CERT",
             "GIT_SSL_CAINFO", "CARGO_HTTP_CAINFO")
    return sorted({v for n in names if (v := os.environ.get(n)) and os.path.isabs(v)})
