"""Core domain types, enums, and contracts for T3 Companion."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class PermissionLevel(StrEnum):
    """Four-tier operational permission model."""

    READ = "READ"
    ACTION = "ACTION"
    CONFIRM = "CONFIRM"
    DENY = "DENY"


class Priority(StrEnum):
    """Notification priority levels (CRITICAL bypasses quiet hours)."""

    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass(slots=True, frozen=True)
class InlineButton:
    """Telegram inline keyboard button (either callback_data or url)."""

    text: str
    callback_data: str | None = None
    url: str | None = None

    def to_telegram(self) -> dict[str, str]:
        if self.url:
            return {"text": self.text, "url": self.url}
        return {"text": self.text, "callback_data": self.callback_data or ""}


@dataclass(slots=True)
class OutgoingMessage:
    """Structured message returned by skills or notifications."""

    text: str
    buttons: list[list[InlineButton]] = field(default_factory=list)
    parse_mode: str | None = None
    disable_web_page_preview: bool = True


@dataclass(slots=True, frozen=True)
class IncomingMessage:
    """Normalized incoming text message (Telegram or Discord)."""

    message_id: int
    chat_id: int
    chat_type: str
    user_id: int
    username: str
    text: str
    date: int
    guild_id: int | None = None
    interaction_id: str = ""
    interaction_token: str = ""


@dataclass(slots=True, frozen=True)
class IncomingCallback:
    """Normalized incoming button/component callback (Telegram or Discord)."""

    callback_id: str
    chat_id: int
    chat_type: str
    message_id: int
    user_id: int
    username: str
    data: str
    guild_id: int | None = None
    interaction_token: str = ""


@dataclass(slots=True, frozen=True)
class IncomingUpdate:
    """Normalized inbound update envelope across transports."""

    update_id: int
    message: IncomingMessage | None = None
    callback: IncomingCallback | None = None
    channel: str = "telegram"


@dataclass(slots=True, frozen=True)
class CommandSpec:
    """Declarative specification for a bot command owned by a skill."""

    name: str  # without leading slash, e.g. "status"
    description: str
    permission: PermissionLevel
    usage: str = ""
    hidden: bool = False


@dataclass(slots=True, frozen=True)
class ToolSpec:
    """Declarative specification for an AI-callable structured tool."""

    name: str
    description: str
    permission: PermissionLevel
    parameters_schema: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Event:
    """Asynchronous event published on the internal EventBus."""

    topic: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "core"
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True, frozen=True)
class HealthStatus:
    """Health report returned by a skill or subsystem."""

    name: str
    ok: bool
    detail: str
