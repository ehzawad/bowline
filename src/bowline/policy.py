"""Who may do what. Pure functions over effects; no command text, no model.

The rule: what can be taken back happens, what cannot is asked. Changes in the project can be taken back. Reaching a host,
changing git's history, touching other folders and leaving the sandbox cannot, so a person decides. So does a change to a
file that other programs run by themselves: by the time anyone looks, it has run.

Being asked often makes people worse at it (they caught 13.6% of planted dangerous commands, and about 5% after fifty
prompts), so questions have to be few, and each names the effect instead of showing a command to decode.
"""

from __future__ import annotations

import fnmatch
import functools
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .config import Config, config_dir, state_dir

Kind = Literal["host", "port", "git", "dir", "autorun", "lose", "unconfined", "limit", "talk"]


@dataclass(frozen=True, slots=True)
class Need:
    """Something only a person can grant."""

    kind: Kind
    what: str
    why: str  # what cannot be undone about it
    show: str = ""  # exactly what would happen, where that can be shown
    paths: tuple[str, ...] = ()  # the files, if it is about files

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.what}"


# Files that something else runs or obeys without the user starting it: on opening the folder, entering it, or committing.
AUTORUN = (
    ".vscode/*", ".idea/*", ".zed/*", ".fleet/*", "*.code-workspace", ".devcontainer/*", ".devcontainer.json", ".exrc", ".vimrc", ".nvimrc", ".nvim.lua", ".lvimrc", ".dir-locals.el",  # editors
    ".envrc", ".envrc.*", ".mise.toml", "mise.toml", ".mise/*", ".config/mise/*", ".config/mise.toml", ".rvmrc", ".autoenv*",  # shells
    ".husky/*", ".githooks/*", ".pre-commit-config.yaml", "lefthook.y*ml", ".lefthook.y*ml", ".gitmodules", ".hg/hgrc*", ".hg/sharedpath", ".sl/config", ".jj/repo/config.toml",  # git and others
    ".claude/*", ".mcp.json", ".cursor/*", ".codex/*", ".gemini/*", ".opencode/*", "opencode.json", ".kiro/*", ".windsurf/*", ".aider.conf.yml", "bowline.toml",  # agents
    "*.pth", "sitecustomize.py", "usercustomize.py")  # python, at every start
KEYS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".password-store", ".config/gcloud", ".config/gh", ".local/share/keyrings", "Library/Keychains")
SYSTEM = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/run", "/sbin", "/sys", "/usr", "/System", "/Library", "/private/etc", "/private/var/run")
# direnv evaluates these again as soon as they change, if the project has an .envrc that uses them.
WITH_DIRENV = ("flake.nix", "shell.nix", "default.nix", "devbox.json", "devenv.nix")
# Changes that are ordinary code but decide who can do what, so the report puts them first.
SENSITIVE = (".github/*", ".gitlab-ci.yml", ".circleci/*", "CODEOWNERS", "Dockerfile*", "docker-compose*", "*.tf", "Makefile", "package.json",
             "*lock*", "requirements*.txt", "pyproject.toml", "go.mod", "Cargo.toml", "conftest.py", "setup.py", ".npmrc", ".yarnrc*", "AGENTS.md", "CLAUDE.md")


def matches(path: str, patterns: Iterable[str]) -> bool:
    return _pattern(tuple(patterns)).fullmatch(path.lower()) is not None  # some file systems do not tell .VSCode from .vscode


@functools.lru_cache(64)
def _pattern(patterns: tuple[str, ...]) -> re.Pattern[str]:
    """One for all of them, because it is asked of every file. A pattern fits a path from any folder on."""
    return re.compile("(?:.*/)?(?:" + "|".join(fnmatch.translate(p.lower()) for p in patterns) + ")" if patterns else r"(?!)", re.S)


def runs_by_itself(path: str, *, direnv: bool = False, told: Iterable[str] = ()) -> bool:
    """A file that acts without being started. `told`: files and folders the user's git settings name. What makes a folder a
    repository, where git would run something, is found in gitcode.py, because no single file shows it."""
    return matches(path, AUTORUN) or (direnv and matches(path, WITH_DIRENV)) or any(path == t or path.startswith(t + "/") for t in told)


def needs(args: dict[str, Any], config: Config) -> list[Need]:
    """What a command asks for beyond its box."""
    out = [Need("host", h, f"anything this command can read could be sent to {h}, and what is sent cannot be recalled")
           for h in args.get("hosts", ()) if h not in config.open_hosts]
    out += [Need("port", str(p), "commands can then use this service of your machine, for example change a database, and undo does not cover that")
            for p in args.get("ports", ()) if str(p) not in config.ports]
    if args.get("git") and not config.git:
        out.append(Need("git", ".git", "it can commit, move branches and drop stashes; hooks and git config stay protected, and its commits are not signed"))
    for d in args.get("dirs", ()):
        keys = keys_in(d)
        out.append(Need("dir", d, "commands can read and change everything in it. Undo does not cover that, and what they put there may later run with all of your access."
                        + (f" It holds keys or sign-ins: {', '.join(keys)}" if keys else "")))
    return out


def keys_in(folder: str) -> list[str]:
    """Well-known places for keys and sign-ins that are in this folder, or that it is in."""
    d, home = Path(folder), Path.home()
    return [k for k in KEYS if (p := home / k).exists() and (p.is_relative_to(d) or d.is_relative_to(p))]


def off_limits(folder: str, project: Path) -> str:
    """Why a folder cannot be opened to commands even if the user were to agree, or nothing. Links are resolved already."""
    d, home = Path(folder), Path(os.path.realpath(Path.home()))
    if project.is_relative_to(d):
        return "contains the project. Name the folder you need"
    if home.is_relative_to(d):
        return "is or contains the user's home folder, with their keys and startup files. Name the folder you need"
    for own in (state_dir(), config_dir()):
        if (o := Path(os.path.realpath(own))).is_relative_to(d) or d.is_relative_to(o):
            return "holds bowline's own files"
    if any(d.is_relative_to(s) for s in SYSTEM):
        return "belongs to the system. Commands can read most of it as it is; to change it, or to use a service such as docker, ask the user to do that part"
    return ""


def missing(wanted: Iterable[Need], granted: set[str]) -> list[Need]:
    return [n for n in wanted if n.key not in granted]


def in_words(kind: str, what: str) -> str:
    """The one place where a need is put into words. Fits after "agree to" and before "needs agreement"."""
    return {"host": f"reaching {what}", "port": f"using the service at port {what} of the user's machine", "git": "changing git state", "dir": f"access to {what}",
            "autorun": f"changing {what}", "lose": f"replacing or deleting {what}, of which no copy can be kept", "unconfined": "doing this without a sandbox", "limit": f"going on, with {what}",
            "talk": f"passing messages to sessions in {what}"}.get(kind, what)


def flag(kind: str, what: str) -> str:
    """How to allow it from the start."""
    return {"host": f"--host {what}", "port": f"--port {what}", "git": "--git", "talk": f"--talk {what}"}.get(kind, "")
