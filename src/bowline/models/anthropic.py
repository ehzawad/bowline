"""Claude through the official SDK.

Everything that keeps long sessions cheap and alive is here or in `context.py`: one cache marker on the fixed prefix and an
automatic one on the growing tail, thinking blocks handed back untouched, and each way a reply can end told apart.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import Block, Cancelled, NotAllowed, Price, Rejected, Reply, Request, Unavailable, Usage


@dataclass(frozen=True, slots=True)
class Spec:
    price: Price | None = None
    window: int = 1_000_000
    max_output: int = 128_000
    effort: bool = True
    system_notes: bool = True  # role "system" inside messages
    updates: bool = True  # progress notes between tool calls come back as readable text
    fallback: bool = True  # a declined request can be answered by another model, on the server
    long_price: tuple[int, Price] | None = None  # (prompt size, price above it)


# Prices from platform.claude.com as of 2026-12-10. An unlisted model works, with its cost shown as unknown, never as zero.
SPECS = {
    "claude-opus-5-6": Spec(Price(4, 20, 0.20, 5, 8)),
    "claude-opus-5-5": Spec(Price(4, 20, 0.20, 5, 8)),
    "claude-opus-5": Spec(Price(5, 25, 0.50, 6.25, 10), updates=False),
    "claude-sonnet-5-6": Spec(Price(2, 10, 0.10, 2.5, 4)),
    "claude-sonnet-5-5": Spec(Price(2, 10, 0.10, 2.5, 4)),
    "claude-sonnet-5": Spec(Price(2, 10, 0.20, 2.5, 4), system_notes=False, updates=False, fallback=False),
    "claude-haiku-5-5": Spec(Price(0.1, 0.5, 0.01, 0.125, 0.2), updates=False, fallback=False,
                             long_price=(100_000, Price(0.5, 2.5, 0.05, 0.625, 1.0))),
    "claude-fable-5-2": Spec(Price(8, 40, 0.20, 10, 16)),
}
UNKNOWN = Spec(None, window=200_000, max_output=32_000, effort=False, system_notes=False, updates=False, fallback=False)

HOW_TO_SIGN_IN = ("no Claude API credentials found. Run `ant auth login` (Claude Console account), or set ANTHROPIC_API_KEY. "
                  "A Claude.ai subscription login cannot be used here; see README, \"What it costs\".")


class Claude:
    def __init__(self, name: str, *, client: Any = None, long_cache: bool = False) -> None:
        """`long_cache`: keep the conversation in the provider's cache for an hour instead of five minutes. Writing to it costs
        more, and reading it after a pause saves far more, so it pays off when a person takes part."""
        try:
            import anthropic
        except ImportError as err:
            raise NotAllowed("the Anthropic SDK is not installed. In the folder of bowline: uv tool install --editable '.[anthropic]'") from err
        self._sdk = anthropic
        self.name = name
        self.spec = SPECS.get(re.sub(r"(-\d{8}|@[\w-]+|\[\w+\])$", "", name), UNKNOWN)  # gateways add a date or a region
        if client is None and credential() == "none found":
            raise NotAllowed(HOW_TO_SIGN_IN)
        self.window, self.max_output, self.system_notes = self.spec.window, self.spec.max_output, self.spec.system_notes
        self.cache_seconds = 3600 if long_cache else 300
        self._direct = client is None and not os.environ.get("ANTHROPIC_BASE_URL", "").replace("https://api.anthropic.com", "").strip("/")
        # `read` is the longest silence between two events; the server sends keep-alives well within it.
        self._client = client or anthropic.Anthropic(max_retries=5, timeout=anthropic.Timeout(None, connect=20, read=180, write=120, pool=20))
        self._last: str | None = None

    @property
    def priced(self) -> bool:
        return self.spec.price is not None

    def price(self, usage: Usage) -> Price | None:
        if self.spec.long_price and usage.prompt > self.spec.long_price[0]:
            return self.spec.long_price[1]
        return self.spec.price

    def _body(self, r: Request) -> dict[str, Any]:
        s, mark = self.spec, {"type": "ephemeral", **({"ttl": "1h"} if self.cache_seconds > 300 else {})}
        tools = [{**t, "eager_input_streaming": True} if self._direct else t for t in r.tools]
        body: dict[str, Any] = {
            "model": r.model, "max_tokens": min(r.max_tokens, s.max_output), "messages": r.messages, "cache_control": mark,
            "system": [{"type": "text", "text": r.system, "cache_control": mark}], "betas": []}
        if tools:
            body["tools"] = tools
        if s.effort:
            body["thinking"] = {"type": "adaptive"}
            if r.effort:
                body["output_config"] = {"effort": r.effort}
        if s.updates:
            body["thinking"]["display"] = "updates"
            body["betas"].append("thinking-display-updates-2026-08-18")
        if s.fallback:
            body["fallbacks"] = "default"
            body["betas"].append("server-side-fallback-2026-07-01")
        if self._direct:
            body["diagnostics"] = {"previous_message_id": self._last}
        if not body["betas"]:
            del body["betas"]
        return body

    def send(self, request: Request, on_text: Callable[[str, str], None], cancelled: Callable[[], bool]) -> Reply:
        sdk = self._sdk
        for attempt in range(3):
            try:
                return self._stream(self._body(request), on_text, cancelled)
            except sdk.APIStatusError as err:
                raise self._translate(err) from err
            except (sdk.APIConnectionError, sdk.APITimeoutError) as err:
                raise Unavailable(f"could not reach the API: {err}") from err
            except (sdk.AnthropicError, TypeError) as err:  # which of them says that there is no key depends on the version of the SDK
                if isinstance(err, TypeError) and "authentication" not in str(err):
                    raise
                raise NotAllowed(HOW_TO_SIGN_IN) from err
            except ValueError as err:  # a tool call whose JSON cannot be read at all; nothing ran, so asking again is safe
                if attempt == 2:
                    raise Unavailable(f"three replies in a row contained an unreadable tool call: {err}") from err
        raise AssertionError("unreachable")

    def _stream(self, body: dict[str, Any], on_text: Callable[[str, str], None], cancelled: Callable[[], bool]) -> Reply:
        with self._client.beta.messages.stream(**body) as stream:
            for event in stream:
                if cancelled():
                    raise Cancelled
                e: Any = event
                if e.type == "text":
                    on_text("text", e.text)
                elif e.type == "content_block_delta" and e.delta.type == "thinking_delta" and e.delta.thinking:
                    on_text("note", e.delta.thinking)
                else:
                    on_text("alive", "")
            m = stream.get_final_message()
        self._last = m.id
        content: list[Block] = [b.to_dict() for b in m.content]
        notes: dict[str, Any] = {}
        if m.stop_reason == "refusal" and m.stop_details:
            notes["refusal"] = {k: getattr(m.stop_details, k, None) for k in ("category", "explanation")}
        why = getattr(m.diagnostics, "cache_miss_reason", None) if m.diagnostics else None
        if why:
            notes["cache_miss_reason"] = getattr(why, "type", str(why))
        if m.model != body["model"]:
            notes["served_by"] = m.model
        return Reply(content, m.stop_reason or "unknown", _usage(m.usage), m.model, m.id, notes)

    def _translate(self, err: Any) -> Exception:
        kind = getattr(err, "type", None) or ""
        said = getattr(err, "message", str(err))
        if err.status_code in (401, 402, 403, 404) or kind in ("authentication_error", "billing_error", "permission_error", "not_found_error"):
            return NotAllowed(f"the API refused this request ({err.status_code}): {said}")
        if err.status_code in (400, 413, 422) or kind in ("invalid_request_error", "request_too_large"):
            return Rejected(said)
        after = err.response.headers.get("retry-after") if err.response is not None else None
        return Unavailable(f"the API is not available ({kind or err.status_code}): {said}" + (f" Retry after {after}s." if after else ""))


def _usage(u: Any) -> Usage:
    split = u.cache_creation
    long = split.ephemeral_1h_input_tokens if split else 0
    return Usage(fresh=u.input_tokens, cache_read=u.cache_read_input_tokens or 0,
                 cache_write=(u.cache_creation_input_tokens or 0) - long, cache_write_1h=long, output=u.output_tokens)


def credential() -> str:
    """Which credential the SDK will use. A forgotten environment variable silently outranking a sign-in is a common way
    to be billed on the wrong account, so `bowline doctor` and every session header say it."""
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(var):
            return f"environment variable {var}"
    if os.environ.get("ANTHROPIC_PROFILE"):
        return f"profile {os.environ['ANTHROPIC_PROFILE']} (ANTHROPIC_PROFILE)"
    config = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "anthropic")
    return "sign-in stored by `ant auth login`" if os.path.isdir(config) else "none found"
