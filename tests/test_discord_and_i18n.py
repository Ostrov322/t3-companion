"""Tests for zero-dependency Discord transport (RFC 6455 WS, Slash Commands, Buttons, Auth) and EN/RU i18n."""

from __future__ import annotations

import asyncio
import struct
import unittest

from t3_companion.config import CompanionConfig, ConfigError
from t3_companion.core.engine import CompanionEngine, build_default_registry
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import CommandSpec, InlineButton, PermissionLevel
from t3_companion.logging_setup import SecretRedactor
from t3_companion.transport.discord_api import (
    build_discord_components,
    build_slash_commands_payload,
    split_discord_message,
)
from t3_companion.transport.discord_gateway import parse_discord_event
from t3_companion.transport.discord_ws import (
    OP_PING,
    OP_TEXT,
    AsyncWebSocketClient,
    compute_accept_key,
)
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


def _encode_server_frame(opcode: int, payload: bytes) -> bytes:
    first = 0x80 | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        return bytes([first, n]) + payload
    return bytes([first, 126]) + struct.pack("!H", n) + payload


class DiscordAndI18nTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdlib_rfc6455_websocket_handshake_ping_pong_and_text(self) -> None:
        received_by_server: list[str] = []

        async def _ws_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                req_line = await reader.readline()
                assert b"GET /?v=10" in req_line
                sec_key = ""
                while True:
                    line = await reader.readline()
                    if line in {b"\r\n", b"\n", b""}:
                        break
                    s = line.decode("latin-1").strip()
                    if s.lower().startswith("sec-websocket-key:"):
                        sec_key = s.split(":", 1)[1].strip()
                accept = compute_accept_key(sec_key)
                writer.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                await writer.drain()

                # Send PING followed by TEXT frame
                writer.write(_encode_server_frame(OP_PING, b"hb"))
                writer.write(_encode_server_frame(OP_TEXT, b'{"op":10,"d":{"heartbeat_interval":41250}}'))
                await writer.drain()

                # Read client frames: expect PONG + masked TEXT
                for _ in range(2):
                    hdr = await reader.readexactly(2)
                    opcode = hdr[0] & 0x0F
                    masked = bool(hdr[1] & 0x80)
                    length = hdr[1] & 0x7F
                    assert masked
                    mask = await reader.readexactly(4)
                    raw = await reader.readexactly(length)
                    unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(raw))
                    if opcode == OP_TEXT:
                        received_by_server.append(unmasked.decode("utf-8"))
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_ws_handler, "127.0.0.1", 0)
        port = int(server.sockets[0].getsockname()[1])
        try:
            ws = await AsyncWebSocketClient.connect(f"ws://127.0.0.1:{port}/?v=10")
            try:
                msg = await asyncio.wait_for(ws.recv_text(), timeout=3.0)
                self.assertIn("heartbeat_interval", msg)
                await ws.send_text('{"op":2}')
                await asyncio.sleep(0.05)
                self.assertEqual(received_by_server, ['{"op":2}'])
            finally:
                await ws.close()
        finally:
            server.close()
            await server.wait_closed()

    def test_discord_chunking_components_slash_commands_and_redaction(self) -> None:
        chunks = split_discord_message("A " * 1500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 2000 for c in chunks))

        rows = build_discord_components(
            [
                [
                    InlineButton("✅ Confirm", callback_data="confirm:yes:tok1"),
                    InlineButton("❌ Cancel", callback_data="confirm:no:tok1"),
                    InlineButton("🌐 Open", url="https://example.com"),
                ]
            ]
        )
        self.assertEqual(len(rows), 1)
        styles = [c["style"] for c in rows[0]["components"]]
        self.assertEqual(styles, [3, 4, 5])

        slash = build_slash_commands_payload(
            [
                CommandSpec("status", "Show status", PermissionLevel.READ),
                CommandSpec("news", "AI news", PermissionLevel.READ, usage="[@handle]"),
            ]
        )
        self.assertEqual(len(slash), 2)
        self.assertNotIn("options", slash[0])
        self.assertEqual(slash[1]["options"][0]["name"], "action")

        # Discord bot token pattern redacted automatically (assembled dynamically so secret scanners ignore test fixture)
        fake_discord_token = ".".join(["M" + "T" * 23, "A" * 6, "0" * 30])
        redactor = SecretRedactor()
        self.assertNotIn(fake_discord_token, redactor.redact(f"Auth: Bot {fake_discord_token}"))

    def test_parse_discord_interactions_and_config_validation(self) -> None:
        slash_upd = parse_discord_event(
            "INTERACTION_CREATE",
            {
                "id": "1300000000000000001",
                "type": 2,
                "token": "inter-tok",
                "channel_id": "200000000000000001",
                "guild_id": "300000000000000001",
                "member": {"user": {"id": "400000000000000001", "username": "builder"}},
                "data": {"name": "news", "options": [{"name": "args", "value": "@elonmusk"}]},
            },
        )
        assert slash_upd is not None and slash_upd.message is not None
        self.assertEqual(slash_upd.channel, "discord")
        self.assertEqual(slash_upd.message.text, "/news @elonmusk")
        self.assertEqual(slash_upd.message.guild_id, 300000000000000001)

        btn_upd = parse_discord_event(
            "INTERACTION_CREATE",
            {
                "id": "1300000000000000002",
                "type": 3,
                "token": "btn-tok",
                "channel_id": "200000000000000001",
                "user": {"id": "400000000000000001", "username": "builder"},
                "message": {"id": "500000000000000001"},
                "data": {"custom_id": "core:toggle_lang:"},
            },
        )
        assert btn_upd is not None and btn_upd.callback is not None
        self.assertEqual(btn_upd.callback.data, "core:toggle_lang:")
        self.assertIsNone(btn_upd.callback.guild_id)

        cfg = CompanionConfig()
        cfg.telegram.enabled = False
        cfg.discord.enabled = True
        cfg.discord.allowed_user_ids = []
        with self.assertRaises(ConfigError):
            cfg.validate()

        cfg.discord.allowed_user_ids = [400000000000000001]
        cfg.app.language = "fr"
        with self.assertRaises(ConfigError):
            cfg.validate()

    async def test_discord_channel_auth_and_live_en_ru_language_switching(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = False
        cfg.app.language = "en"
        cfg.telegram.enabled = False
        cfg.discord.enabled = True
        cfg.discord.allowed_user_ids = [400000000000000001]
        cfg.discord.allowed_guild_ids = [300000000000000001]

        store = SQLiteStorage(":memory:")
        d_client = DryRunBotClient()
        d_transport = DryRunTransport()
        engine = CompanionEngine(
            config=cfg,
            storage=store,
            bot_client=d_client,
            transport=d_transport,
            registry=build_default_registry(),
            primary_channel="discord",
        )
        await engine.start()
        try:
            # Unauthorized guild rejected
            bad_guild = parse_discord_event(
                "INTERACTION_CREATE",
                {
                    "id": "1300000000000000010",
                    "type": 2,
                    "channel_id": "200000000000000001",
                    "guild_id": "999999999999999999",
                    "member": {"user": {"id": "400000000000000001", "username": "builder"}},
                    "data": {"name": "start"},
                },
            )
            assert bad_guild is not None
            await engine.handle_update(bad_guild)
            self.assertEqual(len(d_client.sent), 0)

            # Authorized DM in English
            ok_start = parse_discord_event(
                "INTERACTION_CREATE",
                {
                    "id": "1300000000000000011",
                    "type": 2,
                    "channel_id": "200000000000000001",
                    "user": {"id": "400000000000000001", "username": "builder"},
                    "data": {"name": "start"},
                },
            )
            assert ok_start is not None
            await engine.handle_update(ok_start)
            self.assertIn("Language: EN", d_client.sent[-1].message.text)
            self.assertIn("Choose an action", d_client.sent[-1].message.text)

            # Live toggle EN -> RU via button callback
            toggle_cb = parse_discord_event(
                "INTERACTION_CREATE",
                {
                    "id": "1300000000000000012",
                    "type": 3,
                    "channel_id": "200000000000000001",
                    "user": {"id": "400000000000000001", "username": "builder"},
                    "message": {"id": "1"},
                    "data": {"custom_id": "core:toggle_lang:"},
                },
            )
            assert toggle_cb is not None
            await engine.handle_update(toggle_cb)
            self.assertIn("Настройки ассистента", d_client.sent[-1].message.text)

            # Switch back RU -> EN via command
            lang_en = parse_discord_event(
                "INTERACTION_CREATE",
                {
                    "id": "1300000000000000013",
                    "type": 2,
                    "channel_id": "200000000000000001",
                    "user": {"id": "400000000000000001", "username": "builder"},
                    "data": {"name": "settings", "options": [{"name": "args", "value": "lang en"}]},
                },
            )
            assert lang_en is not None
            await engine.handle_update(lang_en)
            self.assertIn("Language switched to English", d_client.sent[-1].message.text)
        finally:
            await engine.stop()
            store.close()


if __name__ == "__main__":
    unittest.main()
