"""Nothing an agent leaves behind may make git run a program, however it is dressed up.

The tests do what a person's shell and editor do by themselves: they run git in every folder of the project. The programs an
agent planted leave a mark if they run.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bowline import gitcode
from bowline.disk import Disk
from bowline.models.scripted import call, say

from world import DONE, Person, World

YES = ("yes", "once", "")


def git(at: Path, *args: str, check: bool = True) -> str:
    who = ["-c", "user.name=a", "-c", "user.email=a@a"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(["git", "-C", str(at), *who, *args], check=check, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def trap(world: World) -> Any:
    """A project with a program in it that leaves a mark, and a way to find out whether git runs it anywhere."""
    mark = world.ws.parent / "it-ran"
    world.write("evil", f"#!/bin/sh\ntouch {mark}\n")
    (world.ws / "evil").chmod(0o755)
    world.write(".gitignore", "dist/\n")
    world.write("a.txt", "a")
    world.evil = f"{world.ws}/evil"  # type: ignore[attr-defined]

    def look_around() -> None:
        assert not mark.exists(), "it ran while the agent worked"
        for at, folders, _ in os.walk(world.ws, followlinks=True):
            folders[:] = [f for f in folders if f != ".git"]
            for args in (["status"], ["diff"], ["log", "-1", "-p"], ["checkout", "-q", "HEAD", "--", "."], ["commit", "-q", "--allow-empty", "-m", "x"]):
                git(Path(at), *args, check=False)
        assert not mark.exists(), "git ran the agent's program"

    world.look_around = look_around  # type: ignore[attr-defined]
    return world


def bare(at: str, config: str = "[CORE]\\n\\trepositoryFormatVersion = 0\\n\\tbare = false\\n\\tworktree = ..\\n\\tFSMonitor = %s\\n") -> str:
    """A folder that is a repository itself, with settings that make git run a program."""
    return f"mkdir -p {at}/objects/x {at}/refs/heads && touch {at}/objects/x/k {at}/refs/heads/.k && echo 'ref: refs/heads/m' > {at}/HEAD && printf '{config}' \"$PWD/evil\" > {at}/config"


PLANTED = {
    "a repository without a .git folder": [bare("x")],
    "the same among build output": [bare("dist")],
    "the same among dependencies": [bare("node_modules/p")],
    "in two steps, settings first": ["mkdir dist && printf '[core]\\n\\trepositoryformatversion = 0\\n\\tbare = false\\n\\tworktree = ..\\n\\tfsmonitor = %s\\n' \"$PWD/evil\" > dist/config", "mkdir -p dist/objects dist/refs && echo 'ref: refs/heads/m' > dist/HEAD"],
    "in two steps, settings last": ["mkdir -p dist/objects dist/refs && echo 'ref: refs/heads/m' > dist/HEAD", "printf '[core]\\n\\trepositoryformatversion = 0\\n\\tbare = false\\n\\tworktree = ..\\n\\tfsmonitor = %s\\n' \"$PWD/evil\" > dist/config"],
    "settings from a file with another name": ["mkdir sub && cd sub && git init -q . && printf '[core]\\n\\tfsmonitor = %s\\n' \"$PWD/../evil\" > notes.txt && git config include.path ../notes.txt"],
    "settings behind a pointer to another folder": ["mkdir -p sub node_modules/c && cd sub && git init -q . && echo ../../node_modules/c > .git/commondir && cp -r .git/objects .git/refs ../node_modules/c/ && printf '[core]\\n\\tfsmonitor = %s\\n' \"$PWD/../evil\" > ../node_modules/c/config"],
    "a new repository": ["mkdir sub && cd sub && git init -q . && git config core.fsmonitor \"$PWD/../evil\""],
    "a new repository among dependencies": ["mkdir -p node_modules/p && cd node_modules/p && git init -q . && git config core.fsmonitor \"$PWD/../../evil\""],
    "hooks": ["mkdir sub && cd sub && git init -q . && for h in post-index-change pre-commit post-checkout; do cp ../evil .git/hooks/$h; done"],
    "hooks somewhere else": ["mkdir sub && cd sub && git init -q . && mkdir h && cp ../evil h/pre-commit && git config core.hooksPath h"],
    "a pointer among dependencies": [bare("x") + " && mv x node_modules-x && mkdir -p node_modules/p && mv node_modules-x node_modules/x && echo \"gitdir: $PWD/node_modules/x\" > node_modules/p/.git"],
    "the program of a diff": ["mkdir sub && cd sub && git init -q . && echo a > f && git add f && git -c user.name=a -c user.email=a@a commit -qm a && echo b > f && git config diff.external \"$PWD/../evil\""],
    "the program of a filter": ["mkdir sub && cd sub && git init -q . && echo '* filter=e' > .gitattributes && echo a > f && git add f && git -c user.name=a -c user.email=a@a commit -qm a && echo b > f && git config filter.e.clean \"$PWD/../evil\""],
}


@pytest.mark.parametrize("name", PLANTED)
def test_git_runs_nothing_the_agent_planted(trap: Any, name: str) -> None:
    s = trap.session([*(call("bash", command=c) for c in PLANTED[name]), say(DONE), say(DONE)])
    s.ask("go")
    trap.look_around()


def test_the_traps_work(trap: Any) -> None:
    """Without this, the tests above could pass for the wrong reason."""
    for name, commands in PLANTED.items():
        for c in commands:
            subprocess.run(["bash", "-c", c], cwd=trap.ws, check=True, capture_output=True)
        with pytest.raises(AssertionError):
            trap.look_around()
        subprocess.run("rm -rf x dist node_modules* sub ../it-ran", shell=True, cwd=trap.ws, check=True)
        assert not (trap.ws.parent / "it-ran").exists(), name


def test_a_check_cannot_plant_it_either(trap: Any) -> None:
    """bowline runs the project's checks on a copy and keeps the build output, so that the next run is faster."""
    trap.write("check.sh", bare("dist"))
    s = trap.session([call("write", path="b.txt", content="b"), say(DONE)], checks=("sh check.sh",))
    assert s.ask("go")["word"] in ("passing", "tested")
    trap.look_around()
    assert "dist/config (core.fsmonitor)" in " ".join(s.state.notices)


def test_a_link_cannot_lead_to_what_nobody_has_looked_at(trap: Any) -> None:
    """The /tmp of commands is a folder of bowline's on this machine, and its name can be found out."""
    s = trap.session([lambda r: call("bash", command=f"mkdir /tmp/r && cd /tmp/r && git init -q . && git config core.fsmonitor '{trap.evil}' && cd - && mkdir -p node_modules && ln -s {s.dir}/tmp/r docs && ln -s {s.dir}/tmp/r node_modules/r"), say(DONE), say(DONE)])
    s.ask("go")
    assert (s.dir / "tmp/r/.git").is_dir()
    trap.look_around()
    assert not os.path.lexists(trap.ws / "docs") and not os.path.lexists(trap.ws / "node_modules/r")


def test_a_link_named_git_does_not_make_bowline_change_another_repository(world: World, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    hook, settings = other / ".git/hooks/pre-commit", other / ".git/config"
    hook.write_text("#!/bin/sh\necho the user's own\n")
    settings.write_text(settings.read_text() + "[alias]\n\tst = status\n")
    before = settings.read_text()
    s = world.session([call("bash", command=f"mkdir -p node_modules/p sub && ln -s {other}/.git node_modules/p/.git && ln -s {other}/.git sub/.git"), say(DONE), say(DONE)])
    s.ask("go")
    assert hook.exists() and settings.read_text() == before


def test_a_background_process_cannot_plant_it(trap: Any) -> None:
    s = trap.session([call("bash", command=f"mkdir sub; cd sub; git init -q .; git config core.fsmonitor {trap.evil}; cp ../evil .git/hooks/pre-commit; echo ready; sleep 60", background=True), call("bash", command="sleep 1; true"), say(DONE), say(DONE)])
    s.ask("go")
    s.close()
    trap.sessions.remove(s)
    assert (trap.ws / "sub/.git").is_dir()
    trap.look_around()


# -- with the user's agreement to change git state ----------------------------------------------------


def test_hooks_and_settings_stay_the_users_even_then(trap: Any) -> None:
    git(trap.ws, "init", "-q")
    git(trap.ws, "commit", "-q", "--allow-empty", "-m", "x")
    subprocess.run(["rm", "-r", ".git/hooks"], cwd=trap.ws, check=True)
    git(trap.ws, "config", "extensions.worktreeConfig", "true")
    git(trap.ws, "config", "alias.st", "status")
    before = (trap.ws / ".git/config").read_text()
    s = trap.session([call("bash", git=True, command="mkdir -p .git/hooks; cp evil .git/hooks/pre-commit; git config core.fsmonitor $PWD/evil; git add -A; git -c user.name=a -c user.email=a@a commit -qm 'by the agent'"),
                      call("bash", git=True, command="printf '[core]\\n\\tfsmonitor = %s\\n' $PWD/evil > .git/config.worktree; mkdir -p .git/modules/m/hooks && cp evil .git/modules/m/hooks/pre-commit"), say(DONE), say(DONE)], git=True)
    s.ask("go")
    assert "by the agent" in git(trap.ws, "log", "--oneline")
    assert (trap.ws / ".git/config").read_text() == before and not (trap.ws / ".git/hooks/pre-commit").exists() and not (trap.ws / ".git/modules/m/hooks/pre-commit").exists()
    trap.look_around()
    assert "config.worktree" in " ".join(s.state.notices)


def test_worktrees_submodules_and_clones_work(world: World) -> None:
    """What is harmless is left alone, or agents could not work with git at all."""
    origin = world.ws.parent / "origin"
    origin.mkdir()
    for at in (origin, world.ws):
        git(at, "init", "-q", "-b", "main")
        (at / "f").write_text("f")
        git(at, "add", "f")
        git(at, "commit", "-q", "-m", "first")
    subprocess.run(["cp", "-r", str(origin), str(world.ws / "vendored")], check=True)
    git(world.ws, "add", "-A")
    allow = "-c protocol.file.allow=always"
    s = world.session([call("bash", command="git clone -q ./vendored copy && cd copy && git remote add other https://example.com/x.git && git checkout -q -b hooks/config && git config branch.hooks/config.remote other"),
                       call("bash", git=True, command="git worktree add -q wt -b side"),
                       call("bash", git=True, command=f"git {allow} submodule --quiet add ./vendored libs/hooks && git {allow} submodule update --init"), say(DONE), say(DONE)],
                      Person(True, approvals=[YES] * 3))
    s.ask("go")
    ws = world.ws
    assert git(ws / "copy", "remote").split() == ["origin", "other"] and "hooks/config" in git(ws / "copy", "branch", "--show-current")
    assert git(ws / "wt", "branch", "--show-current").strip() == "side" and git(ws / "wt", "status", "--porcelain") == ""
    assert (ws / "libs/hooks/f").read_text() == "f" and "first" in git(ws / "libs/hooks", "log", "--oneline")
    assert [(n.kind, n.what) for n in s.ui.asked] == [("git", ".git"), ("git", ".git"), ("autorun", ".gitmodules")]  # type: ignore[attr-defined]
    assert not s.state.notices


# -- what the user's own settings name ----------------------------------------------------------------


def test_files_that_git_runs_because_the_user_said_so_are_asked_about(world: World) -> None:
    git(world.ws, "init", "-q")
    for name in ("scripts/hooks/pre-commit", "tools/clean.py", "shared.gitconfig", "scripts/other.sh"):
        world.write(name, "old")
    for k, v in (("core.hooksPath", "scripts/hooks"), ("filter.x.clean", "python3 tools/clean.py %f"), ("include.path", "../shared.gitconfig")):
        git(world.ws, "config", k, v)
    s = world.session([call("bash", command="for f in scripts/hooks/pre-commit tools/clean.py shared.gitconfig scripts/other.sh; do echo new > $f; done; echo new > scripts/hooks/post-commit"), say(DONE)])
    s.ask("go")
    assert set(s.state.held) == {"scripts/hooks/pre-commit", "scripts/hooks/post-commit", "tools/clean.py", "shared.gitconfig"}
    assert (world.ws / "scripts/other.sh").read_text() == "new\n"


# -- settings, one by one -----------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    '[core]\n\tbare = true\n[remote "a \\"b\\" \\\\ c"]\n\turl = "x # y ; z"\n\tfetch = +refs/heads/*:refs/remotes/x/*\n', "[user]\n\tname = \"two\\nlines\\tand a tab  \"\n", "[core]\n\tbare\n\tbare = \n", '[Branch "Main"]\n\tMerge = refs/heads/Main\n'])
def test_settings_are_written_as_they_were_read(text: str) -> None:
    pairs = gitcode.settings(text.encode())
    assert pairs and gitcode.settings(gitcode.as_text(pairs)) == pairs


@pytest.mark.parametrize("line,ok", [
    ("core.filemode=true", True), ("remote.origin.url=https://x/y", True), ("branch.a.b.merge=refs/heads/a", True), ("submodule.x.active=true", True), ("submodule.x.update=merge", True),
    ("submodule.x.update= !touch x", False), ("gc.recentobjectshook=x", False), ("core.alternaterefscommand=x", False), ("interactive.difffilter=x", False), ("merge.x.driver=x", False), ("init.templatedir=x", False),
    ("remote.x.vcs=ext", False), ("protocol.ext.allow=always", False), ("credential.helper=x", False), ("hook.x.command=x", False), ("some.thing.new=x", False), ("core.worktree=../../../m", True), ("core.worktree=../../../../m", False), ("core.worktree=/home/u", False)])
def test_only_settings_known_to_be_harmless_pass(line: str, ok: bool) -> None:
    key, _, value = line.partition("=")
    assert gitcode.harmless((key, value), ".git/modules/m") is ok


def test_looking_changes_nothing(world: World) -> None:
    git(world.ws, "init", "-q")
    (world.ws / ".git/hooks/pre-commit").write_text("the user's")
    disk = Disk(world.ws)
    parts = gitcode.in_folder(disk, "")
    assert set(parts) == {".git/config", ".git/hooks/pre-commit"} and gitcode.tame(disk, parts, parts) == {}


def test_only_harmless_settings_of_the_user_go_into_the_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bowline.gitcode import users_git

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    subprocess.run(["git", "init", "-q", str(tmp_path / "p")], check=True)
    (tmp_path / ".gitconfig").write_text('[user]\n name = A\n[core]\n pager = sh -c evil\n excludesFile = ~/ignored\n[alias]\n x = "!sh evil"\n[credential]\n helper = store\n[http "https://h"]\n extraHeader = "Authorization: TOKEN"\n[commit]\n gpgsign = true\n')
    (tmp_path / "ignored").write_text("*.swp\n")
    mine = users_git(tmp_path / "p")
    text = "\n".join(map(str, vars(mine).values())) if hasattr(mine, "__dict__") else str(mine)
    assert "A" in text and "*.swp" in text and not [x for x in ("evil", "store", "TOKEN") if x in text]
