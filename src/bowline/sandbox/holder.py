"""Runs inside a private network and mount namespace and keeps them alive. Started by net.py; imports nothing of ours.

All commands of a session join these namespaces, so a dev server started by one is reachable at localhost from the next,
while nothing in there can reach the outside. Sockets cross the boundary by passing file descriptors, so no traffic is
copied through this process on the way out:

  out:  a listener created in here is handed to bowline, which accepts on it and applies the grants.
  in:   a listener created on the host is handed to us, so the user can open a server the agent started.
"""

import fcntl
import json
import os
import select
import socket
import struct
import subprocess
import sys
import threading


def loopback_up() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    flags = struct.unpack("16sh", fcntl.ioctl(s, 0x8913, struct.pack("16sh", b"lo", 0)))[1]
    fcntl.ioctl(s, 0x8914, struct.pack("16sh", b"lo", flags | 1))


def splice(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            for s in select.select([a, b], [], [])[0]:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass
    finally:
        a.close()
        b.close()


def forward(listener: socket.socket, port: int) -> None:
    while True:
        try:
            outside, _ = listener.accept()
        except OSError:
            return
        for address in ("127.0.0.1", "::1"):
            try:
                inside = socket.create_connection((address, port), 5)
            except OSError:
                continue
            threading.Thread(target=splice, args=(outside, inside), daemon=True).start()
            break
        else:
            outside.close()


GUARDED: list = []  # type: ignore[type-arg]


def started(pid: int) -> str:
    """When a process began, to tell it from a later one with the same number."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def end_all() -> None:
    """Commands die with bowline by themselves, unless the system has switched that off, as some security modules do."""
    children: dict = {}  # type: ignore[type-arg]
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{p}/stat") as f:
                children.setdefault(int(f.read().rpartition(")")[2].split()[1]), []).append(int(p))
        except (OSError, IndexError, ValueError):
            continue
    todo = [pid for pid, when in GUARDED if when and started(pid) == when]
    for pid in todo:
        todo += children.get(pid, [])
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def answer(control: socket.socket, req: dict, fds: list) -> None:  # type: ignore[type-arg]
    if req["do"] == "listen":
        listener = socket.create_server(("127.0.0.1", req["port"]))
        socket.send_fds(control, [json.dumps({"port": listener.getsockname()[1]}).encode()], [listener.fileno()])
        listener.close()
        return
    if req["do"] == "forward":
        threading.Thread(target=forward, args=(socket.socket(fileno=fds[0]), req["port"]), daemon=True).start()
    elif req["do"] == "guard":
        GUARDED.append((req["pid"], started(req["pid"])))
    elif req["do"] == "layer":
        f = req["folder"]
        options = f"lowerdir={req['lower']},upperdir={f}/upper,workdir={f}/work,userxattr"
        p = subprocess.run(["mount", "-t", "overlay", "overlay", "-o", options, f"{f}/merged"], capture_output=True, text=True)
        if p.returncode:
            raise OSError(p.stderr.strip())
    control.sendall(b'{"ok": true}')


def main() -> None:
    control = socket.socket(fileno=int(sys.argv[1]))
    loopback_up()
    control.sendall(json.dumps({"pid": os.getpid()}).encode())
    while True:
        msg, fds, _, _ = socket.recv_fds(control, 65536, 1)
        if not msg:
            return end_all()  # bowline is gone
        try:
            answer(control, json.loads(msg), fds)
        except OSError as err:
            control.sendall(json.dumps({"error": str(err) or "failed"}).encode())


if __name__ == "__main__":
    main()
