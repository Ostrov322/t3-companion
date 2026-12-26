"""Discord Gateway v10 WebSocket transport with heartbeat, resume, and slash/button dispatch."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any

from t3_companion.core.types import (
    CommandSpec,
    IncomingCallback,
    IncomingMessage,
    IncomingUpdate,
)
from t3_companion.transport.base import UpdateHandler
from t3_companion.transport.discord_api import DiscordAPIClient
from t3_companion.transport.discord_ws import AsyncWebSocketClient, WebSocketClosed

logger = logging.getLogger(__name__)

# Minimal Discord Gateway Intents:
# GUILDS (1<<0) | GUILD_MESSAGES (1<<9) | DIRECT_MESSAGES (1<<12) = 4609
# Optional MESSAGE_CONTENT (1<<15) = 32768 (only needed for plain text in guilds; slash commands don't need it!)
INTENTS_BASE = (1 << 0) | (1 << 9) | (1 << 12)
INTENT_MESSAGE_CONTENT = 1 << 15


def parse_discord_event(event_type: str, data: dict[str, Any]) -> IncomingUpdate | None:
    """Normalize Discord Gateway `INTERACTION_CREATE` and `MESSAGE_CREATE` into IncomingUpdate."""
    if event_type == "INTERACTION_CREATE":
        raw_id = str(data.get("id") or "")
        if not raw_id.isdigit():
            return None
        update_id = int(raw_id)
        itype = int(data.get("type", 0))
        token = str(data.get("token") or "")
        channel_id = int(data.get("channel_id") or 0)
        guild_raw = data.get("guild_id")
        guild_id = int(guild_raw) if guild_raw and str(guild_raw).isdigit() else None
        chat_type = "guild" if guild_id is not None else "private"

        member = data.get("member") or {}
        user = member.get("user") or data.get("user") or {}
        if not str(user.get("id", "")).isdigit() or channel_id <= 0:
            return None
        user_id = int(user["id"])
        username = str(user.get("username") or user.get("global_name") or "")

        if itype == 2:  # APPLICATION_COMMAND (Slash Command)
            cmd_data = data.get("data") or {}
            cmd_name = str(cmd_data.get("name") or "").strip().lower()
            if not cmd_name:
                return None
            options = cmd_data.get("options") or []
            arg_parts = [
                str(opt.get("value", "")).strip()
                for opt in options
                if isinstance(opt, dict) and str(opt.get("value", "")).strip()
            ]
            text = f"/{cmd_name}" + (f" {' '.join(arg_parts)}" if arg_parts else "")
            return IncomingUpdate(
                update_id=update_id,
                channel="discord",
                message=IncomingMessage(
                    message_id=update_id,
                    chat_id=channel_id,
                    chat_type=chat_type,
                    user_id=user_id,
                    username=username,
                    text=text,
                    date=0,
                    guild_id=guild_id,
                    interaction_id=raw_id,
                    interaction_token=token,
                ),
            )

        if itype == 3:  # MESSAGE_COMPONENT (Button click)
            comp_data = data.get("data") or {}
            custom_id = str(comp_data.get("custom_id") or "")
            msg = data.get("message") or {}
            msg_id = int(msg["id"]) if str(msg.get("id", "")).isdigit() else 0
            return IncomingUpdate(
                update_id=update_id,
                channel="discord",
                callback=IncomingCallback(
                    callback_id=raw_id,
                    chat_id=channel_id,
                    chat_type=chat_type,
                    message_id=msg_id,
                    user_id=user_id,
                    username=username,
                    data=custom_id,
                    guild_id=guild_id,
                    interaction_token=token,
                ),
            )
        return None

    if event_type == "MESSAGE_CREATE":
        author = data.get("author") or {}
        if author.get("bot"):
            return None
        raw_id = str(data.get("id") or "")
        channel_raw = str(data.get("channel_id") or "")
        user_raw = str(author.get("id") or "")
        content = str(data.get("content") or "").strip()
        if not (raw_id.isdigit() and channel_raw.isdigit() and user_raw.isdigit() and content):
            return None
        guild_raw = data.get("guild_id")
        guild_id = int(guild_raw) if guild_raw and str(guild_raw).isdigit() else None
        chat_type = "guild" if guild_id is not None else "private"
        return IncomingUpdate(
            update_id=int(raw_id),
            channel="discord",
            message=IncomingMessage(
                message_id=int(raw_id),
                chat_id=int(channel_raw),
                chat_type=chat_type,
                user_id=int(user_raw),
                username=str(author.get("username") or ""),
                text=content,
                date=0,
                guild_id=guild_id,
            ),
        )

    return None


class DiscordGatewayTransport:
    """Outbound-only Discord Gateway v10 transport with automatic heartbeat & resume."""

    def __init__(
        self,
        *,
        client: DiscordAPIClient,
        bot_token: str,
        gateway_url: str = "wss://gateway.discord.gg/?v=10&encoding=json",
        commands_to_sync: list[CommandSpec] | None = None,
        guild_id_for_slash_sync: int = 0,
        enable_message_content_intent: bool = False,
        max_concurrent_updates: int = 4,
    ) -> None:
        self._client = client
        self._token = bot_token
        self._gateway_url = gateway_url
        self._commands_to_sync = commands_to_sync or []
        self._guild_id_for_slash_sync = guild_id_for_slash_sync
        self._intents = INTENTS_BASE | (
            INTENT_MESSAGE_CONTENT if enable_message_content_intent else 0
        )
        self._sem = asyncio.Semaphore(max_concurrent_updates)
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._ws: AsyncWebSocketClient | None = None
        self._session_id: str | None = None
        self._resume_url: str | None = None
        self._seq: int | None = None

    async def start(self, on_update: UpdateHandler) -> None:
        if self._task is not None:
            return
        self._stopping = False
        try:
            me = await self._client.get_me()
            logger.info("Discord bot authenticated as %s", me.get("username", "unknown"))
            if self._commands_to_sync:
                count = await self._client.sync_slash_commands(
                    self._commands_to_sync, guild_id=self._guild_id_for_slash_sync
                )
                logger.info("Synced %d Discord slash commands", count)
        except Exception as exc:
            logger.warning("Discord startup getMe/slash sync failed: %s", exc)
        self._task = asyncio.create_task(self._gateway_loop(on_update), name="t3-discord-gateway")

    async def stop(self) -> None:
        self._stopping = True
        if self._ws is not None:
            await self._ws.close(1000, "shutdown")
            self._ws = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _heartbeat_loop(self, ws: AsyncWebSocketClient, interval_s: float) -> None:
        await asyncio.sleep(interval_s * random.uniform(0.1, 0.9))
        while not self._stopping:
            await ws.send_text(json.dumps({"op": 1, "d": self._seq}))
            await asyncio.sleep(interval_s)

    async def _dispatch_update(self, on_update: UpdateHandler, update: IncomingUpdate) -> None:
        async with self._sem:
            try:
                if update.message and update.message.interaction_id and update.message.interaction_token:
                    await self._client.defer_interaction(
                        update.message.interaction_id,
                        update.message.interaction_token,
                        is_component=False,
                    )
                    self._client.set_active_interaction(
                        update.message.chat_id, update.message.interaction_token
                    )
                elif update.callback and update.callback.interaction_token:
                    await self._client.defer_interaction(
                        update.callback.callback_id,
                        update.callback.interaction_token,
                        is_component=True,
                    )
                await on_update(update)
            except Exception as exc:
                logger.exception("Discord update handling failed: %s", exc)
            finally:
                if update.message:
                    self._client.clear_active_interaction(update.message.chat_id)

    async def _gateway_loop(self, on_update: UpdateHandler) -> None:
        backoff = 1.0
        inflight: set[asyncio.Task[None]] = set()
        try:
            while not self._stopping:
                hb_task: asyncio.Task[None] | None = None
                url = self._resume_url or self._gateway_url
                try:
                    ws = await AsyncWebSocketClient.connect(url)
                    self._ws = ws
                    backoff = 1.0

                    # Expect OP 10 HELLO
                    hello_raw = await asyncio.wait_for(ws.recv_text(), timeout=15.0)
                    hello = json.loads(hello_raw)
                    if hello.get("op") != 10:
                        raise ConnectionError(f"Expected Discord HELLO op=10, got {hello.get('op')}")
                    hb_interval_s = float((hello.get("d") or {}).get("heartbeat_interval", 41250)) / 1000.0
                    hb_task = asyncio.create_task(self._heartbeat_loop(ws, hb_interval_s))

                    if self._session_id and self._seq is not None:
                        await ws.send_text(
                            json.dumps(
                                {
                                    "op": 6,
                                    "d": {
                                        "token": self._token,
                                        "session_id": self._session_id,
                                        "seq": self._seq,
                                    },
                                }
                            )
                        )
                    else:
                        await ws.send_text(
                            json.dumps(
                                {
                                    "op": 2,
                                    "d": {
                                        "token": self._token,
                                        "intents": self._intents,
                                        "properties": {
                                            "os": "linux",
                                            "browser": "t3-companion",
                                            "device": "t3-companion",
                                        },
                                    },
                                }
                            )
                        )

                    while not self._stopping:
                        raw_msg = await ws.recv_text()
                        frame = json.loads(raw_msg)
                        op = frame.get("op")
                        if frame.get("s") is not None:
                            self._seq = int(frame["s"])

                        if op == 0:  # DISPATCH
                            etype = str(frame.get("t") or "")
                            edata = frame.get("d") or {}
                            if etype == "READY":
                                self._session_id = str(edata.get("session_id") or "")
                                rurl = str(edata.get("resume_gateway_url") or "")
                                if rurl:
                                    self._resume_url = f"{rurl.rstrip('/')}/?v=10&encoding=json"
                                logger.info("Discord Gateway READY (session established)")
                            elif etype in {"INTERACTION_CREATE", "MESSAGE_CREATE"}:
                                parsed = parse_discord_event(etype, edata)
                                if parsed is not None:
                                    task = asyncio.create_task(self._dispatch_update(on_update, parsed))
                                    inflight.add(task)
                                    task.add_done_callback(inflight.discard)
                        elif op == 1:  # Immediate heartbeat request
                            await ws.send_text(json.dumps({"op": 1, "d": self._seq}))
                        elif op == 7:  # RECONNECT
                            logger.info("Discord requested RECONNECT; resuming session")
                            break
                        elif op == 9:  # INVALID_SESSION
                            resumable = bool(frame.get("d"))
                            if not resumable:
                                self._session_id = None
                                self._resume_url = None
                                self._seq = None
                            await asyncio.sleep(2.0)
                            break
                except asyncio.CancelledError:
                    break
                except (WebSocketClosed, OSError, ConnectionError, TimeoutError) as exc:
                    logger.warning("Discord Gateway disconnected (%s); reconnecting in %.1fs", exc, backoff)
                    await asyncio.sleep(backoff + random.uniform(0.0, 0.5))
                    backoff = min(60.0, backoff * 2)
                except Exception as exc:
                    logger.warning("Unexpected Discord Gateway error (%s); retrying in %.1fs", exc, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(60.0, backoff * 2)
                finally:
                    if hb_task is not None:
                        hb_task.cancel()
                        try:
                            await hb_task
                        except asyncio.CancelledError:
                            pass
                    if self._ws is not None:
                        await self._ws.close()
                        self._ws = None
        finally:
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
