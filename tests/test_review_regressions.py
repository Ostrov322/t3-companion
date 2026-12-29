"""Offline regression coverage for reliability and privacy boundaries."""

import asyncio
import io
import json
import logging
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from t3_companion.config import CompanionConfig, ConfigError, GmailConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.core.scheduler import Scheduler
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import IncomingMessage, IncomingUpdate
from t3_companion.integrations.ai_router import _tool_arguments
from t3_companion.integrations.browser_runtime import has_active_vnc_connections
from t3_companion.integrations.gmail_client import OfficialGmailClient
from t3_companion.logging_setup import RedactingFilter, SecretRedactor
from t3_companion.skills.news_skill import _validate_feed_url


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_exception_and_stack_redacted_by_real_handler(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        secrets = SecretRedactor()
        secrets.register("sample-private-value")
        handler.addFilter(RedactingFilter(secrets))
        logger = logging.Logger("isolated")
        logger.addHandler(handler)
        try:
            raise ValueError("sample-private-value")
        except ValueError:
            logger.exception("network error", stack_info=True)
        self.assertIn("Traceback", stream.getvalue())
        self.assertNotIn("sample-private-value", stream.getvalue())

    def test_fts_keywords_are_plain_text(self):
        store = SQLiteStorage(":memory:")
        self.addCleanup(store.close)
        store.add_memory("server OR AND NOT")
        for query in ("NOT", "AND", "OR", "server OR"):
            self.assertEqual(len(store.search_memories(query)), 1)

    def test_invalid_urls_and_tool_arguments(self):
        for raw in ("[]", "invalid", None, 1):
            with self.assertRaises(ValueError):
                _tool_arguments(raw)
        for url in ("http://[", "https://bad example.com", "https://example.com:bad/"):
            self.assertIsNone(_validate_feed_url(url))
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [1]
        cfg.discord.gateway_url = "ws://example.org"
        with self.assertRaises(ConfigError):
            cfg.validate()
        cfg.discord.gateway_url = "wss://example.org"
        cfg.ai.gemini.base_url = "https://user:pass@example.org/"
        with self.assertRaises(ConfigError):
            cfg.validate()

    async def test_atomic_single_oauth_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            token = Path(d) / "oauth.json"
            token.write_text('{"refresh_token":"mock-refresh"}')
            client = OfficialGmailClient(GmailConfig(token_file=str(token)))
            with patch("urllib.request.urlopen") as api:
                api.return_value.__enter__.return_value.read.return_value = b'{"access_token":"mock-access"}'
                result = await asyncio.gather(*(asyncio.to_thread(client._ensure_access_token_sync)
                                                for _ in range(5)))
            api.assert_called_once()
            self.assertEqual(result, ["mock-access"] * 5)
            self.assertEqual(json.loads(token.read_text())["refresh_token"], "mock-refresh")
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)

    async def test_scheduler_ignores_removed_jobs_and_disables_orphans(self):
        store = SQLiteStorage(":memory:")
        self.addCleanup(store.close)
        scheduler = Scheduler(store)

        async def cancel(_):
            scheduler.cancel_job("interval")
            scheduler.cancel_job("later")

        scheduler.register_handler("cancel", cancel)
        scheduler.register_handler("later", AsyncMock())
        scheduler.schedule_interval(job_id="interval", handler="cancel", interval_seconds=10,
                                    run_immediately=True)
        scheduler.schedule_once(job_id="later", handler="later", run_at=4e9)
        scheduler.schedule_once(job_id="missing", handler="orphan", run_at=1)
        self.assertEqual(await scheduler.run_due_once(now_ts=5e9), 1)
        self.assertEqual(scheduler.list_jobs(), [])
        self.assertIsNone(store.get_job("interval"))
        self.assertFalse(store.get_job("missing").enabled)

    async def test_failed_reminder_leaves_pending_list(self):
        store = SQLiteStorage(":memory:")
        self.addCleanup(store.close)
        scheduler = Scheduler(store)
        rem = store.add_reminder("r", 42, 42, "test", 1)
        scheduler.register_handler("reminders.fire", AsyncMock(side_effect=OSError("failed")))
        scheduler.schedule_once(job_id="r", handler="reminders.fire", run_at=1,
                                max_retries=0, payload={"reminder_id": rem.id})
        await scheduler.run_due_once(now_ts=2)
        self.assertEqual(store.get_reminder(rem.id).status, "failed")

    async def _engine(self):
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.allowed_user_ids = [42]
        engine = build_engine_from_config(cfg)
        self.addCleanup(engine.storage.close)
        await engine.registry.setup_all(engine.runtime)
        self.addAsyncCleanup(engine.registry.shutdown_all)
        return engine

    async def test_live_timezone_and_disabled_jobs(self):
        engine = await self._engine()
        engine.config.browser.enabled = False
        for name in ("browser_activity", "monitor_check", "news_daily_digest"):
            engine.scheduler.schedule_interval(job_id="sys:" + name, handler="test", interval_seconds=5)
        for name in ("browser", "server_monitor", "news"):
            await engine.registry.get_skill(name).setup(engine.runtime)
        for name in ("browser_activity", "monitor_check", "news_daily_digest"):
            self.assertIsNone(engine.storage.get_job("sys:" + name))
        engine.scheduler.schedule_daily(job_id="morning", handler="test", hhmm="10:00", timezone="UTC")
        engine.config.notifications.quiet_hours_enabled = True
        await engine.handle_update(IncomingUpdate(1, message=IncomingMessage(
            1, 42, "private", 42, "", "/settings tz Asia/Tokyo", 0)))
        self.assertEqual(engine.storage.get_job("morning").timezone, "Asia/Tokyo")
        now = datetime(2026, 12, 26, 16, tzinfo=UTC)
        self.assertTrue(engine.notifications.is_quiet_hours(now))
        self.assertEqual(engine.notifications.quiet_until(now), now.timestamp() + 7 * 3600)

    async def test_deferred_multiline_reminder(self):
        engine = await self._engine()
        await engine.handle_update(IncomingUpdate(1, message=IncomingMessage(
            1, 42, "private", 42, "", "/remind 1m line one\nline two", 0)))
        rem = engine.storage.list_reminders()[0]
        self.assertEqual(rem.text, "line one\nline two")
        resume = rem.due_at + 600
        with patch.object(engine.notifications, "quiet_until", return_value=resume):
            await engine.scheduler.run_due_once(now_ts=rem.due_at)
        self.assertEqual(engine.storage.get_job(rem.job_id).next_run_at, resume)
        self.assertEqual(engine.storage.get_reminder(rem.id).status, "pending")
        await engine.scheduler.run_due_once(now_ts=resume)
        self.assertEqual(engine.storage.get_reminder(rem.id).status, "fired")

    async def test_browser_guard_and_stop_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "tcp6").write_text("header\n0: 00000000:17C0 00000000:1000 01\n")
            self.assertTrue(has_active_vnc_connections([6080], str(Path(d, "tcp"))))
        engine = await self._engine()
        browser = engine.registry.get_skill("browser")
        engine.config.browser.enabled = False
        await browser.invoke_tool("open_gemini", {}, chat_id=42, user_id=42)
        self.assertFalse(browser._browser.get_state().running)
        engine.config.browser.enabled = True
        engine.config.browser.novnc_url = ""
        await browser.invoke_tool("open_browser", {"url": "file:///tmp/file"}, chat_id=42, user_id=42)
        self.assertFalse(browser._browser.get_state().running)
        reply = await browser.invoke_tool("open_browser", {}, chat_id=42, user_id=42)
        self.assertTrue(all(b.callback_data for row in reply.buttons for b in row))
        await engine.transport.start(engine.handle_update)
        await engine.transport.inject_callback("browser:stop_now:", user_id=42, chat_id=42)
        self.assertTrue(browser._browser.get_state().running)
        self.assertEqual(engine.permissions.pending_count, 1)
