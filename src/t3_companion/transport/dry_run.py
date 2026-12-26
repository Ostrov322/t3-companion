"""Dry-run transport and in-memory bot client for local offline testing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from t3_companion.core.types import (
    IncomingCallback,
    IncomingMessage,
    IncomingUpdate,
    OutgoingMessage,
)
from t3_companion.transport.base import UpdateHandler, split_telegram_message


@dataclass(slots=True)
class SentRecord:
    message_id: int
    chat_id: int
    message: OutgoingMessage
    edited: bool = False


class DryRunBotClient:
    """Records all outbound messages in memory without touching Telegram servers."""

    def __init__(self, *, echo: bool = False) -> None:
        self._echo = echo
        self._next_id = 1
        self.sent: list[SentRecord] = []
        self.answered_callbacks: list[tuple[str, str]] = []
        self.documents: list[tuple[int, str, str]] = []

    async def get_me(self) -> dict[str, Any]:
        return {"id": 0, "is_bot": True, "username": "t3_companion_dryrun"}

    async def send_message(self, chat_id: int, message: OutgoingMessage) -> list[int]:
        ids: list[int] = []
        chunks = split_telegram_message(message.text)
        for idx, chunk in enumerate(chunks):
            mid = self._next_id
            self._next_id += 1
            msg_copy = OutgoingMessage(
                text=chunk,
                buttons=message.buttons if idx == len(chunks) - 1 else [],
                parse_mode=message.parse_mode,
                disable_web_page_preview=message.disable_web_page_preview,
            )
            self.sent.append(SentRecord(message_id=mid, chat_id=chat_id, message=msg_copy))
            ids.append(mid)
            if self._echo:
                print(f"\n[BOT -> chat {chat_id} #{mid}]\n{chunk}")
                if msg_copy.buttons:
                    btn_labels = [
                        " | ".join(f"[{b.text}]({b.callback_data or b.url})" for b in row)
                        for row in msg_copy.buttons
                    ]
                    print("Buttons:\n  " + "\n  ".join(btn_labels))
        return ids

    async def edit_message(
        self, chat_id: int, message_id: int, message: OutgoingMessage
    ) -> None:
        for rec in self.sent:
            if rec.chat_id == chat_id and rec.message_id == message_id:
                rec.message = message
                rec.edited = True
                if self._echo:
                    print(f"\n[BOT EDIT -> chat {chat_id} #{message_id}]\n{message.text}")
                return
        await self.send_message(chat_id, message)

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.answered_callbacks.append((callback_id, text))

    async def send_document(
        self, chat_id: int, file_path: Path, caption: str = ""
    ) -> int:
        mid = self._next_id
        self._next_id += 1
        self.documents.append((chat_id, str(file_path), caption))
        return mid

    async def send_photo(self, chat_id: int, file_path: Path, caption: str = "") -> int:
        return await self.send_document(chat_id, file_path, caption)


class DryRunTransport:
    """In-process transport allowing deterministic injection of messages and callbacks."""

    def __init__(self) -> None:
        self._on_update: UpdateHandler | None = None
        self._next_update_id = 1
        self._next_message_id = 1

    async def start(self, on_update: UpdateHandler) -> None:
        self._on_update = on_update

    async def stop(self) -> None:
        self._on_update = None

    async def inject_text(
        self,
        text: str,
        *,
        user_id: int = 123456789,
        chat_id: int = 123456789,
        chat_type: str = "private",
        username: str = "owner",
        update_id: int | None = None,
    ) -> int:
        if self._on_update is None:
            raise RuntimeError("DryRunTransport is not started")
        uid = update_id if update_id is not None else self._next_update_id
        self._next_update_id = max(self._next_update_id, uid + 1)
        mid = self._next_message_id
        self._next_message_id += 1
        update = IncomingUpdate(
            update_id=uid,
            message=IncomingMessage(
                message_id=mid,
                chat_id=chat_id,
                chat_type=chat_type,
                user_id=user_id,
                username=username,
                text=text,
                date=0,
            ),
        )
        await self._on_update(update)
        return uid

    async def inject_callback(
        self,
        data: str,
        *,
        user_id: int = 123456789,
        chat_id: int = 123456789,
        chat_type: str = "private",
        message_id: int = 1,
        username: str = "owner",
        update_id: int | None = None,
    ) -> int:
        if self._on_update is None:
            raise RuntimeError("DryRunTransport is not started")
        uid = update_id if update_id is not None else self._next_update_id
        self._next_update_id = max(self._next_update_id, uid + 1)
        update = IncomingUpdate(
            update_id=uid,
            callback=IncomingCallback(
                callback_id=f"cb_{uid}",
                chat_id=chat_id,
                chat_type=chat_type,
                message_id=message_id,
                user_id=user_id,
                username=username,
                data=data,
            ),
        )
        await self._on_update(update)
        return uid
