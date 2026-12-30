"""Pick the sandbox for this machine, attack it, and use it only if it held."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

from ..config import Config
from ..gitcode import UsersGit
from . import Layer, Sandbox
from .probe import Finding, lone_network, probe, probe_layer
from .unboxed import Unboxed


def choose(workspace: Path, project: Path, session: Path, config: Config, nested: tuple[str, ...] = (), foreign: str = "", git: UsersGit | None = None) -> tuple[Sandbox, list[Finding]]:
    """`foreign` names a file that belongs to someone else and that this user may write; layers cannot take over such files."""
    places = (workspace, project / "home", session / "tmp", session / "shared")
    without = Unboxed(*places, env_names=config.env)
    if config.sandbox == "none":
        return without, [Finding("a sandbox is wanted", False, "you turned it off")]
    box: Any
    try:
        if sys.platform == "linux":
            from .bwrap import Bubblewrap

            box = Bubblewrap(*places, readable=config.readable, devices=config.devices, env_names=config.env, protect=("bowline.toml", *config.protect),
                             hide=config.hide, nested_repos=nested, git=git or UsersGit())
        elif sys.platform == "darwin":
            from .seatbelt import Seatbelt

            box = Seatbelt(*places, readable=config.readable, env_names=config.env, protect=("bowline.toml", *config.protect), hide=config.hide, nested_repos=nested, git=git or UsersGit())
        else:
            raise OSError(f"there is no sandbox for {sys.platform} yet; on Windows, use WSL")
    except (OSError, ImportError) as err:
        return without, [Finding("a sandbox is available", False, str(err))]
    session.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="probe-", dir=session) as d:
        ground, layer = Path(d, "project"), Layer.new(Path(d, "layer"))
        ground.mkdir()
        box.workspace, box.nested_repos = ground, ()
        findings = probe(box, ground, Path(d, "outside"))
        box.workspace, box.nested_repos = workspace, nested
        if not all(f.ok for f in findings):
            box.close()
            return without, findings
        found = Finding("commands work on a private layer over the project", False, f"{foreign} belongs to another user or group") if foreign else probe_layer(box, workspace, layer)
        layer.remove()
    box.layers = found.ok
    if box.name == "bubblewrap":
        box.with_caches()
    return box, [*findings, found, lone_network(box.net)]

