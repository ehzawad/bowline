"""An optional second pair of eyes (`--review`).

One reviewer that starts fresh, sees the task and the change but not the agent's reasoning, and tries the result out in a copy
that is thrown away. In a study of seven open models this raised accuracy by 5.9 to 9.5 points on one benchmark for 13 to 25%
more cost. As a judge the same kind of reviewer is close to chance, so its objections are information for the agent, once, and
never decide the verdict.
"""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

from . import prompt, tools, work
from .context import text_of
from .models import Cancelled, Message, NotAllowed, Rejected, Request, Unavailable
from .sandbox import Access, Layer
from .versions import trees_for

if TYPE_CHECKING:
    from .session import Session

SHELL = {"name": "bash", "description": "Run a bash command in the copy. Every call starts a new shell in the project folder; file changes last only for that one call.",
         "input_schema": {"type": "object", "required": ["command"], "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}}}}
TURNS = 30


def review(s: Session) -> str | None:
    """Returns a note for the agent, or None when there is nothing to say."""
    if not s.box.layers:
        s.notice("No review was made: this machine cannot run commands on a throwaway copy.")
        return None
    st = s.state
    task = "\n\n".join(t for n, t in st.human if n >= st.since)
    diff = tools.shorten(s.files.store.diff(*trees_for(s.files.store, st.changed())), 60_000, "the project itself")
    messages: list[Message] = [{"role": "user", "content": [{"type": "text", "text": f"The task, as the user wrote it:\n{task}\n\nThe change:\n{diff}"}]}]
    found: dict[str, Any] = {"objections": [], "unchecked": []}
    for _ in range(TURNS):
        started = time.monotonic()
        try:
            reply = s.model.send(Request(s.model.name, prompt.REVIEW, [SHELL], messages, s.model.max_output, s.config.effort, "review"), lambda k, t: s.ui.live("alive", ""), s.cancelled)
        except (Cancelled, Rejected, Unavailable, NotAllowed) as err:
            s.notice(f"The review was not finished: {err or 'interrupted'}")
            break
        s._log_reply(reply, "review", False, started)
        messages.append({"role": "assistant", "content": reply.content})
        calls = [b for b in reply.content if b["type"] == "tool_use"]
        if not calls or reply.stop != "tool_use":
            found = _parse(text_of(reply.content))
            break
        messages.append({"role": "user", "content": [_try(s, c) for c in calls]})
        if s._over_limit():
            break
    s.record("harness", "review", **found)
    if not found["objections"]:
        return None
    rows = [f"## {o.get('requirement', '?')}\n{o.get('problem', '?')}\nshown by: {o.get('command', '?')}\nobserved: {str(o.get('observed', '?'))[:2000]}" for o in found["objections"][:8]]
    path = s.shared_dir / "review.md"
    path.write_text("\n\n".join(rows))
    # The text comes from another model and from programs it ran, so it is not repeated here, where it would speak for bowline.
    return (f"This is an automatic message. Someone who has not seen your reasoning tried out the result and has {len(rows)} objection{'s' if len(rows) > 1 else ''}, written down in {s.shared(path)}. "
            "Read them. Reviewers are often wrong, so check each point yourself. Fix what is right, and say in your last message which points you did not accept and why. "
            "Write that whole message again, because the user sees only the newest one.")


def _try(s: Session, call: dict[str, Any]) -> dict[str, Any]:
    args = call["input"]
    if bad := tools.problems(SHELL["input_schema"], args):  # type: ignore[arg-type]
        return {"type": "tool_result", "tool_use_id": call["id"], "is_error": True, "content": [{"type": "text", "text": "; ".join(bad)}]}
    number, out = s.next_output("review-")
    layer = Layer.new(s.dir / "layers" / number)
    ran = s.box.start(args["command"], Access(ports=s.open_ports()), out, layer=layer).wait(min(args.get("timeout", 120), 900), cancelled=s.cancelled)
    layer.remove()
    text = tools.shorten(work.slurp(out), s.config.output_chars, s.shared(out)) or "(no output)"
    head = f"exit {ran.exit}" if ran.ended == "exit" else f"stopped ({ran.ended})"
    return {"type": "tool_result", "tool_use_id": call["id"], "content": [{"type": "text", "text": f"{head}\n{text}"}], **({"is_error": True} if not ran.ok else {})}


def _parse(text: str) -> dict[str, Any]:
    for m in reversed(list(re.finditer(r"\{", text))):
        try:
            value = json.loads(text[m.start():].strip().removesuffix("```").strip())
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("objections"), list):
            return {"objections": [o for o in value["objections"] if isinstance(o, dict)], "unchecked": [str(u) for u in value.get("unchecked", [])]}
    return {"objections": [], "unchecked": ["the reviewer's answer could not be read"]}
