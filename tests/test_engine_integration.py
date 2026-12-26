"""End-to-end integration tests across CoreSkill, RemindersSkill, and deterministic mode."""

from __future__ import annotations

import time
import unittest

from t3_companion.config import CompanionConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class EngineIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_commands_memory_and_reminder_lifecycle(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        cfg.ai.enabled = False

        engine = build_engine_from_config(cfg)
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)

            # /start, /help, /health
            await engine.transport.inject_text("/start", user_id=1001, chat_id=1001)
            self.assertIn("T3 Companion", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/help", user_id=1001, chat_id=1001)
            self.assertIn("/status", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/health", user_id=1001, chat_id=1001)
            self.assertIn("Здоровье T3 Companion", engine.bot_client.sent[-1].message.text)

            # Natural language works gracefully with AI disabled
            await engine.transport.inject_text("Что сейчас жрёт оперативку?", user_id=1001, chat_id=1001)
            self.assertIn("/processes", engine.bot_client.sent[-1].message.text)

            # /settings timezone update
            await engine.transport.inject_text("/settings tz Europe/Moscow", user_id=1001, chat_id=1001)
            self.assertIn("Europe/Moscow", engine.bot_client.sent[-1].message.text)

            # /memory add -> search -> clear (with CONFIRM)
            await engine.transport.inject_text("/memory add Платить за VPS 15 числа", user_id=1001, chat_id=1001)
            self.assertIn("Запомнил", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/memory search VPS", user_id=1001, chat_id=1001)
            self.assertIn("Платить за VPS", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/memory clear", user_id=1001, chat_id=1001)
            clear_prompt = engine.bot_client.sent[-1]
            yes_cb = clear_prompt.message.buttons[0][0].callback_data
            assert yes_cb is not None
            await engine.transport.inject_callback(
                yes_cb, user_id=1001, chat_id=1001, message_id=clear_prompt.message_id
            )
            self.assertEqual(engine.storage.list_memories(), [])

            # /remind creates persistent reminder & /tasks lists it & scheduler fires it
            await engine.transport.inject_text("/remind 1s Проверить оплату сервера", user_id=1001, chat_id=1001)
            self.assertIn("Напоминание #1", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/tasks", user_id=1001, chat_id=1001)
            self.assertIn("Проверить оплату сервера", engine.bot_client.sent[-1].message.text)

            # Execute due scheduler job deterministically
            ran = await engine.scheduler.run_due_once(now_ts=time.time() + 5)
            self.assertGreaterEqual(ran, 1)
            self.assertTrue(
                any("Напоминание:\nПроверить оплату сервера" in s.message.text for s in engine.bot_client.sent)
            )
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
