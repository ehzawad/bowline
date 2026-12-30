"""No box. Used where none is available, where the available one did not hold, and where the user says that the whole machine
is disposable. Unless the user said that, a person agrees to every command."""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import PRELUDE, Access, FileRefused, Layer, Running, command_env
from .net import Attempt, Namespace


@dataclass
class Unboxed:
    workspace: Path
    home: Path
    tmp: Path
    shared: Path
    env_names: tuple[str, ...] = ()
    nested_repos: tuple[str, ...] = ()
    dirs: tuple[str, ...] = ()
    name: str = "none"
    confined: bool = False
    layers: bool = False
    net: Namespace | None = None

    def start(self, script: str, access: Access, output: Path, *, layer: Layer | None = None, stdin: int = subprocess.DEVNULL) -> Running:
        if not access.unconfined:
            raise OSError("refusing to run a command without a sandbox and without a person's agreement")
        fd, name = tempfile.mkstemp(prefix="cmd-", dir=self.shared.parent)
        os.write(fd, script.encode("utf-8", "surrogateescape"))
        os.close(fd)
        prelude = self.shared.parent / "prelude"
        prelude.write_text(PRELUDE)
        status = os.pipe()
        env = command_env(self.env_names) | {"HOME": str(Path.home()), "BOWLINE_STATUS": str(status[1]), "BASH_ENV": str(prelude)}

        def done() -> list[Attempt]:
            os.unlink(name)
            return []

        return Running(["bash", name], env, output, access.cwd or str(self.workspace), status, done, sweep=True, stdin=stdin)

    def _allowed(self, path: str) -> Path:
        real = Path(path).resolve()
        if any(real.is_relative_to(Path(d).resolve()) for d in (str(self.shared), *self.dirs)):
            return real
        raise FileRefused("it is outside the project")

    def read(self, path: str, limit: int) -> bytes:
        real = self._allowed(path)
        if real.is_dir():
            raise FileRefused("it is a folder")
        if not real.is_file():
            raise FileRefused("No such file or directory" if not real.exists() else "it is not a regular file")
        with real.open("rb") as f:
            return f.read(limit)

    def write(self, path: str, data: bytes, mode: int = 0o644) -> None:
        real = self._allowed(path)
        if real.is_relative_to(self.shared.resolve()):
            raise FileRefused("bowline's own records cannot be changed")
        try:
            real.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".bowline-", dir=real.parent)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, mode)
            os.replace(tmp, real)
        except OSError as err:
            raise FileRefused(str(err)) from err

    def close(self) -> None: ...

    @property
    def tmp_seen(self) -> str:
        return str(self.tmp)

    def apart(self, folder: Path) -> Unboxed:
        return self
