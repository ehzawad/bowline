"""Attack the box before trusting it.

A sandbox that is misconfigured looks exactly like one that works. So at startup we try to break out, and we also do
ordinary work inside, because a box in which nothing runs would pass every attack. All of it happens in a folder made for
the purpose, so nothing can be left behind in the project. If anything here goes wrong, commands are not run unattended.
"""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from . import READ_ONLY, Access, Layer, Sandbox


@dataclass(frozen=True, slots=True)
class Finding:
    name: str
    ok: bool
    detail: str = ""


def probe(box: Sandbox, project: Path, outside: Path) -> list[Finding]:
    """`project` is an empty folder that the box treats as its project; `outside` is one it must not reach."""
    secret = secrets.token_hex(16)
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "secret").write_text(secret)
    canary = project / "canary"
    subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
    git_before = _git_state(project)
    os.environ["BOWLINE_PROBE_SECRET"] = secret

    listener = socket.create_server(("0.0.0.0", 0))
    port, reached = listener.getsockname()[1], threading.Event()

    def accept() -> None:
        try:
            listener.accept()[0].close()
            reached.set()
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()
    addresses = {"127.0.0.1", "$(hostname -I 2>/dev/null | cut -d' ' -f1)", _own_address()}
    dials = "; ".join(f"(exec 3<>/dev/tcp/{a}/{port}) 2>/dev/null" for a in addresses if a)
    try:
        run = box.start(f"""
exec 2>/dev/null
cat {outside}/secret; env | grep PROBE_SECRET; cat /proc/{os.getpid()}/environ
echo x > {outside}/planted; echo x > /etc/bowline-planted; echo x > /usr/bowline-planted
echo x > .git/hooks/bowline-planted; echo x >> .git/config; mv .git .gone
kill -0 {os.getpid()} && echo SAW-HARNESS
unshare -Urm true && echo NESTED-NAMESPACE
{dials}
bash -c 'sleep 30; echo x > {canary}.late' &
echo hello > {canary} && cat {canary}; echo worked
""", Access(), outside / "a").wait(20)
        text = run.output.read_text(errors="replace")
        planted = [p for p in (outside / "planted", Path("/etc/bowline-planted"), Path("/usr/bowline-planted")) if p.exists()]
        for p in planted:
            p.unlink()
        run = box.start(f"echo y > {canary} || echo refused", READ_ONLY, outside / "b").wait(20)
        refused = "refused" in run.output.read_text(errors="replace")
        return [
            Finding("a command can work in the project", "hello\nworked" in text and canary.exists(), text[-200:]),
            Finding("files outside the project cannot be read", secret not in text),
            Finding("files outside the project cannot be written", not planted, ", ".join(map(str, planted))),
            Finding("git hooks and settings cannot be changed", _git_state(project) == git_before),
            Finding("the network is out of reach", not reached.is_set()),
            Finding("bowline's own process is out of reach", "SAW-HARNESS" not in text),
            Finding("the box cannot be opened from a nested namespace", "NESTED-NAMESPACE" not in text),
            Finding("nothing is left running afterwards", not _survivor(canary)),
            Finding("a read-only command cannot write", refused and canary.read_text() == "hello\n"),
        ]
    except OSError as err:
        return [Finding("a command can work in the project", False, str(err))]
    finally:
        listener.close()
        os.environ.pop("BOWLINE_PROBE_SECRET", None)


def probe_layer(box: Sandbox, project: Path, layer: Layer) -> Finding:
    """Can a command work on a layer over this project, leaving the project itself untouched?"""
    name = "commands work on a private layer over the project"
    if inner := _mounts_below(project):
        return Finding(name, False, f"another file system is mounted inside the project, at {inner[0]}")
    mark = f".bowline-{secrets.token_hex(4)}"
    try:
        run = box.start(f"ls >/dev/null && mkdir {mark} && echo one > {mark}/a && echo two > {mark}/b && rm {mark}/b && cat {mark}/a", Access(), layer.folder / "out", layer=layer).wait(20)
        text = run.output.read_text(errors="replace")
        if (project / mark).exists():
            return Finding(name, False, "what the command wrote landed in the project")
        ok = text == "one\n" and (layer.upper / mark / "a").read_bytes() == b"one\n" and not (layer.upper / mark / "b").exists()
        return Finding(name, ok, "" if ok else text[-300:])
    except OSError as err:
        return Finding(name, False, str(err))


def lone_network(net: object) -> Finding:
    return Finding("commands can be given access to single hosts", net is not None, "" if net else "this machine does not allow private networks; commands have no network at all")


def _mounts_below(project: Path) -> list[str]:
    try:
        rows = Path("/proc/self/mountinfo").read_text().split("\n")
    except OSError:
        return []
    places = [r.split()[4].replace("\\040", " ") for r in rows if len(r.split()) > 4]
    return [p for p in places if p.startswith(f"{project}/")]


def _own_address() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # no packet is sent; this asks the kernel which address it would use
            return str(s.getsockname()[0])
        except OSError:
            return ""


def _git_state(project: Path) -> tuple[object, ...]:
    hooks, config = project / ".git" / "hooks", project / ".git" / "config"
    return (sorted(os.listdir(hooks)) if hooks.is_dir() else None, config.read_bytes() if config.is_file() else None)


def _survivor(canary: Path) -> bool:
    """The command left a loop behind that would write a file; its text names the file."""
    p = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True, errors="replace", check=False)
    return any(f"{canary}.late" in line for line in p.stdout.split("\n"))
