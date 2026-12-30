"""Shared fixtures. Tests that need the real sandbox are skipped, loudly, where it cannot run."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bowline.files import Files
from bowline.sandbox import Access, Layer, Ran
from bowline.store import Store
from bowline.versions import Done


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    d = tmp_path / "ws"
    d.mkdir()
    return d


@pytest.fixture
def git_ws(ws: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    return ws


class Box:
    """A real sandbox plus one-line ways to run something in it."""

    def __init__(self, ws: Path, state: Path) -> None:
        from bowline.sandbox.bwrap import Bubblewrap

        self.ws, self.state = ws, state
        self.box = Bubblewrap(ws, state / "home", state / "tmp", state / "shared")
        self._n = 0

    def __call__(self, script: str, access: Access | None = None, timeout: float = 20, layer: Layer | None = None) -> tuple[Ran, str]:
        self._n += 1
        out = self.state / f"out-{self._n}"
        ran = self.box.start(script, access or Access(), out, layer=layer).wait(timeout)
        return ran, out.read_text(errors="replace")

    def files(self) -> Files:
        f = Files(self.ws, Store(self.state / "store"), self.state, index=self.state / "index.json")
        f.look()
        return f

    def step(self, files: Files, script: str, access: Access | None = None, meanwhile: Callable[[], None] = lambda: None) -> tuple[Ran, str, Done]:
        """Run a command as a transaction. `meanwhile` happens after it has ended and before its changes are carried over."""
        self._n += 1
        out, layer = self.state / f"out-{self._n}", Layer.new(self.state / "layers" / str(self._n))
        files.before_command()
        running = self.box.start(script, access or Access(), out, layer=layer)
        ran = running.wait(20)
        meanwhile()
        done = files.carry_over(files.plan(layer.upper, running.since))
        layer.remove()
        return ran, out.read_text(errors="replace"), done


@pytest.fixture
def make_box(tmp_path: Path) -> Iterator[Callable[[Path], Box]]:
    made: list[Box] = []

    def make(ws: Path) -> Box:
        try:
            b = Box(ws, tmp_path / f"state-{len(made)}")
        except OSError as err:
            pytest.skip(f"no sandbox on this machine: {err}")
        made.append(b)
        return b

    yield make
    for b in made:
        b.box.close()


@pytest.fixture
def box(git_ws: Path, make_box: Callable[[Path], Box]) -> Box:
    return make_box(git_ws)


# -- whole sessions ----------------------------------------------------------------------------------


@pytest.fixture
def world(git_ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    from bowline.session import Session

    from world import World

    monkeypatch.setattr(Session, "forgiving", False)
    w = World(git_ws)
    yield w
    for s in w.sessions:
        s.close()


@pytest.fixture
def calc(world: Any) -> Any:
    from world import BROKEN, TESTS

    world.write("calc.py", BROKEN)
    world.write("test_calc.py", TESTS)
    return world
