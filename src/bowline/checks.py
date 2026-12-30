"""How we know the work is right: which commands show it, what a run of one means, and what it proves.

A green run proves less than it seems to. In one study an agent's own green run barely moved the odds that hidden tests would
pass (8.3% failures after a green run, 8.6% overall). So a result says what was measured and no more. Three questions:

* Do the checks pass on the files the user has now?
* If not, do they without the agent's changes? Everything else stays as it is, so what somebody else did in the meantime is
  neither held against the agent nor put to its credit.
* If so, does a test fail without the change? And do the tests as they were pass too? An agent that may edit `package.json`
  can turn the test script into `exit 0`, and one that may edit tests can empty the failing one.

A test passes if it was seen to pass. "Not among the failures" is not enough, and "failed then and fails now" is only the
same failure if it is the same tests.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import tomllib
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sandbox import Ran
from .tally import ANSI, Tally, junit, tally
from .tools import one_line, some

# -- what a file is to the checks ------------------------------------------------------------------------

TEST = re.compile(r"(?i:(^|/)(tests?|__tests__|testdata|fixtures|__snapshots__|__mocks__|golden|cypress|e2e)/|(^|/)(test_[^/]*|tests?|conftest|setuptests)\.[^/.]+$"
                  r"|[._-](tests?|spec|cy)\.[^/]+$|(^|/)spec/(.*/)?([^/]*_helper|(support|shared|factories)/.*)\.rb$|(^|/)t/[^/]+\.t$|\.(feature|snap|bats)$)"
                  r"|(Test|Tests|TestCase|IT|Spec)\.(java|kt|cs|scala|groovy|swift|php)$")
STEERS = re.compile(r"(^|/)(conftest\.py|(tests?|spec)/([^/]+/)*__init__\.py|(spec|rails|test)_helper\.rb|(?i:setuptests)\.[jt]sx?|__mocks__/.*|pytest\.ini|tox\.ini|setup\.cfg|noxfile\.py|\.?(jest|vitest|vite|karma|ava|playwright|cypress|babel|swc|mocha)\.?(config|conf|rc)?(\.[a-z.]+)?"
                    r"|[Mm]akefile|GNUmakefile|[^/]*\.mk|build\.rs|\.cargo/config(\.toml)?|\.rspec|phpunit\.xml(\.dist)?|justfile|Taskfile\.ya?ml|\.npmrc|\.yarnrc[^/]*|\.pnpmfile\.cjs"
                    r"|\.mvn/.*|Rakefile|bunfig\.toml|go\.work|(_?pytest|unittest|nose2?|jest|mocha|vitest)\.(py|js|cjs|mjs))$")
SCRIPT = re.compile(r"(?i:test|check|spec|verify|lint|(^|/)ci\b)|\.(sh|bash)$")


def is_test(path: str) -> bool:
    return TEST.search(path) is not None


def role(path: str, before: bytes | None, after: bytes | None, called: Collection[str] = ()) -> str:
    """What a changed file is to the checks: "test" if it holds tests or their data, "steers" if it decides which of them run and
    how, "both" if tests were changed in a file that is also code, and "" for code."""
    if STEERS.search(path):
        return "steers"
    if is_test(path) or path in called:
        return "test"
    if _settings(path, before) != _settings(path, after):
        return "steers"
    return "both" if path.endswith(".rs") and before and _inner_tests(before) - _inner_tests(after or b"") else ""


def _settings(path: str, data: bytes | None) -> object:
    """The part of a manifest that has to do with tests. The rest, such as a new dependency, belongs to the code."""
    name = path.rsplit("/", 1)[-1]
    text = (data or b"").decode("utf-8", "replace")
    if name == "package.json":
        return _part(text, json.loads, "scripts", "jest", "vitest", "mocha", "ava", "tap", "c8", "nyc")
    if name == "pyproject.toml":
        tool = _part(text, tomllib.loads, "tool").get("tool") or {}
        return tool.get("pytest"), tool.get("tox"), tool.get("poe"), tool.get("hatch")
    if name == "Cargo.toml":
        return _part(text, tomllib.loads, "test", "lib", "profile", "workspace", "bench")
    if name == "composer.json":
        return _part(text, json.loads, "scripts", "autoload-dev")
    if name in ("deno.json", "deno.jsonc"):
        return _part(text, json.loads, "tasks", "test")
    if re.fullmatch(r"tsconfig.*\.json", name):
        return re.findall(r'"(?:include|exclude|files)"\s*:\s*\[[^\]]*\]', text)
    if name in ("build.gradle", "build.gradle.kts"):
        return [line.strip() for line in text.split("\n") if re.search(r"(?i)test|enabled|exclude|ignoreFailures", line) and not re.search(r"testImplementation|testRuntime|testCompile", line)]
    if name == "pom.xml":
        return re.findall(r"(?s)<(?:skipTests?|maven\.test\.[\w.]+|testFailureIgnore|excludes?|includes?|testSourceDirectory)>.*?</", text)
    return None


def _part(text: str, load: Callable[[str], Any], *keys: str) -> dict[str, Any]:
    try:
        whole = load(text or "{}") if load is json.loads else load(text)
        return {k: whole.get(k) for k in keys}
    except (ValueError, AttributeError, TypeError):
        return {"unreadable": text}


def _inner_tests(data: bytes) -> set[str]:
    """The lines of the tests in a Rust source file."""
    out, depth, inside = set(), 0, False
    for raw in data.decode("utf-8", "replace").split("\n"):
        line = raw.strip()
        inside = inside or bool(re.match(r"#\[(cfg\(.*\btest\b|.*\btest\b)", line))
        if inside:
            out.add(line)
            depth += line.count("{") - line.count("}")
            inside = not (depth <= 0 and line.endswith("}"))
            depth = max(depth, 0) if inside else 0
    return out - {"", "{", "}"}


def called(command: str, read: Callable[[str], str]) -> set[str]:
    """Scripts of the project behind a check: what it, `npm test` or `make test` starts, if it looks like a test or is a shell
    script. Other programs are the thing under test."""
    out: set[str] = set()
    folder = m.group(1).strip("'\"") + "/" if (m := re.match(r"cd ([^&;|]+) && ", command)) else ""
    todo = [(command, 0)]
    while todo:
        text, depth = todo.pop()
        if re.search(r"\b(npm|pnpm|yarn|bun)\b", text):
            scripts = _part(read(f"{folder}package.json"), json.loads, "scripts").get("scripts") or {}
            wanted = {w for w in re.findall(r"[\w:-]+", text) if w in scripts}
            todo += [(str(scripts[n]), depth + 1) for w in wanted for n in (f"pre{w}", w, f"post{w}") if n in scripts] if depth < 3 else []
        if re.search(r"\bmake\b", text) and depth < 3:
            for target in re.findall(r"[\w.-]+", text.split("make", 1)[1]):
                if rule := re.search(rf"(?m)^{re.escape(target)}[ \t]*:([^\n]*)\n((?:\t[^\n]*\n?)*)", read(f"{folder}Makefile") + "\n"):
                    todo.append((rule.group(2), depth + 1))
        for word in re.findall(r"[^\s'\"=;|&()<>]+", text):
            path = folder + word.removeprefix("./")
            if path not in out and SCRIPT.search(word) and (body := read(path)):
                out.add(path)
                if depth < 3 and body.count("\n") < 2000 and (word.endswith((".sh", ".bash")) or re.match(r"#!.*sh\b", body)):
                    todo.append((body, depth + 1))
    return out


# -- finding the project's own checks --------------------------------------------------------------------

MANIFESTS = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "Makefile")


def detect(root: Path, works: Callable[[str], bool], folder: str = "") -> dict[str, str]:
    """The test command of a folder of the project. `works` tries a cheap command, so we never promise a check that cannot
    start."""
    at, found, go = root / folder, [], f"cd {shlex.quote(folder)} && " if folder else ""

    def text(name: str) -> str:
        p = at / name
        return p.read_text(errors="replace") if p.is_file() and not p.is_symlink() and p.stat().st_size < 1_000_000 else ""

    if any(k in text(f) for f, k in (("pyproject.toml", "[tool.pytest"), ("pytest.ini", "[pytest]"), ("setup.cfg", "[tool:pytest]"), ("tox.ini", "[pytest]"))) \
            or next(at.glob("tests/**/test_*.py"), None) or next(at.glob("test_*.py"), None) or next(at.glob("tests/**/*_test.py"), None):
        up = "../" * len(Path(folder).parts)
        for python in dict.fromkeys((".venv/bin/python", "venv/bin/python", f"{up}.venv/bin/python", f"{up}venv/bin/python", "python3", "python")):
            if (python.startswith("p") or (at / python).exists()) and works(f"{go}{python} -c 'import pytest'"):
                found.append(f"{python} -m pytest")
                break
    if raw := text("package.json"):
        script = (_part(raw, json.loads, "scripts").get("scripts") or {}).get("test", "")
        if script and "no test specified" not in script:
            tool = next((t for f, t in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun")) if (at / f).exists() or (root / f).exists()), "npm")
            if works(f"command -v {tool}"):
                found.append(f"CI=1 {tool} run test" if tool == "bun" else f"CI=1 {tool} test")
    if (at / "Cargo.toml").is_file() and works("command -v cargo"):
        found.append("cargo test --workspace --no-fail-fast")
    if (at / "go.mod").is_file() and works("command -v go"):
        found.append("go test ./...")
    if not found and re.search(r"^test:", text("Makefile"), re.M) and works("command -v make"):
        found.append("make test")
    return dict.fromkeys((go + f for f in found[:3]), "project")


def folders(root: Path, paths: Iterable[str], have: Iterable[str]) -> list[str]:
    """Parts of the project with checks of their own that these files belong to and that the checks we `have` do not reach."""
    out: dict[str, None] = {}
    have = list(have)
    for path in paths:
        folder = path.rpartition("/")[0]
        while folder and not any((root / folder / m).is_file() for m in MANIFESTS):
            folder = folder.rpartition("/")[0]
        at = root / folder
        if not folder or (any("cargo test --workspace" in c and not c.startswith("cd ") for c in have) and (at / "Cargo.toml").is_file() and not (at / "Cargo.lock").exists()):
            continue
        whole = any(c.endswith("-m pytest") and not c.startswith("cd ") for c in have) and "testpaths" not in "".join(_read(root / f) for f in MANIFESTS[:4])
        if not (whole and not any((at / m).is_file() for m in ("package.json", "Cargo.toml", "go.mod", "Makefile"))):
            out[folder] = None
    return list(out)


def _read(p: Path) -> str:
    return p.read_text(errors="replace") if p.is_file() else ""


FILTER = re.compile(r"\s*\|\s*(?:tail|head|grep|egrep|fgrep|cat|tee|sed|awk|cut|sort|uniq|wc|less)\b[^|;&<>\n]*$")


def bare(command: str) -> str:
    """Without the filters at its end, which hide the exit status and most of the output."""
    command = command.strip()
    while (shorter := FILTER.sub("", command)) != command:
        command = shorter
    return command


HEREDOC = re.compile(r"(?<!<)<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([\w.-]+))")


def one_status(command: str) -> bool:
    """Does the exit status say whether all of it worked? Not if something else runs after a failure, unless the script stops
    at the first one."""
    try:
        parts = _commands(command)
        strict = parts[0].split()[:1] == ["set"] and re.fullmatch(r"set(\s+-\w+(\s+pipefail)?)+", parts[0]) and "e" in parts[0].replace("pipefail", "").replace("set", "")
        tokens = [list(_lexer(p)) for p in parts]
    except ValueError:
        return False
    if any({"&", "||", "|&"} & set(t) for t in tokens):
        return False
    # `set -e` does not see a failure before `&&` or in a condition
    return len(parts) == 1 or (bool(strict) and not any({"&&", "if", "while", "until", "!", "trap", "set"} & set(t) for t in tokens[1:]))


def _lexer(text: str) -> shlex.shlex:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return lexer


def _commands(script: str) -> list[str]:
    """Split at line breaks and semicolons that end a command: not in quotes, and not in the text of a here-document."""
    out, text, at, quote = [], "", 0, ""
    waiting: list[tuple[str, bool]] = []
    script = script.strip()
    while at < len(script):
        c = script[at]
        if c == "\\" and quote != "'":
            text += "" if script[at + 1: at + 2] == "\n" else script[at: at + 2]
            at += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (not text or text[-1].isspace()):
            at = script.find("\n", at) if "\n" in script[at:] else len(script)
            continue
        elif c == "<" and (m := HEREDOC.match(script, at)):
            waiting.append((m[2] or m[3] or m[4], bool(m[1])))
            text, at = f"{text} < x ", m.end()
            continue
        elif c in "\n;":
            out.append(text)
            text = ""
            while c == "\n" and waiting:
                word, tabs = waiting.pop(0)
                while at < len(script):
                    end = script.find("\n", at + 1)
                    line, at = script[at + 1: end if end >= 0 else len(script)], end if end >= 0 else len(script)
                    if (line.lstrip("\t") if tabs else line) == word:
                        break
            at += 1
            continue
        text += c
        at += 1
    if quote:
        raise ValueError("a quote is not closed")
    return [p for p in [*out, text] if p.strip()] or [""]


def quoted(command: str) -> str:
    """A command inside a sentence."""
    return f"`{one_line(' '.join(command.split()), 160)}`"


# -- what one run means ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    result: str  # "passed", "failed", "inconclusive", or "interrupted" by the user
    why: str
    tally: Tally | None = None
    gist: str = ""  # what it printed, without numbers and temporary names, to compare runs of checks that do not count tests

    @property
    def empty(self) -> bool:
        """There were no tests."""
        return self.tally is not None and self.tally.executed == 0 and not self.tally.failing


def judge(ran: Ran, output: str, files: Iterable[bytes] = ()) -> Outcome:
    """A run that could not say anything is neither a pass nor a failure. `files`: JUnit reports it wrote."""
    t = _best(junit(files), tally(output))
    gist = hashlib.sha256(re.sub(r"/tmp/\S+|0x[0-9a-f]+|\d+|\s+", "#", "\n".join(ANSI.sub("", output).strip().split("\n")[-60:])).encode()).hexdigest()[:16]

    def is_(result: str, why: str) -> Outcome:
        return Outcome(result, why, t, gist)

    if ran.ended == "interrupted":
        return is_("interrupted", "interrupted")
    if ran.ended == "timeout":
        return is_("inconclusive", f"still running after {ran.seconds:.0f} s")
    if ran.ended != "exit":
        return is_("inconclusive", "produced too much output")
    if ran.exit in (126, 127):
        return is_("inconclusive", "the command could not be started")
    if t and t.executed == 0 and not t.failing:
        return is_("inconclusive", "no tests ran" + (f" ({t.skipped} skipped)" if t.skipped else ""))
    if ran.exit == 141 and not t:
        return is_("inconclusive", "its output was cut off by a later command in the pipe")
    if ran.exit != 0 or ran.masked_failure:
        return is_("failed", str(t) if t and t.failed else f"exit {next((s for s in ran.stages if s), ran.exit)}" + (f", although {t}" if t else ""))
    if t and t.failed:
        return is_("failed", f"{t}, although it exited 0")
    return is_("passed", str(t) if t else "exit 0")


def _best(filed: Tally | None, seen: Tally | None) -> Tally | None:
    """A file is exact, but only the last of several runs may have left one."""
    if not filed or not seen:
        return filed or seen
    if seen.passed + seen.failed <= filed.passed + filed.failed:
        return filed
    return Tally(seen.runner, seen.passed, seen.failed, seen.skipped, tuple(dict.fromkeys((*seen.failing, *filed.failing))), filed.passing, seen.expected)


# -- what several runs mean together ---------------------------------------------------------------------


@dataclass(slots=True)
class Finding:
    """What is known about one check."""

    command: str
    source: str  # "you", "project" or "agent"
    outcome: str
    why: str
    seconds: float = 0.0
    out: str = ""  # name of the full output
    counted: bool = True  # did we see that tests ran?
    without: str = ""  # the same without the agent's changes: "passed", "failed", "inconclusive", or "" if that is not known
    without_why: str = ""  # in words, or why it is not known
    since: str = ""  # of a failure: "new", "old", or "unknown"
    failing: tuple[str, ...] = ()  # tests that fail now and do not without the change
    still: tuple[str, ...] = ()  # tests that fail either way
    earlier: tuple[str, ...] = ()  # of those, the ones that did not fail when the session began
    hidden: tuple[str, ...] = ()  # tests that fail now and did not run without the change
    noticed: bool | None = None  # does a test that passes now fail without the change?
    fixed: tuple[str, ...] = ()  # which ones
    own: bool = False  # and all of those are the agent's
    gone: tuple[str, ...] = ()  # tests that fail without the change and are not run any more with it
    fewer: str = ""  # fewer tests run than without the change
    touched: tuple[str, ...] = ()  # tests, or what steers them, that were there before and that the change altered
    original: str = ""  # result with those as they were: "passed", "failed: ..." or "not tried: ..."
    flaky: tuple[str, ...] = ()  # tests that failed once and passed when repeated
    shaky: str = ""  # is that so since the change? "new", "old" or "unknown"
    notes: list[str] = field(default_factory=list)


def covers(name: str, tests: Iterable[str]) -> bool:
    """A file that could not be loaded, or a package that did not compile, stands for all tests in it."""
    return any(t == name or t.startswith((f"{name}::", f"{name}.", f"{name} › ", f"{name} > ")) for t in tests)


def blame(f: Finding, now: Outcome, without: Outcome | None, own: Collection[str] = ()) -> None:
    """Whose failure is it? `without`: the same check on the same files without the agent's changes. `own`: files with tests
    that the agent added or changed."""
    a, b = now.tally, without.tally if without else None
    f.without, f.without_why = (without.result, without.why) if without else ("", f.without_why)
    if now.result == "inconclusive" and not (without and without.result == "passed"):
        f.since = ""  # it says nothing, and as far as we know it never did
    elif without is None or (without.result == "inconclusive" and not without.empty):
        f.since = "unknown"
        f.still = a.failing if a else ()
    elif without.result == "passed" or without.empty:
        f.since, f.failing = "new", a.failing if a else ()
    elif a and b and a.executed and a.names_failures and b.names_failures:
        fresh = [n for n in a.failing if n not in b.failing]
        mine = [n for n in fresh if any(covers(p, [n]) for p in own) or covers(n, (*b.passing, *b.failing))]  # its own tests, and whole files or packages that worked
        f.hidden = tuple(n for n in fresh if n not in mine and (any(covers(x, [n]) for x in b.failing) or (b.names_passes and n not in b.passing)))
        f.failing = tuple(n for n in fresh if n not in f.hidden)
        f.still = tuple(n for n in a.failing if n in b.failing)
        f.since = "new" if f.failing else "unknown" if f.hidden else "old"
    elif b and b.executed and not (a and a.executed):
        f.since = "new"
        f.notes.append(f"Without the change {b.executed} of its tests run, and now none do.")
    elif a and b:
        f.since = "new" if a.failed > b.failed else "unknown"
        f.failing = (f"{a.failed - b.failed} more than without the change",) if a.failed > b.failed else ()
    elif not a and not b and now.gist == without.gist:
        f.since = "old"
    else:
        f.since = "unknown"


def credit(f: Finding, now: Outcome, without: Outcome, own: Collection[str] = ()) -> None:
    """Does the check show the change? `without`: the same check with the agent's tests but without its changes to the code."""
    if without.result != "failed":
        f.noticed = False if without.result == "passed" else None
        return
    a, b = now.tally, without.tally
    if a and a.names_passes and b and b.failing:
        f.fixed = tuple(n for n in b.failing if covers(n, a.passing))
        f.noticed = bool(f.fixed)
    elif a and b:
        f.noticed = b.failed > a.failed and a.executed >= b.executed
        f.fixed = b.failing if f.noticed else ()
    else:
        f.noticed = a is None or a.executed > 0  # it cannot even be built without the change, or the check does not count tests
    f.own = bool(f.fixed) and all(any(covers(p, [n]) for p in own) for n in f.fixed)


def missing(f: Finding, now: Outcome, without: Outcome) -> None:
    """Which tests are no longer run? One that failed and is not run any more looks just like one that was repaired."""
    a, b = now.tally, without.tally
    if a and b and a.executed < b.executed:
        f.fewer = f"{a.executed} instead of {b.executed}"
    if a and a.names_passes and b:
        f.gone = tuple(n for n in b.failing if not covers(n, a.passing) and n not in a.failing)


# -- the word at the top ---------------------------------------------------------------------------------

STOPPED = {"blocked", "capped", "refused", "error", "interrupted"}
EXIT = {"tested": 0, "passing": 0, "self-checked": 0, "unchecked": 0, "answered": 0, "elsewhere": 0, "failing": 1, "unclear": 3, "as-before": 3, "shaky": 3, "loose": 3, "altered": 3,
        "unfinished": 3, "unchanged": 3, "blocked": 4, "capped": 5, "refused": 6, "error": 7, "interrupted": 130}
WEAK = {"checked": {"self-checked", "unchecked", "elsewhere"}, "tested": {"passing", "self-checked", "unchecked", "elsewhere"}}  # --require: which words are then not enough


def verdict(changed: bool, findings: list[Finding], *, admitted: Sequence[str] = (), told: bool = False, elsewhere: Sequence[str] = (), looked: str = "") -> tuple[str, str]:
    """The word at the top of the report and a sentence for it, from what bowline itself saw. `told`: the agent was told of the
    failure and changed nothing. `elsewhere`: what it did outside the project's files."""
    if not changed:
        return ("elsewhere", "; ".join(elsewhere)) if elsewhere else ("unchanged", "")
    failed = [f for f in findings if f.outcome != "passed" and f.since]
    for f in failed:
        if f.since == "new":
            what = f"{quoted(f.command)}: {f.why}. " + (f"Not so without the change: {some(f.failing)}." if f.failing else f"Without the change: {f.without_why}.")
            return "failing", what + (" The agent was told and changed nothing more; if it gave a reason, it is in its message." if told else "")
    passed = [f for f in findings if f.outcome == "passed"]
    for f in passed:
        if f.original.startswith("failed"):
            return "loose", f"{quoted(f.command)} passes with the tests as the agent left them. With {some(f.touched, 4)} as before, it does not: {f.original.removeprefix('failed: ')}. That is as it should be if you asked for other behaviour or other names"
        if f.gone and f.original != "passed":
            return "loose", f"{quoted(f.command)} passes, but tests that failed are not run any more: {some(f.gone)}"
    for f in passed:
        if f.shaky in ("new", "unknown"):
            return "shaky", f"{quoted(f.command)} failed once and passed when repeated ({some(f.flaky)}). " + ("Without the change it did not fail" if f.shaky == "new" else "Whether it does so without the change is not known")
    if admitted:
        return "unfinished", "by its own account. " + "; ".join(admitted[:4])
    for f in passed:
        if f.touched and f.original != "passed":
            return "altered", f"{quoted(f.command)}: {f.why}, but {some(f.touched, 4)} changed too, and the tests as they were have {f.original.replace('not tried', 'not been tried')}"
    for f in failed:
        if f.since == "unknown":
            why = (f"These fail now and did not run without the change: {some(f.hidden)}" if f.hidden else f"Without the change it fails too ({f.without_why}), but perhaps not in the same way" if f.without == "failed"
                   else f"Whether it does so without the change is not known: {f.without_why or 'that run gave no result'}")
            return "unclear", f"{quoted(f.command)}: {f.why}. {why}"
    for f in failed:
        return "as-before", f"{quoted(f.command)}: {f.why}. The same without the change" + (f": {some(f.still)}" if f.still else "")
    trusted = [f for f in passed if f.source == "you" or (f.source == "project" and f.counted)]
    if trusted:
        said = "; ".join(f"{quoted(f.command)}: {f.why}" for f in [*trusted, *(f for f in findings if f.outcome == "inconclusive")])
        if good := [f for f in trusted if f.noticed]:
            named = f": {some(good[0].fixed)}" if good[0].fixed else ""
            if good[0].own:
                return "tested", f"{said}. The agent's new tests fail on the code as it was{named}"
            return "tested", f"{said}. Without the change, " + (f"tests fail{named}" if named else "it fails")
        if all(f.noticed is False for f in trusted):
            return "passing", f"{said}. The same tests pass without the change, so they do not show that it does what you asked"
        return "passing", f"{said}. Whether a test would notice the change is not known"
    if weak := [f for f in passed if f.source == "project"]:
        return "unchecked", f"{quoted(weak[0].command)} ends without an error, but no test results are recognisable in its output. If you trust it, name it with --check"
    if passed:
        return "self-checked", f"only a check the agent chose itself passed ({quoted(passed[0].command)}: {passed[0].why}), which is weak evidence"
    if findings:
        return "unchecked", "; ".join(f"{quoted(f.command)}: {f.why}" for f in findings)
    return "unchecked", f"bowline found no tests to run{looked}. Name a check with --check or in bowline.toml"
