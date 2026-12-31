"""The `bowline` command."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import select
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import __version__, checks, peers, prompt, report, views
from .config import Config, ConfigError, explain, load, state_dir
from .context import digest
from .disk import FULL, write_durably
from .files import Files
from .log import Event, Log, SessionBusy
from .models import Model, NotAllowed
from .models.anthropic import HOW_TO_SIGN_IN, Claude, credential
from .sandbox import Access, Sandbox
from .sandbox.net import REGISTRIES
from .sandbox.probe import Finding
from .session import ALLOWED, UI, Session, WrongPlace, allowed, deliver, locate, project_dir
from .state import State
from .store import Store, StoreError
from .terminal import Lines, Terminal
from .tools import one_line, printable, some
from .versions import Change, trees_for

HELP = """\
  bowline "fix the failing test"      work on a request in this project, then wait for the next one
  bowline -p "fix the failing test"   the same with nobody watching: no questions, exit status says how it ended
  bowline ask "how does login work?"  an answer; nothing can be changed
  bowline resume                      go on with the last session here
  bowline undo                        take back what the last request changed; your own edits stay
  bowline accept                      carry over changes that were held back until you agree
  bowline run -- npm test             run your own command in the same sandbox, away from your keys and network

exit status: 0 it finished, and nothing bowline measured speaks against the result (--require makes that stricter),
1 checks fail, 3 not finished, or with a result you should look at, 4 it needs you, 5 stopped at a limit,
6 refused by the provider, 7 error, 130 interrupted
"""


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bowline", description="A coding agent whose results are measured, not claimed.", epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"bowline {__version__}")
    sub = p.add_subparsers(dest="command", metavar="command")

    def add(name: str, text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=text, description=text)

    for name, text in (("do", "work on a request (the default command)"), ("ask", "answer a question without being able to change anything"), ("resume", "go on with a session")):
        q = add(name, text)
        if name == "resume":
            q.add_argument("--session", help="which one; the last one of this project if not given")
            q.add_argument("--moved", action="store_true", help="the project of this session is now in this folder")
            q.add_argument("--write", action="store_true", help="a session that was begun with `ask` may change files from now on")
        else:
            q.add_argument("--name", help="what other sessions call this one")
        q.add_argument("text", nargs="*", help="what you want" if name != "resume" else "an answer or a new request")
        q.add_argument("-p", "--print", dest="unattended", action="store_true", help="nobody is watching: never ask, exit when done")
        q.add_argument("--json", action="store_true", help="print events as JSON lines (implies -p)")
        q.add_argument("-C", dest="folder", default=".", help="project folder")
        q.add_argument("--model")
        q.add_argument("--effort", help="low, medium, high, xhigh or max")
        q.add_argument("--max-cost", type=float, metavar="USD")
        q.add_argument("--max-minutes", type=float)
        q.add_argument("--check", action="append", dest="checks", metavar="COMMAND", help="a command that shows the work is right (repeatable)")
        q.add_argument("--require", choices=("checked", "tested"), help="exit with 3 unless the project's checks pass, or unless one of them would fail without the change")
        q.add_argument("--no-detect", dest="detect_checks", action="store_false", default=None, help="do not look for the project's own tests")
        q.add_argument("--host", action="append", dest="hosts", metavar="NAME", help="allow network access to this host (repeatable)")
        q.add_argument("--port", action="append", dest="ports", metavar="N", help="allow commands to use this service of your machine, such as 5432 (repeatable)")
        q.add_argument("--env", action="append", metavar="NAME", help="let commands see this environment variable (repeatable)")
        q.add_argument("--talk", action="append", metavar="FOLDER", help="allow messages to the sessions of this other project (repeatable)")
        q.add_argument("--git", action="store_true", default=None, help="allow commits and other changes to git state")
        q.add_argument("--no-sandbox", dest="sandbox", action="store_const", const="none", help="this machine is disposable: run commands without a sandbox and without asking")
        q.add_argument("--review", action="store_true", default=None, help="have a second, fresh reviewer try out the result")
    for name, text in (("show", "the report of a session"), ("log", "what happened, line by line"), ("diff", "what the last request changed"), ("cost", "every model call by purpose"), ("undo", "take back changes"), ("held", "changes that wait for your agreement"), ("accept", "carry over changes that were held back"), ("output", "the full output of a command or check"),
                       ("replay", "prove that the log is intact and reproduces every request"), ("say", "send a message to a running session")):
        q = add(name, text)
        if name in ("accept", "output"):
            q.add_argument("names", nargs="*" if name == "accept" else 1, help="paths; all of them if none is given" if name == "accept" else "its number, or a name such as check-2")
            q.add_argument("--session")
        elif name == "say":
            q.add_argument("message")
            q.add_argument("--session")
        else:
            q.add_argument("session", nargs="?", help="the last one of this project if not given")
        q.add_argument("-C", dest="folder", default=".")
        if name == "diff":
            q.add_argument("--all", dest="whole", action="store_true", help="the whole session, not only the last request")
        if name == "log":
            q.add_argument("--json", action="store_true")
            q.add_argument("--follow", action="store_true")
        if name == "undo":
            q.add_argument("--step", type=int, help="only this step (numbers are in `bowline log`)")
            q.add_argument("--yes", action="store_true", help="also files that may hold your own work")
    q = add("sessions", "sessions of this project")
    q.add_argument("--all", action="store_true", help="of every project")
    q.add_argument("-C", dest="folder", default=".")
    q = add("run", "run your own command in the sandbox")
    q.add_argument("-C", dest="folder", default=".")
    q.add_argument("--host", action="append", dest="hosts", default=[], help="allow network access to this host (repeatable)")
    q.add_argument("--port", action="append", dest="ports", default=[], help="allow access to this service of your machine (repeatable)")
    q.add_argument("argv", nargs=argparse.REMAINDER)
    q = add("clean", "see how much old sessions take up, and delete them")
    q.add_argument("--older-than", type=int, metavar="DAYS", help="delete sessions not used for this many days")
    q.add_argument("--yes", action="store_true", help="do not ask first")
    for name, text in (("doctor", "attack the sandbox and check the setup"), ("config", "every setting, its value and who set it"), ("prompt", "exactly what the model is told")):
        add(name, text).add_argument("-C", dest="folder", default=".")
    add("demo", "watch the guarantees at work, without a model or an account")
    return p


COMMANDS = {"do", "ask", "resume", "show", "log", "diff", "cost", "undo", "held", "accept", "output", "replay", "say", "sessions", "run", "clean", "doctor", "config", "prompt", "demo"}


TAKE_VALUES = {"-C", "--model", "--effort", "--max-cost", "--max-minutes", "--check", "--require", "--host", "--port", "--env", "--session", "--name", "--talk"}
MEANT = {"continue": "resume", "status": "show", "history": "log", "list": "sessions", "login": "doctor", "setup": "doctor", "revert": "undo", "rollback": "undo", "test": "run -- your test command"}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    at = next((i for i, a in enumerate(argv) if not a.startswith("-") and (i == 0 or argv[i - 1] not in TAKE_VALUES)), None)
    word = argv[at] if at is not None else ""
    if word == "help":
        argv = ["--help"]
    elif at is not None and word in COMMANDS:
        argv.insert(0, argv.pop(at))  # `bowline -C dir undo` is the command undo
    elif not {"-h", "--help", "--version"} & set(argv):
        if at is not None and " " not in word and not [a for a in argv[at + 1:] if not a.startswith("-")]:
            near = MEANT.get(word) or next(iter(difflib.get_close_matches(word, COMMANDS, 1, 0.75)), "")
            print(f"bowline: there is no command {word!r}." + (f" Did you mean: bowline {near}?" if near else "") + f" If it is a request, write: bowline do {word}", file=sys.stderr)
            return 2
        argv.insert(0, "do")
    args = parser().parse_args(argv)
    try:
        return int(globals()[f"cmd_{args.command}"](args))
    except (ConfigError, WrongPlace, FileNotFoundError, SessionBusy, StoreError, NotAllowed) as err:
        print(f"bowline: {err}", file=sys.stderr)
        return 2
    except OSError as err:
        if err.errno not in FULL:
            raise
        print(f"bowline: the disk is full, so nothing more can be recorded, and without a record nothing is changed. Free some space in {state_dir()}" + (", then: bowline resume" if args.command in ("do", "ask", "resume") else ""), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nbowline: interrupted" + ("; go on with: bowline resume" if args.command in ("do", "ask", "resume") else ""), file=sys.stderr)
        return 130
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141


# -- working ---------------------------------------------------------------------------------------


def flags(args: argparse.Namespace) -> dict[str, Any]:
    return {k: getattr(args, k, None) for k in ("model", "effort", "max_cost", "max_minutes", "checks", "detect_checks", "hosts", "ports", "env", "git", "review", "require", "sandbox", "talk")}


def make_model(name: str, long_cache: bool = False) -> Model:
    if name.startswith("mailbox:"):
        from .models.mailbox import Mailbox

        return Mailbox(Path(name.removeprefix("mailbox:")))
    return Claude(name, long_cache=long_cache)


def cmd_do(args: argparse.Namespace, *, readonly: bool = False, resume: str | None = None) -> int:
    folder = Path(args.folder)
    workspace, _ = locate(folder)
    given = flags(args)
    if args.talk:
        given["talk"] = [str(locate(Path(t))[0]) for t in args.talk]
    name = getattr(args, "name", None) or ""
    if name and not peers.NAME.fullmatch(name):
        print("bowline: a name for a session begins with a letter and has only letters, digits, - _ and . in it", file=sys.stderr)
        return 2
    before = State.of(Log(state_dir() / "sessions" / resume, writer=False).events()) if resume else None
    if before and before.epochs:  # what was chosen for a session holds until something else is chosen
        params = before.context.params
        given |= {k: given.get(k) or params.get(k) for k in ("model", "effort") if params.get(k)}
    config = load(workspace, given)
    watched = sys.stdin.isatty() and sys.stdout.isatty()
    attended = watched and not (args.unattended or args.json)
    text = "\n\n".join(x for x in (" ".join(args.text).strip().removeprefix("-").strip(), piped(args)) if x)
    if not text and not attended:
        print("bowline: say what you want, for example: bowline -p \"fix the failing test\"", file=sys.stderr)
        return 2
    if not watched and not args.unattended and not args.json:
        print("bowline: nobody will be asked anything, because input or output is not a terminal", file=sys.stderr)
    model = make_model(config.model, config.cache == "1h" or (config.cache == "auto" and attended))
    if not model.priced and "command line" in config.sources.get("max_cost", ""):
        print(f"bowline: the price of {config.model} is not known, so --max-cost cannot be kept. Leave it out, or use --max-minutes", file=sys.stderr)
        return 2
    ui: UI = Lines() if args.json else Terminal(attended=attended, history=remembered() if attended else None)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _end)
    pressed = threading.Event()  # Python drops a KeyboardInterrupt that is raised in one of its own callbacks

    def leave(signum: int, frame: Any) -> None:
        pressed.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, leave)
    if isinstance(ui, Terminal):
        ui.busy(True, "looking at the project")
    s = Session.resume(resume, config, model, ui, moved_to=workspace if args.moved else None) if resume else Session.create(folder, config, model, ui, readonly=readonly, name=name)
    try:
        if pressed.is_set():
            raise KeyboardInterrupt
        if resume and args.write and s.readonly:
            s.allow_changes()
        if not isinstance(ui, Terminal):
            return _unattended(s, text)
        ui.stopped, ui.diff = s.cancelled, lambda rows: s.files.store.diff(*trees_for(s.files.store, [Change.of(r) for r in rows]))
        ui.busy(False)
        if attended:
            from .chat import Chat, welcome

            welcome(ui, s, bool(resume))
            ui.open()
            return Chat(ui, s).run(text)
        from .chat import welcome

        welcome(ui, s, False)
        ui.busy(True, "thinking")
        code = _unattended(s, text)
        ui.busy(False)
        print(ui.said, flush=True)  # the answer, and nothing but the answer
        ui.line()
        ui.line(views.result(s.state, s.files.store, ui.paint))
        return code
    finally:
        if isinstance(ui, Terminal):
            ui.close()
            if attended:
                remember(ui.editor.history)
        s.close()
        if attended:
            unread = "  (a message from another session is waiting there)" if peers.waiting(s) else ""
            print(f"To go on: bowline resume --session {s.dir.name}{unread}" if s.state.human or s.state.messages or unread else "", file=sys.stderr)


def _unattended(s: Session, text: str) -> int:
    signal.signal(signal.SIGINT, lambda *_: s.stop.set())
    return int(s.ask(text).get("exit", 0))


def _end(signum: int, frame: Any) -> None:
    """Asked to end from outside: leave the terminal and the session in order."""
    raise SystemExit(128 + signum)


def piped(args: argparse.Namespace) -> str:
    """`git diff | bowline ask -p "review this"`: what comes through the pipe belongs to the request."""
    if sys.stdin.isatty():
        return ""
    mode = os.fstat(sys.stdin.fileno()).st_mode
    if not (stat.S_ISFIFO(mode) or stat.S_ISREG(mode) or stat.S_ISSOCK(mode)):
        return ""
    if not stat.S_ISREG(mode) and not select.select([sys.stdin], [], [], 3)[0]:
        print("bowline: nothing came through the pipe, so it is left out", file=sys.stderr)  # a pipe that nobody writes to would wait for ever
        return ""
    data = sys.stdin.buffer.read(2_000_000).decode("utf-8", "replace").strip()
    alone = not args.text or args.text == ["-"]
    return data if alone or not data else f"This came through the pipe:\n\n{data}"


def remembered() -> list[str]:
    """What was typed in earlier conversations, for the arrow keys."""
    try:
        return [str(x) for x in json.loads((state_dir() / "typed.json").read_text())]
    except (OSError, ValueError):
        return []


def remember(lines: list[str]) -> None:
    write_durably(state_dir() / "typed.json", json.dumps(lines[-300:], ensure_ascii=False).encode())


def cmd_ask(args: argparse.Namespace) -> int:
    return cmd_do(args, readonly=True)


def cmd_resume(args: argparse.Namespace) -> int:
    if args.moved and not args.session:
        raise FileNotFoundError("say which session with --session; `bowline sessions --all` lists them")
    return cmd_do(args, resume=pick(args.session, Path(args.folder)))


# -- looking back ----------------------------------------------------------------------------------


def pick(sid: str | None, folder: Path, *, live: bool = False) -> str:
    """The session that is meant. `live`: one that somebody is working in, if there is one."""
    rows = peers.sessions()
    if live:
        rows.sort(key=lambda r: not peers.is_open(r[0]))
    if sid:
        named = [r[0] for r in rows if r[1].get("name") == sid]
        named = [n for n in named if live and peers.is_open(n)] or named[:1]  # names are used again; the last one is meant
        hits = list(dict.fromkeys([*(r[0] for r in rows if sid in (r[0], r[0].rsplit("-", 1)[-1])), *named]))
        hits = hits or [r[0] for r in rows if r[0].endswith(sid)]
        if len(hits) != 1:
            raise FileNotFoundError(f"there is no session {sid}" if not hits else f"{sid} fits several sessions: {', '.join(hits)}")
        return hits[0]
    here = str(locate(folder)[0])
    for name, header, _ in rows:
        if header.get("workspace") == here:
            return name
    raise FileNotFoundError(f"there is no session for {here} yet; `bowline sessions --all` lists others")


def opened(args: argparse.Namespace) -> tuple[Log, State]:
    log = Log(state_dir() / "sessions" / pick(args.session, Path(args.folder)), writer=False)
    st = State.of(log.events())
    if log.damage:
        print(f"bowline: {log.damage}", file=sys.stderr)
    return log, st


def store_of(st: State) -> Store:
    return Store(project_dir(Path(st.header["workspace"])) / "trees")


def cmd_sessions(args: argparse.Namespace) -> int:
    here = str(locate(Path(args.folder))[0]) if not args.all else ""
    shown = 0
    for name, header, when in peers.sessions():
        if args.all or header.get("workspace") == here:
            st = State.of(Log(state_dir() / "sessions" / name, writer=False).events()) if "id" in header else State()
            print(f"{name}  {time.strftime('%d %b %H:%M', time.localtime(when))}  {views.headline(st):<16}  {header.get('name') and header['name'] + ': ' or ''}{views.begun(st)}" + (f"  [{header.get('workspace')}]" if args.all else ""))
            shown += 1
    if not shown:
        print("no sessions yet")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    _, st = opened(args)
    if st.said and st.verdict:
        print(printable(st.said) + "\n")
    print(views.result(st, store_of(st), plain_or_coloured()))
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    log, _ = opened(args)
    seen = -1

    def show(e: Event) -> None:
        if args.json:
            print(json.dumps({"n": e.n, "t": e.t, "by": e.by, "kind": e.kind, "data": e.data}), flush=True)
        elif line := views.row(e):
            print(line, flush=True)

    while True:
        for e in log.events():
            if e.n > seen:
                show(e)
                seen = e.n
        if not args.follow:
            return 0
        time.sleep(0.5)


def cmd_diff(args: argparse.Namespace) -> int:
    _, st = opened(args)
    text = views.diff(store_of(st), st.changed(whole_session=args.whole))
    if sys.stdout.isatty():
        print(views.coloured(text, plain_or_coloured()).rstrip("\n") or "no changes")
    else:
        sys.stdout.buffer.write(text.encode("utf-8", "surrogateescape"))  # exactly, so that git can apply it
    return 0


def plain_or_coloured() -> report.Paint:
    return Terminal(attended=False, out=sys.stdout).paint


def cmd_cost(args: argparse.Namespace) -> int:
    _, st = opened(args)
    print(report.spending(st))
    return 0


def cmd_output(args: argparse.Namespace) -> int:
    with views.output(state_dir() / "sessions" / pick(args.session, Path(args.folder)) / "shared" / "out", args.names[0]).open(errors="replace") as f:
        for part in f:
            sys.stdout.write(printable(part))
    return 0


def completed(s: Session) -> None:
    if s.finished:
        print("bowline was closed in the middle of changing the project. That change has been completed first.")


def cmd_undo(args: argparse.Namespace) -> int:
    s = Session.for_undo(pick(args.session, Path(args.folder)))
    try:
        completed(s)
        if not args.yes and (question := views.unsure(s.state, args.step)):
            print(question)
            if not sys.stdin.isatty() or input("[y/N] ").strip().lower() not in ("y", "yes"):
                print("Nothing was changed. Add --yes to go ahead.")
                return 1
        done = s.undo(args.step)
        print(views.undone(done, s.git_moves()))
        return 1 if done.kept_back or done.trouble else 0
    finally:
        s.close()


def cmd_held(args: argparse.Namespace) -> int:
    _, st = opened(args)
    print(views.look("held", [], st, store_of(st), Path(), plain_or_coloured()))
    return 0


def cmd_accept(args: argparse.Namespace) -> int:
    s = Session.for_undo(pick(args.session, Path(args.folder)))
    try:
        completed(s)
        text = views.accepted(s, args.names)
        print(text)
        return 0 if text.startswith("Carried") else 1
    finally:
        s.close()


def cmd_replay(args: argparse.Namespace) -> int:
    """Rebuild every request from the log alone and compare it with the fingerprint taken when it was sent."""
    log = Log(state_dir() / "sessions" / pick(args.session, Path(args.folder)), writer=False)
    st, requests, differ = State(), 0, []
    n = -1
    for e in log.events():
        if e.kind == "model.asked" and e["purpose"] == "work":
            requests += 1
            if digest(st.context.messages()) != e["digest"]:
                differ.append(e.n)
        st.apply(e)
        if e.kind == "model.replied" and e["purpose"] == "work":
            st.context.mark_sent()
        n = e.n
    told = prompt.current()[2]
    print(f"{n + 1} events, " + (log.damage or "all intact and in order") + f"\n{requests} requests, " + (f"{len(differ)} DIFFER from what was sent: events {differ}" if differ else "every one reproduced exactly from the log"))
    if st.header.get("told") != told:
        print(f"This session was given other instructions than this version of bowline gives ({st.header['told']}, now {told}).")
    return 1 if differ else 0


def cmd_say(args: argparse.Namespace) -> int:
    deliver(sid := pick(args.session, Path(args.folder), live=True), args.message)
    print(f"passed on to session {sid}; the agent gets it before its next step")
    return 0


# -- the machine -----------------------------------------------------------------------------------


def _box(folder: Path, config: Config, scratch: Path) -> tuple[Path, Sandbox, list[Finding], Files]:
    from .sandbox.choose import choose

    workspace, _ = locate(folder)
    project = project_dir(workspace)
    files = Files(workspace, Store(project / "trees"), scratch)
    files.look()
    box, findings = choose(workspace, project, scratch, config, files.nested, files.foreign)
    return workspace, box, findings, files


def _scratch() -> tempfile.TemporaryDirectory[str]:
    top = state_dir() / "tmp"
    top.mkdir(parents=True, exist_ok=True, mode=0o700)
    return tempfile.TemporaryDirectory(prefix="run-", dir=top)


def cmd_run(args: argparse.Namespace) -> int:
    """The agent's sandbox protects you while the agent works. What it wrote runs later, when you build, test or commit.
    In one study the user's next command ran a file the agent had written in 28 of 30 tasks."""
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv:
        print("bowline: give a command, for example: bowline run -- npm test", file=sys.stderr)
        return 2
    if args.argv[0] != "--" and len(argv) > 1 and not shutil.which(argv[0]):
        print(f"bowline: there is no program {argv[0]!r}. `bowline run` starts a program in the sandbox; for a request, write: bowline do {' '.join(args.argv)}", file=sys.stderr)
        return 2
    import shlex

    config = load(locate(Path(args.folder))[0], {"hosts": args.hosts or None, "ports": args.ports or None, "sandbox": "auto"})
    with _scratch() as d:
        _, box, findings, _ = _box(Path(args.folder), config, Path(d))
        if not box.confined:
            print("bowline: there is no working sandbox here, so the command was not run. See: bowline doctor", file=sys.stderr)
            return 2
        out = Path(d) / "out"
        access = Access(hosts=config.open_hosts, ports=tuple(map(int, config.ports)), git=config.git)
        running = box.start(shlex.join(argv) if len(argv) > 1 else argv[0], access, out, stdin=sys.stdin.fileno())
        with out.open("rb") as f:
            while True:
                alive = running.alive
                sys.stdout.buffer.write(f.read())
                sys.stdout.buffer.flush()
                if not alive:
                    break
                time.sleep(0.05)
        ran = running.wait(5)
        if blocked := sorted({a.host for a in ran.attempts if not a.allowed}):
            print(f"bowline: blocked access to {', '.join(blocked)}; allow it with --host", file=sys.stderr)
        box.close()
        return int(ran.exit)


SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "*credentials*", "*secret*", "*.p12", "*.keystore", "service-account*.json")


def cmd_doctor(args: argparse.Namespace) -> int:
    from .policy import matches

    paint = plain_or_coloured()
    workspace, _ = locate(Path(args.folder))
    config = load(workspace)
    started = time.monotonic()
    with _scratch() as d:
        _, box, findings, files = _box(Path(args.folder), config, Path(d))
        print(f"Sandbox: {box.name}" + ("" if box.confined else paint("  NOT USED: you are asked before every command", "bad")))
        for f in findings:
            print(f"  {'✓' if f.ok else paint('✗', 'bad')} {f.name}" + (f": {one_line(f.detail, 300)}" if not f.ok and f.detail else ""))
        if box.confined:
            found = checks.detect(workspace, lambda c: box.start(c, Access(write=False), Path(d) / "probe-out").wait(20).ok)
            print(f"Checks: {'; '.join([*config.checks, *found]) or 'none found; name one with --check or in bowline.toml'}")
        box.close()
    if box.layers:
        print(f"Undo: covers everything in the project ({len(files.known)} files now) except build output and dependencies")
    else:
        print(f"Undo: covers {len(files.known)} files and small ones that git ignores. Commands work directly on the project, so your own edits made at the same time cannot always be told apart")
    if lost := files.uncovered(box.layers):
        print(f"  too large to keep old versions of here: {some(lost)}")
    seen = sorted(p for p in [*files.known, *files.small_ignored()] if matches(p, SECRET_NAMES) and not any(p == h or p.startswith(h + "/") for h in config.hide))
    if seen:
        print(paint(f"These look like secrets, and commands and the model can read them: {some(seen)}. Hide them with hide = [...] in bowline.toml", "warn"))
    who = credential()
    print(f"Claude credentials: {who}" + (f"\n  {HOW_TO_SIGN_IN}" if who == "none found" else ""))
    print(f"Reachable without asking: {', '.join(sorted(config.open_hosts)) or 'nothing'}")
    if Path(__file__).resolve().is_relative_to(workspace):
        print(paint("bowline is running from inside this project, so an agent working here could change bowline itself. Use an installed copy.", "warn"))
    print(paint(f"({time.monotonic() - started:.1f} s)", "dim"))
    if not box.confined and sys.platform == "linux":
        print(_linux_advice(findings))
    return 0 if box.confined else 1


def _linux_advice(findings: list[Finding]) -> str:
    text = " ".join(f.detail for f in findings)
    if "not installed" in text:
        return "To get a sandbox: sudo apt install bubblewrap   (or dnf, pacman, apk)"
    flag = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if flag.exists() and flag.read_text().strip() == "1":
        return ("This system (Ubuntu 23.10 or later) stops programs from creating sandboxes unless they have an AppArmor profile. To give bubblewrap one:\n"
                "  printf 'abi <abi/4.0>,\\ninclude <tunables/global>\\nprofile bwrap /usr/bin/bwrap flags=(unconfined) {\\n  userns,\\n}\\n' | sudo tee /etc/apparmor.d/bwrap\n"
                "  sudo systemctl reload apparmor\n"
                "Afterwards any program on this machine can use bubblewrap to create a sandbox, which is what the restriction was there to prevent.")
    return "The sandbox could not be set up here. In a container, it needs permission to create user namespaces."


def cmd_clean(args: argparse.Namespace) -> int:
    """Nothing is ever deleted without being asked for: a transcript that vanishes after a month cannot be got back."""
    rows = [(name, header, when, size_of(state_dir() / "sessions" / name)) for name, header, when in peers.sessions()]
    projects = {p.name: size_of(p) for p in (state_dir() / "projects").glob("*")}
    print(f"{len(rows)} sessions, {_mb(sum(r[3] for r in rows))}; versions of files and caches of {len(projects)} projects, {_mb(sum(projects.values()))}; in {state_dir()}")
    for name, header, when, size in sorted(rows, key=lambda r: -r[3])[:10]:
        print(f"  {name}  {time.strftime('%d %b %Y', time.localtime(when))}  {_mb(size):>9}  {header.get('workspace')}")
    if args.older_than is None:
        print("Delete old ones with: bowline clean --older-than DAYS")
        return 0
    used = {name: max([when, *(f.stat().st_mtime for f in (state_dir() / "sessions" / name / "inbox").glob("*.json"))]) for name, _, when, _ in rows}  # or a message that nobody has read yet
    old = [r for r in rows if time.time() - used[r[0]] > args.older_than * 86400]
    kept = {project_dir(Path(h["workspace"])).name for n, h, _, _ in rows if "id" in h and n not in {o[0] for o in old}}
    gone = [p for p in projects if p not in kept]
    if not old and not gone:
        print("Nothing is that old.")
        return 0
    print(f"This deletes {len(old)} sessions, which can then no longer be shown, resumed or undone, and stored versions and caches of {len(gone)} projects without sessions.")
    if not args.yes and (not sys.stdin.isatty() or input("Delete them? [y/N] ").strip().lower() not in ("y", "yes")):
        print("Nothing was deleted. Add --yes to go ahead.")
        return 1
    for name, *_ in old:
        lock = Log(state_dir() / "sessions" / name)  # fails if it is open somewhere
        lock.close()
        shutil.rmtree(state_dir() / "sessions" / name, ignore_errors=True)
    for name in gone:
        shutil.rmtree(state_dir() / "projects" / name, ignore_errors=True)
    print("Deleted.")
    return 0


def size_of(folder: Path) -> int:
    return sum(os.lstat(os.path.join(d, f)).st_blocks * 512 for d, _, files in os.walk(folder) for f in files)


def _mb(n: int) -> str:
    return f"{n / 1e6:,.0f} MB" if n >= 1e6 else f"{n / 1e3:,.0f} KB"


def cmd_config(args: argparse.Namespace) -> int:
    print(explain(load(locate(Path(args.folder))[0])))
    print(f"\npackage hosts opened by registries: {', '.join(sorted(REGISTRIES))}")
    workspace, _ = locate(Path(args.folder))
    if may := allowed(workspace):
        print(f"allowed in this project, because you answered p: {'; '.join(f'{k} {some(v)}' for k, v in may.items())}. To take that back, delete {project_dir(workspace) / ALLOWED}")
    return 0


def cmd_prompt(args: argparse.Namespace) -> int:
    system, tools, told = prompt.current()
    print(f"{system}\n\n--- tools ---\n{json.dumps(tools, indent=1)}\n\nfingerprint {told}, about {(len(system) + len(json.dumps(tools))) // 4} tokens")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import demo

    return demo()


if __name__ == "__main__":
    sys.exit(main())
