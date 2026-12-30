"""macOS: sandbox-exec.

NOT TESTED ON A MAC. This backend was written on Linux, from Apple's profile language and the published profile of Anthropic's
sandbox-runtime (Apache-2.0). It is only ever used if it passes the attacks in `probe.py` on your machine; if it does not,
bowline asks before each command, as it does where there is no sandbox.

Two things differ from Linux. There are no layers, so commands work on the project itself and bowline compares it with how it
was before. And there is no private network: commands can start servers, but reach only the ports of servers this session
started and those the user agreed to.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ..gitcode import UsersGit, git_dirs
from . import PRELUDE, Access, FileRefused, Layer, Running, command_env
from .bwrap import HOME_TOOLS, _cert_paths, _tool_roots, _unlink, furnish
from .net import Attempt, Door

READABLE = ("/usr", "/bin", "/sbin", "/System", "/Library", "/opt", "/Applications/Xcode.app", "/private/etc", "/private/var/db/dyld", "/private/var/db/timezone",
            "/private/var/select", "/private/var/db/xcode_select_link", "/dev", "/nix")
SERVICES = ("com.apple.system.logger", "com.apple.logd", "com.apple.system.notification_center", "com.apple.system.opendirectoryd.libinfo",
            "com.apple.system.opendirectoryd.membership", "com.apple.bsd.dirhelper", "com.apple.lsd.mapdb", "com.apple.FontObjectsServer", "com.apple.fonts", "com.apple.PowerManagement.control",
            "com.apple.distributed_notifications@Uv3")


class HostNet:
    """The machine's own network, reached only through doors."""

    def __init__(self) -> None:
        self.running: list[Running] = []

    def door(self, hosts: frozenset[str]) -> Door:
        listener = socket.create_server(("127.0.0.1", 0))
        return Door(listener, int(listener.getsockname()[1]), hosts)

    def passage(self, port: int) -> None: ...

    def expose(self, port: int) -> int:
        return port  # it already listens on the user's own machine

    def listening(self) -> set[int]:
        """Ports of servers this session has started."""
        self.running = [r for r in self.running if r.alive]
        out = set()
        for r in self.running:
            p = subprocess.run(["lsof", "-nP", "-a", "-g", str(r.proc.pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True, text=True, check=False)
            out |= {int(x.rsplit(":", 1)[1]) for x in p.stdout.split("\n") if x.startswith("n") and x.rsplit(":", 1)[-1].isdigit()}
        return out

    def close(self) -> None: ...


@dataclass
class Seatbelt:
    workspace: Path
    home: Path
    tmp: Path
    shared: Path
    readable: tuple[str, ...] = ()
    env_names: tuple[str, ...] = ()
    protect: tuple[str, ...] = ()
    hide: tuple[str, ...] = ()
    nested_repos: tuple[str, ...] = ()
    dirs: tuple[str, ...] = ()
    name: str = "sandbox-exec"
    confined: bool = True
    layers: bool = False
    net: HostNet = field(default_factory=HostNet)
    git: UsersGit = field(default_factory=UsersGit)

    def __post_init__(self) -> None:
        if not shutil.which("sandbox-exec"):
            raise OSError("sandbox-exec is missing")
        for d in (self.home, self.tmp, self.shared):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        furnish(self.home, self.git)
        self._prelude = self.shared.parent / "prelude"
        self._prelude.write_text(PRELUDE)

    # -- the box -----------------------------------------------------------------------------------

    def profile(self, access: Access, door: int, script: Path | None = None) -> str:
        """Later rules win, so what is allowed comes first and what is protected inside it comes after."""
        user = Path.home()
        tools = [user / t for t in HOME_TOOLS if (user / t).exists()]
        read = [*map(Path, READABLE), *tools, *map(Path, (*_tool_roots(user), *_cert_paths(), *self.readable, *([self.git.hooks] if self.git.hooks else []))), self.workspace, self.home, self.tmp, self.shared, self._prelude,
                *map(Path, access.dirs), *([script] if script else [])]
        write = [self.home, self.tmp, *([self.workspace] if access.write else []), *map(Path, access.dirs)]
        deny = [*(self.workspace / p for p in self.protect), *map(Path, access.fixed)]
        for root in (self.workspace, *(self.workspace / n for n in self.nested_repos), *map(Path, access.dirs)):
            dot = root / ".git"
            for d in git_dirs(root):
                deny += [d / n for n in ("config", "config.worktree", "hooks", "info/attributes")] if access.git else [d]
                read.append(d)
                write += [d] if access.git else []
            if dot.is_file():
                deny.append(dot)
        ports = sorted({door, *access.ports, *self.net.listening()})
        return "\n".join([
            "(version 1)", "(deny default)", "(allow process-exec)", "(allow process-fork)", "(allow process-info* (target same-sandbox))", "(allow signal (target same-sandbox))",
            "(allow user-preference-read)", "(allow sysctl-read)", "(allow ipc-posix-shm)", "(allow ipc-posix-sem)", "(allow iokit-get-properties)",
            f"(allow mach-lookup {' '.join(f'(global-name {quoted(s)})' for s in SERVICES)})",
            "(allow file-read-metadata)", '(allow file-read* (literal "/"))', f"(allow file-read* {paths(read)})", f"(allow file-write* {paths(write)})",
            '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (regex #"^/dev/fd/"))',
            '(allow file-ioctl (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper"))',
            *([f"(deny file-write* {paths(deny)})"] if deny else []),
            f"(deny file-write* (literal {quoted(self.workspace / '.git')}))",  # it can neither be renamed nor replaced
            *([f"(deny file-read* {paths([self.workspace / h for h in self.hide])})"] if self.hide else []),
            '(allow network-bind (local ip "localhost:*"))', '(allow network-inbound (local ip "localhost:*"))',
            *(f'(allow network-outbound (remote ip "localhost:{p}"))' for p in ports),
        ])

    # -- running -----------------------------------------------------------------------------------

    def start(self, script: str, access: Access, output: Path, *, layer: Layer | None = None, stdin: int = subprocess.DEVNULL) -> Running:
        if layer:
            raise OSError("there are no layers on this system")
        fd, name = tempfile.mkstemp(prefix="cmd-", dir=self.shared.parent)
        os.write(fd, script.encode("utf-8", "surrogateescape"))
        os.close(fd)
        file, status = Path(name), os.pipe()
        ours = {"BOWLINE_STATUS": str(status[1]), "BASH_ENV": str(self._prelude)}
        if access.unconfined:
            return Running(["bash", name], {**os.environ, **ours}, output, access.cwd or str(self.workspace), status, lambda: _unlink(file), sweep=True, stdin=stdin)
        door = self.net.door(access.hosts)
        env = command_env(self.env_names) | ours | door.env() | {"HOME": str(self.home), "TMPDIR": str(self.tmp)}
        for var, rel in (("RUSTUP_HOME", ".rustup"), ("PYENV_ROOT", ".pyenv"), ("NVM_DIR", ".nvm")):
            if (Path.home() / rel).is_dir():
                env.setdefault(var, str(Path.home() / rel))

        def done() -> list[Attempt]:
            _unlink(file)
            return door.close()

        argv = ["sandbox-exec", "-p", self.profile(access, door.port, file), "/bin/bash", name]
        running = Running(argv, env, output, access.cwd or str(self.workspace), status, done, sweep=True, stdin=stdin)
        self.net.running.append(running)
        return running

    def _file(self, access: Access, argv: list[str], data: bytes | None = None) -> bytes:
        p = subprocess.run(["sandbox-exec", "-p", self.profile(access, 1), *argv], input=data, capture_output=True, check=False, env=command_env() | {"HOME": str(self.home)}, timeout=60)
        if p.returncode != 0:
            raise FileRefused(p.stderr.decode(errors="replace").strip().split("\n")[-1][:300] or f"exit {p.returncode}")
        return p.stdout

    def read(self, path: str, limit: int) -> bytes:
        return self._file(Access(write=False, dirs=self.dirs), ["/usr/bin/head", "-c", str(limit), path])

    def write(self, path: str, data: bytes, mode: int = 0o644) -> None:
        self._file(Access(write=False, dirs=self.dirs), ["/bin/sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1" && chmod "$2" "$1"', "sh", path, f"{mode:o}"], data)

    def close(self) -> None: ...

    @property
    def tmp_seen(self) -> str:
        return str(self.tmp)

    def apart(self, folder: Path) -> Seatbelt:
        return self


def quoted(value: object) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def paths(items: list[Path]) -> str:
    """Seatbelt compares real paths, and on macOS /tmp and /var are links."""
    return " ".join(dict.fromkeys(f"(subpath {quoted(os.path.realpath(p))})" for p in items))
