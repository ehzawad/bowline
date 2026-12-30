"""Read what a test runner says: how many tests really ran, which failed, and which were seen to pass.

An exit status is not enough. A suite in which every test is skipped exits 0; so does a mistyped path in some runners.
Names are what makes a result comparable and useful. "Not among the failures" is not the same as "passed": the test may have
been deleted, skipped or never reached. And told which tests fail, models repaired 44.5% of misses in a round, against 16.8%
for "verification failed".

JUnit files are read where a runner writes them (pytest is asked to), printed output otherwise. That part is best effort:
when a summary is not recognised the answer is None, meaning "not known", never "no tests". Every pattern stays within one
line, so that a long run of blank lines costs nothing.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import partial

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


@dataclass(frozen=True, slots=True)
class Tally:
    runner: str
    passed: int
    failed: int
    skipped: int = 0
    failing: tuple[str, ...] = ()
    passing: tuple[str, ...] = ()  # those seen to pass by name; many runners do not say
    expected: int = 0  # tests that are marked as failing, and do
    unit: str = ""  # what was counted, if not tests

    @property
    def executed(self) -> int:
        return self.passed + self.failed + self.expected

    @property
    def names_failures(self) -> bool:
        return len(self.failing) >= self.failed

    @property
    def names_passes(self) -> bool:
        return self.passed > 0 and len(self.passing) >= self.passed

    def __str__(self) -> str:
        unit = f" {self.unit if self.passed == 1 else self.unit + 's'}" if self.unit else ""
        parts = [f"{self.passed}{unit} passed"]
        parts += [f"{self.failed} failed"] if self.failed else []
        parts += [f"{self.expected} failed as expected"] if self.expected else []
        parts += [f"{self.skipped} skipped"] if self.skipped else []
        return ", ".join(parts)


def _sum(pattern: str, text: str) -> int:
    return sum(int(x) for x in re.findall(pattern, text, re.M))


def _names(pattern: str, text: str) -> tuple[str, ...]:
    return _once(m.group(1).strip() for m in re.finditer(pattern, text, re.M))


def _once(names: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(names))


# -- Python --------------------------------------------------------------------------------------------


def _pytest(t: str) -> Tally | None:
    lines = re.findall(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+|no tests ran)(?: \([^\n]*\))? in [\d.]+s?\b", t, re.M)
    # A parametrised name can contain " - ", so the message begins only after the closing bracket.
    failing = _names(r"^(?:FAILED|ERROR) ([^\s\[\n][^\[\n]*?(?:\[.*?\](?= - |$))?)(?: - .*)?$", t) if lines or "short test summary info" in t else ()
    failing = tuple(n for n in failing if "::" in n or n.endswith(".py"))
    if not lines:
        dots = "".join(re.findall(r"^([.FEsxX]+)(?: +\[ *\d+%\])?$", t, re.M)) if failing or re.search(r"\[100%\]$", t, re.M) else ""
        if not failing and not dots:
            return None
        return Tally("pytest", dots.count(".") + dots.count("X"), max(len(failing), dots.count("F") + dots.count("E")), dots.count("s"), failing, (), dots.count("x"))
    n = {k: sum(int(m) for ln in lines for m in re.findall(rf"(\d+) {k}\b", ln)) for k in ("passed", "failed", "errors?", "skipped", "xfailed", "xpassed")}
    return Tally("pytest", n["passed"] + n["xpassed"], n["failed"] + n["errors?"], n["skipped"], failing, _names(r"^(\S+::.*?) PASSED\b", t) or _names(r"^PASSED (\S+::.*)$", t), n["xfailed"])


def _unittest(t: str) -> Tally | None:
    ran = re.findall(r"^Ran (\d+) tests? in ", t, re.M)
    if not ran:
        return None
    ends = "\n".join(re.findall(r"^(?:FAILED|OK) \(([^)\n]*)\)$", t, re.M))  # not from anywhere else: programs print "errors=2" too
    bad, skipped, expected = _sum(r"\b(?:failures|errors|unexpected successes)=(\d+)", ends), _sum(r"\bskipped=(\d+)", ends), _sum(r"\bexpected failures=(\d+)", ends)

    def full(m: re.Match[str]) -> str:  # "test_a (pkg.mod.Case.test_a)", or without the method in older versions
        name, where, rest = m.group(1), m.group(2), (m.group(3) or "").strip()
        return (where if where.endswith("." + name) else f"{where}.{name}") + (f" {rest}" if rest else "")

    case = r"(\w+) \(([\w.]+)\)"
    failing = _once(full(m) for m in re.finditer(rf"^(?:FAIL|ERROR): {case}(.*)$", t, re.M)) or _names(r"^(?:FAIL|ERROR): (.+)$", t)
    passing = _once(full(m) for m in re.finditer(rf"^{case}()(?:\n[^\n]*)? \.\.\. ok$", t, re.M))
    return Tally("unittest", max(0, sum(map(int, ran)) - bad - skipped - expected), bad, skipped, failing, passing, expected)


# -- JavaScript ----------------------------------------------------------------------------------------


def _tree(t: str, line: str, separator: str) -> Iterator[tuple[str, str]]:
    """Names from an indented list. `line` has the groups indent, mark and name; a line without a mark is a heading."""
    above: list[tuple[int, str]] = []
    for m in re.finditer(line, t, re.M):
        depth, name = len(m["indent"]), m["name"].strip()
        while above and above[-1][0] >= depth:
            above.pop()
        if m["mark"]:
            yield m["mark"], separator.join([*(n for _, n in above), name])
        else:
            above.append((depth, name))


def _jest(t: str) -> Tally | None:
    rows = re.findall(r"^[ \t]*Tests:?[ \t]+((?:\d+ \w+(?:, | \| )?)+)", t, re.M)
    if not rows:
        return None
    n = {k: sum(int(m) for r in rows for m in re.findall(rf"(\d+) {k}\b", r)) for k in ("passed", "failed", "skipped", "todo", "pending")}
    lost = _names(r"^(?: ?FAIL +)(\S+)(?: \([\d.]+ m?s\))?\n[ \t]*● Test suite failed to run$", t) if "Test suite failed to run" in t else ()  # it did not get as far as its tests
    failing = [x for x in _names(r"^[ \t]*● (\S.*)$", t) if x not in ("Test suite failed to run", "Console", "Cannot log after tests are done.") and not x.startswith("Validation")]
    failing += _names(r"^ FAIL +(\S.* > .+)$", t)
    passing = _once(name for mark, name in _tree(t, r"^(?P<indent>[ \t]+)(?:(?P<mark>[✓√✕×○])[ ])?(?P<name>[^\s●›│|].*?)(?: \([\d.]+ m?s\)| \d+m?s)?$", " › ") if mark in "✓√") if " total" in rows[0] or "total" in t else ()
    return Tally("jest/vitest", n["passed"], n["failed"] + len(lost), n["skipped"] + n["todo"] + n["pending"], _once([*failing, *lost]), passing)


def _mocha(t: str) -> Tally | None:
    if not re.search(r"^[ \t]+\d+ passing \(", t, re.M):
        return None
    tree, _, end = t.partition(" passing (")
    failing = _once(" › ".join(x.strip().rstrip(":") for x in m.group(1).split("\n")) for m in re.finditer(r"^[ \t]+\d+\) (\S[^\n]*?(?:\n[ \t]{6,}\S[^\n]*?)*?):$", end, re.M))
    passing = _once(name for _, name in _tree(tree, r"^(?P<indent>[ \t]+)(?:(?P<mark>[✓✔])[ ])?(?P<name>\S.*?)(?: \(\d+m?s\))?$", " › "))
    return Tally("mocha", _sum(r"^[ \t]+(\d+) passing \(", t), _sum(r"^[ \t]+(\d+) failing$", t), _sum(r"^[ \t]+(\d+) pending$", t), failing, passing)


def _node(t: str) -> Tally | None:
    if not re.search(r"^[#ℹ] pass \d+$", t, re.M):
        return None
    good: list[str] = []
    bad: list[str] = []
    if re.search(r"^TAP version ", t, re.M):
        path: list[str] = []
        for m in re.finditer(r"^( *)(?:# Subtest: (.*)|(not )?ok \d+ - .*)$", t, re.M):
            depth = len(m.group(1)) // 4
            if m.group(2) is not None:
                path = [*path[:depth], m.group(2)]
            elif not re.search(r" # (?:SKIP|TODO)\b", m.group(0)):
                (bad if m.group(3) else good).append(" > ".join(path[: depth + 1]))
    else:
        for mark, name in _tree(t.partition("failing tests:")[0], r"^(?P<indent> *)(?:▶|(?P<mark>[✔✖])) (?P<name>.+?)(?: \([\d.]+ms\))?(?: # \w+)?$", " > "):
            (good if mark == "✔" else bad).append(name)
    leaves = [n for n in bad if not any(o.startswith(n + " > ") for o in bad)]  # a group fails because of what is in it
    return Tally("node", _sum(r"^[#ℹ] pass (\d+)$", t), _sum(r"^[#ℹ] (?:fail|cancelled) (\d+)$", t), _sum(r"^[#ℹ] (?:skipped|todo) (\d+)$", t), _once(leaves), _once(good))


def _bun(t: str) -> Tally | None:
    if not re.search(r"^ *\d+ pass$", t, re.M) or not re.search(r"^ *\d+ fail$", t, re.M):
        return None
    name = r" (.+?)(?: \[[\d.]+m?s\])?$"
    return Tally("bun", _sum(r"^ *(\d+) pass$", t), _sum(r"^ *(\d+) fail$", t), _sum(r"^ *(\d+) (?:skip|todo)$", t), _names(r"^(?:\(fail\)|✗)" + name, t), _names(r"^(?:\(pass\)|✓)" + name, t))


def _deno(t: str) -> Tally | None:
    m = re.search(r"^(?:ok|FAILED) \| (\d+) passed.*? \| (\d+) failed(?: \| (\d+) ignored)?", t, re.M)
    return Tally("deno", int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), _names(r"^(\S.*?) \.\.\. FAILED\b", t), _names(r"^(\S.*?) \.\.\. ok\b", t)) if m else None


# -- compiled languages --------------------------------------------------------------------------------


def _go(t: str) -> Tally | None:
    """With -v, which bowline asks for, tests are listed before the line of their package."""
    good: list[str] = []
    bad: list[str] = []
    held: list[tuple[str, str, str]] = []
    count = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    packages = broken = empty = 0
    line = r"^(?:( *)--- (PASS|FAIL|SKIP): (\S+) \(|(ok|FAIL|\?)[ ]*\t(\S+)(?:\t(.*)| (\[(?:build|setup) failed\]))$)"
    for m in re.finditer(line, t, re.M):
        if m.group(2):
            held.append((m.group(1), m.group(2), m.group(3)))
            continue
        package, rest = m.group(5), m.group(6) or m.group(7) or ""
        packages += m.group(4) == "ok" and "[no tests to run]" not in rest
        empty += m.group(4) == "?" or "[no tests to run]" in rest
        for indent, word, name in held:
            count[word] += not indent
            if word != "SKIP" and not (word == "FAIL" and any(o.startswith(name + "/") for _, w, o in held if w == "FAIL")):
                (good if word == "PASS" else bad).append(f"{package}.{name}")
        if m.group(4) == "FAIL" and not any(w == "FAIL" for _, w, _ in held):
            broken += 1
            bad.append(package)  # it did not compile, or ended before its tests did
        held = []
    if not packages and not broken and not empty and not any(count.values()):
        return None
    if count["PASS"] or count["SKIP"]:
        return Tally("go", count["PASS"], count["FAIL"] + broken, count["SKIP"], _once(bad), _once(good))
    failed = len(re.findall(r"^FAIL[ ]*\t\S+(?:\t| \[)", t, re.M))  # without -v only failures have names
    return Tally("go", packages, max(failed, broken), empty, _once(bad), (), 0, "package")


def _cargo(t: str) -> Tally | None:
    if not re.search(r"^test result: ", t, re.M):
        return None
    unit = ""
    good: list[str] = []
    bad: list[str] = []
    for m in re.finditer(r"^(?:[ ]+Running .*\((?:.*[/\\])?([\w-]+?)(?:-[0-9a-f]{16})?(?:\.exe)?\)|[ ]+Doc-tests (\S+)|test (.+?)(?: - should panic)? \.\.\. (ok|FAILED)(?: <.*>)?)$", t, re.M):
        if m.group(3) is None:
            unit = m.group(1) or f"{m.group(2)} (docs)"
        else:
            (good if m.group(4) == "ok" else bad).append(f"{unit}::{m.group(3)}" if unit else m.group(3))
    passed, failed, ignored = (_sum(rf"^test result: .*?(\d+) {k}", t) for k in ("passed", "failed", "ignored"))
    return Tally("cargo", passed, failed, ignored, _once(bad), _once(good))


def _maven(t: str) -> Tally | None:
    rows = re.findall(r"^(?:\[\w+\] +)*Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+) *$", t, re.M)
    if not rows:
        return None
    total, f, e, s = (sum(int(r[i]) for r in rows) for i in range(4))
    return Tally("junit", total - f - e - s, f + e, s, _names(r"^\[ERROR\] +(\S+[.:]\S+?):\d+", t))


def _gradle(t: str) -> Tally | None:
    m = re.search(r"^(\d+) tests completed, (\d+) failed(?:, (\d+) skipped)?", t, re.M)
    if not m:
        return None
    total, bad, skip = (int(x or 0) for x in m.groups())
    return Tally("gradle", total - bad - skip, bad, skip, _names(r"^(\S+ > .+) FAILED$", t))


def _dotnet(t: str) -> Tally | None:
    rows = re.findall(r"Failed:[ \t]+(\d+), Passed:[ \t]+(\d+), Skipped:[ \t]+(\d+), Total:", t)
    if not rows:
        return None
    return Tally("dotnet", sum(int(r[1]) for r in rows), sum(int(r[0]) for r in rows), sum(int(r[2]) for r in rows), _names(r"^[ \t]+Failed (\S.*?) \[", t), _names(r"^[ \t]+Passed (\S.*?) \[", t))


def _ctest(t: str) -> Tally | None:
    m = re.search(r"^(\d+)% tests passed, (\d+) tests failed out of (\d+)", t, re.M)
    if not m:
        return None
    line = r"^[ ]*\d+/\d+ Test +#\d+: (\S+) \.+[ *]*{} "
    return Tally("ctest", int(m.group(3)) - int(m.group(2)), int(m.group(2)), 0, _names(r"^[ \t]+\d+ - (\S+) \(", t), _names(line.replace("{}", "Passed"), t))


# -- others --------------------------------------------------------------------------------------------


def _rspec(t: str) -> Tally | None:
    m = re.findall(r"^(\d+) examples?, (\d+) failures?(?:, (\d+) pending)?(?:, (\d+) errors? occurred outside)?", t, re.M)
    if not m:
        return None
    total, bad, pend, lost = (sum(int(x[i] or 0) for x in m) for i in range(4))
    # By what they say and not by their line numbers, which change with every edit above them.
    return Tally("rspec", total - bad - pend, bad + lost, pend, _names(r"^rspec \S+ # (.+)$", t) + _names(r"^An error occurred while loading (\S+?)\.?$", t))


def _minitest(t: str) -> Tally | None:
    m = re.findall(r"^(\d+) (?:runs|tests), \d+ assertions, (\d+) failures, (\d+) errors, (\d+) skips", t, re.M)
    if not m:
        return None
    total, f, e, s = (sum(int(x[i]) for x in m) for i in range(4))
    return Tally("minitest", total - f - e - s, f + e, s, _names(r"^ *(?:\d+\) (?:Failure|Error):\n)?(\w[\w:]*#test_\S+?)(?: \[.*\])?:$", t))


def _phpunit(t: str) -> Tally | None:
    if m := re.search(r"^OK \((\d+) tests?, ", t, re.M):
        return Tally("phpunit", int(m.group(1)), 0)
    m = re.search(r"^Tests: (\d+), Assertions: \d+(.*)$", t, re.M)
    if not m:
        return None
    bad, skip = _sum(r"(?:Failures|Errors): (\d+)", m.group(2)), _sum(r"(?:Skipped|Incomplete): (\d+)", m.group(2))
    return Tally("phpunit", int(m.group(1)) - bad - skip, bad, skip, _names(r"^\d+\) (\S+::\S+.*)$", t))


def _mix(t: str) -> Tally | None:
    m = re.search(r"^(?:\d+ doctests?, )?(\d+) tests?, (\d+) failures?(?:, (\d+) (?:excluded|skipped))?", t, re.M)
    if not m or "examples" in t:
        return None
    return Tally("mix", int(m.group(1)) - int(m.group(2)) - int(m.group(3) or 0), int(m.group(2)), int(m.group(3) or 0), _names(r"^ +\d+\) (?:test|doctest) (.+)$", t))


def _tap(t: str) -> Tally | None:
    """The Test Anything Protocol. Only with its plan, because many programs print a line that begins with "ok"."""
    if not re.search(r"^1\.\.\d+", t, re.M) or re.search(r"^[#ℹ] pass \d+$", t, re.M):
        return None
    skipped = 0
    good: list[str] = []
    bad: list[str] = []
    for m in re.finditer(r"^(not )?ok\b(?: (\d+))?(?: -)? ?(.*?)(?: # (?i:(skip|todo))\b.*)?$", t, re.M):
        if m.group(4):
            skipped += 1
        else:
            (bad if m.group(1) else good).append(m.group(3).strip() or f"test {m.group(2)}")
    return Tally("tap", len(good), len(bad), skipped, _once(bad), _once(good)) if good or bad or skipped else None


PARSERS: tuple[Callable[[str], Tally | None], ...] = (_pytest, _unittest, _cargo, _jest, _mocha, _node, _bun, _deno, _go, _rspec, _minitest, _phpunit, _mix, _maven, _gradle, _dotnet, _ctest, _tap)


def tally(output: str) -> Tally | None:
    text = ANSI.sub("", output).replace("\r\n", "\n")
    return together([r for p in PARSERS if (r := p(text))])


def together(found: list[Tally]) -> Tally | None:
    """Several runners in one command."""
    if len(found) < 2:
        return found[0] if found else None
    add = partial(sum, start=0)
    return Tally(" + ".join(dict.fromkeys(f.runner for f in found)), add(f.passed for f in found), add(f.failed for f in found), add(f.skipped for f in found),
                 _once(n for f in found for n in f.failing), _once(n for f in found for n in f.passing), add(f.expected for f in found))


# -- JUnit files ---------------------------------------------------------------------------------------


def junit(files: Iterable[bytes]) -> Tally | None:
    """pytest writes one when asked, Maven and Gradle always do."""
    count = {"passed": 0, "failed": 0, "skipped": 0, "expected": 0}
    runner = ""
    good: list[str] = []
    bad: list[str] = []
    for data in files:
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            continue
        for case in root.iter("testcase"):
            child = next((c for c in case if c.tag in ("failure", "error", "skipped")), None)
            word = "passed" if child is None else "failed" if child.tag != "skipped" else "expected" if child.get("type") == "pytest.xfail" else "skipped"
            count[word] += 1
            name, runner = _case(case), "pytest" if case.get("file") else runner or "junit"
            if word in ("passed", "failed"):
                (good if word == "passed" else bad).append(name)
    if not any(count.values()):
        return None
    return Tally(runner, count["passed"], count["failed"], count["skipped"], _once(bad), _once(n for n in good if n not in bad), count["expected"])


def _case(case: ET.Element) -> str:
    """As pytest itself writes it (path::Class::test), or Class.test."""
    name, group, file = case.get("name", ""), case.get("classname", ""), case.get("file")
    if not file:
        return f"{group}.{name}" if group else name
    if not group:
        return file  # a file that could not be imported
    inner = group.removeprefix(file.removesuffix(".py").replace("/", ".")).strip(".")
    return "::".join([file, *([inner.replace(".", "::")] if inner else []), name])
