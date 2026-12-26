"""Official Discord REST API v10 client (stdlib HTTPS only, Slash Commands & ActionRow buttons)."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from t3_companion.core.types import CommandSpec, InlineButton, OutgoingMessage
from t3_companion.logging_setup import GLOBAL_REDACTOR
from t3_companion.transport.base import split_telegram_message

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


def build_slash_commands_payload(commands: list[CommandSpec]) -> list[dict[str, Any]]:
    """Convert registered CommandSpecs into Discord Slash Command definitions."""
    payload: list[dict[str, Any]] = []
    for spec in commands:
        if spec.hidden:
            continue
        entry: dict[str, Any] = {
            "name": spec.name.lower()[:32],
            "description": (spec.description or spec.name)[:100],
            "type": 1,
        }
        if spec.usage:
            entry["options"] = [
                {
                    "type": 3,  # STRING
                    "name": "args",
                    "description": spec.usage[:100],
                    "required": False,
                }
            ]
        payload.append(entry)
    return payload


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
        # Tracks active deferred interaction tokens per channel for native slash-command replies
        self._pending_interaction_tokens: dict[int, str] = {}

    def set_active_interaction(self, channel_id: int, interaction_token: str) -> None:
        if interaction_token:
            self._pending_interaction_tokens[channel_id] = interaction_token

    def clear_active_interaction(self, channel_id: int) -> None:
        self._pending_interaction_tokens.pop(channel_id, None)

    def _sync_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | list[Any] | None = None,
    ) -> Any:
        url = f"{self._base_url}/{path.lstrip('/')}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": "DiscordBot (https://github.com/Ostrov322/t3-companion, 0.1.0)",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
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
        payload: dict[str, Any] | list[Any] | None = None,
    ) -> Any:
        attempt = 0
        while True:
            attempt += 1
            try:
                return await asyncio.to_thread(self._sync_request, method, path, payload)
            except DiscordAPIError as exc:
                if exc.status_code == 429 and exc.retry_after and attempt <= self._max_retries:
                    wait_s = min(30.0, exc.retry_after + 0.25)
                    logger.warning("Discord 429 rate limit on %s; waiting %.2fs", path, wait_s)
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
        self, interaction_id: str, interaction_token: str, *, is_component: bool = False
    ) -> None:
        # Type 5 = DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE, Type 6 = DEFERRED_UPDATE_MESSAGE
        cb_type = 6 if is_component else 5
        await self.request(
            "POST",
            f"/interactions/{interaction_id}/{interaction_token}/callback",
            {"type": cb_type},
        )

    async def open_dm_channel(self, user_id: int) -> int:
        cached = self._dm_channel_cache.get(user_id)
        if cached:
            return cached
        res = await self.request("POST", "/users/@me/channels", {"recipient_id": str(user_id)})
        cid = int(res["id"])
        self._dm_channel_cache[user_id] = cid
        return cid

    async def send_message(self, chat_id: int, message: OutgoingMessage) -> list[int]:
        chunks = split_discord_message(message.text)
        components = build_discord_components(message.buttons) if message.buttons else []
        sent_ids: list[int] = []

        # If responding to a deferred interaction in this channel, edit the @original slot first
        interaction_token = self._pending_interaction_tokens.pop(chat_id, None)
        for idx, chunk in enumerate(chunks):
            body: dict[str, Any] = {"content": chunk}
            if idx == len(chunks) - 1 and components:
                body["components"] = components

            if interaction_token and self.application_id:
                if idx == 0:
                    res = await self.request(
                        "PATCH",
                        f"/webhooks/{self.application_id}/{interaction_token}/messages/@original",
                        body,
                    )
                else:
                    res = await self.request(
                        "POST",
                        f"/webhooks/{self.application_id}/{interaction_token}",
                        body,
                    )
            else:
                res = await self.request("POST", f"/channels/{chat_id}/messages", body)

            if isinstance(res, dict) and "id" in res:
                sent_ids.append(int(res["id"]))
        return sent_ids

    async def edit_message(
        self, chat_id: int, message_id: int, message: OutgoingMessage
    ) -> None:
        chunks = split_discord_message(message.text)
        components = build_discord_components(message.buttons) if message.buttons else []
        body: dict[str, Any] = {"content": chunks[0], "components": components}
        await self.request("PATCH", f"/channels/{chat_id}/messages/{message_id}", body)
        for extra in chunks[1:]:
            await self.request("POST", f"/channels/{chat_id}/messages", {"content": extra})

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        # Deferred component interactions are already acknowledged in DiscordGatewayTransport
        return None

    async def send_document(
        self, chat_id: int, file_path: Path, caption: str = ""
    ) -> int:
        text = f"{caption}\n`{file_path.name}`".strip()
        ids = await self.send_message(chat_id, OutgoingMessage(text=text))
        return ids[0] if ids else 0

    async def send_photo(self, chat_id: int, file_path: Path, caption: str = "") -> int:
        return await self.send_document(chat_id, file_path, caption)
