"""Confinement for everything the model runs.

Three ideas shape this package.

* Policy never reads a command string. Text rules fail in both directions: `cd x && git status` prompts,
  `rm -rf "$(cmd)"` does not. Here a command may do anything inside its box, and the box is what is decided.
* A command works on a private layer over the project. What it wrote is looked at before any of it reaches the project
  (`files.py`), so the question is never "may this command run?" but "may this change happen?".
* The box is not assumed to work. At startup `probe.py` attacks it, and unless every attack fails and every legitimate
  action succeeds, bowline treats the machine as having no sandbox and asks before each command.
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from ..disk import discard
from .net import Attempt

Ending = Literal["exit", "timeout", "interrupted", "output-limit", "stopped"]


@dataclass(frozen=True, slots=True)
class Access:
    """What one command may touch. The defaults are the least that is useful."""

    write: bool = True  # the project is writable
    git: bool = False  # .git is writable too (its hooks and config never are)
    hosts: frozenset[str] = frozenset()
    dirs: tuple[str, ...] = ()  # folders outside the project
    ports: tuple[int, ...] = ()  # services on the user's own machine
    unconfined: bool = False  # no box at all; only ever set by an explicit human answer
    cwd: str = ""  # where it starts, if not in the project's top folder
    fixed: tuple[str, ...] = ()  # what stays read-only although the folder it is in can be written


READ_ONLY = Access(write=False)


@dataclass(frozen=True, slots=True)
class Layer:
    """A private layer over the project. The command sees the project at its usual path, and what it writes lands in
    `upper`. Files put into `upper` beforehand hide the project's own, which is how older versions are tested."""

    folder: Path
    absent: tuple[str, ...] = ()  # files that are not to be seen

    @property
    def upper(self) -> Path:
        return self.folder / "upper"

    @staticmethod
    def new(folder: Path) -> Layer:
        for d in ("upper", "work", "merged"):
            (folder / d).mkdir(parents=True)
        return Layer(folder)

    def remove(self) -> None:
        inner = self.folder / "work" / "work"  # the kernel leaves this one without any permissions
        if inner.is_dir():
            inner.chmod(0o700)
        discard(self.folder)


@dataclass(slots=True)
class Ran:
    exit: int
    ended: Ending
    seconds: float
    output: Path
    stages: tuple[int, ...] = ()  # exit status of each stage of the last pipeline
    leftover: int = 0  # background jobs that ended with the command
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.ended == "exit" and self.exit == 0

    @property
    def masked_failure(self) -> bool:
        """The command reported success although a stage before the last pipe failed. 141 is a stage that was
        cut short because the next one had read enough, which is normal."""
        return self.ok and any(s not in (0, 141) for s in self.stages[:-1])


# Read by bash before the script. A pipeline ends with the status of its last stage, so `pytest | tail` always succeeds;
# this reports every stage. Nothing is added to the script itself, where an unfinished here-document would swallow it.
PRELUDE = """unset BASH_ENV
trap '{ echo "${PIPESTATUS[*]}/$(jobs -pr | wc -l)" >&"$BOWLINE_STATUS"; } 2>/dev/null' EXIT
"""


class _Starter:
    """Starts every process from one thread that lives as long as bowline. A command is set to die with the *thread* that
    started it, so one started from a short-lived thread would vanish with that."""

    def __init__(self) -> None:
        self._jobs: queue.SimpleQueue[tuple[dict[str, Any], queue.SimpleQueue[Any]]] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def __call__(self, **how: Any) -> subprocess.Popen[bytes]:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, daemon=True)
                self._thread.start()
        answer: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._jobs.put((how, answer))
        got = answer.get()
        if isinstance(got, BaseException):
            raise got
        return got  # type: ignore[no-any-return]

    def _work(self) -> None:
        while True:
            how, answer = self._jobs.get()
            try:
                answer.put(subprocess.Popen(**how))
            except BaseException as err:  # noqa: BLE001 - handed to the caller
                answer.put(err)


start_process = _Starter()


class Running:
    """A started command. Output goes to a file, never through memory."""

    def __init__(self, argv: list[str], env: dict[str, str], output: Path, cwd: str | None, status_fd: tuple[int, int],
                 done: Callable[[], list[Attempt]], *, sweep: bool = False, stdin: int = subprocess.DEVNULL) -> None:
        """`sweep`: end what a finished command has left behind. Needed where no private process space does that."""
        self.output, self._sweep = output, sweep
        self._status_r = status_fd[0]
        self._done = done
        self.since = time.time_ns()
        self._started = time.monotonic()
        with open(output, "ab") as out:
            self.proc = start_process(args=argv, env=env, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                      cwd=cwd, start_new_session=True, pass_fds=(status_fd[1],))
        os.close(status_fd[1])
        self._ended = 0.0
        if hasattr(os, "waitid"):
            threading.Thread(target=self._note_end, daemon=True).start()
        self._result: Ran | None = None
        self._lock = threading.Lock()

    def _note_end(self) -> None:
        """When it ended, not when somebody looked."""
        try:
            os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOWAIT)
        except OSError:
            return  # somebody was looking
        self._ended = time.monotonic()

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    @property
    def seconds(self) -> float:
        return time.monotonic() - self._started

    def wait(self, timeout: float, *, cancelled: Callable[[], bool] = lambda: False) -> Ran:
        """Wait for the command to end, or end it."""
        return self.watch(timeout, cancelled=cancelled) or self.stop("timeout")

    def watch(self, timeout: float, *, cancelled: Callable[[], bool] = lambda: False, max_output: int = 200_000_000) -> Ran | None:
        """Wait for the command to end. None if it is still running when the time is up."""
        deadline, pause = time.monotonic() + timeout, 0.002
        while self.proc.poll() is None:
            if cancelled():
                return self.stop("interrupted")
            if self.output.stat().st_size > max_output:
                return self.stop("output-limit")
            if time.monotonic() > deadline:
                return None
            time.sleep(pause)
            pause = min(pause * 1.5, 0.05)
        return self._finish("exit")

    def stop(self, why: Ending = "stopped", grace: float = 5.0) -> Ran:
        """Ask everything inside to end, so that git can remove its lock and a database can close; then end it."""
        inside = _descendants(self.proc.pid)
        if inside:
            for pid in inside:
                _signal(pid, signal.SIGTERM)
        else:
            self._signal_group(signal.SIGTERM)
        end = time.monotonic() + grace
        while self.proc.poll() is None and time.monotonic() < end:
            time.sleep(0.01)
        self._signal_group(signal.SIGKILL)
        return self._finish(why)

    def _signal_group(self, sig: signal.Signals) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _finish(self, ended: Ending) -> Ran:
        with self._lock:
            if self._result is None:
                code = self.proc.wait()
                if self._sweep:
                    self._signal_group(signal.SIGKILL)
                os.set_blocking(self._status_r, False)
                try:
                    raw = os.read(self._status_r, 65536)
                except OSError:
                    raw = b""
                os.close(self._status_r)
                last = raw.decode("latin-1").rstrip("\n").rsplit("\n", 1)[-1]  # ours is written last; what comes before is the command's
                stages, _, jobs = last.partition("/")
                self._result = Ran(128 - code if code < 0 else code, ended, round((self._ended or time.monotonic()) - self._started, 2), self.output,
                                   tuple(int(x) for x in stages.split() if x.isdigit()) if ended == "exit" else (), int(jobs) if jobs.isdigit() else 0, self._done())
            return self._result


def _descendants(pid: int) -> list[int]:
    """What runs inside, seen from outside. Leaves out the processes of the box itself. Empty where there is no /proc."""
    children: dict[int, list[tuple[int, str]]] = {}
    for p in os.listdir("/proc") if os.path.isdir("/proc") else ():
        if p.isdigit():
            try:
                comm, _, rest = Path("/proc", p, "stat").read_text(errors="replace").partition("(")[2].rpartition(")")
                children.setdefault(int(rest.split()[1]), []).append((int(p), comm))
            except (OSError, IndexError, ValueError):
                continue
    out: list[int] = []
    todo = [pid]
    while todo:
        for child, name in children.get(todo.pop(), ()):
            todo.append(child)
            if name != "bwrap":
                out.append(child)
    return out


def _signal(pid: int, sig: signal.Signals) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class FileRefused(Exception):
    """The box refused a file operation; the message says why."""


class Sandbox(Protocol):
    name: str
    confined: bool
    layers: bool  # can commands run on a layer over the project?
    net: Any  # None where there is no private network
    home: Path
    tmp: Path

    @property
    def tmp_seen(self) -> str:
        """The path of `tmp` for commands."""
        ...

    def start(self, script: str, access: Access, output: Path, *, layer: Layer | None = None, stdin: int = subprocess.DEVNULL) -> Running: ...
    def read(self, path: str, limit: int) -> bytes: ...
    def write(self, path: str, data: bytes, mode: int = 0o644) -> None: ...
    def close(self) -> None: ...

    def apart(self, folder: Path) -> Sandbox:
        """A box for one run of a check that shares nothing with the agent's commands but the project and what tools have
        downloaded. The caller closes it. Where that cannot be had, it is the same box."""
        ...


PASS_ENV = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "USER", "LOGNAME", "JAVA_HOME", "GOROOT", "GOPATH", "GOMODCACHE",
            "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "NVM_DIR", "PYENV_ROOT", "RBENV_ROOT", "SDKMAN_DIR", "VOLTA_HOME",
            "BUN_INSTALL", "DENO_DIR", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "ANDROID_HOME", "NIX_PROFILES",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "PIP_CERT",
            "GIT_SSL_CAINFO", "CARGO_HTTP_CAINFO")
FIXED_ENV = {"TERM": "dumb", "NO_COLOR": "1", "PAGER": "cat", "GIT_PAGER": "cat", "MANPAGER": "cat", "GIT_TERMINAL_PROMPT": "0",
             "GIT_OPTIONAL_LOCKS": "0", "PYTHONUNBUFFERED": "1", "DEBIAN_FRONTEND": "noninteractive", "SHELL": "/bin/bash",
             "TMPDIR": "/tmp", "NPM_CONFIG_UPDATE_NOTIFIER": "false"}


def command_env(extra: tuple[str, ...] = ()) -> dict[str, str]:
    """An allowlist, so a key exported in the user's shell is not handed to whatever the model runs."""
    return {k: v for k in (*PASS_ENV, *extra) if (v := os.environ.get(k)) is not None} | FIXED_ENV
