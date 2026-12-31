"""The seven tools the model has, and the checks on what it passes them.

Few on purpose. Every definition is paid for on every request, and what a shell can do needs no second way to do it. The
flags on `bash` are requests, not promises: what a call marked `readonly` writes is thrown away, and one that lists a host
gets that host and no other.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Any

from .tally import ANSI

BASH = {
    "name": "bash",
    "description": "Run a bash command. Every call is a new shell in the project folder: `cd` and variables do not carry over, files do (also in /tmp). "
                   "Long output is shortened for you and kept in full in the file named in the result, so there is no need for head or tail, which hide the exit status.",
    "input_schema": {"type": "object", "required": ["command"], "properties": {
        "command": {"type": "string"},
        "timeout": {"type": "integer", "description": "Seconds to wait, default 120. A command that needs longer is not stopped: it goes on in the background."},
        "readonly": {"type": "boolean", "description": "Throw away whatever it writes in the project. Such calls run side by side."},
        "background": {"type": "boolean", "description": "For servers and watchers: return at once and leave it running. Later commands reach it on localhost."},
        "check": {"type": "boolean", "description": "This command shows that the work is right. bowline runs it again on the final files, so it must not change the project itself. Not needed for the checks named in the first message."},
        "hosts": {"type": "array", "items": {"type": "string"}, "description": "Exact host names it must reach. Python, Rust, Go and Maven packages work without. The user may be asked."},
        "ports": {"type": "array", "items": {"type": "integer"}, "description": "Ports of services on the user's machine it must reach, such as a database. The user may be asked."},
        "dirs": {"type": "array", "items": {"type": "string"}, "description": "Folders outside the project it must read or write. The user is asked."},
        "git": {"type": "boolean", "description": "It changes git state. Without this, stash, add, commit, checkout, restore and reset fail, some of them silently. The user may be asked."}}},
}
PROCESS = {
    "name": "process",
    "description": "Wait for a command that runs in the background, or stop it. `wait` returns when it ends or the time is up, so there is no need to poll with sleep.",
    "input_schema": {"type": "object", "required": ["id", "action"], "properties": {
        "id": {"type": "string"}, "action": {"type": "string", "enum": ["wait", "stop"]},
        "timeout": {"type": "integer", "description": "With wait: seconds, default 120."}}},
}
READ = {
    "name": "read",
    "description": "Read a text file or look at an image. Shows up to 2,000 lines; if the file is longer, the result says where to go on.",
    "input_schema": {"type": "object", "required": ["path"], "properties": {
        "path": {"type": "string"}, "line": {"type": "integer", "description": "First line to show, from 1."},
        "count": {"type": "integer", "description": "How many lines."}}},
}
EDIT = {
    "name": "edit",
    "description": "Replace text in one or more files. Each `old` must be copied exactly from the file and occur once, unless `all` is set. "
                   "Either every edit is applied or none is.",
    "input_schema": {"type": "object", "required": ["edits"], "properties": {"edits": {"type": "array", "items": {
        "type": "object", "required": ["path", "old", "new"], "properties": {
            "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}, "all": {"type": "boolean"}}}}}},
}
WRITE = {
    "name": "write",
    "description": "Create a file, or replace everything in it. For a change to part of a file, use edit.",
    "input_schema": {"type": "object", "required": ["path", "content"], "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
}
ASK = {
    "name": "ask",
    "description": "Ask the user something only they can answer. If you can sensibly go on without an answer, say with what in `default`. If nobody is "
                   "watching you get no answer; the question goes into the report, and you carry on with everything that does not depend on it.",
    "input_schema": {"type": "object", "required": ["question"], "properties": {
        "question": {"type": "string", "description": "Must make sense on its own. If you are blocked, say by what and what you tried."},
        "options": {"type": "array", "items": {"type": "string"}}, "default": {"type": "string"}}},
}
MESSAGE = {
    "name": "message",
    "description": "Pass a message to the agent of another bowline session of this user, as context for its work. It sees this text and nothing else of your conversation, so it must make "
                   "sense on its own. Use it when the user wants that, or when the other session would otherwise go wrong. Without `to` you get the list of sessions, or, with `wait`, the next message from any of them.",
    "input_schema": {"type": "object", "properties": {
        "to": {"type": "string", "description": "Name or id of the session."}, "text": {"type": "string"},
        "wait": {"type": "integer", "description": "Seconds to wait for a message back, up to 600, if you cannot go on without it. One that comes later is announced to you."}}},
}
ALL = [ASK, BASH, EDIT, MESSAGE, PROCESS, READ, WRITE]  # sorted by name, so the request bytes never depend on code order
SCHEMAS: dict[str, dict[str, Any]] = {t["name"]: t["input_schema"] for t in ALL}  # type: ignore[misc]

KINDS = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


def problems(schema: dict[str, Any], value: Any, at: str = "") -> list[str]:
    """Check arguments against the small part of JSON Schema used above. A streamed call can arrive incomplete and still
    parse, so nothing runs before this passes."""
    kind = schema.get("type")
    here = at or "arguments"
    if kind and (not isinstance(value, KINDS[kind]) or (kind == "integer" and isinstance(value, bool))):
        return [f"{here} must be a {kind}, not {type(value).__name__}"]
    out: list[str] = []
    if kind == "object":
        known = schema.get("properties", {})
        out += [f"{at + '.' if at else ''}{k} is missing" for k in schema.get("required", ()) if k not in value]
        out += [f"there is no parameter {k!r}; known: {', '.join(known)}" for k in value if k not in known]
        for k, v in value.items():
            if k in known:
                out += problems(known[k], v, f"{at + '.' if at else ''}{k}")
    elif kind == "array":
        for i, v in enumerate(value):
            out += problems(schema.get("items", {}), v, f"{at}[{i}]")
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{here} must be one of {', '.join(schema['enum'])}")
    return out


def title(name: str, args: dict[str, Any]) -> str:
    """One line for the screen, the log and the report. Always says which file or command."""
    if name == "bash":
        first = str(args.get("command", "")).strip().split("\n")
        return one_line(first[0] + (f"  [+{len(first) - 1} lines]" if len(first) > 1 else ""))
    if name == "edit":
        edits = args.get("edits") or []
        paths = list(dict.fromkeys(str(e.get("path", "?")) for e in edits if isinstance(e, dict)))
        return one_line("edit " + ", ".join(paths[:4]) + (f" and {len(paths) - 4} more" if len(paths) > 4 else ""))
    if name == "read":
        span = f" from line {args['line']}" if args.get("line") else ""
        return one_line(f"read {args.get('path', '?')}{span}")
    if name == "process":
        return one_line(f"{args.get('action', '?')} {args.get('id', '?')}")
    if name == "ask":
        return one_line(f"ask: {args.get('question', '')}")
    if name == "message":
        return one_line(f"message to {args['to']}: {args.get('text', '')}" if args.get("to") else "wait for a message" if args.get("wait") else "list the other sessions")
    return one_line(f"{name} {args.get('path', '')}")


def one_line(text: str, limit: int = 160) -> str:
    """Safe to print: model-written text must not be able to move the cursor, recolour the screen or fake a prompt."""
    flat = "".join(c if c.isprintable() else " " for c in text)
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def printable(text: str) -> str:
    """The same for text of several lines: escape sequences go, control characters and what turns the writing direction around
    show as a mark, and everything else stays as it is, unusual spaces included."""
    text = ANSI.sub("", text).replace("\r\n", "\n")
    return text if text.isascii() and text.isprintable() else "".join(c if c in "\n\t" or harmless(c) else "\ufffd" for c in text)


def harmless(c: str) -> bool:
    return c.isprintable() or unicodedata.category(c) == "Zs" or c in "\u200b\u200c\u200d\u2060\ufeff\u00ad"


def some(names: Sequence[str], n: int = 5) -> str:
    return ", ".join(one_line(x, 200) for x in names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def shorten(text: str, limit: int, full: str) -> str:
    """Keep the start (what ran) and more of the end (what went wrong), and say what is missing and where it is."""
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 2 // 5], text[-(limit * 3 // 5):]
    head = head[: head.rfind("\n") + 1] or head
    tail = tail[tail.find("\n") + 1:] or tail
    lines = text.count("\n") - head.count("\n") - tail.count("\n")
    gone = len(text) - len(head) - len(tail)
    return f"{head}[... {lines} lines, {gone} characters not shown; everything is in {full} ...]\n{tail}"
