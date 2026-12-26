"""Transport abstractions, message chunking, and Telegram Update parsing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

from t3_companion.core.types import (
    IncomingCallback,
    IncomingMessage,
    IncomingUpdate,
    OutgoingMessage,
)

TELEGRAM_MAX_MESSAGE_LEN = 4096

UpdateHandler = Callable[[IncomingUpdate], Awaitable[None]]


class TelegramAPIError(RuntimeError):
    """Error raised when Telegram Bot API returns a non-OK response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class BotClient(Protocol):
    """Abstract client for outbound Telegram Bot API operations."""

    async def get_me(self) -> dict[str, Any]: ...

    async def send_message(self, chat_id: int, message: OutgoingMessage) -> list[int]: ...

    async def edit_message(
        self, chat_id: int, message_id: int, message: OutgoingMessage
    ) -> None: ...

    async def answer_callback(self, callback_id: str, text: str = "") -> None: ...

    async def send_document(
        self, chat_id: int, file_path: Path, caption: str = ""
    ) -> int: ...

    async def send_photo(self, chat_id: int, file_path: Path, caption: str = "") -> int: ...


class TelegramTransport(Protocol):
    """Abstract inbound transport delivering IncomingUpdate objects to CompanionEngine."""

    async def start(self, on_update: UpdateHandler) -> None: ...

    async def stop(self) -> None: ...


def split_telegram_message(text: str, max_len: int = TELEGRAM_MAX_MESSAGE_LEN) -> list[str]:
    """Split a long message into chunks <= max_len, preferring paragraph and line breaks."""
    if not text:
        return [""]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = window.rfind("\n\n")
        if split_at < max_len // 3:
            split_at = window.rfind("\n")
        if split_at < max_len // 3:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = max_len
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks or [""]


def parse_telegram_update(raw: dict[str, Any]) -> IncomingUpdate | None:
    """Parse a raw Telegram Update JSON dict into a normalized IncomingUpdate."""
    update_id = raw.get("update_id")
    if not isinstance(update_id, int):
        return None

    if "message" in raw and isinstance(raw["message"], dict):
        msg = raw["message"]
        sender = msg.get("from") or {}
        chat = msg.get("chat") or {}
        text = msg.get("text")
        if isinstance(text, str) and isinstance(sender.get("id"), int) and isinstance(chat.get("id"), int):
            return IncomingUpdate(
                update_id=update_id,
                message=IncomingMessage(
                    message_id=int(msg.get("message_id", 0)),
                    chat_id=int(chat["id"]),
                    chat_type=str(chat.get("type", "")),
                    user_id=int(sender["id"]),
                    username=str(sender.get("username") or sender.get("first_name") or ""),
                    text=text,
                    date=int(msg.get("date", 0)),
                ),
            )
        return IncomingUpdate(update_id=update_id)

    if "callback_query" in raw and isinstance(raw["callback_query"], dict):
        cb = raw["callback_query"]
        sender = cb.get("from") or {}
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        if isinstance(sender.get("id"), int) and isinstance(chat.get("id"), int):
            return IncomingUpdate(
                update_id=update_id,
                callback=IncomingCallback(
                    callback_id=str(cb.get("id", "")),
                    chat_id=int(chat["id"]),
                    chat_type=str(chat.get("type", "")),
                    message_id=int(msg.get("message_id", 0)),
                    user_id=int(sender["id"]),
                    username=str(sender.get("username") or sender.get("first_name") or ""),
                    data=str(cb.get("data", "")),
                ),
            )
        return IncomingUpdate(update_id=update_id)

    return IncomingUpdate(update_id=update_id)
