"""What the harness needs from a model provider, and nothing else.

Messages use the shape of the Anthropic Messages API (content blocks, tool_use and tool_result, `system` messages in the
middle of a conversation). An adapter for another provider translates from it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

Block = dict[str, Any]
Message = dict[str, Any]
Purpose = Literal["work", "summary", "review"]


@dataclass(frozen=True, slots=True)
class Request:
    model: str
    system: str
    tools: list[dict[str, Any]]
    messages: list[Message]
    max_tokens: int
    effort: str | None
    purpose: Purpose


@dataclass(frozen=True, slots=True)
class Usage:
    """Tokens by price class. `fresh` excludes cache reads and writes; adding them up gives the prompt size."""

    fresh: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0
    output: int = 0

    @property
    def prompt(self) -> int:
        return self.fresh + self.cache_read + self.cache_write + self.cache_write_1h

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Reply:
    content: list[Block]
    stop: str
    usage: Usage
    model: str  # the model that actually answered, which can differ from the one asked
    id: str = ""
    notes: dict[str, Any] = field(default_factory=dict)  # provider details worth logging


@dataclass(frozen=True, slots=True)
class Price:
    """US dollars per million tokens."""

    fresh: float
    output: float
    cache_read: float
    cache_write: float
    cache_write_1h: float

    def of(self, u: Usage) -> float:
        return (u.fresh * self.fresh + u.output * self.output + u.cache_read * self.cache_read
                + u.cache_write * self.cache_write + u.cache_write_1h * self.cache_write_1h) / 1e6


class Rejected(Exception):
    """The provider says this request can never succeed. Sending it again would fail the same way, so the harness must
    change the conversation, not retry."""


class Unavailable(Exception):
    """The provider could not answer now, after retries. The session is intact and can be resumed."""


class NotAllowed(Exception):
    """Credentials, billing or permissions. Only the user can fix it."""


class Cancelled(Exception):
    """The user interrupted the reply."""


class Model(Protocol):
    name: str
    window: int  # context size in tokens
    max_output: int
    system_notes: bool  # accepts role "system" inside `messages`
    cache_seconds: int  # how long the provider remembers a conversation that is not continued

    def send(self, request: Request, on_text: Callable[[str, str], None], cancelled: Callable[[], bool]) -> Reply:
        """`on_text(kind, text)` receives "text", "note" (a progress note) and "alive" (something arrived)."""
        ...

    def price(self, usage: Usage) -> Price | None: ...

    @property
    def priced(self) -> bool:
        """Is it known what this model costs? If not, no cost limit can be kept."""
        ...
