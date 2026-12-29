"""Official Discord REST API v10 client (stdlib HTTPS only, Slash Commands & ActionRow buttons)."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import secrets
import ssl
import urllib.error
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from t3_companion.core.types import CommandSpec, InlineButton, OutgoingMessage
from t3_companion.logging_setup import GLOBAL_REDACTOR
from t3_companion.transport.base import split_telegram_message
from t3_companion.transport.discord_commands import build_slash_commands_payload

logger = logging.getLogger(__name__)

DISCORD_MAX_MESSAGE_LEN = 2000


class DiscordAPIError(RuntimeError):
    """Error raised when Discord REST API returns a non-2xx response."""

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


def split_discord_message(text: str, max_len: int = DISCORD_MAX_MESSAGE_LEN) -> list[str]:
    """Split text cleanly under Discord's 2000-character message limit."""
    return split_telegram_message(text, max_len=max_len)


def build_discord_components(buttons: list[list[InlineButton]]) -> list[dict[str, Any]]:
    """Convert InlineButton rows into Discord ActionRow components (max 5 rows x 5 buttons)."""
    rows: list[dict[str, Any]] = []
    for row in buttons[:5]:
        comps: list[dict[str, Any]] = []
        for btn in row[:5]:
            label = (btn.text or "Action")[:80]
            if btn.url:
                comps.append({"type": 2, "style": 5, "label": label, "url": btn.url})
            else:
                cb = (btn.callback_data or "noop")[:100]
                style = 2  # Secondary gray
                if cb.startswith("confirm:yes:"):
                    style = 3  # Success green
                elif cb.startswith("confirm:no:") or label.startswith(("❌", "🛑")):
                    style = 4  # Danger red
                comps.append({"type": 2, "style": style, "label": label, "custom_id": cb})
        if comps:
            rows.append({"type": 1, "components": comps})
    return rows


def _component_pages(buttons: list[list[InlineButton]]) -> list[list[dict[str, Any]]]:
    rows = [row[i:i + 5] for row in buttons for i in range(0, len(row), 5)]
    if len(rows) > 5:
        # Compact sparse keyboards (e.g. ten individual reminder rows) before paging.
        flat = [btn for row in rows for btn in row]
        rows = [flat[i:i + 5] for i in range(0, len(flat), 5)]
    return [build_discord_components(rows[i:i + 5]) for i in range(0, len(rows), 5)]


@dataclass(slots=True)
class _Interaction:
    channel_id: int
    token: str
    private: bool
    replied: bool = False


@dataclass(slots=True)
class _Upload:
    payload: dict[str, Any]
    path: Path

    def encode(self) -> tuple[bytes, str]:
        boundary = secrets.token_hex(24)
        name = re.sub(r'[\x00-\x1f\x7f"\\]', '_', self.path.name)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        metadata = json.dumps(self.payload, ensure_ascii=False)
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
            f'Content-Type: application/json\r\n\r\n{metadata}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{name}"\r\n'
            f'Content-Type: {mime}\r\n\r\n'
        ).encode()
        with self.path.open("rb") as stream:
            data = stream.read(10 * 1024 * 1024 + 1)
        if len(data) > 10 * 1024 * 1024:
            raise DiscordAPIError("Discord attachment exceeds 10 MiB")
        return header + data + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


_COLORS = {"pr": 0x8250DF, "monitor": 0xE89122, "news": 0x259966, "mail": 0x367BC4,
           "t3": 0x6366F1, "browser": 0xDE6253, "reminder": 0xE1AD32}


class DiscordAPIClient:
    """Async-friendly official Discord REST API v10 client implementing BotClient."""

    def __init__(
        self,
        bot_token: str,
        *,
        base_url: str = "https://discord.com/api/v10",
        request_timeout: float = 25.0,
        max_retries: int = 3,
    ) -> None:
        self._token = bot_token
        GLOBAL_REDACTOR.register(bot_token)
        self._base_url = base_url.rstrip("/")
        self._timeout = request_timeout
        self._max_retries = max_retries
        self._ssl_ctx = ssl.create_default_context()
        self.application_id: str = ""
        self._dm_channel_cache: dict[int, int] = {}
        self._interaction: ContextVar[_Interaction | None] = ContextVar("interaction", default=None)

    def set_active_interaction(self, channel_id: int, token: str, *, private: bool) -> None:
        self._interaction.set(_Interaction(channel_id, token, private))

    async def finish_interaction(self) -> None:
        context = self._interaction.get()
        self._interaction.set(None)
        if context and not context.replied and self.application_id:
            try:
                await self.request("DELETE", f"/webhooks/{self.application_id}/{context.token}/messages/@original")
            except Exception as exc:
                logger.warning("Could not dismiss unused Discord response (%s)", type(exc).__name__)

    def _sync_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | list[Any] | _Upload | None = None,
    ) -> Any:
        url = f"{self._base_url}/{path.lstrip('/')}"
        content_type = "application/json"
        if isinstance(payload, _Upload):
            data, content_type = payload.encode()
        else:
            data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": "DiscordBot (https://github.com/Ostrov322/t3-companion, 0.1.0)",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            retry_after: float | None = None
            try:
                err_json = json.loads(raw_err)
                if "retry_after" in err_json:
                    retry_after = float(err_json["retry_after"])
            except Exception:
                pass
            raise DiscordAPIError(
                GLOBAL_REDACTOR.redact(f"Discord API HTTP {exc.code}: {raw_err[:240] or exc.reason}"),
                status_code=exc.code,
                retry_after=retry_after,
            ) from None
        except urllib.error.URLError as exc:
            raise DiscordAPIError(
                GLOBAL_REDACTOR.redact(f"Discord network error: {exc.reason}"),
                status_code=0,
            ) from None

    async def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | list[Any] | _Upload | None = None,
    ) -> Any:
        attempt = 0
        while True:
            attempt += 1
            try:
                return await asyncio.to_thread(self._sync_request, method, path, payload)
            except DiscordAPIError as exc:
                if exc.status_code == 429 and exc.retry_after and attempt <= self._max_retries:
                    wait_s = min(30.0, exc.retry_after + 0.25)
                    logger.warning("Discord 429 rate limit; waiting %.2fs", wait_s)
                    await asyncio.sleep(wait_s)
                    continue
                if exc.status_code in {0, 500, 502, 503, 504} and attempt <= self._max_retries:
                    await asyncio.sleep(min(8.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                raise

    async def get_me(self) -> dict[str, Any]:
        res = await self.request("GET", "/users/@me")
        if isinstance(res, dict) and res.get("id"):
            self.application_id = str(res["id"])
        return dict(res) if isinstance(res, dict) else {}

    async def sync_slash_commands(
        self, commands: list[CommandSpec], *, guild_id: int = 0
    ) -> int:
        if not self.application_id:
            await self.get_me()
        if not self.application_id:
            return 0
        payload = build_slash_commands_payload(commands)
        path = (
            f"/applications/{self.application_id}/guilds/{guild_id}/commands"
            if guild_id > 0
            else f"/applications/{self.application_id}/commands"
        )
        res = await self.request("PUT", path, payload)
        return len(res) if isinstance(res, list) else len(payload)

    async def defer_interaction(
        self, interaction_id: str, interaction_token: str, *, private: bool
    ) -> None:
        # Create a new private reply even on buttons from shared notification messages.
        await self.request(
            "POST", f"/interactions/{interaction_id}/{interaction_token}/callback",
            {"type": 5, "data": {"flags": 64} if private else {}},
        )

    async def open_dm_channel(self, user_id: int) -> int:
        cached = self._dm_channel_cache.get(user_id)
        if cached:
            return cached
        res = await self.request("POST", "/users/@me/channels", {"recipient_id": str(user_id)})
        cid = int(res["id"])
        self._dm_channel_cache[user_id] = cid
        return cid

    async def _send(
        self, chat_id: int, message: OutgoingMessage, *, edit_id: int | None = None,
        category: str | None = None, file: Path | None = None,
    ) -> list[int]:
        # Proactive messages never consume an in-flight command's deferred response.
        context = self._interaction.get() if category is None else None
        if context and (not self.application_id or context.channel_id != chat_id):
            raise DiscordAPIError("Missing or mismatched Discord interaction context")
        chunks = split_discord_message(message.text)
        pages = _component_pages(message.buttons)
        bodies: list[dict[str, Any]] = []
        for chunk in chunks:
            if category and chunk:
                bodies.append({"embeds": [{"description": chunk, "color": _COLORS.get(category, 0x5865F2)}]})
            else:
                bodies.append({"content": chunk})
        if pages:
            bodies[-1]["components"] = pages[0]
            for i, page in enumerate(pages[1:], 2):
                bodies.append({"content": f"{i}/{len(pages)}", "components": page})
        sent_ids = []
        for idx, body in enumerate(bodies):
            body["allowed_mentions"] = {"parse": []}
            method = "POST"
            if context:
                path = f"/webhooks/{self.application_id}/{context.token}"
                if not context.replied:
                    method = "PATCH"
                    path += "/messages/@original"
                elif context.private:
                    body["flags"] = 64
            else:
                path = f"/channels/{chat_id}/messages"
                if idx == 0 and edit_id is not None:
                    method = "PATCH"
                    path += f"/{edit_id}"
                    body.setdefault("components", [])
            result = await self.request(method, path, _Upload(body, file) if file and idx == 0 else body)
            if context:
                context.replied = True
            if isinstance(result, dict) and "id" in result:
                sent_ids.append(int(result["id"]))
        return sent_ids

    async def send_message(self, chat_id: int, message: OutgoingMessage) -> list[int]:
        return await self._send(chat_id, message)

    async def send_notification(self, chat_id: int, message: OutgoingMessage, category: str) -> None:
        await self._send(chat_id, message, category=category)

    async def edit_message(self, chat_id: int, message_id: int, message: OutgoingMessage) -> None:
        await self._send(chat_id, message, edit_id=message_id)

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        # Deferred component interactions are already acknowledged by the gateway.
        return None

    async def send_document(self, chat_id: int, file_path: Path, caption: str = "") -> int:
        ids = await self._send(chat_id, OutgoingMessage(caption), file=file_path)
        return ids[0] if ids else 0

    async def send_photo(self, chat_id: int, file_path: Path, caption: str = "") -> int:
        return await self.send_document(chat_id, file_path, caption)
