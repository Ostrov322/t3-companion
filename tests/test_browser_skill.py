"""Tests for Browser on Demand: lockfile check, manual Gemini, CONFIRM stop, and real inactivity."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from t3_companion.config import CompanionConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.integrations.browser_runtime import (
    DryRunBrowserRuntime,
    has_active_vnc_connections,
    is_profile_locked,
)
from t3_companion.skills.browser_skill import BrowserSkill
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class BrowserSkillTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_lock_detection_and_proc_net_tcp_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            self.assertFalse(is_profile_locked(pdir))
            # Simulate active Firefox symlink lock pointing to current live PID
            os.symlink(f"127.0.1.1:+{os.getpid()}", pdir / "lock")
            self.assertTrue(is_profile_locked(pdir))

            # Simulate /proc/net/tcp with an ESTABLISHED (01) connection on port 6080 (0x17C0)
            tcp_file = pdir / "tcp"
            tcp_file.write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue\n"
                "   0: 0100007F:17C0 0100007F:ABCD 01 00000000:00000000\n",
                encoding="utf-8",
            )
            self.assertTrue(has_active_vnc_connections([5910, 6080], str(tcp_file)))
            self.assertFalse(has_active_vnc_connections([9999], str(tcp_file)))

    async def test_gemini_launch_inactivity_warning_extend_and_confirm_stop(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        cfg.browser.idle_timeout_minutes = 30
        cfg.browser.warning_before_shutdown_minutes = 5
        cfg.browser.activity_check_interval_seconds = 0  # drive deterministically in test

        runtime = DryRunBrowserRuntime(cfg.browser)
        engine = build_engine_from_config(cfg, browser_runtime=runtime)
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)
            skill = engine.registry.get_skill("browser")
            assert isinstance(skill, BrowserSkill)

            # /gemini opens Gemini Web for manual use and returns noVNC URL without secrets
            await engine.transport.inject_text("/gemini", user_id=1001, chat_id=1001)
            msg = engine.bot_client.sent[-1].message.text
            self.assertIn("https://gemini.google.com/", msg)
            self.assertIn(cfg.browser.novnc_url, msg)
            self.assertTrue(runtime.get_state().running)

            # Simulate 26 minutes of real inactivity -> warning sent with Extend button
            runtime.simulated_idle_seconds = 26 * 60
            res_warn = await skill.evaluate_inactivity()
            self.assertEqual(res_warn, "warned")
            self.assertIn("неактивен", engine.bot_client.sent[-1].message.text)

            # User clicks Extend -> session stays alive even after check
            await engine.transport.inject_callback("browser:extend:30", user_id=1001, chat_id=1001)
            self.assertEqual(await skill.evaluate_inactivity(), "active")
            self.assertTrue(runtime.get_state().running)

            # /stopbrowser requires explicit CONFIRM
            await engine.transport.inject_text("/stopbrowser", user_id=1001, chat_id=1001)
            confirm_msg = engine.bot_client.sent[-1]
            self.assertTrue(runtime.get_state().running)
            yes_btn = confirm_msg.message.buttons[0][0].callback_data
            assert yes_btn is not None and yes_btn.startswith("confirm:yes:")

            await engine.transport.inject_callback(
                yes_btn, user_id=1001, chat_id=1001, message_id=confirm_msg.message_id
            )
            self.assertFalse(runtime.get_state().running)

            # Relaunch and simulate full 31-min timeout -> graceful auto-shutdown
            await engine.transport.inject_text("/browser https://example.com", user_id=1001, chat_id=1001)
            runtime.simulated_idle_seconds = 31 * 60
            res_auto = await skill.evaluate_inactivity()
            self.assertEqual(res_auto, "auto_stopped")
            self.assertFalse(runtime.get_state().running)
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
