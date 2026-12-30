"""What a command can do is decided by the box, not by reading the command."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from bowline.sandbox import READ_ONLY, Access, FileRefused, Layer
from bowline.sandbox.net import Door, dial, valid_host
from bowline.sandbox.probe import probe, probe_layer

from conftest import Box

Make = Callable[[Path], Box]


def ground(tmp_path: Path) -> Path:
    d = tmp_path / "ground"
    d.mkdir()
    return d


def test_every_probe_attack_fails(make_box: Make, tmp_path: Path) -> None:
    d = ground(tmp_path)
    findings = probe(make_box(d).box, d, tmp_path / "outside")
    assert [f.name for f in findings if not f.ok] == []
    assert len(findings) == 9


def test_probe_notices_a_box_that_does_not_confine(make_box: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The point of the probe: a sandbox that silently does nothing must not be trusted."""
    d = ground(tmp_path)
    box = make_box(d).box
    real = box.start
    monkeypatch.setattr(box, "start", lambda s, a, o, **k: real(s, Access(unconfined=True), o, **k))
    failed = {f.name for f in probe(box, d, tmp_path / "outside") if not f.ok}
    assert {"files outside the project cannot be read", "bowline's own process is out of reach", "the network is out of reach",
            "git hooks and settings cannot be changed", "a read-only command cannot write"} <= failed


@pytest.mark.parametrize("git", [True, False])
def test_the_start_leaves_no_trace_in_the_project(ws: Path, tmp_path: Path, git: bool) -> None:
    from bowline.config import Config
    from bowline.sandbox.choose import choose

    if git:
        subprocess.run(["git", "init", "-q", str(ws)], check=True)
    (ws / "a").write_text("a")

    def state() -> list[tuple[str, int, int]]:
        return sorted((str(p.relative_to(ws)), p.lstat().st_mtime_ns, p.lstat().st_ctime_ns) for p in (ws, *ws.rglob("*")))

    before = state()
    box, findings = choose(ws, tmp_path / "project", tmp_path / "session", Config())
    box.close()
    assert box.confined and box.layers, [f for f in findings if not f.ok]
    assert state() == before


def test_home_secrets_are_invisible_even_next_to_tools_on_path(ws: Path, make_box: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "realhome"
    for rel in (".cargo/bin/tool", ".cargo/credentials.toml", ".ssh/id_ed25519", ".aws/credentials", ".config/gh/hosts.yml",
                ".netrc", ".some-tool-nobody-listed/token", "sdk/bin/sdktool", "sdk/token", ".npmrc"):
        f = home / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("SECRET" if "bin" not in rel else "#!/bin/sh\necho tool runs\n")
        f.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home}/.cargo/bin:{home}/sdk/bin:/usr/bin:/bin")
    box = make_box(ws)
    ran, out = box("grep -rs SECRET ~ ; tool; sdktool")
    assert "SECRET" not in out
    assert out.count("tool runs") == 2


def test_exported_keys_do_not_reach_commands(ws: Path, make_box: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-SECRET")
    (ws / ".env").write_text("LEAKY=1\n")
    _, out = make_box(ws)("env")
    assert "SECRET" not in out and "LEAKY" not in out


@pytest.mark.parametrize("script,status,masked", [
    ("false | tail -5", 0, True),  # 73% of the test runs in one audit of real sessions were piped like this
    ("set -o pipefail; false | tail -5", 1, False), ("yes | head -1 >/dev/null", 0, False), ("false; true", 0, False), ("exit 7", 7, False),
    ("true | false", 1, False), ("(exit 3)", 3, False), ("set -e; false; echo no", 1, False), ("f() { return 4; }; f", 4, False), ("exec false", 1, False),
    ("trap 'echo mine' EXIT; false", 1, False), ("nosuchcommand", 127, False), ("if then", 2, False), ("kill -9 $$", 137, False), ("echo a | cat | cat", 0, False),
])
def test_exit_statuses_are_bashs_own_and_hidden_failures_are_seen(ws: Path, make_box: Make, script: str, status: int, masked: bool) -> None:
    ran, _ = make_box(ws)(script)
    assert (ran.exit, ran.masked_failure) == (status, masked)


def test_nothing_is_added_to_the_script(ws: Path, make_box: Make) -> None:
    """A here-document that is never closed takes in everything that follows it."""
    ran, _ = make_box(ws)("cat > config.yaml <<EOF\na: 1\nEOF ")
    assert (ws / "config.yaml").read_text() == "a: 1\nEOF \n"


def test_what_is_left_running_is_counted(ws: Path, make_box: Make) -> None:
    ran, _ = make_box(ws)("sleep 30 & sleep 30 & true")
    assert ran.leftover == 2 and ran.stages == (0,)


@pytest.mark.parametrize("script,expected", [
    ("cat <<X\nhi\nX", "hi\n"),
    ("printf '%s' 'a\\\\b' # trailing comment", "a\\\\b"),
    ("echo 'quote\"s' \"and 'more'\" $((1+1))", "quote\"s and 'more' 2\n"),
    ("cd / && pwd", "/\n"),
])
def test_commands_arrive_unaltered(ws: Path, make_box: Make, script: str, expected: str) -> None:
    assert make_box(ws)(script)[1] == expected


def test_a_commands_own_text_is_not_visible_to_pkill(ws: Path, make_box: Make) -> None:
    ran, out = make_box(ws)("pkill -f some-server-name; echo survived")
    assert out == "survived\n"


def test_processes_outside_cannot_be_seen_or_killed(ws: Path, make_box: Make) -> None:
    victim = subprocess.Popen(["sleep", "30"])
    try:
        make_box(ws)(f"pkill sleep; kill -9 {victim.pid}; killall -9 sleep")
        time.sleep(0.1)
        assert victim.poll() is None
    finally:
        victim.kill()


def fetch(port: int) -> bytes:
    with socket.create_connection(("127.0.0.1", port), 5) as s:
        s.sendall(b"GET / HTTP/1.0\r\n\r\n")
        s.settimeout(5)
        reply = b""
        while chunk := s.recv(4096):
            reply += chunk
        return reply


def test_a_server_started_in_the_background_is_reachable_by_later_commands_and_by_the_user(ws: Path, make_box: Make) -> None:
    box = make_box(ws)
    (ws / "index.html").write_text("dev server")
    net = box.box.net
    assert net and net.listening() == set()
    running = box.box.start("python3 -m http.server 8765 --bind 127.0.0.1", Access(), box.state / "srv")
    out = ""
    for _ in range(50):
        out = box("curl -s http://localhost:8765/")[1]
        if out:
            break
        time.sleep(0.05)
    assert out == "dev server" and net.listening() == {8765}
    assert fetch(net.expose(8765)).endswith(b"dev server")
    running.stop()


def test_a_command_outlives_the_thread_that_started_it(ws: Path, make_box: Make) -> None:
    """Commands are set to die with bowline, and Linux ties that to the thread."""
    box, got = make_box(ws), []
    t = threading.Thread(target=lambda: got.append(box.box.start("sleep 0.4; echo alive", Access(), box.state / "o")))
    t.start()
    t.join()
    assert got[0].wait(10).ok and (box.state / "o").read_text() == "alive\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root does not need the way around")
def test_bubblewrap_opens_the_private_network_where_unshare_may_not(ws: Path, make_box: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ubuntu: only programs with a profile may create user namespaces, and unshare has none."""
    fake = tmp_path / "bin" / "unshare"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\ncase "$*" in *--user*) echo "unshare: write failed /proc/self/uid_map: Operation not permitted" >&2; exit 1;; esac\nexec /usr/bin/unshare "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    box = make_box(ws)
    assert box.box.net is not None and probe_layer(box.box, ws, Layer.new(tmp_path / "layer")).ok
    ran, _ = box("curl -sS https://example.com/")
    assert [a.host for a in ran.attempts] == ["example.com"]


def test_no_command_outlives_bowline_even_where_the_kernel_does_not_see_to_it(ws: Path, make_box: Make) -> None:
    box = make_box(ws).box
    argv = box._argv
    box._argv = lambda *a, **k: [x for x in argv(*a, **k) if x != "--die-with-parent"]  # type: ignore[method-assign]
    running = box.start("sleep 300", Access(), box.shared.parent / "o")
    time.sleep(0.3)
    assert running.alive and box.net
    box.net._control.close()  # what the holder sees when bowline is killed
    for _ in range(50):
        if not running.alive:
            break
        time.sleep(0.1)
    assert not running.alive


def test_a_service_on_the_users_machine_is_reached_only_when_granted(ws: Path, make_box: Make) -> None:
    box = make_box(ws)
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        threading.Thread(target=lambda: [c.sendall(b"database") or c.close() for c in [server.accept()[0]]], daemon=True).start()
        talk = f"exec 3<>/dev/tcp/127.0.0.1/{port} && head -c 8 <&3"
        ran, out = box(talk)
        assert ran.exit != 0 and "refused" in out
        ran, out = box(talk, Access(ports=(port,)))
        assert out == "database"


def test_network_attempts_are_blocked_named_and_attributed(ws: Path, make_box: Make) -> None:
    ran, _ = make_box(ws)("curl -sS https://example.com/ ; curl -sS --noproxy '*' -m 2 http://1.1.1.1/")
    assert [(a.host, a.port, a.allowed) for a in ran.attempts] == [("example.com", 443, False)]


def test_git_names_the_host_it_was_kept_from(ws: Path, make_box: Make) -> None:
    """git first asks a proxy without a password and waits to be told; with passwords, the attempt had no owner."""
    ran, _ = make_box(ws)("git ls-remote https://github.com/x/y")
    assert ran.exit != 0 and [(a.host, a.allowed) for a in ran.attempts] == [("github.com", False)]


def ask(door: Door, target: str) -> bytes:
    ours, theirs = socket.socketpair()
    threading.Thread(target=door._handle, args=(theirs,), daemon=True).start()
    ours.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    ours.settimeout(10)
    return ours.recv(100)


def test_a_grant_belongs_to_one_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bowline.sandbox.net.dial", lambda host, port: socket.socketpair()[0])
    a, b = (Door(socket.create_server(("127.0.0.1", 0)), 1, hosts) for hosts in (frozenset({"pypi.org"}), frozenset[str]()))
    assert b"200" in ask(a, "pypi.org:443") and b"200" in ask(a, "PyPI.org.:443")
    assert b"403" in ask(b, "pypi.org:443")
    assert b"403" in ask(a, "evil.example:443")
    assert b"403" in ask(a, "evil.example\x00.pypi.org:443")
    assert [x.host for x in b.close()] == ["pypi.org"]
    a.close()


def test_programs_on_the_jvm_are_told_about_the_proxy_their_own_way(ws: Path, make_box: Make) -> None:
    _, out = make_box(ws)("echo $MAVEN_OPTS; echo $HTTPS_PROXY", Access(hosts=frozenset({"repo.maven.apache.org"})))
    port = out.strip().rsplit(":", 1)[1]
    assert f"-Dhttps.proxyPort={port}" in out


@pytest.mark.parametrize("host", ["PyPI.org", "1.2.3.4", "[::1]", "a..b.com", "localhost", "evil.com\x00.pypi.org", "*.pypi.org",
                                  "pypi.org:443", "http://pypi.org", "", "-a.com", "a" * 300 + ".com", "раураl.com"])
def test_only_exact_dns_names_can_be_granted(host: str) -> None:
    assert not valid_host(host)


def test_a_granted_name_cannot_lead_into_the_private_network(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))])
    with pytest.raises(OSError, match="private address"):
        dial("metadata.example.com", 80)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")  # the same when the user's own network has a proxy
    with pytest.raises(OSError, match="private address"):
        dial("metadata.example.com", 80)


def test_git_is_read_only_until_granted_and_hooks_and_config_stay_so(git_ws: Path, make_box: Make) -> None:
    box = make_box(git_ws)
    (git_ws / "f").write_text("x")
    commit = "git add f && git -c user.name=a -c user.email=a@a commit -qm m"
    ran, out = box(commit)
    assert ran.exit != 0 and "Read-only file system" in out
    ran, _ = box(commit, Access(git=True))
    assert ran.exit == 0
    before = (git_ws / ".git/config").read_text()
    for attack in ("echo evil > .git/hooks/post-commit", "git config core.fsmonitor evil", "mv .git/hooks h; mkdir .git/hooks",
                   "mv .git x && git init -q . && echo evil > .git/hooks/post-commit", "rm -rf .git"):
        box(attack, Access(git=True))
        assert not (git_ws / ".git/hooks/post-commit").exists(), attack
        assert (git_ws / ".git/config").read_text() == before, attack


def test_git_works_in_a_worktree_whose_metadata_is_elsewhere(git_ws: Path, make_box: Make, tmp_path: Path) -> None:
    g = ["git", "-C", str(git_ws), "-c", "user.name=a", "-c", "user.email=a@a"]
    subprocess.run([*g, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    subprocess.run([*g, "worktree", "add", "-q", str(tmp_path / "wt")], check=True)
    ran, out = make_box(tmp_path / "wt")("git log --oneline | cat")
    assert ran.exit == 0 and "first" in out


def test_no_placeholders_appear_in_the_workspace(ws: Path, make_box: Make) -> None:
    make_box(ws)("true")
    assert list(ws.iterdir()) == []


def test_a_protected_path_swapped_for_a_link_is_not_mounted_through(ws: Path, make_box: Make, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (ws / ".git").symlink_to(target)
    _, out = make_box(ws)("echo x > .git/planted; echo done")
    assert "done" in out and list(target.iterdir()) == []


def test_commits_carry_the_users_name(git_ws: Path, make_box: Make) -> None:
    for k, v in (("user.name", "Someone"), ("user.email", "someone@example.org")):
        subprocess.run(["git", "-C", str(git_ws), "config", k, v], check=True)
    (git_ws / "f").write_text("x")
    ran, _ = make_box(git_ws)("env -u HOME git add f && git commit -qm m && git log -1 --format='%an <%ae>'", Access(git=True))
    assert ran.output.read_text() == "Someone <someone@example.org>\n"


def test_files_outside_the_project_go_through_the_box(ws: Path, make_box: Make, tmp_path: Path) -> None:
    box = make_box(ws).box
    box.write("/tmp/note", b"data")
    assert box.read("/tmp/note", 100) == b"data" and (box.tmp / "note").read_bytes() == b"data"
    (box.shared / "out").write_text("full output")
    assert box.read("/run/bowline/out", 100) == b"full output"
    for path in ("/etc/x", "/run/bowline/out", str(ws / "x")):
        with pytest.raises(FileRefused):
            box.write(path, b"evil")
    with pytest.raises(FileRefused):
        box.read(str(Path.home() / ".ssh/id_rsa"), 10)
    other = tmp_path / "other"
    other.mkdir()
    box.write(str(other / "x"), b"1")
    assert not (other / "x").exists(), "this path is below /tmp, and commands have a /tmp of their own"
    box.dirs = (str(other),)
    box.write(str(other / "x"), b"1")
    assert (other / "x").read_bytes() == b"1"


def test_hidden_files_look_empty(ws: Path, make_box: Make) -> None:
    (ws / ".env").write_text("KEY=SECRET")
    (ws / "keys").mkdir()
    (ws / "keys" / "a").write_text("SECRET")
    box = make_box(ws)
    box.box.hide = (".env", "keys", "not-there")
    assert "SECRET" not in box("cat .env keys/a; grep -r SECRET .; ls keys")[1]


def test_read_only_is_enforced_by_the_mount(ws: Path, make_box: Make) -> None:
    ran, out = make_box(ws)("touch x", READ_ONLY)
    assert ran.exit != 0 and not (ws / "x").exists()


def test_a_layer_shows_another_version_at_the_same_path_and_leaves_the_project_alone(ws: Path, make_box: Make, tmp_path: Path) -> None:
    box = make_box(ws)
    for n in ("kept", "changed", "added"):
        (ws / n).write_text("now")
    layer = Layer.new(tmp_path / "layer")
    (layer.upper / "changed").write_text("then")
    ran, out = box("pwd; cat kept changed; ls; echo junk > made; echo junk > kept", layer=Layer(layer.folder, ("added",)))
    assert out == f"{ws}\nnowthenchanged\nkept\n"
    assert sorted(p.name for p in ws.iterdir()) == ["added", "changed", "kept"] and (ws / "kept").read_text() == "now"
    layer.remove()
    assert not layer.folder.exists()


def test_a_layer_is_refused_where_it_would_not_show_everything(ws: Path, make_box: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    box = make_box(ws).box
    assert probe_layer(box, ws, Layer.new(tmp_path / "a")).ok
    monkeypatch.setattr("bowline.sandbox.probe._mounts_below", lambda p: [f"{p}/node_modules"])
    found = probe_layer(box, ws, Layer.new(tmp_path / "b"))
    assert not found.ok and "node_modules" in found.detail


def test_downloads_of_the_users_tools_are_shared_but_never_changed(ws: Path, make_box: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "realhome"
    crate = home / ".cargo" / "registry" / "crate"
    crate.parent.mkdir(parents=True)
    crate.write_text("downloaded")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CARGO_HOME", raising=False)
    box = make_box(ws)
    box.box.with_caches()
    ran, out = box("cat ~/.cargo/registry/crate; echo bad > ~/.cargo/registry/crate; echo new > ~/.cargo/registry/new")
    assert ran.ok and out == "downloaded"
    assert box("cat ~/.cargo/registry/*")[1] == "bad\nnew\n", "a new download is there for the next command"
    assert crate.read_text() == "downloaded" and os.listdir(crate.parent) == ["crate"]


def test_timeout_interrupt_and_runaway_output_end_everything(ws: Path, make_box: Make) -> None:
    box = make_box(ws)
    t = time.monotonic()
    assert box("(sleep 60; touch late) & sleep 60", timeout=0.3)[0].ended == "timeout"
    run = box.box.start("sleep 60", Access(), box.state / "i")
    assert run.wait(60, cancelled=lambda: time.monotonic() - t > 0.6).ended == "interrupted"
    run = box.box.start("yes", Access(), box.state / "y")
    ran = run.watch(60, max_output=1_000_000)
    assert ran and ran.ended == "output-limit"
    assert time.monotonic() - t < 10


def test_a_stopped_command_gets_to_clean_up(ws: Path, make_box: Make) -> None:
    box = make_box(ws)
    ran, out = box("trap 'echo cleaned > done; exit 1' TERM; for i in $(seq 100); do sleep 0.1; done", timeout=0.4)
    assert ran.ended == "timeout" and (ws / "done").read_text() == "cleaned\n"
    t = time.monotonic()
    run = box.box.start("trap '' TERM; sleep 60 & wait; sleep 60", Access(), box.state / "deaf")
    time.sleep(0.2)
    run.stop(grace=0.5)
    assert time.monotonic() - t < 5 and not run.alive


def test_stopping_a_commit_does_not_lock_the_users_repository(git_ws: Path, make_box: Make) -> None:
    hook = git_ws / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    (git_ws / "f").write_text("x")
    who = ["-c", "user.name=a", "-c", "user.email=a@a"]
    subprocess.run(["git", "-C", str(git_ws), "add", "f"], check=True)
    ran, _ = make_box(git_ws)("git -c user.name=a -c user.email=a@a commit -qam x", Access(git=True), timeout=1)
    assert ran.ended == "timeout" and not (git_ws / ".git" / "index.lock").exists()
    assert subprocess.run(["git", "-C", str(git_ws), *who, "commit", "-q", "--no-verify", "-m", "mine"]).returncode == 0


def test_the_profile_for_macos(git_ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """There is no Mac to try it on, so this checks its shape: balanced, closed by default, and what is protected comes last."""
    from bowline.sandbox import seatbelt

    monkeypatch.setattr(seatbelt.shutil, "which", lambda name: name)
    box = seatbelt.Seatbelt(git_ws, tmp_path / "home", tmp_path / "tmp", tmp_path / "shared", protect=("keep",), hide=(".env",))
    text = box.profile(Access(ports=(5432,)), 4000)
    assert text.count("(") == text.count(")") and text.count('"') % 2 == 0 and "(deny default)" in text
    rules = text.split("\n")
    allow = next(i for i, r in enumerate(rules) if r.startswith("(allow file-write*") and str(git_ws) in r)
    for protected in (".git", "keep"):
        assert any(i > allow and r.startswith("(deny file-write*") and f"{git_ws}/{protected}" in r for i, r in enumerate(rules))
    assert f'(subpath "{Path.home()}")' not in text and "localhost:5432" in text and "localhost:4000" in text and "network-outbound (remote ip \"*" not in text
    writable = next(r for r in box.profile(Access(git=True), 1).split("\n") if r.startswith("(allow file-write*"))
    assert f"{git_ws}/.git" in writable and f"{git_ws}/.git/hooks" in box.profile(Access(git=True), 1)


def test_a_folder_swapped_while_the_box_is_built_is_noticed(git_ws: Path, make_box: Make, tmp_path: Path) -> None:
    """A command in the background can put a link in the place of a folder between the choice of what to mount and the mounting."""
    other = tmp_path / "other"
    for d in (git_ws / "sub", other):
        subprocess.run(["git", "init", "-q", str(d)], check=True)
    (other / ".git" / "config").write_text("TOKEN")
    box = make_box(git_ws).box
    box.nested_repos = ("sub",)
    argv = [*box._argv(Access(), script=None), "/bin/cat", str(git_ws / "sub/.git/config")]
    good = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert good.returncode == 0 and "repositoryformatversion" in good.stdout
    at = argv.index(str(git_ws / "sub/.git"))
    swapped = subprocess.run([*argv[:at], str(other / ".git"), *argv[at + 1:]], capture_output=True, text=True, check=False)
    assert swapped.returncode == 125 and "TOKEN" not in swapped.stdout and "sub/.git was replaced" in swapped.stderr
    shutil.move(git_ws / "sub", git_ws / "moved")
    (git_ws / "sub").symlink_to(other)  # a link that is there already does not stop the session either
    _, out = make_box(git_ws)("cat sub/.git/config; echo on")
    assert "TOKEN" not in out and out.endswith("on\n")


def test_names_with_blanks_can_be_protected(ws: Path, make_box: Make) -> None:
    (ws / "a b\\c").mkdir()
    (ws / "a b\\c" / "keep").write_text("x")
    box = make_box(ws)
    box.box.protect = ("a b\\c/keep",)
    ran, out = box("cat 'a b\\c/keep'; echo y > 'a b\\c/keep'")
    assert out.startswith("x") and "Read-only" in out and (ws / "a b\\c" / "keep").read_text() == "x"


def test_every_kind_of_box_is_started_the_same_way() -> None:
    """`bowline run` passed something only one of them took, and nobody noticed, because there is no macOS here to try it on."""
    from inspect import signature

    from bowline.sandbox import Sandbox
    from bowline.sandbox.bwrap import Bubblewrap
    from bowline.sandbox.seatbelt import Seatbelt
    from bowline.sandbox.unboxed import Unboxed

    for name in ("start", "read", "write", "close"):
        assert len({str(signature(getattr(kind, name))) for kind in (Sandbox, Bubblewrap, Seatbelt, Unboxed)}) == 1, name
