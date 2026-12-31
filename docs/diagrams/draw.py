#!/usr/bin/env python3
"""Draws the diagrams of the documentation: `python3 docs/diagrams/draw.py`.

Each one is written twice, for light and dark pages. Blue is bowline, orange is the agent and what it starts, grey is
yours. The drawings are plain SVG: no script, no fonts or pictures from elsewhere, text that can be selected and searched.
"""

from __future__ import annotations

import sys
from html import escape
from pathlib import Path

HERE = Path(__file__).parent
FONT = "Helvetica Neue, Helvetica, Arial, Liberation Sans, sans-serif"
LIGHT = {"page": "#ffffff", "ink": "#1f2328", "soft": "#57606a", "box": "#ffffff", "stop": "#b42318", "good": "#1a7f37",
         "bowline": ("#eaf2fb", "#2b6cb0"), "agent": ("#fdf1e3", "#a65300"), "yours": ("#f1f3f5", "#6b7580")}
DARK = {"page": "#0d1117", "ink": "#e6edf3", "soft": "#a3adb8", "box": "#0d1117", "stop": "#ff8f85", "good": "#56d072",
        "bowline": ("#12243b", "#64a8ee"), "agent": ("#2f210f", "#e59a45"), "yours": ("#1b2027", "#8d97a3")}


class Drawing:
    def __init__(self, width: int, height: int, title: str, says: str, look: dict) -> None:
        self.look, self.arrows = look, set()
        self.size, self.title, self.says = (width, height), title, says
        self.out: list[str] = []

    def color(self, kind: str) -> str:
        c = self.look[kind]
        return c if isinstance(c, str) else c[1]

    def text(self, x: float, y: float, words: str, *, size: int = 13, kind: str = "soft", bold: bool = False, at: str = "start") -> None:
        self.out.append(f'<text x="{x:g}" y="{y:g}" font-size="{size}" fill="{self.color(kind)}" text-anchor="{at}"{" font-weight=" + chr(34) + "600" + chr(34) if bold else ""}>{escape(words)}</text>')

    def zone(self, x: float, y: float, w: float, h: float, kind: str, name: str = "", *, below: bool = False) -> None:
        fill = "none" if kind == "yours" else self.look[kind][0]
        self.out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{fill}" stroke="{self.color(kind)}" stroke-dasharray="5 4"/>')
        if name:
            self.text(x + 16, y + h - 12 if below else y + 23, name, kind=kind, bold=True)

    def box(self, x: float, y: float, w: float, h: float, kind: str, name: str, *lines: str) -> None:
        fill = self.look[kind][0] if kind == "yours" else self.look["box"]
        self.out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="{fill}" stroke="{self.color(kind)}" stroke-width="1.5"/>')
        top = y + h / 2 - (18 * len(lines)) / 2 + 5
        self.text(x + w / 2, top, name, size=15, kind="ink", bold=True, at="middle")
        for i, line in enumerate(lines, 1):
            self.text(x + w / 2, top + 1 + 18 * i, line, at="middle")

    def arrow(self, kind: str, *points: tuple[float, float], says: tuple[str, ...] = (), where: tuple[float, float] = (0, 0), at: str = "start") -> None:
        self.arrows.add(kind)
        path = " ".join(f"{x:g},{y:g}" for x, y in points)
        self.out.append(f'<polyline points="{path}" fill="none" stroke="{self.color(kind)}" stroke-width="1.75" marker-end="url(#{kind})"/>')
        for i, line in enumerate(says):
            self.text(where[0], where[1] + 16 * i, line, at=at)

    def line(self, x1: float, y1: float, x2: float, y2: float, kind: str, *, wide: float = 1, dashed: bool = False) -> None:
        self.out.append(f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" stroke="{self.color(kind)}" stroke-width="{wide}"{" stroke-dasharray=" + chr(34) + "3 4" + chr(34) if dashed else ""}/>')

    def key(self, x: float, y: float) -> None:
        for kind, name, w in (("bowline", "bowline", 82), ("agent", "the agent and what it starts", 202), ("yours", "yours", 0)):
            self.out.append(f'<rect x="{x}" y="{y - 11}" width="14" height="14" rx="3" fill="{self.look[kind][0]}" stroke="{self.color(kind)}" stroke-width="1.5"/>')
            self.text(x + 21, y, name)
            x += w + 14

    def svg(self) -> str:
        w, h = self.size
        heads = "".join(f'<marker id="{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" fill="{self.color(k)}"/></marker>' for k in sorted(self.arrows))
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" font-family="{FONT}" role="img" aria-labelledby="title says">\n'
                f'<title id="title">{escape(self.title)}</title>\n<desc id="says">{escape(self.says)}</desc>\n<defs>{heads}</defs>\n'
                f'<rect width="{w}" height="{h}" fill="{self.look["page"]}"/>\n' + "\n".join(self.out) + "\n</svg>\n")


def system(look: dict) -> Drawing:
    d = Drawing(1040, 624, "bowline as a whole", "The model works through bowline. What it starts runs in a sandbox and writes to a private layer. bowline looks at that, keeps the old versions and carries the changes over into your project.", look)
    d.zone(16, 16, 800, 568, "yours", "Your machine")
    d.box(48, 50, 736, 50, "yours", "You", "at the terminal, or a script")
    d.zone(32, 148, 768, 224, "bowline", "bowline")
    d.box(48, 184, 528, 56, "bowline", "Log", "every event, only ever added to; request, state and report are computed from it")
    d.box(632, 184, 152, 168, "bowline", "Session", "asks the model,", "carries out its calls,", "stops at your limits")
    d.box(48, 284, 160, 68, "bowline", "Checks", "runs your tests itself")
    d.box(240, 284, 336, 68, "bowline", "Landing", "looks at every change before it happens")
    d.arrow("yours", (672, 100), (672, 184), says=("request",), where=(664, 128), at="end")
    d.arrow("bowline", (712, 184), (712, 100), says=("questions,", "the report"), where=(720, 122))
    d.arrow("bowline", (632, 212), (576, 212), says=("events",), where=(604, 204), at="middle")
    d.arrow("bowline", (128, 284), (128, 240), says=("results",), where=(136, 267))
    d.arrow("bowline", (408, 284), (408, 240), says=("the plan, before its first step",), where=(416, 267))
    d.zone(488, 420, 312, 140, "agent", "Sandbox: no keys, no home folder", below=True)
    d.box(48, 440, 264, 100, "yours", "Your project", "the real files,", "your own edits among them")
    d.box(344, 440, 120, 100, "bowline", "Old versions", "for undo")
    d.box(500, 440, 120, 74, "agent", "Private layer", "over the project")
    d.box(676, 440, 112, 74, "agent", "Command", "of the agent")
    d.arrow("bowline", (128, 352), (128, 440), says=("tests them",), where=(136, 402))
    d.arrow("bowline", (276, 352), (276, 440), says=("2. carries over",), where=(284, 402))
    d.arrow("bowline", (400, 352), (400, 440), says=("1. keeps the old",), where=(408, 402))
    d.arrow("agent", (556, 440), (556, 352), says=("what it wrote",), where=(564, 402))
    d.arrow("bowline", (736, 352), (736, 440), says=("starts",), where=(728, 402), at="end")
    d.arrow("agent", (676, 477), (620, 477), says=("writes",), where=(648, 469), at="middle")
    d.box(904, 192, 120, 92, "agent", "Claude", "decides", "what to do")
    d.arrow("bowline", (784, 220), (904, 220), says=("conversation",), where=(860, 212), at="middle")
    d.arrow("agent", (904, 260), (784, 260), says=("tool calls",), where=(860, 252), at="middle")
    d.box(904, 440, 120, 74, "yours", "Hosts", "you allowed")
    d.arrow("agent", (788, 477), (904, 477), says=("by proxy",), where=(860, 469), at="middle")
    d.key(16, 610)
    return d


def command(look: dict) -> Drawing:
    d = Drawing(1040, 444, "The way of one command into your project", "A command writes to a private layer. When it has ended, bowline looks at what is there, writes a plan into the log, keeps the old versions and only then changes your files.", look)
    d.line(24, 50, 606, 50, "good", wide=3)
    d.text(24, 38, "Killed before the plan is in the log: nothing in your project has changed", kind="ink")
    d.line(692, 50, 1016, 50, "bowline", wide=3)
    d.text(692, 38, "Killed after that: the next start finishes the plan", kind="ink")
    d.box(24, 84, 150, 92, "agent", "Command", "sees your files at", "their usual path")
    d.box(232, 84, 150, 92, "agent", "Private layer", "all it writes", "lands here")
    d.box(440, 84, 150, 92, "bowline", "bowline looks", "once the command", "has ended")
    d.box(692, 84, 324, 92, "bowline", "Plan in the log", "every step, before the first is taken")
    d.arrow("agent", (174, 130), (232, 130), says=("writes",), where=(203, 122), at="middle")
    d.arrow("bowline", (382, 130), (440, 130))
    d.arrow("bowline", (590, 116), (692, 116), says=("can be undone",), where=(640, 108), at="middle")
    d.box(232, 276, 150, 80, "agent", "Thrown away", "nothing has", "happened")
    d.arrow("stop", (307, 176), (307, 276), says=("interrupted",), where=(299, 230), at="end")
    d.box(440, 276, 150, 80, "bowline", "Held", "until you say yes;", "you see the content")
    d.arrow("stop", (515, 176), (515, 276), says=("others run it:", ".envrc, .husky"), where=(507, 222), at="end")
    d.arrow("yours", (590, 316), (644, 316), (644, 156), (692, 156), says=("yes",), where=(652, 240))
    d.box(692, 276, 130, 80, "bowline", "Old versions", "outside", "the project")
    d.box(886, 276, 130, 80, "yours", "Your project", "changed file", "by file")
    d.arrow("bowline", (757, 176), (757, 276), says=("1. keep the old",), where=(765, 230))
    d.arrow("bowline", (951, 176), (951, 276), says=("2. write",), where=(959, 230))
    d.arrow("bowline", (822, 316), (886, 316), says=("undo",), where=(853, 308), at="middle")
    d.text(1016, 384, "You changed the same file meanwhile? Merged if possible, otherwise yours stays and the other is kept.", at="end")
    d.text(1016, 426, "In the background, for a server, or without layers, a command works on your files directly.", at="end")
    d.key(24, 426)
    return d


def sandbox(look: dict) -> Drawing:
    rows = (("Your project", "every file, at its usual path", "reads", "bowline", "Files as they are; writing goes to a private layer"),
            (".git", "history, hooks, settings", "reads", "bowline", "Commits if you agree, hooks and settings never"),
            ("System", "/usr, /etc", "reads", "bowline", "Programs as on your machine"),
            ("Home folder", "~/.ssh, ~/.aws, browser, mail", "", "stop", "A home of its own: your tools, not your keys"),
            ("Environment", "ANTHROPIC_API_KEY and the like", "", "stop", "A short list of harmless variables"),
            ("Local services", "a database on port 5432", "", "stop", "Only the ports you allow"),
            ("Internet", "", "by proxy", "bowline", "Some package registries, and the hosts you allow"))
    d = Drawing(1000, 640, "What a command can reach", "Your files and system programs can be read. Your home folder, your keys, local services and the internet stay outside until you allow something.", look)
    d.text(24, 36, "On your machine and beyond", kind="yours", bold=True)
    d.zone(500, 16, 484, 540, "agent", "In the sandbox, a command has")
    for i, (name, what, how, kind, has) in enumerate(rows):
        y = 56 + 70 * i
        d.box(24, y, 270, 54, "yours", name, *([what] if what else []))
        d.box(524, y, 436, 54, "agent", "")
        d.text(742, y + 32, has, size=14, kind="ink", at="middle")
        if kind == "stop":
            d.line(294, y + 27, 484, y + 27, "stop", wide=1.75)
            d.line(478, y + 19, 494, y + 35, "stop", wide=3)
            d.line(494, y + 19, 478, y + 35, "stop", wide=3)
            d.text(386, y + 19, "stays outside", kind="stop", at="middle")
        else:
            d.arrow(kind, (294, y + 27), (524, y + 27), says=(how,), where=(386, y + 19), at="middle")
    d.text(24, 584, "At every start, bowline tries to break out of this box. If one attempt succeeds, you are asked before each command instead.", kind="ink")
    d.key(24, 620)
    return d


def measured(look: dict) -> Drawing:
    d = Drawing(1040, 560, "How a result is measured", "The checks run on your files, and again on the same files less the agent's changes. The difference decides what the report says.", look)

    def run(x: int, y: int, name: str, has: str, *, w: int = 316) -> None:
        d.box(x, y, w, 86, "bowline", "")
        d.text(x + w / 2, y + 26, name, size=15, kind="ink", bold=True, at="middle")
        for i, (letter, part, kind) in enumerate((("f", "your files", "yours"), ("c", "its code", "agent"), ("t", "its tests", "agent"))):
            left, there = x + 14 + i * 98, letter in has
            fill, edge = (look[kind][0], d.color(kind)) if there else ("none", d.color("soft"))
            d.out.append(f'<rect x="{left}" y="{y + 42}" width="92" height="28" rx="4" fill="{fill}" stroke="{edge}"{"" if there else " stroke-dasharray=" + chr(34) + "3 3" + chr(34)}/>')
            d.text(left + 46, y + 61, part if there else "taken out", kind="ink" if there else "soft", at="middle")

    def says(x: int, y: int, w: int, words: str, status: str, kind: str, why: str) -> None:
        d.out.append(f'<rect x="{x}" y="{y}" width="{w}" height="82" rx="6" fill="{look["page"]}" stroke="{d.color(kind)}" stroke-width="2"/>')
        half = words.split("|")
        for i, part in enumerate(half):
            d.text(x + w / 2, y + (32 if len(half) == 1 else 22) + 17 * i, part, kind=kind, bold=True, at="middle")
        d.text(x + w / 2, y + 57, why, at="middle")
        d.text(x + w / 2, y + 74, f"exit status {status}", at="middle")

    run(362, 24, "1. On the files you have now", "fct")
    run(24, 196, "2. Without the agent's changes", "f")
    run(362, 196, "2. Without its code", "ft")
    run(700, 196, "3. With the tests as they were", "fc")
    d.arrow("stop", (362, 67), (182, 67), (182, 196), says=("fails",), where=(190, 158))
    d.arrow("good", (520, 110), (520, 196), says=("passes",), where=(528, 158))
    d.arrow("good", (678, 67), (858, 67), (858, 196), says=("passes, and it changed tests",), where=(850, 158), at="end")
    y = 390
    says(24, y, 150, "CHECKS FAIL", "1", "stop", "the agent broke it")
    says(190, y, 150, "CHECKS FAIL, ALSO|WITHOUT THIS", "3", "soft", "was broken before")
    says(362, y, 150, "TESTED", "0", "good", "a test notices")
    says(528, y, 150, "CHECKS PASS", "0", "good", "no test notices")
    says(748, y, 220, "CHECKS PASS ONLY|WITH CHANGED TESTS", "3", "soft", "look at what it did to them")
    d.arrow("soft", (99, 282), (99, y), says=("passes",), where=(107, 340))
    d.arrow("soft", (265, 282), (265, y), says=("fails too",), where=(273, 340))
    d.arrow("soft", (437, 282), (437, y), says=("fails",), where=(445, 340))
    d.arrow("soft", (603, 282), (603, y), says=("passes too",), where=(611, 340))
    d.arrow("soft", (858, 282), (858, y), says=("fails",), where=(866, 340))
    d.text(24, 506, "The checks also run once before the agent's first change, so that it knows what was broken already. The README lists the rarer results.")
    d.key(24, 542)
    return d


def messages(look: dict) -> Drawing:
    d = Drawing(1040, 640, "One session asks another", "A message goes from one session's agent through bowline into the inbox and the log of the other session. The agent there is told who wrote and reads the text with a call. The answer comes back the same way.", look)
    web, web_b, api_b, api = 130, 390, 650, 910
    d.zone(16, 16, 488, 552, "yours", "Session web, in one terminal")
    d.zone(536, 16, 488, 552, "yours", "Session api, in another one")
    for x, kind, name in ((web, "agent", "Agent"), (web_b, "bowline", "bowline"), (api_b, "bowline", "bowline"), (api, "agent", "Agent")):
        d.line(x, 90, x, 552, kind, dashed=True)
        d.box(x - 60, 50, 120, 40, kind, name)

    def step(n: int, y: int, a: int, b: int, words: str) -> None:
        kind = "agent" if a in (web, api) else "bowline"
        if {a, b} == {web_b, api_b}:  # room for the words between the two sessions
            d.out.append(f'<rect x="430" y="{y - 23}" width="180" height="20" fill="{look["page"]}"/>')
        d.arrow(kind, (a, y), (b + (3 if b < a else -3), y), says=(f"{n}. {words}",), where=((a + b) / 2, y - 8), at="middle")

    def note(x: int, y: int, *lines: str) -> None:
        d.out.append(f'<rect x="{x - 108}" y="{y}" width="216" height="46" rx="6" fill="{look["bowline"][0]}" stroke="{d.color("bowline")}"/>')
        for i, line in enumerate(lines):
            d.text(x, y + 19 + 17 * i, line, kind="ink", at="middle")

    step(1, 130, web, web_b, "message to api, and wait")
    note(web_b, 146, "Another project? You see", "the whole text and decide")
    step(2, 224, web_b, api_b, "a file in the inbox of api")
    note(api_b, 240, "Into the log, then out of the", "inbox; wakes an idle session")
    step(3, 318, api_b, api, "who wrote, where the text is")
    step(4, 358, api, api_b, "read that file")
    step(5, 398, api_b, api, "the text, as a call's result")
    step(6, 438, api, api_b, "message to web")
    step(7, 478, api_b, web_b, "a file in the inbox of web")
    step(8, 518, web_b, web, "the answer, as the result of 1")
    d.text(16, 594, "The text is never shown as your words, and nothing in it can allow anything.", kind="ink")
    d.key(16, 626)
    return d


def main() -> int:
    """With --check, nothing is written; it fails if a file is not what this script draws."""
    stale = []
    for name, draw in {"system": system, "command": command, "sandbox": sandbox, "measured": measured, "messages": messages}.items():
        for suffix, look in (("", LIGHT), ("-dark", DARK)):
            path, svg = HERE / f"{name}{suffix}.svg", draw(look).svg()
            if "--check" not in sys.argv:
                path.write_text(svg, encoding="utf-8")
            elif not path.is_file() or path.read_text(encoding="utf-8") != svg:
                stale.append(path.name)
    if stale:
        print("Not up to date: " + ", ".join(stale))
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
