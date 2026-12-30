"""Egress: nothing by default, then exactly the hosts that were granted, and a record of every attempt.

Commands get a private loopback and no route out. The only way to the network is a door: a proxy that belongs to one
command and passes on connections to the hosts granted to that command. So it is known which command asked for what, and a
cryptic DNS failure becomes "it tried pypi.org; ask for that". A door is known by its port and needs no password, because
many programs (git, anything on the JVM) fail in odd ways when a proxy asks for one.

What this does not stop, by design of TLS: a granted host can receive data. Granting github.com lets a command push to any
repository it has a credential for. The question put to the user says so.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
# Hosts of public package registries that only hand out packages. A registry where the same host also accepts uploads, such as
# registry.npmjs.org, is not here: with an account of their own, an attacker could read there what a command sent.
REGISTRIES = frozenset({
    "pypi.org", "files.pythonhosted.org", "index.crates.io", "static.crates.io", "proxy.golang.org", "sum.golang.org",
    "repo.maven.apache.org", "repo1.maven.org", "services.gradle.org", "downloads.gradle.org", "api.nuget.org", "repo.hex.pm"})


def valid_host(host: str) -> bool:
    """Exact lowercase DNS names only. No wildcards, IP addresses, ports or unusual bytes: every published
    bypass of a host allowlist began with a name two parsers read differently."""
    return HOST.fullmatch(host) is not None


@dataclass
class Attempt:
    host: str
    port: int
    allowed: bool
    why: str = ""


class Door:
    """One command's way out."""

    def __init__(self, listener: socket.socket, port: int, hosts: frozenset[str]) -> None:
        self.port, self.hosts = port, hosts
        self.attempts: list[Attempt] = []
        self._listener = listener
        self._slots = threading.BoundedSemaphore(256)
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> list[Attempt]:
        _end(self._listener)
        return self.attempts

    def env(self) -> dict[str, str]:
        url, local = f"http://127.0.0.1:{self.port}", "localhost,127.0.0.1,::1"
        env = {k: url for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") for k in (n, n.lower())} | {"NO_PROXY": local, "no_proxy": local}
        if self.hosts - REGISTRIES:  # not for nothing: node warns about it on every start, and some tests look at what is printed
            env["NODE_USE_ENV_PROXY"] = "1"
        if self.hosts:
            java = " ".join(f"-D{s}.proxyHost=127.0.0.1 -D{s}.proxyPort={self.port}" for s in ("http", "https")) + " -Dhttp.nonProxyHosts=localhost|127.*|[::1]"
            env |= {"MAVEN_OPTS": java, "GRADLE_OPTS": java, "SBT_OPTS": java}
        return env

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                conn.close()  # a command cannot use up bowline's threads
                continue
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        try:
            self._handle(conn)
        finally:
            self._slots.release()

    def _note(self, host: str, port: int, allowed: bool, why: str = "") -> None:
        if len(self.attempts) < 1000:
            self.attempts.append(Attempt(host[:253], port, allowed, why))

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk or len(head) > 32768:
                    return
                head += chunk
            raw, rest = head.split(b"\r\n\r\n", 1)
            lines = raw.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            if method == "CONNECT":
                host, _, port_s = target.rpartition(":")
                port, first = int(port_s), b""
            else:  # plain http: rewrite to origin form
                url = urllib.parse.urlsplit(target)
                host, port = url.hostname or "", url.port or 80
                path = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
                keep = [h for h in lines[1:] if ":" in h and not h.lower().startswith(("proxy-", "connection:"))]
                first = "\r\n".join([f"{method} {path} {version}", *keep, "Connection: close", "", ""]).encode("latin-1") + rest
            host = host.lower().rstrip(".")
            if not valid_host(host) or host not in self.hosts:
                self._note(host, port, False)
                said = b"" if method == "CONNECT" else b"Blocked by the sandbox: this command may not reach this host.\n"
                conn.sendall(b"HTTP/1.1 403 Host-Not-Granted\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(said), said))
                return
            try:
                upstream = dial(host, port)
            except OSError as err:
                self._note(host, port, True, str(err)[:200])
                conn.sendall(b"HTTP/1.1 502 Upstream-Failed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            self._note(host, port, True)
            if method == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                upstream.sendall(first)
            _splice(conn, upstream)
        except (OSError, ValueError):
            pass
        finally:
            conn.close()


class Passage:
    """Lets commands reach one service on the user's own machine, at the same port."""

    def __init__(self, listener: socket.socket, port: int) -> None:
        self.port, self._listener = port, listener
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        _end(self._listener)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            try:
                there = socket.create_connection(("127.0.0.1", self.port), 5)
            except OSError:
                conn.close()
                continue
            threading.Thread(target=_both_ways, args=(conn, there), daemon=True).start()


def _both_ways(a: socket.socket, b: socket.socket) -> None:
    _splice(a, b)
    a.close()


def _end(listener: socket.socket) -> None:
    try:
        listener.shutdown(socket.SHUT_RDWR)  # wakes up the thread that waits in accept(), which close() does not
    except OSError:
        pass
    listener.close()


def dial(host: str, port: int) -> socket.socket:
    """Connect to a granted host. Names that resolve to private or local addresses are refused, so a grant for
    a public name cannot be used to reach the user's own network or a cloud metadata service."""
    env = os.environ
    via = None if _bypass(host, env.get("NO_PROXY") or env.get("no_proxy") or "") else (env.get("HTTPS_PROXY") or env.get("https_proxy"))
    if via:  # the user's own network requires a proxy: chain through it
        try:
            private = any(not ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError:
            private = False  # names can only be resolved by the proxy here, so this check is up to it
        if private:
            raise OSError(f"{host} resolves to a private address")
        u = urllib.parse.urlsplit(via)
        s = socket.create_connection((u.hostname or "", u.port or 3128), 20)
        auth = ""
        if u.username:
            cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
            auth = f"Proxy-Authorization: Basic {base64.b64encode(cred.encode()).decode()}\r\n"
        s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth}\r\n".encode())
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = s.recv(4096)
            if not chunk:
                raise OSError("upstream proxy closed the connection")
            reply += chunk
        status = reply.split(b"\r\n", 1)[0].decode("latin-1")
        if " 200" not in status:
            raise OSError(f"upstream proxy said: {status}")
        return s
    error: OSError = OSError(f"{host} did not resolve")
    for family, kind, proto, _, addr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(addr[0]).is_global:
            error = OSError(f"{host} resolves to a private address")
            continue
        s = socket.socket(family, kind, proto)
        s.settimeout(20)
        try:
            s.connect(addr)
            return s
        except OSError as err:
            s.close()
            error = err
    raise error


def _bypass(host: str, no_proxy: str) -> bool:
    return any(host == p or host.endswith("." + p) for p in (x.strip().lstrip("*.") for x in no_proxy.split(",")) if p)


def _splice(a: socket.socket, b: socket.socket) -> None:
    a.settimeout(None)
    b.settimeout(None)
    try:
        while True:
            ready = select.select([a, b], [], [], 300)[0]
            if not ready:
                return
            for s in ready:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass
    finally:
        b.close()


class Namespace:
    """The private network shared by a session's commands (Linux), and a private view of the mounts."""

    def __init__(self, beside: Namespace | None = None) -> None:
        """`beside`: with the mounts of that one, and a network of its own."""
        self._lock = threading.Lock()
        self._passages: dict[int, Passage] = {}
        self._doors: set[int] = set()
        if beside:
            self._start([*beside.enter(net=False), "unshare", "--net", "--mount", "--"])
            return
        if os.geteuid() == 0:
            self._start(["unshare", "--net", "--mount", "--"])
            return
        try:
            self._start(["unshare", "--user", "--map-root-user", "--net", "--mount", "--"])
        except OSError as err:
            # Ubuntu lets only programs with a profile do this. Where bubblewrap has one, it can do it for us.
            if not shutil.which("bwrap"):
                raise
            try:
                self._start(["bwrap", "--unshare-user", "--unshare-net", "--uid", "0", "--gid", "0", "--cap-add", "ALL", "--dev-bind", "/", "/", "--die-with-parent", "--"])
            except OSError:
                raise err from None

    def _start(self, launch: list[str]) -> None:
        ours, theirs = socket.socketpair()
        self._control = ours
        self.proc = subprocess.Popen(
            [*launch, sys.executable, "-I", "-S", str(Path(__file__).with_name("holder.py")), str(theirs.fileno())],
            pass_fds=(theirs.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        theirs.close()
        ours.settimeout(10)
        try:
            hello = json.loads(ours.recv(4096) or b"null")
        except (OSError, ValueError):
            hello = None
        if not hello:
            ours.close()
            self.proc.kill()
            said = self.proc.communicate()[1].decode(errors="replace").strip()
            raise OSError(f"cannot create a network namespace: {said or 'no reply'}")
        self.pid = int(hello["pid"])

    def _ask(self, what: dict[str, object], fds: tuple[int, ...] = ()) -> tuple[dict[str, object], list[int]]:
        with self._lock:
            socket.send_fds(self._control, [json.dumps(what).encode()], fds)
            msg, got, _, _ = socket.recv_fds(self._control, 65536, 1)
        reply = json.loads(msg or b'{"error": "it is gone"}')
        if reply.get("error"):
            raise OSError(str(reply["error"]))
        return reply, list(got)

    def enter(self, *, net: bool = True) -> list[str]:
        """Command prefix that runs what follows inside the namespace."""
        user = [] if os.geteuid() == 0 else ["--user", "--preserve-credentials"]
        return ["nsenter", "--target", str(self.pid), *user, *(["--net"] if net else []), "--mount", "--"]

    def door(self, hosts: frozenset[str]) -> Door:
        reply, fds = self._ask({"do": "listen", "port": 0})
        door = Door(socket.socket(fileno=fds[0]), int(str(reply["port"])), hosts)
        self._doors.add(door.port)
        return door

    def passage(self, port: int) -> None:
        """From now on, commands of this session reach this port of the user's machine."""
        if port not in self._passages:
            _, fds = self._ask({"do": "listen", "port": port})
            self._passages[port] = Passage(socket.socket(fileno=fds[0]), port)

    def guard(self, pid: int) -> None:
        """End this process when bowline is gone, however that happened."""
        self._ask({"do": "guard", "pid": pid})

    def layer(self, lower: Path, folder: Path) -> Path:
        """A writable view of a folder that leaves the folder itself alone, for the whole session."""
        for d in ("upper", "work", "merged"):
            (folder / d).mkdir(parents=True, exist_ok=True)
        self._ask({"do": "layer", "lower": str(lower), "folder": str(folder)})
        return folder / "merged"

    def listening(self) -> set[int]:
        """Ports on which servers started by commands are waiting."""
        out = set()
        for table in ("tcp", "tcp6"):
            try:
                rows = Path(f"/proc/{self.pid}/net/{table}").read_text().split("\n")[1:]
            except OSError:
                continue
            out |= {int(r.split()[1].rsplit(":", 1)[1], 16) for r in rows if r.split()[3:4] == ["0A"]}
        return out - self._doors - set(self._passages)

    def expose(self, port: int) -> int:
        """Let the user open a server that runs inside. Returns the port on the host's loopback."""
        try:
            listener = socket.create_server(("127.0.0.1", port))
        except OSError:
            listener = socket.create_server(("127.0.0.1", 0))
        self._ask({"do": "forward", "port": port}, (listener.fileno(),))
        actual = int(listener.getsockname()[1])
        listener.close()
        return actual

    def close(self) -> None:
        for p in self._passages.values():
            p.close()
        self._control.close()
        try:
            self.proc.wait(2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stderr:
            self.proc.stderr.close()
