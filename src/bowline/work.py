"""Carrying out tool calls.

Every call ends in exactly one honest result: it ran and this happened, it did not run and this is why, or it was cut off
and this is what is known. Facts the model would otherwise have to guess (which files a command changed, which host it tried
to reach, that a failure was hidden behind a pipe) are part of the result, at the moment they matter.
"""

from __future__ import annotations

import difflib
import os
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import checks, landing, media, peers, policy, tools
from .disk import Missing
from .edits import Edit, EditError, Text, apply, changed_lines, is_binary
from .gitcode import Guard, git_dirs, kept
from .models import Block
from .sandbox import Access, FileRefused, Layer, Ran, Running
from .sandbox.net import valid_host
from .store import StoreError
from .tally import tally
from .tools import some
from .versions import Change, Version, Want, net, same

if TYPE_CHECKING:
    from .session import Session

MAX_FILE = 20_000_000
GIT_STATE = re.compile(r"\bgit\s+(?:-[cC]\s+\S+\s+|-\S+\s+)*(?:(stash(?!\s+(?:list|show)\b)|checkout|restore|reset)|add|commit|switch|merge|rebase|cherry-pick|revert|rm|mv|am|pull"
                       r"|tag\s+(?!-l|--list|-n)\S+|worktree\s+(?!list\b)\w+|branch\s+-[dDmMcC])(?=\s|$|[;&|)])")
LOCAL_PORT = re.compile(r"(?:localhost|127\.0\.0\.1|::1)\D{1,12}?(\d{2,5})\b")


@dataclass
class Result:
    ok: bool
    shown: list[Block]
    data: dict[str, Any] = field(default_factory=dict)  # further facts for the log


def say(ok: bool, text: str, **data: Any) -> Result:
    return Result(ok, [{"type": "text", "text": text}], data)


class Interrupted(Exception):
    """The user closed a question without answering it."""


def carry_out(s: Session, call: Block) -> Result:
    name, args = call["name"], call["input"]
    if name not in tools.SCHEMAS:
        return say(False, f"Not run: there is no tool called {name!r}. The tools are {', '.join(tools.SCHEMAS)}.")
    if bad := tools.problems(tools.SCHEMAS[name], args):
        return say(False, "Not run: " + "; ".join(bad) + ".")
    do: Callable[[Session, Block, dict[str, Any]], Result] = {"bash": bash, "process": process, "read": read, "edit": edit, "write": write, "ask": ask, "message": message}[name]
    if s.readonly and name in ("edit", "write"):
        return say(False, "Not done: this session changes no files. To try something out, write a script to /tmp with bash. If you meant a change for the user, describe it.")
    try:
        return do(s, call, args)
    except StoreError as err:
        return say(False, f"Not done: bowline could not keep the old versions of the files, and does not change anything it cannot undo. {err}")


def side_by_side(s: Session, call: Block) -> bool:
    """May this call run at the same time as its neighbours? Only if nothing it writes is kept."""
    a = call["input"]
    if call["name"] == "read":
        return True
    return bool(call["name"] == "bash" and isinstance(a, dict) and (a.get("readonly") is True or s.readonly) and s.confined
                and not any(a.get(k) for k in ("background", "git", "dirs", "hosts", "ports")))


# -- shell -----------------------------------------------------------------------------------------


def bash(s: Session, call: Block, args: dict[str, Any]) -> Result:
    if bad := [h for h in args.get("hosts", ()) if not valid_host(h)]:
        return say(False, f"Not run: not a plain host name: {', '.join(bad)}. Give exact names such as registry.npmjs.org, without port, path or wildcard.")
    if bad := [str(p) for p in args.get("ports", ()) if not 0 < p < 65536]:
        return say(False, f"Not run: not a port: {', '.join(bad)}.")
    if bad := [d for d in args.get("dirs", ()) if not os.path.isdir(d) or not os.path.isabs(d)]:
        return say(False, f"Not run: there is no folder {some(bad)}. Give absolute paths of folders that exist.")
    if args.get("dirs"):  # a link could make a harmless name lead anywhere, so the user is asked about where it leads
        real = [os.path.realpath(d) for d in args["dirs"]]
        args = {**args, "dirs": [d for d in real if s.files.disk.inside(d) is None and d != str(s.workspace)]}
        for d in args["dirs"]:
            if why := policy.off_limits(d, s.workspace):
                return say(False, f"Not run: {d} {why}.")
    title, readonly, command = tools.title("bash", args), bool(args.get("readonly")) or s.readonly, args["command"]
    if args.get("git") and args.get("background"):
        return say(False, "Not run: something that runs in the background cannot change git state. Run the git command by itself.")
    if s.readonly and (args.get("git") or args.get("dirs") or args.get("background")):
        return say(False, "Not run: this session only answers a question, so nothing can be changed or left running.")
    wanted = policy.needs(args, s.config)
    if not s.confined and not s.free:
        wanted.append(policy.Need("unconfined", title, "there is no working sandbox here, so it runs with all of your access", tools.printable(command)))
    if refusal := s.grant(wanted, title):
        return say(False, f"Not run: {policy.in_words(*s.last_refused)} needs the user's agreement. {refusal}")
    background_ = bool(args.get("background"))
    access = Access(write=not readonly or s.box.layers, git=(bool(args.get("git")) or s.config.git) and not readonly and not background_, hosts=frozenset(args.get("hosts", ())) | s.open_hosts(),
                    ports=(*args.get("ports", ()), *s.open_ports()), dirs=tuple(args.get("dirs", ())), unconfined=not s.confined, cwd=s.cwd)
    number, out = s.next_output()
    if background_:
        s.begin(call, title)
        return background(s, access, command, title, number, out)
    if not s.box.layers and not readonly:
        s.before_first_change()
        s.look(force=True)
    s.begin(call, title)
    layer = Layer.new(s.dir / "layers" / number) if s.box.layers else None
    access, guard = guarded(s, access, live=layer is None and not readonly)
    s.files.before_command()
    running = s.box.start(command, access, out, layer=layer)
    limit = min(max(args.get("timeout", 120), 1), 3600, s.seconds_left())
    ran = running.watch(limit, cancelled=s.cancelled)
    if ran is None:
        pid = s.adopt(running, title, number, layer, guard, throw_away=readonly, git=access.git)
        text = tools.shorten(slurp(out), 4000, s.shared(out))
        later = " What it writes appears in the project when it ends." if layer and not readonly else ""
        return say(True, f"Still running after {limit:.0f} s. It goes on as {pid}: wait for it with process, or stop it.{later} If it is a server, stop it and start it with background. "
                         f"Its output is in {s.shared(out)}" + (f"; so far:\n{text}" if text.strip() else "."), out=number, process=pid)
    text = slurp(out)
    data, facts = collect(s, running, ran, layer, title, guard, throw_away=readonly, git=access.git, call=call["id"])
    return finished(s, args, ran, text, number, out, access, data, facts)


def guarded(s: Session, access: Access, *, live: bool) -> tuple[Access, Guard | None]:
    """For a command that can write to more than its layer. `live`: to the project itself. Without a sandbox it could have
    done anything already, so there is nothing to guard."""
    if access.unconfined or not (live or access.git):
        return access, None

    def repositories() -> list[Path]:
        return [d for r in (s.workspace, *(s.workspace / n for n in s.files.nested), *map(Path, access.dirs)) for d in git_dirs(r)]

    def places() -> list[tuple[Path, str]]:
        return [*([(s.workspace, "")] if live else []), *((d.parent, d.name) for d in (repositories() if access.git else ()))]

    dirs, solid = repositories(), {s.workspace, *map(Path, access.dirs)}
    fixed = [*(landing.acting_places(s) if live else ()), *(p for d in dirs for p in kept(d, access.git))]
    guard = Guard(places, fixed, solid | {d for d in dirs if not live or d.parent in solid})
    return replace(access, fixed=tuple(map(str, guard.fixed))), guard


def collect(s: Session, running: Running, ran: Ran, layer: Layer | None, title: str, guard: Guard | None, *, throw_away: bool, git: bool, **who: str) -> tuple[dict[str, Any], list[str]]:
    """What the command wrote goes into the project, or not. `who`: the call or process it was."""
    left = landing.put_back(s, guard)
    if layer is None:
        data, facts = ({}, []) if throw_away else landing.land_live(s, title, guard)
        return data, [*facts, *left]
    try:
        data, facts = _from_layer(s, running, ran, layer, title, throw_away, git, who)
    finally:
        if s.state.applying is None:
            layer.remove()  # otherwise it is still needed to finish what was begun
    return data, [*facts, *left]


def _from_layer(s: Session, running: Running, ran: Ran, layer: Layer, title: str, throw_away: bool, git: bool, who: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    if throw_away:
        wrote = s.files.glance(layer.upper)
        return {}, [f"This call was read-only, so what it wrote in the project was thrown away: {some(wrote)}."] if wrote else []
    if ran.ended != "interrupted":
        return landing.land(s, layer, running.since, title, **who)
    if not git:
        return {}, ["Nothing it wrote in the project was kept."]
    data, facts = landing.land(s, layer, running.since, title, **who)
    return data, ["What it had done to git's state by then stays, so what it had written in the project was kept too: the one may belong to the other.", *facts]


def finished(s: Session, args: dict[str, Any], ran: Ran, text: str, number: str, out: Path, access: Access, data: dict[str, Any], facts: list[str]) -> Result:
    data = {"out": number, "exit": ran.exit, "ended": ran.ended, "seconds": ran.seconds, **({"git": True} if access.git else {}), **data}
    if ran.attempts:
        data["network"] = [[a.host, a.port, a.allowed, a.why] for a in ran.attempts[:50]]
    facts = [*facts, *hints(s, args["command"], ran, text, access)]
    t = tally(text)
    if args.get("check") or (t and t.executed):
        code = [r[0] for r in data.get("rows", ()) if r[0] not in data.get("ignored", ())]
        test = checks.bare(args["command"])
        lasting = not access.git and not access.dirs and access.hosts <= s.open_hosts() and set(access.ports) <= set(s.open_ports())
        if not code and lasting and checks.one_status(test) and ran.ended != "interrupted":
            if args.get("check") and not ran.ok and test not in s.state.checks:  # perhaps the check itself has a mistake
                facts.append("Not kept as a check yet, because it fails. It counts from the first time it passes.")
            else:
                data["check" if args.get("check") else "tested"] = test
        elif args.get("check") or not s.state.checks:
            why = ("this call also changed files, and repeating it would undo later work" if code else "it needed access that was only given once" if not lasting
                   else "it consists of several commands, so its exit status can hide a failure of the first ones. Join them with `&&`, or begin with a line `set -e`")
            facts.append(f"Not counted as a check, because {why}." + (" Run the test command by itself to have it counted." if code or not lasting else ""))
    body = tools.shorten(text, s.config.output_chars, s.shared(out)) if text.strip() else "(no output)"
    return Result(ran.ok, [{"type": "text", "text": "\n".join([status(ran), body, *facts])}], data)


def status(ran: Ran) -> str:
    took = f" after {ran.seconds:.0f} s" if ran.seconds >= 5 else ""
    if ran.ended == "interrupted":
        return f"Stopped by the user after {ran.seconds:.0f} s. Output until then:"
    if ran.ended == "output-limit":
        return "Stopped because it produced more than 200 MB of output. Output until then:"
    if ran.ended in ("timeout", "stopped"):
        return f"Stopped after {ran.seconds:.0f} s; it may have done part of its work. Output until then:"
    if ran.masked_failure:
        return (f"exit 0{took}, but part of the pipeline FAILED (exit statuses {', '.join(map(str, ran.stages))}): the 0 is only the last command's. "
                "Long output is shortened for you, so there is no need to pipe through tail or head.")
    return f"exit {ran.exit}{took}"


def hints(s: Session, command: str, ran: Ran, text: str, access: Access) -> list[str]:
    """Things about the box that the output does not say, or says in a way that misleads."""
    out = []
    blocked = sorted({a.host for a in ran.attempts if not a.allowed and valid_host(a.host)})
    failed = sorted({f"{a.host} ({a.why})" for a in ran.attempts if a.allowed and a.why})
    if blocked:
        out.append(f"Blocked: it tried to reach {some(blocked, 8)}" + (", and ended without an error all the same. Only if" if ran.ok else ". If") + " the task needs that, run it again with hosts: [" + ", ".join(f'"{h}"' for h in blocked[:8]) + "].")
    if others := sorted({a.host for a in ran.attempts if not a.allowed and not valid_host(a.host)}):
        out.append(f"Blocked: it tried to reach {some([tools.one_line(o, 80) for o in others], 8)}. Only hosts with a full name can be allowed, no addresses and no short names.")
    if failed:
        out.append(f"Allowed but not reachable: {some(failed)}.")
    if not access.git and (s.workspace / ".git").exists() and s.confined and (hit := GIT_STATE.search(command)):
        out.append("Git state was read-only for this command, so any stash, add, commit, checkout, restore or reset in it did nothing. Do not rely on a "
                   "before/after comparison made with it. To change git state, run it again with git set." + (s.before_in_words() if hit[1] else ""))
    elif not access.git and "Read-only file system" in text and ".git" in text:
        out.append("Git state is read-only for this command. To change it, run it again with git set.")
    if "cross-device link" in text.lower() or "EXDEV" in text:
        out.append("A folder that is already in the project cannot be renamed in one step here. `mv` works, because it copies (for a tracked folder: mv, then git add).")
    if ran.leftover and ran.ended == "exit":
        out.append(f"{ran.leftover} background job{'s' if ran.leftover > 1 else ''} of this command ended with it. Use background for something that must keep running.")
    if "refused" in text.lower() and s.confined and (ports := [p for p in dict.fromkeys(LOCAL_PORT.findall(text)) if int(p) not in access.ports and open_here(int(p))]):
        out.append(f"Something listens on port {', '.join(ports[:3])} of the user's machine, but commands cannot reach it. If the task needs it, run it again with ports: [{', '.join(ports[:3])}].")
    return out


def open_here(port: int) -> bool:
    if not 0 < port < 65536:
        return False
    with socket.socket() as c:
        c.settimeout(0.2)
        return c.connect_ex(("127.0.0.1", port)) == 0


def background(s: Session, access: Access, command: str, title: str, number: str, out: Path) -> Result:
    """Works on the project itself, not on a layer: a server has to see later edits."""
    s.before_first_change()
    s.look(force=True, ignored=True)  # so that what it does to ignored files is noticed, and their old versions are kept
    access, guard = guarded(s, access, live=True)
    running = s.box.start(command, access, out)
    for _ in range(15):  # most mistakes show within a moment
        if not running.alive or s.cancelled():
            break
        s.sleep(0.1)
    if not running.alive:
        ran = running.wait(1)
        s.look(force=True, ignored=True, ended=(title, guard))
        return say(False, f"It ended at once with exit {ran.exit}.\n{tools.shorten(slurp(out), s.config.output_chars, s.shared(out))}", out=number, exit=ran.exit)
    pid = s.adopt(running, title, number, None, guard)
    lines = [f"Running as {pid}. Its output goes to {s.shared(out)}."]
    if not s.ui.attended and s.box.net and (ports := sorted(s.box.net.listening())):
        lines.append(f"It listens on port {some([str(p) for p in ports])} for your commands. Nobody is watching this run, so it is stopped when you end your turn. Do not tell the user that it is running; tell them how to start it.")
    for port, actual in s.open_to_user():
        lines.append(f"It listens on port {port}; the user can open http://localhost:{actual}.")
        s.record("harness", "port.opened", port=port, actual=actual)
    text = slurp(out)
    return say(True, "\n".join([*lines, *(["So far:", tools.shorten(text, 2000, s.shared(out))] if text.strip() else [])]), out=number, process=pid)


def process(s: Session, call: Block, args: dict[str, Any]) -> Result:
    p = s.processes.get(args["id"])
    if p is None:
        known = ", ".join(s.processes) or "none"
        return say(False, f"There is no running process {args['id']!r}. Running: {known}.")
    s.begin(call, tools.title("process", args))
    ran = p.running.stop() if args["action"] == "stop" else p.running.watch(min(max(args.get("timeout", 120), 1), 3600), cancelled=lambda: False if not s.cancelled() else _raise())
    text = tools.shorten(slurp(p.out), s.config.output_chars, s.shared(p.out)) or "(no output)"
    if ran is None:
        return say(True, f"{args['id']} is still running.\n{text}")
    data, facts = s.process_ended(args["id"], ran)
    return say(args["action"] == "stop" or ran.ok, "\n".join([f"{args['id']} ended with exit {ran.exit}.", text, *facts, *hints(s, p.title, ran, text, Access(git=True))]), **data)


def _raise() -> bool:
    raise Interrupted("you stopped the run")


# -- files -----------------------------------------------------------------------------------------


def place(s: Session, path: str) -> tuple[str, str | None]:
    """The full path, and the path in the project if it is there, links resolved."""
    if path.startswith("~"):
        raise FileRefused("the user's home folder is not available here")
    full = os.path.normpath(os.path.join(s.cwd, path))
    rel = s.files.disk.inside(full)
    if rel and (rel == ".git" or rel.startswith(".git/") or "/.git/" in rel):
        raise FileRefused("this is git's own folder; use git commands")
    return full, rel


def outside(s: Session, full: str, err: Exception) -> str:
    if s.confined and os.path.lexists(full) and not full.startswith("/run/bowline"):
        return "that path exists on this machine, but this session cannot see it. Reach it with a command that lists its folder in dirs, or ask the user for the content"
    return str(err)


def fetch(s: Session, path: str, *, to_write: bool = False) -> tuple[str, str | None, bytes, Version | None]:
    """A file as it is now. `Missing` if there is none and it could be made."""
    full, rel = place(s, path)
    if rel is None:
        try:
            return full, None, s.box.read(full, MAX_FILE), None
        except FileRefused as err:
            absent = "No such file" in str(err) or "nonexistent" in str(err)
            if to_write and absent:
                raise Missing from err
            raise FileRefused(outside(s, full, err) if absent else str(err)) from err
    if s.hidden(rel):
        raise FileRefused("the user's settings hide this file")
    st = s.files.disk.stat(rel)
    if st is None:
        raise Missing("No such file")
    if s.files.disk.is_folder(rel):
        raise FileRefused("it is a folder; list it with a command")
    if st.st_size > MAX_FILE:
        raise FileRefused(f"it has {st.st_size // 1_000_000} MB; use a command to look at parts of it")
    try:
        version, _ = s.files.version(rel)
        return full, rel, s.files.disk.read(rel), version
    except OSError as err:
        raise FileRefused(err.strerror or str(err)) from err


def read(s: Session, call: Block, args: dict[str, Any]) -> Result:
    try:
        full, rel, data, version = fetch(s, args["path"])
    except (FileRefused, Missing) as err:
        return say(False, f"Could not read {args['path']}: {err}.")
    s.begin(call, tools.title("read", args))
    saw = {rel: version.id} if rel and version else {}
    if media.sniff(data):
        try:
            kind = media.check(data)
        except media.MediaError as err:
            return say(False, f"Could not show {args['path']}: {err}")
        return Result(True, [{"type": "image", "source": {"type": "blob", "media_type": kind, "ref": s.blobs.put(data)}}], {"saw": saw})
    if is_binary(data):
        return say(False, f"{args['path']} is a binary file ({len(data)} bytes). Use a command to inspect it.")
    text = Text.decode(data).value.lstrip("\ufeff").replace("\r\n", "\n")
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    first = max(args.get("line", 1), 1)
    part = lines[first - 1 : first - 1 + max(args.get("count", 2000), 1)]
    body, limit = "\n".join(part), 60_000
    if len(body) > limit:
        cut = body[:limit].rfind("\n")
        part = part[: body.count("\n", 0, cut) + 1] if cut > 0 else [body[:limit]]
        body = "\n".join(part)
    more = [f"[{note}]"] if rel and (note := s.instructions_for(rel)) else []
    if not lines:
        return say(True, "\n".join([f"{args['path']} is empty.", *more]), saw=saw)
    if not part:
        return say(False, f"{args['path']} has only {len(lines)} lines.")
    last = first + len(part) - 1
    whole = first == 1 and last == len(lines)
    head = [] if whole else [f"[lines {first}-{last} of {len(lines)}{'' if last == len(lines) else f'; continue with line: {last + 1}'}]"]
    return say(True, "\n".join([*more, *head, body]), saw=saw)


def edit(s: Session, call: Block, args: dict[str, Any]) -> Result:
    by_path: dict[str, list[dict[str, Any]]] = {}
    for e in args["edits"]:
        by_path.setdefault(e["path"], []).append(e)
    if not by_path:
        return say(False, "Not run: `edits` is empty.")
    plan = []
    for path, edits in by_path.items():
        try:
            full, rel, old, version = fetch(s, path)
            t = Text.decode(old)
            value = apply(t.value, [Edit(e["old"], e["new"], bool(e.get("all"))) for e in edits])
            where = changed_lines(t.value, value)
            plan.append((full, rel, old, version, t.encode(value), f"Edited {rel or full}" + (f" (now lines {where})" if where else "")))
        except (FileRefused, Missing, EditError) as err:
            others = " No file was changed." if len(by_path) > 1 else ""
            return say(False, f"{path}: {err}{others}")
    return store(s, call, tools.title("edit", args), plan)


def write(s: Session, call: Block, args: dict[str, Any]) -> Result:
    new = args["content"].encode("utf-8", "replace")
    try:
        full, rel, old, version = fetch(s, args["path"], to_write=True)
    except Missing:
        full, rel = place(s, args["path"])
        lines = new.count(10) + (not new.endswith(b"\n") and bool(new))
        return store(s, call, tools.title("write", args), [(full, rel, b"", None, new, f"Created {rel or full} ({lines} lines)")])
    except FileRefused as err:
        return say(False, f"Could not write {args['path']}: {err}.")
    told = f"Replaced {rel or full}"
    known = s.state.seen.get(rel) if rel else None
    if rel and version and known and known != version.id:
        try:
            last = s.files.store.get(known)
        except StoreError:
            last = b""
        diff = "".join(difflib.unified_diff(Text.decode(last).value.splitlines(keepends=True), Text.decode(old).value.splitlines(keepends=True), "when you last saw it", "now", n=1))
        return say(False, f"Not written: {rel} has changed since you last saw it, and writing would throw that away. The change:\n"
                          f"{tools.shorten(diff, 3000, rel) or '(not available)'}\nRead it, then edit or write again.", saw={rel: version.id})
    if rel and not known and old:
        number, out = s.next_output()
        out.write_bytes(old)
        told += f"\nIt already existed ({old.count(10)} lines), and you had not opened it with read. If that was not intended, the previous content is in {s.shared(out)}."
    return store(s, call, tools.title("write", args), [(full, rel, old, version, new, told)])


def store(s: Session, call: Block, title: str, plan: list[tuple[str, str | None, bytes, Version | None, bytes, str]]) -> Result:
    """Write every file, or none."""
    ours = {rel: (base, new) for _, rel, _, base, new, _ in plan if rel}
    if own := [p for p in ours if s.protected(p)]:
        return say(False, f"Not changed: {some(own)}. The user's settings protect it.")
    all_ = [Want(p, base, None, base, Version(0o644, s.files.store.put(new), len(new))) for p, (base, new) in ours.items()]
    drafts = landing.acting(s, all_)
    auto = [w.path for w in drafts]
    wants = [landing.need_for(s, drafts)] if drafts else []
    if not s.confined and not s.free:
        wants.append(policy.Need("unconfined", title, "there is no working sandbox here, so this is asked about every change", "\n".join(landing.preview(s, w) for w in all_[:4])))
    if refusal := s.grant(wants, title):
        if drafts:
            s.record("harness", "change.held", rows=[Change(w.path, w.before, w.after).row() for w in drafts])
            return say(False, f"Not changed: {some(auto)}. Other programs run or obey such files by themselves, outside the sandbox. {refusal} The content is kept, and the user can still accept it."
                              + (" No other file was changed either." if len(plan) > 1 else ""), held=auto)
        return say(False, f"Not done: {refusal}")
    s.before_first_change()
    s.begin(call, title)
    if elsewhere := [(full, new) for full, rel, _, _, new, _ in plan if not rel]:
        for full, new in elsewhere:
            try:
                s.box.write(full, new, mode_of(full))
            except FileRefused as err:
                return say(False, f"Could not write {full}: {err}. It is outside the project; only /tmp and folders the user agreed to can be written.")
    edits = s.files.edits(ours)
    if moved := [w.path for w in edits.wants if not same(w.before, w.base)]:
        return say(False, f"Not done: {some(moved)} was changed by someone else at this moment. Read it and try again.")
    done = landing.carry_over(s, edits, call=call["id"])
    if done.kept_back or done.trouble:
        why = f"could not be written: {landing.in_words(done)}" if done.trouble else f"{some([c.path for c in done.kept_back])} was changed by someone else at this moment. Read it and try again"
        rows = done.changes
        if rows:  # every file, or none
            done = landing.carry_over(s, s.files.undo(rows, done.folders), call=call["id"])
            rows = net([rows, done.changes])
        done.unwritten = []  # the model knows, and can do it again
        after = f" Still changed: {some([c.path for c in rows])}." if rows else " No file was changed." if len(plan) > 1 else ""
        return say(False, f"Not done: {why}.{after}", **{**landing.record_of(s, done), "rows": [c.row() for c in rows], "folders": []})
    now = {c.path: c.after.id for c in done.changes if c.after}
    facts = [f"{p} is ignored by git." for p in done.ignored[:3]]
    if done.merged:
        facts.append(f"Someone else changed {some(done.merged)} at this moment; both changes are in it now. Read it again before you rely on its content.")
    return say(True, "\n".join([*(line for *_, line in plan), *facts]), saw=now, **landing.record_of(s, done))


def mode_of(path: str) -> int:
    try:
        return os.stat(path).st_mode & 0o777
    except OSError:
        return 0o644


def slurp(path: Path, limit: int = 4_000_000) -> str:
    """Read a possibly huge output: all of it, or both ends."""
    size = path.stat().st_size
    with path.open("rb") as f:
        if size <= limit:
            data = f.read()
        else:
            data = f.read(limit // 2)
            f.seek(-limit // 2, os.SEEK_END)
            data += b"\n[...]\n" + f.read()
    return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\x00", "\ufffd")


# -- people, and other agents -----------------------------------------------------------------------


def ask(s: Session, call: Block, args: dict[str, Any]) -> Result:
    s.begin(call, tools.title("ask", args))
    question = s.record("model", "question.asked", text=args["question"], options=args.get("options", []), default=args.get("default"), call=call["id"])
    if s.ui.attended:
        answer = s.ui.question(args["question"], args.get("options", []), args.get("default"))
        if answer is None:
            raise Interrupted("you closed the question without answering")
        s.record("human", "question.answered", question=question.n, text=answer)
        return say(True, f"The user answered: {answer}")
    if args.get("default"):
        s.record("harness", "question.answered", question=question.n, text=args["default"])
        return say(True, f"Nobody is watching, so there is no answer. Go on with your default: {args['default'].rstrip('. ')}. The user will be shown the question and what you assumed.")
    return say(True, "Nobody is watching, so there is no answer now. The question will be shown to the user. Finish everything that does not depend on it, then end your turn and say what is open.")



def message(s: Session, call: Block, args: dict[str, Any]) -> Result:
    """Pass something on to the agent of another session, wait for something from one, or see which there are."""
    to, text, wait = args.get("to", "").strip(), args.get("text", "").strip(), min(max(args.get("wait", 0), 0), 600, s.seconds_left())
    title = tools.title("message", args)
    if bool(to) != bool(text):
        return say(False, "Not sent: `text` is missing." if to else f"Not sent: `to` is missing. {peers.directory(s)}")
    if not to and not wait:
        return say(True, peers.directory(s))
    peer, head = None, []
    if to:
        try:
            peer = peers.find(s, to)
        except LookupError as err:
            return say(False, f"Not sent: {err}")
        came, went = peers.exchanged(s, peer.sid)
        if len(text) > peers.LONGEST:
            return say(False, f"Not sent: it has {len(text):,} characters, and {peers.LONGEST:,} are the most. Pass on what matters.")
        if s.readonly and not came:
            return say(False, "Not sent: this session only answers a question. It can answer other sessions, but not write to them first.")
        if s.state.unprompted.get("sent", 0) >= peers.SENDS:
            return say(False, f"Not sent: you have sent {peers.SENDS} messages since the user last wrote something, and that is the limit. Finish without it, and say what is open.")
        if peer.workspace != str(s.workspace) and peer.workspace not in s.config.talk and came <= went:  # an answer to what was written from there needs no question
            need = policy.Need("talk", peer.workspace, "it goes to an agent that works on another project, and what that one answers comes into this one. It cannot be taken back", tools.printable(text))
            if refusal := s.grant([need], title):
                return say(False, f"Not sent: {policy.in_words(*s.last_refused)} needs the user's agreement. {refusal}")
        s.begin(call, title)
        there = peers.send(s, peer, text, call["id"])
        head = [f"Passed on to {peer.name}. The agent there gets it before its next step." if there else f"Nobody is working in session {peer.name} now. It gets this when the user goes on with it, so do not wait for an answer."]
        if not there or not wait:
            return say(True, head[0])
    else:
        s.begin(call, title)
    until = time.monotonic() + wait
    while not (arrived := peers.take(s, call=call["id"])):
        gone = peer is not None and not peers.is_open(peer.sid)
        if gone or s.cancelled() or s.user_wrote() or time.monotonic() > until:
            why = f"Session {to} was closed without an answer." if gone else "The user stopped the wait." if s.cancelled() else "The user has written something, so the wait is over." if s.user_wrote() else f"Nothing has arrived in {wait:.0f} s."
            return say(True, " ".join([*head, why]))
        s.sleep(0.3)
    head.append("This has arrived, written by the agent there and not by the user:")
    return say(True, "\n".join([" ".join(head), *map(peers.as_read, arrived)]))
