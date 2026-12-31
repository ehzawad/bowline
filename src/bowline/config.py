"""Settings, and where each one came from.

Three sources, later ones win: built-in defaults, the user's own file, the command line. A project may also carry a
`bowline.toml`, but a repository is something you clone from strangers, so it can only say how to check the work and make
things stricter. It can never grant itself anything.

An unknown or impossible setting is an error. A setting that is accepted and then ignored is worse than none.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from .sandbox.net import REGISTRIES, valid_host


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    max_cost: float = 10.0  # US dollars per session; the harness stops there and can be resumed
    max_minutes: float = 0.0  # 0 means no limit
    max_turns: int = 400
    compact_at: int = 200_000  # prompt tokens. Lower is not cheaper in the end: see docs/DESIGN.md
    cache: str = "auto"  # how long the provider keeps the conversation at hand: "5m", "1h", or by whether someone is watching
    output_chars: int = 30_000  # how much of a command's output the model is shown; the rest stays on disk
    checks: tuple[str, ...] = ()
    detect_checks: bool = True
    check_minutes: float = 15.0
    fix_rounds: int = 3  # how often a failing check sends an unattended agent back
    require: str = ""  # "checked" or "tested": the exit status is 3 when the result is weaker than that
    review: bool = False
    hosts: tuple[str, ...] = ()  # reachable without asking
    registries: bool = True  # download-only package hosts are reachable without asking
    git: bool = False  # commits and other changes to .git without asking
    readable: tuple[str, ...] = ()  # paths outside the project that commands may read
    env: tuple[str, ...] = ()  # names of environment variables commands may see
    devices: tuple[str, ...] = ()  # e.g. /dev/nvidia0
    protect: tuple[str, ...] = ()  # paths in the project that commands may not write
    hide: tuple[str, ...] = ()  # paths in the project whose content neither commands nor the model get to see
    ports: tuple[str, ...] = ()  # services on this machine that commands may reach without asking, such as 5432
    talk: tuple[str, ...] = ()  # folders of other projects whose sessions the agent may write to without asking
    wake: bool = True  # an idle session starts working when a message from another session arrives
    sandbox: str = "auto"  # "none" says that this whole machine is disposable: commands run without a sandbox and without questions
    max_file_mb: int = 50  # larger files are not covered by undo
    sources: Mapping[str, str] = field(default_factory=dict, compare=False)

    @property
    def open_hosts(self) -> frozenset[str]:
        return frozenset(self.hosts) | (REGISTRIES if self.registries else frozenset())


PROJECT_MAY_SET = {"checks", "hide", "protect"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
TYPES: dict[str, Any] = {f.name: type(f.default) for f in fields(Config) if f.name != "sources"}


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "bowline"


def user_file() -> Path:
    return config_dir() / "config.toml"


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "bowline"


def load(workspace: Path, flags: Mapping[str, Any] | None = None) -> Config:
    config = Config()
    if (f := user_file()).is_file():
        config = _merge(config, _read(f), str(f))
    if (f := workspace / "bowline.toml").is_file() and not f.is_symlink():
        wanted = _read(f)
        if extra := sorted(set(wanted) - PROJECT_MAY_SET):
            raise ConfigError(f"{f} sets {', '.join(extra)}. A project file can only set {' and '.join(sorted(PROJECT_MAY_SET))}, because "
                              f"anyone who can change the repository can change it. Put the rest in {user_file()}.")
        config = _merge(config, wanted, str(f))
    return _merge(config, {k: v for k, v in (flags or {}).items() if v is not None}, "command line")


def _read(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as err:
        raise ConfigError(f"{path}: {err}") from err


def _merge(config: Config, values: Mapping[str, Any], source: str) -> Config:
    new: dict[str, Any] = {}
    for key, value in values.items():
        if key not in TYPES:
            raise ConfigError(f"{source}: there is no setting called {key!r}. Known settings: {', '.join(sorted(TYPES))}.")
        want = TYPES[key]
        if want is tuple:
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{source}: {key} must be a list of strings.")
            value = tuple(dict.fromkeys((*getattr(config, key), *value))) if key in ("hosts", "protect", "hide", "readable", "env", "ports", "talk") else tuple(value)
        elif want is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        elif type(value) is not want:
            raise ConfigError(f"{source}: {key} must be a {want.__name__}, not {value!r}.")
        new[key] = value
    config = replace(config, **new, sources={**config.sources, **dict.fromkeys(new, source)})
    if config.effort not in EFFORTS:
        raise ConfigError(f"{source}: effort must be one of {', '.join(EFFORTS)}.")
    if config.require not in ("", "checked", "tested"):
        raise ConfigError(f"{source}: require must be checked or tested.")
    if config.cache not in ("auto", "5m", "1h"):
        raise ConfigError(f"{source}: cache must be auto, 5m or 1h.")
    if config.sandbox not in ("auto", "none"):
        raise ConfigError(f"{source}: sandbox must be auto or none.")
    if bad := [p for p in config.ports if not (p.isdigit() and 0 < int(p) < 65536)]:
        raise ConfigError(f"{source}: not a port number: {', '.join(bad)}.")
    if bad := [h for h in config.hosts if not valid_host(h)]:
        raise ConfigError(f"{source}: not an exact host name: {', '.join(bad)}. Wildcards, addresses and ports are not accepted.")
    if config.output_chars < 1000 or config.compact_at < 50_000:
        raise ConfigError(f"{source}: output_chars must be at least 1000 and compact_at at least 50000; below that the model works half blind.")
    return config


def explain(config: Config) -> str:
    """Every effective value and who set it."""
    rows = [(name, getattr(config, name), config.sources.get(name, "default")) for name in TYPES]
    width = max(len(n) for n, _, _ in rows)
    return "\n".join(f"{n:<{width}}  {_plain(v):<32}  {s}" for n, v, s in rows)


def _plain(v: Any) -> str:
    return "[" + ", ".join(v) + "]" if isinstance(v, tuple) else str(v).lower() if isinstance(v, bool) else str(v)
