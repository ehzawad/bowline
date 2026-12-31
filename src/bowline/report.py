"""The report at the end of a request, computed from the log.

Order of importance: what was measured, what changed, what you would not think to look for. What bowline saw and what the
agent says are never mixed; the agent's own words are its last message, above the report.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from . import policy
from .checks import is_test
from .sandbox.net import REGISTRIES
from .state import State
from .tools import one_line, printable, some

HEAD = {"tested": "TESTED", "passing": "CHECKS PASS", "self-checked": "CHECKED ONLY BY THE AGENT ITSELF", "unchecked": "NOT CHECKED", "answered": "ANSWERED", "elsewhere": "NO FILE OF THE PROJECT WAS CHANGED",
        "failing": "CHECKS FAIL", "unclear": "CHECKS FAIL, NOT KNOWN IF BECAUSE OF THIS CHANGE", "as-before": "CHECKS FAIL, ALSO WITHOUT THIS CHANGE", "shaky": "CHECKS FAIL NOW AND THEN",
        "loose": "CHECKS PASS ONLY WITH CHANGED TESTS", "altered": "CHECKS PASS, AND TESTS WERE CHANGED", "unfinished": "NOT FINISHED", "unchanged": "NOTHING WAS CHANGED",
        "blocked": "IT NEEDS YOU", "capped": "STOPPED AT A LIMIT", "refused": "REFUSED BY THE PROVIDER", "interrupted": "INTERRUPTED", "error": "STOPPED BY AN ERROR"}
GOOD, BAD = {"tested", "answered", "elsewhere"}, {"failing", "error", "refused"}
URL = re.compile(r"""https?://([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})""")
ENV = re.compile(r"""(?:os\.environ(?:\.get)?[\[(]\s*|getenv\(\s*|process\.env\.|process\.env\[\s*|ENV\[\s*|env::var\(\s*|os\.Getenv\(\s*)["']?([A-Z][A-Z0-9_]{2,})""")


def signals(diff: str) -> list[str]:
    """New reach in the changed code. Requests like "make the tests pass" do not cover these, and no test notices them."""
    path, removed = "", set()
    added: dict[str, str] = {}
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            path = line[6:]
        elif line.startswith("-") and not line.startswith("---"):
            removed |= {*URL.findall(line), *ENV.findall(line)}
        elif line.startswith("+") and not path.endswith((".md", ".rst", ".txt", ".lock", "lock.json", "lock.yaml", ".sum")) and not is_test(path):
            for host in URL.findall(line):
                if not host.startswith("www.w3.org") and host not in ("example.com", "example.org", "localhost"):
                    added.setdefault(host, f"contacts or links to {host} ({path})")
            for name in ENV.findall(line):
                added.setdefault(name, f"reads the environment variable {name} ({path})")
    return [text for key, text in added.items() if key not in removed][:8]


def worth_knowing(st: State, diff: str = "", *, inside: bool = False) -> list[str]:
    """Things nobody asked about that the record shows. `inside`: commands are typed in the conversation, not in the shell."""
    do = "/" if inside else "bowline "
    v = st.verdict or {}
    out: list[str] = []
    if st.held:
        out.append(f"Waiting for you, and not in the project: {some(list(st.held))}. See {do}held; {do}accept carries them over.")
    if others := v.get("others"):
        out.append(f"Changed by someone else while the agent worked, and not judged here: {some(others)}")
    now = {f["command"] for f in v.get("findings", []) if f["touched"]}
    left = {c.path for c in st.changed(whole_session=True)}
    if bent := sorted({p for command, paths in st.bent.items() if command not in now for p in paths if p in left}):
        out.append(f"Tests changed earlier in this session, and the old ones failed then: {some(bent)}")
    if either := v.get("either"):
        out.append(f"Changed while a background process of the agent was running, by that or by you: {some(either)}")
    changed = v.get("changed", [])
    mine = [s for s in st.steps if s.by == "agent" and s.n > st.since]
    if gone := [c["path"] for c in changed if c["status"] == "D" and c["path"] not in v.get("moved", {}).values()]:
        out.append(f"Deleted {len(gone)} file{'s' if len(gone) > 1 else ''} that existed before: {some(gone)}")
    if own := [c["path"] for c in changed if c["ignored"]]:
        out.append(f"Changed although git ignores {'them' if len(own) > 1 else 'it'}, so git will not show it: {some(own)}")
    if built := v.get("built"):
        out.append("Dependencies or build output changed. Undo does not cover them, and nobody looked at their content: " + ", ".join(f"{p} ({n} files)" if n else f"{p} (removed)" for p, n in list(built.items())[:6]))
    if careful := [c["path"] for c in changed if policy.matches(c["path"], policy.SENSITIVE)]:
        out.append(f"Changes to how the project is built, tested or who may do what: {some(careful)}")
    if auto := [c["path"] for c in changed if policy.matches(c["path"], policy.AUTORUN)]:
        out.append(f"Runs by itself when you open or enter the project: {some(auto)}")
    if vague := sorted({c.path for s in mine if not s.sure for c in s.changes}):
        out.append(f"Changed while a command ran directly on the project, so some of this may be your own work: {some(vague)}")
    if v.get("word") != "elsewhere":
        out += [f"{x}. Undo does not cover this." for x in v.get("elsewhere", [])]
    if hosts := sorted(st.reached.get("hosts", set()) - REGISTRIES):
        out.append(f"Commands reached {some(hosts)}")
    if blocked := sorted(st.reached.get("blocked", set()) - st.reached.get("hosts", set())):
        out.append(f"Blocked: commands tried to reach {_clean(some(blocked))}")
    out += [f"New in the code: {x}" for x in signals(diff)]
    refused = {(d["kind"], d["what"], d["answer"]) for d in st.refused}
    out += [f"Needed your agreement and did not get it: {policy.in_words(k, w)}" + (f" (allow it with {flag})" if (flag := policy.flag(k, w)) else "") for k, w, a in sorted(refused) if a == "nobody" and k != "autorun"]
    out += [f"Assumed because nobody was there to answer: {q['text']} -> {q['answer']}" for q in st.questions if q["by"] == "harness" and q["n"] > st.since]
    out += [f"Still open: {q['text']}" for q in st.open_questions[1:]]
    out += st.notices
    out += [f"Still running: {p['title']} ({p['id']})" for p in st.running if st.header.get("attended")]
    if lost := st.header.get("uncovered"):
        out.append(f"Too large to keep old versions of here: {some(lost)}")
    if not v.get("confined", True) and not st.header.get("free") and any(c["name"] == "bash" and c["n"] > st.since for c in st.calls):
        out.append("There was no working sandbox, so no command could run. `bowline doctor` says why." if not st.header.get("attended") else "There was no working sandbox: commands ran with all of your access, each after you agreed. `bowline doctor` says why.")
    return out


Paint = Callable[[str, str], str]


def plain(text: str, style: str) -> str:
    return text


def render(st: State, diff: str = "", paint: Paint = plain, *, inside: bool = False) -> str:
    v = st.verdict
    if v is None:
        return "No request has been finished in this session yet."
    word = v["word"]
    lines = [f"{paint(HEAD[word], 'good' if word in GOOD else 'bad' if word in BAD else 'warn')}  {_clean(v['why'])}"]
    if v.get("taken_back"):
        lines.insert(0, paint("TAKEN BACK", "warn") + "  What follows is about changes that have been undone since.")
    elif v["tree"] != st.tree:
        lines.insert(0, paint("OUTDATED", "warn") + "  Files have changed since this was measured.")
    for f in v["findings"]:
        lines += finding(f, paint, "/" if inside else "bowline ")
    if changed := v["changed"]:
        lines += ["", f"Changed: {len(changed)} file{'s' if len(changed) > 1 else ''}"]
        for c in changed[:25]:
            count = "binary" if c["added"] is None else f"+{c['added']} -{c['removed']}"
            was = f"  (was {_clean(v['moved'][c['path']])})" if c["path"] in v.get("moved", {}) else ""
            lines.append(f"  {c['status']} {_clean(c['path'])}  {paint(count, 'dim')}{was}")
        if len(changed) > 25:
            lines.append(f"  and {len(changed) - 25} more")
    if known := worth_knowing(st, diff, inside=inside):
        lines += ["", "Worth knowing", *(f"  - {_clean(k)}" for k in known)]
    lines += ["", paint(footer(st, "/" if inside else "bowline "), "dim")]
    return "\n".join(lines)


def finding(f: dict[str, Any], paint: Paint, do: str) -> list[str]:
    """One check: what came out, and everything the comparisons showed, whatever the headline is about."""
    mark = {"passed": "✓", "failed": "✗"}.get(f["outcome"], "?")
    who = {"you": "your check", "project": "the project's check", "agent": "a check the agent chose"}[f["source"]]
    without = f"; without the change: {f['without_why']}" if f["without"] else ""
    out = [f"  {mark} {one_line(f['command'], 300)}: {_clean(f['why'])}  {paint(f'({who}, run by bowline{_clean(without)})', 'dim')}"]
    out += [f"      {_clean(name)}" for name in f["failing"][:12]] + ([f"      and {len(f['failing']) - 12} more"] if len(f["failing"]) > 12 else [])
    out += [f"      also without the change: {_clean(some(f['still']))}"] if f["still"] else []
    out += [f"      broken earlier in this session: {_clean(some(f['earlier']))}"] if f["earlier"] else []
    out += [f"      did not run without the change: {_clean(some(f['hidden']))}"] if f["hidden"] else []
    if f["touched"]:
        told = {"passed": "they pass as they were, too"}.get(f["original"], f"as they were: {f['original']}")
        out.append(f"      tests or test settings changed: {_clean(some(f['touched'], 4))}; {_clean(told)}")
    if f["noticed"] and f["own"]:
        out.append("      the agent's new tests fail on the code as it was" + (f": {_clean(some(f['fixed']))}" if f["fixed"] else ""))
    out += [f"      not run any more: {_clean(some(f['gone']))}, which failed without the change"] if f["gone"] else []
    out += [f"      fewer tests run than without the change: {f['fewer']}"] if f["fewer"] else []
    out += [f"      failed once and passed when repeated: {_clean(some(f['flaky']))}. {'So it was before. ' if f['shaky'] == 'old' else ''}"] if f["flaky"] else []
    out += [f"      {_clean(n)}" for n in f["notes"]]
    if f["outcome"] != "passed" and f["since"] in ("old", "unknown"):
        out.append(paint("      bowline runs checks in its sandbox, with an empty /tmp and home folder and no servers. If this passes when you run it, look there first", "dim"))
    return out + ([paint(f"      full output: {do}output {f['out']}", "dim")] if f["outcome"] != "passed" else [])


def footer(st: State, do: str = "bowline ") -> str:
    cost = f"${st.cost:.2f}" + (f" plus {st.unpriced} replies of unknown price" if st.unpriced and st.cost else "") if st.cost or not st.unpriced else "cost not known"
    undo = f"  ·  {do}diff  ·  {do}undo" if st.verdict and st.verdict["changed"] else ""
    return f"{cost}, {st.turns} replies  ·  session {st.header['id']}{undo}"


def last_words(message: dict[str, Any], room: int = 12) -> str:
    """The end of a message, for someone who comes back to a conversation."""
    rows = printable("\n".join(b["text"] for b in message["content"] if b["type"] == "text")).strip().split("\n")
    return "\n".join((["..."] if len(rows) > room else []) + rows[-room:])


def spending(st: State) -> str:
    """Every model call by purpose. There are no others."""
    rows = [("purpose", "calls", "prompt tokens", "from cache", "output", "cost")]
    for purpose, r in sorted(st.spend.items()):
        cached = f"{r['cached'] / r['prompt']:.0%}" if r["prompt"] else "-"
        rows.append((purpose, f"{r['calls']:.0f}", f"{r['prompt']:,.0f}", cached, f"{r['output']:,.0f}", f"${r['cost']:.4f}" if r["cost"] or not st.unpriced else "not known"))
    width = [max(len(r[i]) for r in rows) for i in range(6)]
    out = ["  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(r, width, strict=True))) for r in rows]
    if st.misses:
        out.append(f"Paid twice for {sum(m['tokens'] for m in st.misses):,} prompt tokens that were no longer cached (${sum(m['cost'] for m in st.misses):.2f}): "
                   + "; ".join(sorted({f"{m['reason']}" for m in st.misses})))
    return "\n".join(out)


def _clean(text: Any) -> str:
    return printable(str(text)).replace("\n", "\n    ")


def _start(text: str) -> str:
    return one_line(text, 400) + ("  (whole text: bowline log)" if len(text) > 400 else "")


def row(e: Any) -> str | None:
    """One line per event, for the screen and `bowline log`. None for events that say nothing to a person."""
    d = e.data
    names = some([r[0] for r in d["rows"]], 3) if d.get("rows") else ""
    match e.kind:
        case "human.said":
            return f"you: {one_line(d['text'], 300)}"
        case "message.arrived":
            return f"< from session {d['name']}: {_start(d['text'])}"
        case "message.sent":
            return f"> to session {d['name']}{'' if d['open'] else ' (closed; it gets this when you go on with it)'}: {_start(d['text'])}"
        case "call.finished" if d["name"] not in ("ask", "message") or not d["ok"]:
            extra = [f"{d['seconds']:.0f} s"] if d.get("seconds", 0) >= 1 else []
            extra += [f"exit {d['exit']}"] if not d["ok"] and d.get("exit") else []
            extra += [f"changed {names}"] if names and d["name"] == "bash" else []
            extra += [f"also wrote {some([f'{p}/' for p in d['built']], 3)}"] if d.get("built") else []
            return f"{'✓' if d['ok'] else '✗'} {d['title']}" + (f"  ({'; '.join(extra)})" if extra else "")
        case "check.ran":
            mark = {"passed": "✓", "failed": "✗"}.get(d["outcome"], "?") if d["view"] in ("final", "before") else "·"  # a failure without the change is good news
            label = {"final": "check", "before": "check on the untouched files"}.get(d["view"], f"check {d['view']}")
            return f"{mark} {label}: {one_line(d['command'])}: {one_line(d['why'])}  ({d['seconds']:.0f} s)"
        case "need.asked":
            return f"? needs agreement: {one_line(policy.in_words(d['kind'], d['what']), 300)}"
        case "need.answered":
            return f"  {'agreed' if d['answer'] == 'yes' else 'refused' if d['answer'] == 'no' else 'nobody there to agree'}"
        case "change.held":
            return f"~ held back until you accept it: {names}"
        case "git.tamed":
            return f"! left out, because git would run or obey it by itself: {names}"
        case "change.accepted":
            return f"~ accepted: {names}"
        case "question.asked":
            return f"? asks: {one_line(d['text'], 400)}"
        case "question.answered":
            return f"  answer: {one_line(d['text'], 400)}" + ("" if e.by == "human" else "  (its own default; nobody was there)")
        case "tree.moved":
            return f"~ changed by {d['who']}: {names}"
        case "undo.applied":
            return f"~ {one_line(d['what'])}: {names or 'nothing left to take back'}"
        case "epoch.opened" if d["n"] > 1:
            return f"~ fresh context, because {one_line(d['reason'], 200)}"
        case "harness.noted" if d.get("sent_back"):
            return "~ sent back: " + ("the checks do not pass" if "On your final files" in d["text"] else "something is missing")
        case "process.started":
            return f"~ running in the background: {d['title']} ({d['id']})"
        case "port.opened":
            return f"~ open in your browser: http://localhost:{d['actual']}"
        case "process.ended":
            return f"~ {d['id']} ended" + (f" with exit {d['exit']}" if d["exit"] is not None else "") + (f", changed {names}" if names else "")
        case "model.failed" if d["why"] != "cancelled":
            return f"! {one_line(d['detail'], 300)}"
        case "model.replied" if d.get("missed") and d["missed"]["cost"] >= 0.05:
            return f"! cache miss: {d['missed']['tokens']:,} tokens paid again (${d['missed']['cost']:.2f}; {d['missed']['reason']})"
        case "log.repaired":
            return f"! the session's log was damaged; {d['whole_events']} events were cut off and kept in {d['kept_in']}"
        case "notice":
            return f"! {one_line(d['text'], 300)}"
        case "verdict":
            return f"= {HEAD[d['word']]}: {one_line(d['why'], 300)}"
    return None
