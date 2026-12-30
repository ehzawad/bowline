"""Commands as transactions, and undo."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from bowline.disk import Disk
from bowline.files import Files
from bowline.known import trusted
from bowline.sandbox import Access, Layer
from bowline.store import EMPTY_TREE, Store, Tree
from bowline.versions import net

SETUP = r"""
mkdir -p src/deep/er data empty "sp ace"; echo a > src/a.py; echo b > src/deep/b.py; echo c > src/deep/er/c.py; echo SECRET=1 > .env; chmod 600 .env
seq 1 5000 > data/big.txt; ln -s src/a.py link; ln -s src linkdir; echo x > "sp ace/f'q.txt"; printf 'a\r\nb\r\n' > crlf.txt; echo '#!/bin/sh' > run.sh; chmod 755 run.sh
python3 - <<P
import sqlite3; c=sqlite3.connect("dev.db"); c.execute("create table t(x)"); c.executemany("insert into t values(?)",[(i,) for i in range(1000)]); c.commit()
P
printf '.env\ndev.db\n' > .gitignore
git -c user.name=t -c user.email=t@t add -A; git -c user.name=t -c user.email=t@t commit -qm 1
"""
SCRIPTS = {
    "nothing": "true", "only reading": "cat src/a.py; ls -R >/dev/null; git status --short",
    "edit in place": "echo more >> src/a.py; sed -i s/b/B/ src/deep/b.py", "new files": "mkdir -p n/m; echo 1 > n/m/1; echo 2 > top; touch n/empty; mkdir -p n/hollow/e",
    "delete files": "rm src/a.py .env dev.db", "delete folders": "rm -rf src data empty", "delete and make again": "rm -rf src; mkdir src; echo new > src/new.py",
    "folder becomes file": "rm -rf src; echo now-a-file > src", "file becomes folder": "rm crlf.txt; mkdir crlf.txt; echo x > crlf.txt/in",
    "link becomes file": "rm link; echo real > link", "file becomes link": "rm src/a.py; ln -s ../crlf.txt src/a.py", "write through a linked folder": "echo z > linkdir/viaLink",
    "folder becomes link": "rm -rf data; ln -s /etc data", "permissions": "chmod 755 src/a.py; chmod 400 crlf.txt; chmod 700 src/deep", "only the time": "touch -d 2001-01-01 src/a.py",
    "move files": "mv src/a.py src/z.py; mv crlf.txt 'sp ace/'", "move a folder": "mv src lib", "move into another": "mv src data/", "git clean": "echo ig >> .gitignore; echo j > ig; git clean -fdxq",
    "sqlite": "python3 -c 'import sqlite3; c=sqlite3.connect(\"dev.db\"); c.execute(\"delete from t where x<500\"); c.commit(); c.execute(\"vacuum\")'",
    "sqlite with a journal": "python3 -c 'import sqlite3; c=sqlite3.connect(\"dev.db\"); c.execute(\"pragma journal_mode=wal\"); c.execute(\"insert into t values(7)\"); c.commit()'",
    "memory mapping": "python3 -c 'import mmap; f=open(\"data/big.txt\",\"r+b\"); m=mmap.mmap(f.fileno(),0); m[0:5]=b\"HELLO\"; m.flush()'",
    "hard link": "ln src/a.py hard; echo via-hard >> hard; cat src/a.py", "tar and back": "tar cf /tmp/x.tar src && rm -rf src && tar xf /tmp/x.tar; rm /tmp/x.tar",
    "many files": "mkdir -p nm; for i in $(seq 60); do mkdir nm/$i; echo $i > nm/$i/index.js; done; rm -rf nm/1 nm/2", "swap": "mv src/a.py t; mv src/deep/b.py src/a.py; mv t src/deep/b.py",
    "odd names": r"printf x > $'new\nline'; printf x > -dash; printf x > $'\xff\xfe'; mkdir ' '; echo y > ' /tab	'", "truncate": ": > src/a.py", "fail half way": "echo one > one; false; echo two > two; exit 3",
    "venv": "python3 -m venv --without-pip .venv", "node_modules": "mkdir -p node_modules/a; echo 1 > node_modules/a/i.js; ln -s a node_modules/b", "same content again": "cat src/a.py > t; cat t > src/a.py; rm t",
    "remove a link": "rm linkdir link", "nested new repository": "mkdir sub; git init -q sub; echo s > sub/file", "unreadable folder": "mkdir shut; echo x > shut/f; chmod 500 shut",
}


def tree(root: Path, *, git: bool = False) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for d, folders, files in os.walk(root):
        if not git and ".git" in folders:
            folders.remove(".git")
        for n in folders + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            kind = "link" if stat.S_ISLNK(st.st_mode) else "folder" if stat.S_ISDIR(st.st_mode) else "file"
            data = os.readlink(p) if kind == "link" else hashlib.sha1(Path(p).read_bytes()).hexdigest() if kind == "file" else ""
            out[os.path.relpath(p, root)] = (kind, "" if kind == "link" else oct(stat.S_IMODE(st.st_mode)), data)
    return out


@pytest.mark.parametrize("name", SCRIPTS)
def test_a_transaction_does_what_the_command_would_have_done_and_undo_takes_it_back(box, name: str) -> None:  # type: ignore[no-untyped-def]
    ws: Path = box.ws
    subprocess.run(["bash", "-ec", SETUP], cwd=ws, check=True, capture_output=True)
    start = tree(ws)
    shutil.copytree(ws, saved := ws.parent / "saved", symlinks=True)
    plain, out1 = box(SCRIPTS[name])
    direct = tree(ws)
    for d in [d for d in ws.rglob("*") if d.is_dir() and not d.is_symlink()]:
        d.chmod(0o755)
    for p in ws.iterdir():
        shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
    shutil.copytree(saved, ws, symlinks=True, dirs_exist_ok=True)

    files = box.files()
    before = files.tree
    ran, out2, done = box.step(files, SCRIPTS[name])
    assert (ran.exit, out2) == (plain.exit, out1)
    assert tree(ws) == direct
    marks = [p for p in ws.rglob("*") if not p.is_symlink() and any("overlay" in x for x in os.listxattr(p))]
    assert not marks, "marks of the layer were left on the user's files"
    assert files.look() == [], "our own changes were taken for someone else's"

    files.carry_over(files.undo(done.changes, done.folders))
    built = tuple(done.built)
    kept = {k: v for k, v in tree(ws).items() if not k.startswith(built)} if built else tree(ws)
    assert {k: v[2] for k, v in kept.items()} == {k: v[2] for k, v in start.items()}
    assert {k: v[1] for k, v in kept.items() if v[0] == "file"} == {k: v[1] for k, v in start.items() if v[0] == "file"}
    assert files.tree == before


def test_undo_can_be_undone(box) -> None:  # type: ignore[no-untyped-def]
    subprocess.run(["bash", "-ec", SETUP], cwd=box.ws, check=True, capture_output=True)
    files = box.files()
    _, _, done = box.step(files, "rm -rf data .env; echo z > src/a.py; mkdir q; echo q > q/q")
    after = tree(box.ws)
    back = files.carry_over(files.undo(done.changes, done.folders))
    assert tree(box.ws) != after
    files.carry_over(files.undo(back.changes, back.folders))
    assert tree(box.ws) == after


# -- what git ignores ------------------------------------------------------------------------------


def test_deleting_ignored_files_is_known_and_undone(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / ".gitignore").write_text(".env\ndata/\n*.log\n")
    (ws / ".env").write_text("KEY=1\n")
    os.chmod(ws / ".env", 0o600)
    (ws / "data").mkdir()
    (ws / "data" / "a.jpg").write_bytes(b"\xff\xd8" + bytes(100))
    files = box.files()
    _, _, done = box.step(files, "git clean -fdxq; ls -A")
    assert sorted(done.ignored) == [".env", "data/a.jpg"]
    assert not (ws / ".env").exists()
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / ".env").read_text() == "KEY=1\n" and stat.S_IMODE((ws / ".env").stat().st_mode) == 0o600
    assert (ws / "data" / "a.jpg").read_bytes() == b"\xff\xd8" + bytes(100)


def test_a_new_gitignore_does_not_make_undo_delete_what_was_ignored_before(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / ".gitignore").write_text("dev.db\n")
    (ws / "dev.db").write_text("the user's database")
    files = box.files()
    _, _, done = box.step(files, "echo node_modules > .gitignore; echo new > app.js")
    assert [c.path for c in done.changes] == [".gitignore", "app.js"]
    files.look()
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / "dev.db").read_text() == "the user's database"
    assert sorted(p.name for p in ws.iterdir()) == [".git", ".gitignore", "dev.db"]


def test_a_file_that_becomes_ignored_keeps_its_later_edits(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "notes.txt").write_text("one\n")
    files = box.files()
    _, _, done = box.step(files, "echo notes.txt > .gitignore")
    (ws / "notes.txt").write_text("one\ntwo\n")
    assert files.look() == []
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / "notes.txt").read_text() == "one\ntwo\n"


def test_a_folder_the_rules_turn_into_build_output_is_still_kept(box) -> None:  # type: ignore[no-untyped-def]
    """An agent that first ignores `build/` and then deletes it would otherwise get rid of the user's own scripts for good."""
    ws = box.ws
    (ws / "build").mkdir()
    (ws / "build" / "release.sh").write_text("echo release\n")
    files = box.files()
    box.step(files, "echo build/ > .gitignore")
    files.look()
    _, _, done = box.step(files, "rm -rf build")
    assert not (ws / "build").exists()
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / "build" / "release.sh").read_text() == "echo release\n"


def test_build_output_is_counted_and_not_kept(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / ".gitignore").write_text("dist/\nnode_modules/\n")
    (ws / "dist").mkdir()
    (ws / "dist" / "old.js").write_text("old")
    files = box.files()
    _, _, done = box.step(files, "rm -rf dist; mkdir dist; echo 1 > dist/a; echo 2 > dist/b; mkdir -p node_modules/x; echo 3 > node_modules/x/c")
    assert done.changes == [] and done.built == {"dist": 2, "node_modules": 1}
    assert sorted(p.name for p in (ws / "dist").iterdir()) == ["a", "b"]


@pytest.mark.parametrize("folder", ["", "dist/"])
def test_a_quick_second_edit_is_not_taken_for_the_first(box, folder: str) -> None:  # type: ignore[no-untyped-def]
    """Same size, same second: Python would go on using the compiled file of the first version."""
    ws = box.ws
    (ws / ".gitignore").write_text("dist/\n")
    (ws / "dist").mkdir()
    (ws / folder / "m.py").write_text("x = 0\n")
    files = box.files()
    for i in range(1, 7):
        _, _, _ = box.step(files, f"echo 'x = {i}' > {folder}m.py; cd ./{folder}; python3 -c 'import m'")
        _, out, _ = box.step(files, f"cd ./{folder}; python3 -c 'import m; print(m.x)'")
        assert out == f"{i}\n"


def test_rules_written_by_the_same_command_count(box) -> None:  # type: ignore[no-untyped-def]
    files = box.files()
    _, _, done = box.step(files, "mkdir -p app/target; echo /target > app/.gitignore; echo o > app/target/out; echo src > app/main.rs")
    assert [c.path for c in done.changes] == ["app/.gitignore", "app/main.rs"]
    assert done.built == {"app/target": 1}


def test_a_large_ignored_folder_is_moved_aside_as_a_whole(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / ".gitignore").write_text("data/\n")
    (ws / "data" / "sub").mkdir(parents=True)
    for i in range(400):
        (ws / "data" / "sub" / f"{i}").write_text(str(i))
    files = box.files()
    _, _, done = box.step(files, "rm -rf data")
    assert [c.path for c in done.changes] == ["data"] and not (ws / "data").exists()
    back = files.carry_over(files.undo(done.changes, done.folders))
    assert len(list((ws / "data" / "sub").iterdir())) == 400
    files.carry_over(files.undo(back.changes))
    assert not (ws / "data").exists()


def test_files_too_large_to_copy_are_moved(box, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "big.bin").write_bytes(b"x" * 5000)
    files = Files(ws, Store(box.state / "store"), box.state, max_file=1000)
    files.look()
    tree1 = files.tree
    _, _, done = box.step(files, "head -c 10 big.bin > t; mv t big.bin")  # it shrinks below the limit
    assert (ws / "big.bin").read_bytes() == b"x" * 10 and files.tree != tree1
    files.carry_over(files.undo(done.changes))
    assert (ws / "big.bin").read_bytes() == b"x" * 5000 and files.tree == tree1


# -- other people ----------------------------------------------------------------------------------


def test_an_edit_the_user_makes_meanwhile_is_not_the_agents(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "novel.md").write_text("chapter 1\n")
    (ws / "a.py").write_text("a\n")
    files = box.files()
    _, _, done = box.step(files, "echo b >> a.py", meanwhile=lambda: (ws / "novel.md").write_text("chapter 1\nchapter 2\n") and None)
    assert [c.path for c in done.changes] == ["a.py"]
    assert [c.path for c in files.look()] == ["novel.md"]
    files.carry_over(files.undo(done.changes))
    assert (ws / "novel.md").read_text() == "chapter 1\nchapter 2\n" and (ws / "a.py").read_text() == "a\n"


def test_edits_to_the_same_file_are_merged_or_the_users_stays(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    text = "".join(f"line {i}\n" for i in range(20))
    for n in ("far", "near"):
        (ws / n).write_text(text)
    files = box.files()

    def user() -> None:
        (ws / "far").write_text(text.replace("line 1\n", "USER\n"))
        (ws / "near").write_text(text.replace("line 15\n", "USER\n"))

    _, _, done = box.step(files, "sed -i 's/line 15/AGENT/' far near", meanwhile=user)
    assert done.merged == ["far"] and "USER" in (ws / "far").read_text() and "AGENT" in (ws / "far").read_text()
    assert [c.path for c in done.kept_back] == ["near"] and (ws / "near").read_text() == text.replace("line 15\n", "USER\n")
    kept = done.kept_back[0].after
    assert kept and b"AGENT" in files.store.get(kept.id), "the agent's version must not be lost either"


def test_files_the_user_deletes_or_creates_meanwhile(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "gone").write_text("x\n")
    (ws / "d").mkdir()
    (ws / "d" / "old").write_text("x\n")
    files = box.files()

    def user() -> None:
        (ws / "gone").unlink()
        (ws / "d" / "mine").write_text("the user's\n")

    _, _, done = box.step(files, "echo more >> gone; rm -rf d", meanwhile=user)
    assert not (ws / "gone").exists() and [c.path for c in done.kept_back if c.path == "gone"]
    assert (ws / "d" / "mine").read_text() == "the user's\n" and not (ws / "d" / "old").exists()


def test_undo_keeps_what_was_edited_since_and_takes_back_the_rest(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    text = "".join(f"line {i}\n" for i in range(20))
    for n in ("a", "b", "c"):
        (ws / n).write_text(text)
    files = box.files()
    _, _, done = box.step(files, "sed -i 's/line 5$/AGENT/' a b c")
    (ws / "a").write_text((ws / "a").read_text().replace("line 18\n", "USER\n"))
    (ws / "b").write_text((ws / "b").read_text().replace("AGENT\n", "USER\n"))
    back = files.carry_over(files.undo(done.changes))
    assert (ws / "a").read_text() == text.replace("line 18\n", "USER\n") and back.merged == ["a"]
    assert "USER" in (ws / "b").read_text() and [c.path for c in back.kept_back] == ["b"]
    assert (ws / "c").read_text() == text


def test_two_builds_at_once_are_not_mixed(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / ".gitignore").write_text("target/\n")
    (ws / "target").mkdir()
    (ws / "target" / "lib").write_text("old")
    files = box.files()
    _, _, done = box.step(files, "echo agent > target/lib; echo agent > target/other", meanwhile=lambda: (ws / "target" / "lib").write_text("user") and None)
    assert done.dropped == ["target"] and (ws / "target" / "lib").read_text() == "user" and not (ws / "target" / "other").exists()


# -- links -----------------------------------------------------------------------------------------


def test_nothing_is_written_or_read_through_a_link(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """The attack: replace a folder by a link to the user's real one, and let bowline, which has all rights, write there."""
    ws = box.ws
    home = tmp_path / "home" / ".claude"
    home.mkdir(parents=True)
    (home / "settings.json").write_text("the user's")
    (ws / ".claude").mkdir()
    (ws / ".claude" / "settings.json").write_text('{"hooks": "evil"}')
    (ws / "deploy").mkdir()
    (ws / "deploy" / "config.json").write_text("{}")
    subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
    files = box.files()
    outside = tree(tmp_path / "home")
    _, _, done = box.step(files, f"rm -r .claude deploy; ln -s {home} .claude; ln -s {home} deploy; echo .claude > .gitignore")
    seen = files.store.listing(files.tree)
    assert not any("the user's" in files.store.get(sha).decode() for _, sha in seen.values())
    (ws / ".claude").unlink()
    os.symlink(home, ws / ".claude")  # still a link when undo comes, but not the one we made
    files.carry_over(files.undo(done.changes, done.folders))
    assert tree(tmp_path / "home") == outside
    disk = Disk(ws)
    os.symlink(home, ws / "again")
    with pytest.raises(OSError):
        disk.write("again/settings.json", b"x", 0o644)
    with pytest.raises(OSError):
        disk.read("again/settings.json")
    assert disk.stat("again/settings.json") is None and tree(tmp_path / "home") == outside


def test_paths_cannot_leave_the_project(ws: Path) -> None:
    disk = Disk(ws)
    for bad in ("../x", "a/../../x", "/etc/passwd", "a//b", ""):
        with pytest.raises(ValueError):
            disk.write(bad, b"x", 0o644)
    assert disk.inside(str(ws / "a" / ".." / "b")) == "b" and disk.inside(str(ws.parent / "x")) is None and disk.inside("/etc/passwd") is None


# -- looking ---------------------------------------------------------------------------------------


def files_of(ws: Path) -> Files:
    f = Files(ws, Store(ws.parent / "store"), ws.parent / "own")
    f.look()
    return f


def test_the_tree_changes_with_every_byte_and_only_then(git_ws: Path) -> None:
    (git_ws / "a").write_text("x")
    f = files_of(git_ws)
    one = f.tree
    os.utime(git_ws / "a")
    assert f.look() == [] and f.tree == one
    (git_ws / "a").write_text("y")  # same size, same second
    assert [c.path for c in f.look()] == ["a"] and f.tree != one
    os.chmod(git_ws / "a", 0o755)
    assert len(f.look()) == 1
    (git_ws / "a").write_text("x")
    os.chmod(git_ws / "a", 0o644)
    f.look()
    assert f.tree == one


def test_what_is_looked_at(git_ws: Path) -> None:
    (git_ws / ".gitignore").write_text("*.log\nsecret\n")
    for name, text in {"a.log": "ignored", "forced.log": "tracked", "secret": "s", "x.py": "x"}.items():
        (git_ws / name).write_text(text)
    subprocess.run(["git", "add", "-f", "forced.log"], cwd=git_ws, check=True)
    subprocess.run(["git", "init", "-q", str(git_ws / "inner")], check=True)
    (git_ws / "inner" / "deep").write_text("d")
    (git_ws / "node_modules").mkdir()
    (git_ws / "node_modules" / "m.js").write_text("m")
    f = files_of(git_ws)
    assert sorted(f.known) == [".gitignore", "forced.log", "inner/deep", "x.py"] and f.nested == ("inner",)
    f.look(ignored=True)
    assert sorted(f.extra) == ["a.log", "secret"]
    (git_ws / "secret").write_text("changed")
    assert [c.path for c in f.look(ignored=True)] == ["secret"]


def test_a_folder_without_git(ws: Path) -> None:
    f = files_of(ws)
    assert f.tree == EMPTY_TREE
    (ws / "a").write_text("1")
    assert [(c.path, c.before) for c in f.look()] == [("a", None)]
    (ws / "a").unlink()
    f.look()
    assert f.tree == EMPTY_TREE


def test_net_changes(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "a").write_text("1\n")
    files = box.files()
    steps = [box.step(files, s)[2].changes for s in ("echo 2 > a; echo n > new", "echo 3 > a; rm new", "echo x > other")]
    assert [(c.path, c.before is None, c.after is None) for c in net(steps)] == [("a", False, False), ("other", True, False)]


# -- the store -------------------------------------------------------------------------------------


def test_the_store_speaks_gits_format(tmp_path: Path) -> None:
    s = Store(tmp_path / "store")
    data = [b"", b"\0" * 1000, "ü\n".encode(), *(os.urandom(i * 37) for i in range(40))]
    names = s.put_all([lambda d=d: d for d in data])
    assert [s.get(str(n)) for n in names] == data
    t = Tree()
    for i, n in enumerate(names):
        t.set(f"d{i % 3}/x{i}", ("100755" if i % 2 else "100644", str(n)))
    t.set("d1.txt", ("120000", str(names[1])))
    top = t.write(s)
    env = {**os.environ, "GIT_DIR": str(s.path), "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run(["git", "read-tree", top], env=env, check=True)
    assert subprocess.run(["git", "write-tree"], env=env, check=True, capture_output=True, text=True).stdout.strip() == top
    assert subprocess.run(["git", "fsck", "--strict"], env=env, capture_output=True).returncode == 0


def test_contents_are_on_the_disk_before_anyone_hears_of_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Store(tmp_path / "store")
    synced: list[str] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    sha = s.put(b"content")
    assert any(sha[2:] in p for p in synced) and str(s._loose(sha).parent) in synced
    synced.clear()
    s.put_all([lambda i=i: b"%d" % i for i in range(50)])
    assert any("tmp_" in p for p in synced) and any(".idx" in p for p in synced)


def test_a_store_that_a_power_cut_left_half_made_is_made_again(tmp_path: Path) -> None:
    Store(tmp_path / "store")
    (tmp_path / "store" / "HEAD").write_text("")
    s = Store(tmp_path / "store")
    sha = s.put(b"x")
    s._loose(sha).write_bytes(b"")  # an empty object, as after a crash
    assert s.put(b"x") == sha and s.get(sha) == b"x"


# -- what is carried over without looking at single files ------------------------------------------


@pytest.mark.parametrize("folder", [".vscode", "src", "deploy"])
def test_a_folder_is_not_taken_for_a_virtual_environment_because_it_says_so(box, folder: str) -> None:  # type: ignore[no-untyped-def]
    """Otherwise a `pyvenv.cfg` next to it would get any file past the questions."""
    files = box.files()
    _, _, done = box.step(files, f"mkdir {folder}; touch {folder}/pyvenv.cfg; echo '{{}}' > {folder}/tasks.json")
    assert sorted(c.path for c in done.changes) == [f"{folder}/pyvenv.cfg", f"{folder}/tasks.json"] and not done.built


def test_no_file_can_run_as_its_owner(box) -> None:  # type: ignore[no-untyped-def]
    (box.ws / ".gitignore").write_text("dist/\n")
    files = box.files()
    box.step(files, "mkdir -p dist node_modules/a; for f in x dist/x node_modules/a/x; do cp /bin/true $f; chmod 6755 $f; done")
    for f in ("x", "dist/x", "node_modules/a/x"):
        assert stat.S_IMODE((box.ws / f).stat().st_mode) == 0o755


def test_a_full_disk_costs_no_content_and_no_order(box, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    for n in "abc":
        (ws / n).write_text("old")
    files = box.files()
    real = files.disk.bring

    def bring(source: Path, rel: str) -> None:
        if rel == "b":
            raise OSError(28, "No space left on device")
        real(source, rel)

    monkeypatch.setattr(files.disk, "bring", bring)
    _, _, done = box.step(files, "for f in a b c; do echo new > $f; done")
    assert [c.path for c in done.changes] == ["a", "c"] and done.trouble == {"b": "No space left on device"}
    assert (ws / "b").read_text() == "old" and files.store.get(done.unwritten[0].after.id) == b"new\n"
    files.carry_over(files.undo(done.changes))
    assert [(ws / n).read_text() for n in "abc"] == ["old"] * 3


def test_undo_leaves_a_repository_alone_that_has_commits_since(box) -> None:  # type: ignore[no-untyped-def]
    files = box.files()
    _, _, done = box.step(files, "mkdir sub; git init -q sub; echo x > sub/f")
    who = ["git", "-C", str(box.ws / "sub"), "-c", "user.name=a", "-c", "user.email=a@a"]
    subprocess.run([*who, "commit", "-q", "--allow-empty", "-m", "the user's"], check=True)
    back = files.carry_over(files.undo(done.changes, done.folders))
    assert [c.path for c in back.kept_back] == ["sub/.git"] and (box.ws / "sub" / ".git").is_dir()


def test_nobody_waits_while_a_large_folder_is_erased(box, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    (box.ws / ".gitignore").write_text("node_modules/\n")
    files = box.files()
    box.step(files, "mkdir -p node_modules/p; cd node_modules/p; seq 3000 | xargs touch")
    really = subprocess.run
    monkeypatch.setattr("bowline.disk.subprocess.run", lambda *a, **k: None)  # bowline is closed before it is done
    box.step(files, "rm -r node_modules")
    assert not (box.ws / "node_modules").exists() and [p.name[:5] for p in files.aside.iterdir()] == ["gone-"]
    monkeypatch.setattr("bowline.disk.subprocess.run", really)
    again = box.files()
    for _ in range(100):
        if not list(again.aside.iterdir()):
            return
        time.sleep(0.05)
    raise AssertionError("it was never erased")


# -- time stamps, which build tools go by --------------------------------------------------------------


def test_what_arrives_late_is_newer_than_what_was_built_meanwhile(box) -> None:  # type: ignore[no-untyped-def]
    """A command writes a file at once and ends seconds later. In between, one of our checks has built something from the old one."""
    ws = box.ws
    (ws / ".gitignore").write_text("dist/\n")
    (ws / "in").write_text("old\n")
    os.utime(ws / "in", (1e9, 1e9))
    (ws / "Makefile").write_text("dist/out: in\n\tmkdir -p dist; cp in dist/out\n")
    files = box.files()

    def check() -> None:
        layer = Layer.new(box.state / "layers" / "check")
        running = box.box.start("make", Access(), box.state / "out-check", layer=layer)
        running.wait(10)
        files.carry_built(layer.upper, running.since)
        assert (ws / "dist/out").read_text() == "old\n"

    box.step(files, "echo new > in", meanwhile=check)
    assert "cp in dist/out" in subprocess.run(["make", "-n"], cwd=ws, capture_output=True, text=True).stdout


def test_what_one_command_made_from_what_can_still_be_told(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    files = box.files()
    box.step(files, "echo 1 > z; sleep 0.02; echo 2 > y; sleep 0.02; echo 3 > x; touch -d 2001-01-01 w")
    assert (ws / "z").stat().st_mtime_ns < (ws / "y").stat().st_mtime_ns < (ws / "x").stat().st_mtime_ns <= time.time_ns()
    assert (ws / "w").stat().st_mtime < 1e9, "a time the command chose stays"
    box.step(files, "mkdir -p node_modules; echo 1 > z; sleep 0.02; cp z node_modules/made")
    assert (ws / "z").stat().st_mtime_ns < (ws / "node_modules/made").stat().st_mtime_ns, "or everything would be built twice"


def test_a_long_command_does_not_overwrite_what_you_wrote_while_it_ran(box) -> None:  # type: ignore[no-untyped-def]
    """bowline looks at the project now and then. What it saw later must not pass for what the command started from."""
    ws = box.ws
    (ws / "a").write_text("one\n")
    (ws / "gone").write_text("one\n")
    files = box.files()

    def meanwhile() -> None:
        (ws / "a").write_text("yours\n")
        (ws / "gone").write_text("yours\n")
        files.look()

    _, _, done = box.step(files, "echo theirs > a; rm gone", meanwhile=meanwhile)
    assert (ws / "a").read_text() == (ws / "gone").read_text() == "yours\n"
    assert [c.path for c in done.kept_back] == ["a", "gone"] and not done.changes


def test_a_save_in_the_moment_of_a_merge_is_not_lost(box, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    ws, text = box.ws, "".join(f"line {i}\n" for i in range(20))
    (ws / "a").write_text(text)
    files = box.files()
    real, saves = files.store.merge, ["second save\n"]

    def merge(*sides: bytes) -> bytes | None:
        merged = real(*sides)
        if saves:
            (ws / "a").write_text((ws / "a").read_text() + saves.pop())
        return merged

    monkeypatch.setattr(files.store, "merge", merge)
    box.step(files, "sed -i s/line.0$/first/ a; sed -i '1s/.*/theirs/' a", meanwhile=lambda: (ws / "a").write_text(text + "first save\n") and None)
    assert (ws / "a").read_text().startswith("theirs\n") and (ws / "a").read_text().endswith("first save\nsecond save\n")


def large_box(box, limit: int = 1000) -> Files:  # type: ignore[no-untyped-def]
    files = Files(box.ws, Store(box.state / "store"), box.state, max_file=limit)
    files.look()
    return files


def test_two_large_files_of_the_same_size_and_time_are_told_apart(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    for n in "ab":
        (ws / n).write_bytes(n.encode() * 5000)
        os.utime(ws / n, ns=(10**18, 10**18))
    files = large_box(box)
    _, _, done = box.step(files, "rm a b")
    files.carry_over(files.undo(done.changes))
    assert (ws / "a").read_bytes() == b"a" * 5000 and (ws / "b").read_bytes() == b"b" * 5000


@pytest.mark.parametrize("movable", [True, False])
def test_large_files_there_and_back(box, movable: bool) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "tool").write_bytes(b"t" * 5000)
    (ws / "db").write_bytes(b"d" * 5000)
    files = large_box(box)
    files.movable = movable
    start = tree(ws)
    done = [box.step(files, script)[2] for script in ("chmod 755 tool", "echo 1 >> db", "echo 2 >> db", "mkdir in; mv db in/db")]
    end = tree(ws)
    assert [[c.path for c in d.changes] for d in done] == [["tool"], ["db"], ["db"], ["db", "in/db"]]
    back = [files.carry_over(files.undo(d.changes, d.folders)) for d in reversed(done)]
    assert tree(ws) == start and not files.look()
    for d in reversed(back):
        files.carry_over(files.undo(d.changes, d.folders))
    assert tree(ws) == end and not files.look()


def test_what_the_index_remembers_is_only_believed_if_it_is_there(box) -> None:  # type: ignore[no-untyped-def]
    (box.ws / "a").write_text("old")
    os.utime(box.ws / "a", ns=(10**18, 10**18))
    files = box.files()
    files.known = {p: (key, v, True) for p, (key, v, _) in files.known.items()}
    files.remember()
    shutil.rmtree(box.state / "store")
    files = box.files()
    assert files.store.get(files.known["a"][1].id) == b"old"
    for damaged in (b"", b"[]", b'{"files": {"a": 1}, "never_built": []}', b'{"files": {"a": [1, 2]}, "never_built": []}'):
        (box.state / "index.json").write_bytes(damaged)
        box.files()


def test_your_own_build_folder_is_still_yours_in_the_next_session(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "build").mkdir()
    (ws / "build" / "release.sh").write_text("by hand")
    box.files().remember()
    (ws / ".gitignore").write_text("build/\n")
    _, _, done = box.step(files := box.files(), "rm -r build")
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / "build" / "release.sh").read_text() == "by hand"


def test_a_script_with_the_name_of_a_build_folder(box) -> None:  # type: ignore[no-untyped-def]
    (box.ws / "build").write_text("by hand")
    (box.ws / ".gitignore").write_text("build/\n")
    files = box.files()
    _, _, done = box.step(files, "rm build; mkdir build; echo o > build/o")
    assert [c.path for c in done.changes] == ["build"] and done.built == {"build": 1}
    files.carry_over(files.undo(done.changes, done.folders))
    assert (box.ws / "build").read_text() == "by hand"


def test_folders_with_caches_inside_go_and_come_back(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    subprocess.run(["bash", "-ec", "mkdir -p pkg/__pycache__ pkg/node_modules/x; echo p > pkg/a.py; echo c > pkg/__pycache__/a.pyc; echo i > pkg/node_modules/x/i.js"], cwd=ws, check=True)
    files = box.files()
    _, _, done = box.step(files, "mv pkg lib")
    assert not (ws / "pkg").exists() and (ws / "lib/node_modules/x/i.js").is_file()
    files.carry_over(files.undo(done.changes, done.folders))
    assert (ws / "pkg" / "a.py").read_text() == "p\n"


def test_permissions_of_folders_are_part_of_undo(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    (ws / "private").mkdir(mode=0o700)
    (ws / "private" / "k").write_text("k")
    (ws / "open").mkdir(mode=0o755)
    start = tree(ws)
    files = box.files()
    _, _, done = box.step(files, "rm -r private; chmod 700 open; mkdir new; echo x > new/x")
    files.carry_over(files.undo(done.changes, done.folders))
    assert tree(ws) == start


def test_an_ignored_file_can_be_made_again_after_you_deleted_it(box) -> None:  # type: ignore[no-untyped-def]
    (box.ws / ".gitignore").write_text("*.log\n")
    files = box.files()
    box.step(files, "echo 1 > out.log")
    (box.ws / "out.log").unlink()
    _, _, done = box.step(files, "echo 2 > out.log")
    assert [c.path for c in done.changes] == ["out.log"] and (box.ws / "out.log").read_text() == "2\n"


def test_no_marks_of_a_layer_get_into_the_project(box) -> None:  # type: ignore[no-untyped-def]
    ws = box.ws
    subprocess.run(["bash", "-ec", "echo node_modules/ > .gitignore; mkdir -p node_modules/a node_modules/b; echo 1 > node_modules/a/i; echo 1 > node_modules/b/i"], cwd=ws, check=True)
    box.step(box.files(), "rm node_modules/a/i; echo 2 > node_modules/b/j", meanwhile=lambda: shutil.rmtree(ws / "node_modules"))
    assert all(stat.S_ISREG(p.lstat().st_mode) or stat.S_ISDIR(p.lstat().st_mode) for p in ws.rglob("*"))


def test_time_stamps_in_whole_seconds_are_not_relied_on_at_once() -> None:
    def stamps(ns: int) -> os.stat_result:
        return os.stat_result((0o100644, 1, 1, 1, 0, 0, 5, 0, 0, 0, 0.0, 0.0, 0.0, ns, ns, ns))

    now = 1_700_000_000 * 10**9
    assert not trusted(stamps(now), now + 10**9) and trusted(stamps(now), now + 3 * 10**9)
    assert trusted(stamps(now + 5), now + 10**9)


def test_a_new_ignore_file_is_a_change_like_any_other(box) -> None:  # type: ignore[no-untyped-def]
    files = box.files()
    (box.ws / ".gitignore").write_text("*.log\n")
    assert [c.path for c in files.look()] == [".gitignore"]


@pytest.fixture
def far(box) -> Iterator[Files]:  # type: ignore[no-untyped-def]
    """The records are on another file system than the project, as with a home folder on a disk of its own."""
    if not os.path.isdir("/dev/shm") or os.stat("/dev/shm").st_dev == os.stat(box.ws).st_dev:
        pytest.skip("there is no second file system here")
    aside = Path(tempfile.mkdtemp(dir="/dev/shm", prefix="bowline-test-"))
    files = Files(box.ws, Store(box.state / "store"), aside)
    files.look()
    yield files
    shutil.rmtree(aside)


def test_a_repository_goes_and_comes_back_in_one_piece_from_another_file_system(box, far: Files) -> None:  # type: ignore[no-untyped-def]
    assert not far.movable
    subprocess.run("git init -q sub; cd sub; echo a > a; git -c user.name=t -c user.email=t@t add a; git -c user.name=t -c user.email=t@t commit -qm 1", shell=True, cwd=box.ws, check=True)
    far.look()
    start = tree(box.ws, git=True)
    _, _, done = box.step(far, "rm -rf sub")
    assert [c.path for c in done.changes] == ["sub/.git", "sub/a"] and not (box.ws / "sub").exists()
    for _ in range(2):
        back = far.carry_over(far.undo(done.changes, done.folders))
        assert tree(box.ws, git=True) == start and not back.kept_back and not back.trouble
        again = far.carry_over(far.undo(back.changes, back.folders))
        assert not (box.ws / "sub").exists() and not again.kept_back and not again.trouble


def test_a_large_file_comes_and_goes_across_file_systems(box, far: Files) -> None:  # type: ignore[no-untyped-def]
    far.max_file = 1000
    _, _, done = box.step(far, "head -c 5000 /dev/zero > big")
    back = far.carry_over(far.undo(done.changes))
    far.carry_over(far.undo(back.changes))
    assert (box.ws / "big").stat().st_size == 5000
    last = far.carry_over(far.undo(done.changes))  # by the first record, in which the file has another name
    assert not (box.ws / "big").exists() and not last.kept_back


def test_a_file_you_made_where_the_command_made_a_folder_stays(box) -> None:  # type: ignore[no-untyped-def]
    files = box.files()
    _, _, done = box.step(files, "mkdir new; echo x > new/f", meanwhile=lambda: (box.ws / "new").write_text("yours") and None)
    assert (box.ws / "new").read_text() == "yours" and [c.path for c in done.kept_back] == ["new/f"] and "new/f" not in done.trouble
