"""Regression tests for routing, interaction privacy and multi-transport upgrades."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, patch

from t3_companion.__main__ import main
from t3_companion.config import CompanionConfig, ConfigError
from t3_companion.core.engine import CompanionEngine, build_default_registry
from t3_companion.core.storage import SQLiteStorage, _MIGRATIONS
from t3_companion.core.types import IncomingMessage, IncomingUpdate, InlineButton, OutgoingMessage
from t3_companion.transport.discord_api import DiscordAPIClient, DiscordAPIError
from t3_companion.transport.discord_commands import (
    autocomplete_choices,
    build_slash_commands_payload,
    command_text,
)
from t3_companion.transport.discord_gateway import DiscordGatewayTransport, parse_discord_event
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport
from t3_companion.transport.polling import LongPollingTransport


def interaction(uid, command, *, user=22, callback=False):
    event = parse_discord_event("INTERACTION_CREATE", {
        "id": str(uid), "type": 3 if callback else 2, "token": f"reply-{uid}",
        "channel_id": "9001", "user": {"id": str(user)}, "guild_id": "7001",
        "message": {"id": "77"},
        "data": ({"custom_id": command} if callback else {
            "name": command.split(" ", 1)[0],
            "options": [{"name": "args", "value": command.partition(" ")[2]}],
        }),
    })
    assert event
    return event


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [10, 11, 10]
        cfg.discord.enabled = True
        cfg.discord.allowed_guild_ids = [7001]
        cfg.discord.allowed_user_ids = [22, 23, 22]
        cfg.discord.notify_channel_id = 8001
        cfg.discord.notification_channels = {"pr": 8002, "news": 0}
        self.tg, self.dc = DryRunBotClient(), DryRunBotClient()
        self.store = SQLiteStorage(":memory:")
        self.engine = CompanionEngine(
            config=cfg, storage=self.store, registry=build_default_registry(),
            transport=DryRunTransport(), bot_client=self.tg,
            extra_channels={"discord": (self.dc, DryRunTransport())},
        )
        await self.engine.registry.setup_all(self.engine.runtime)
        self.addCleanup(self.store.close)
        self.addAsyncCleanup(self.engine.registry.shutdown_all)

    async def test_v5_upgrade_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t3_companion.db"
            conn = sqlite3.connect(path)
            snowflake = 1300000000000000010
            with conn:
                for version, sql in _MIGRATIONS:
                    if version <= 5:
                        conn.executescript(sql)
                        conn.execute("INSERT INTO schema_migrations VALUES (?, 1)", (version,))
                conn.execute("INSERT INTO processed_updates VALUES (101, 1), (?, 1)", (snowflake,))
                conn.execute("INSERT INTO reminders VALUES (1,'r',2,?,'text',1,'pending',1)", (snowflake,))
            conn.close()
            config = Path(d) / "backup.toml"
            config.write_text(f'[app]\ndata_dir = "{d}"\n[telegram]\nallowed_user_ids = [10]\n')
            snapshot = Path(d) / "snapshot.db"
            self.assertEqual(main(["backup", "-c", str(config), "-o", str(snapshot)]), 0)
            for db in (path, snapshot):
                copied = sqlite3.connect(db)
                self.assertEqual(copied.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0], 5)
                self.assertEqual(copied.execute("SELECT COUNT(*) FROM processed_updates").fetchone()[0], 2)
                copied.close()
            store = SQLiteStorage(path)
            self.addCleanup(store.close)
            self.assertEqual(store.get_reminder(1).channel, "discord")
            self.assertFalse(store.mark_update_processed(snowflake, "discord"))
            self.assertTrue(store.mark_update_processed(101, "discord"))
            self.assertTrue(store.mark_update_processed(99, "telegram"))
            self.assertEqual(store.prune_processed_updates(1), 2)
            self.assertEqual(store.get_last_update_id("discord"), snowflake)
            poll = LongPollingTransport(AsyncMock(), store)
            await poll.start(self.engine.handle_update)
            try:
                self.assertEqual(poll._offset, 102)
            finally:
                await poll.stop()

    async def test_broadcast_once_per_destination_and_private_mail(self):
        for category, expected in [("general", [8001]), ("pr", [8002]), ("news", [22, 23]),
                                   ("mail", [22, 23]), ("monitor", [8001])]:
            self.tg.sent.clear()
            self.dc.sent.clear()
            self.assertTrue(await self.engine.notifications.notify("test", category=category))
            self.assertEqual([x.chat_id for x in self.tg.sent], [10, 11])
            self.assertEqual([x.chat_id for x in self.dc.sent], expected)
        self.engine.config.telegram.enabled = False
        self.dc.sent.clear()
        await self.engine.notifications.notify("test", category="pr")
        self.assertEqual([x.chat_id for x in self.dc.sent], [8002])

    async def test_discord_dm_failure_never_falls_back_to_public(self):
        client = DiscordAPIClient("test")
        client.open_dm_channel = AsyncMock(side_effect=[DiscordAPIError("blocked"), 1023])
        client.request = AsyncMock(return_value={"id": "1"})
        self.engine.channels["discord"] = (client, DryRunTransport())
        await self.engine.notifications.notify("mail", category="mail")
        client.request.assert_awaited_once()
        _, path, body = client.request.await_args.args
        self.assertEqual(path, "/channels/1023/messages")
        self.assertEqual(body["embeds"][0]["description"], "mail")
        self.assertEqual(body["allowed_mentions"]["parse"], [])

    async def test_only_owner_can_list_cancel_and_receive_reminders(self):
        await self.engine.handle_update(interaction(1, "remind 5m private-DC"))
        await self.engine.handle_update(IncomingUpdate(1, message=IncomingMessage(
            1, 10, "private", 10, "", "/remind 5m private-TG", 0)))
        self.assertEqual(len(self.store.list_reminders()), 2)
        await self.engine.handle_update(interaction(2, "tasks", user=23))
        self.assertNotIn("private-", self.dc.sent[-1].message.text)
        await self.engine.handle_update(interaction(3, "reminders:cancel:1", user=23, callback=True))
        self.assertEqual(self.store.get_reminder(1).status, "pending")
        await self.engine.handle_update(interaction(4, "tasks"))
        self.assertIn("private-DC", self.dc.sent[-1].message.text)
        self.assertNotIn("private-TG", self.dc.sent[-1].message.text)
        self.tg.sent.clear()
        self.dc.sent.clear()
        skill = self.engine.registry.get_skill("reminders")
        for rem in self.store.list_reminders():
            await skill._fire_reminder(self.store.get_job(rem.job_id).payload)
        self.assertEqual([r.chat_id for r in self.dc.sent], [22])
        self.assertEqual([r.chat_id for r in self.tg.sent], [10])
        self.assertIn("private-DC", self.dc.sent[0].message.text)
        self.assertIn("private-TG", self.tg.sent[0].message.text)

    async def test_tasks_pagination_and_revoked_owner(self):
        for i in range(11):
            await self.engine.handle_update(interaction(i + 1, f"remind 5m task-{i}"))
        await self.engine.handle_update(interaction(12, "tasks"))
        buttons = self.dc.sent[-1].message.buttons
        self.assertEqual(len(buttons), 11)
        await self.engine.handle_update(interaction(13, buttons[-1][0].callback_data, callback=True))
        self.assertIn("task-10", self.dc.sent[-1].message.text)
        self.engine.config.discord.allowed_user_ids = [23]
        self.dc.sent.clear()
        skill = self.engine.registry.get_skill("reminders")
        await skill._fire_reminder({"reminder_id": 1, "chat_id": 8001, "text": "legacy"})
        self.assertFalse(self.dc.sent)
        self.assertFalse(self.tg.sent)

    def test_bad_channel_overrides(self):
        for bad in [{"mail": 123}, {"reminder": 123}, {"pr": -1}, {"pr": True}, {"news": "0"}]:
            cfg = CompanionConfig()
            cfg.telegram.allowed_user_ids = [10]
            cfg.discord.notification_channels = bad
            with self.assertRaisesRegex(ConfigError, "notification_channels"):
                cfg.validate()


class DiscordTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = DiscordAPIClient("test")
        self.client.application_id = "app"
        self.gateway = DiscordGatewayTransport(client=self.client, bot_token="test")

    async def test_parallel_slash_and_button_replies_never_go_public(self):
        self.client.request = AsyncMock(return_value={"id": "1"})
        barrier = asyncio.Barrier(2)

        async def handler(update):
            await barrier.wait()
            message = OutgoingMessage(str(update.update_id) * 2100)
            if update.callback:
                await self.client.edit_message(9001, 77, message)
            else:
                await self.client.send_message(9001, message)

        await asyncio.gather(*(
            self.gateway._dispatch_update(handler, event) for event in [
                interaction(1, "mail"), interaction(2, "core:toggle_lang:", callback=True)]))
        self.assertEqual(self.client.request.await_count, 6)
        for call in self.client.request.await_args_list:
            method, path, body = call.args
            if path.startswith("/interactions"):
                self.assertEqual(body, {"type": 5, "data": {"flags": 64}})
            else:
                self.assertIn(f"/webhooks/app/reply-{body['content'][0]}", path)
                if method == "POST":
                    self.assertEqual(body["flags"], 64)
                else:
                    self.assertTrue(path.endswith("/@original"))

    async def test_guild_message_does_not_invoke_commands(self):
        handler = AsyncMock()
        event = parse_discord_event("MESSAGE_CREATE", {"id": "31", "guild_id": "7001",
            "channel_id": "9001", "author": {"id": "22"}, "content": "/mail"})
        await self.gateway._dispatch_update(handler, event)
        handler.assert_not_awaited()

    async def test_all_buttons_survive_compaction_and_overflow(self):
        self.client.request = AsyncMock(return_value={"id": "1"})
        for count in (10, 26):
            self.client.request.reset_mock()
            buttons = [[InlineButton("cancel", callback_data=str(i))] for i in range(count)]
            await self.client.send_message(123, OutgoingMessage("tasks", buttons))
            ids = []
            for call in self.client.request.await_args_list:
                rows = call.args[2]["components"]
                self.assertLessEqual(len(rows), 5)
                for row in rows:
                    self.assertLessEqual(len(row["components"]), 5)
                    ids.extend(c["custom_id"] for c in row["components"])
            self.assertEqual(ids, list(map(str, range(count))))

    async def test_file_and_photo_multipart(self):
        with tempfile.TemporaryDirectory() as d, patch("urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b'{"id":"55"}'
            for ext, upload in [("png", self.client.send_photo), ("txt", self.client.send_document)]:
                path = Path(d) / ("file.\"\n." + ext)
                path.write_bytes(b"abc\x00\xff")
                self.assertEqual(await upload(123, path, "caption"), 55)
                req = send.call_args.args[0]
                header = f"Content-Type: {req.get_header('Content-type')}\r\n\r\n".encode()
                msg = BytesParser(policy=policy.default).parsebytes(header + req.data)
                metadata, part = msg.iter_parts()
                self.assertEqual(json.loads(metadata.get_payload())["content"], "caption")
                self.assertEqual(part.get_param("name", header="content-disposition"), "files[0]")
                self.assertEqual(part.get_payload(decode=True), path.read_bytes())
                self.assertEqual(part.get_filename(), f"file.__.{ext}")

    async def test_real_engine_authorizes_before_defer_and_finishes_buttons(self):
        cfg = CompanionConfig()
        cfg.telegram.enabled = False
        cfg.discord.enabled = True
        cfg.discord.allowed_guild_ids = [7001]
        cfg.discord.allowed_user_ids = [22]
        self.client.request = AsyncMock(return_value={"id": "1"})
        store = SQLiteStorage(":memory:")
        self.addCleanup(store.close)
        engine = CompanionEngine(config=cfg, storage=store, registry=build_default_registry(),
                                 bot_client=self.client, transport=self.gateway, primary_channel="discord")
        await engine.registry.setup_all(engine.runtime)
        self.addAsyncCleanup(engine.registry.shutdown_all)
        dispatch = self.gateway._dispatch_update
        await dispatch(engine.handle_update, interaction(1, "mail", user=24))
        cfg.discord.allowed_guild_ids = []
        await dispatch(engine.handle_update, interaction(2, "mail"))
        self.client.request.assert_not_awaited()
        cfg.discord.allowed_guild_ids = [7001]
        await dispatch(engine.handle_update, interaction(3, "core:missing:", callback=True))
        self.assertIn("недоступна", self.client.request.await_args.args[2]["content"])
        with patch.object(engine.registry.get_skill("gmail"), "handle_command",
                          AsyncMock(side_effect=RuntimeError("private-error"))):
            with self.assertLogs(level="ERROR"):
                await dispatch(engine.handle_update, interaction(4, "core:cmd:mail", callback=True))
        self.assertEqual(store.recent_audit()[0]["outcome"], "error")
        method, path, body = self.client.request.await_args.args
        self.assertEqual((method, path), ("PATCH", "/webhooks/app/reply-4/messages/@original"))
        self.assertNotIn("private-error", body["content"])
        for category in ("browser", "t3", "reminder"):
            self.client.open_dm_channel = AsyncMock(return_value=1111)
            await engine.notifications.notify(category, category=category, channel="discord", chat_id=22)
            self.assertEqual(self.client.request.await_args.args[1], "/channels/1111/messages")

    async def test_missing_heartbeat_ack_interrupts_stalled_read(self):
        ws = AsyncMock()
        ws.recv_text.side_effect = asyncio.Event().wait
        ack = asyncio.Event()
        ack.set()
        beat = asyncio.create_task(self.gateway._heartbeat_loop(ws, 0.01, ack))
        with self.assertRaisesRegex(ConnectionError, "acknowledged"):
            await asyncio.wait_for(self.gateway._receive(ws, beat), 1)
        ws.send_text.assert_awaited_once()

    def test_native_options_and_autocomplete(self):
        self.assertEqual(command_text({"name": "news", "options": None}), "/news")
        self.assertEqual(autocomplete_choices({"name": "settings", "options": None}), [])
        self.assertEqual(command_text({"name": "news", "options": [
            {"name": "source", "value": "@handle"}]}), "/news add @handle")
        commands = build_slash_commands_payload(build_default_registry().all_commands())
        options = {c["name"]: c.get("options", []) for c in commands}
        self.assertEqual(options["mail"][0]["type"], 4)
        self.assertEqual(options["mail"][0]["max_value"], 50)
        self.assertTrue(options["pr"][0]["choices"])
        self.assertEqual(command_text({"name": "remind", "options": [
            {"name": "text", "value": "check mail"}, {"name": "when", "value": "1h"}]}),
            "/remind 1h check mail")
        self.assertEqual(command_text({"name": "memory", "options": [
            {"name": "value", "value": "clear"}]}), "/memory")
        choices = autocomplete_choices({"name": "settings", "options": [
            {"name": "setting", "value": "tz"}, {"name": "value", "value": "moscow"}]})
        self.assertIn({"name": "Europe/Moscow", "value": "Europe/Moscow"}, choices)
