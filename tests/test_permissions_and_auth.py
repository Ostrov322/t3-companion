"""Tests for authorization allowlist, private chats only, DENY actions, and CONFIRM tokens."""

from __future__ import annotations

import unittest

from t3_companion.config import CompanionConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.core.permissions import PermissionErrorDenied
from t3_companion.core.types import OutgoingMessage, PermissionLevel
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class PermissionsAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        cfg.telegram.private_chats_only = True
        self.engine = build_engine_from_config(cfg)
        await self.engine.start()
        assert isinstance(self.engine.transport, DryRunTransport)
        assert isinstance(self.engine.bot_client, DryRunBotClient)
        self.transport = self.engine.transport
        self.bot = self.engine.bot_client

    async def asyncTearDown(self) -> None:
        await self.engine.stop()
        self.engine.storage.close()

    async def test_rejects_unauthorized_user_and_group_chat(self) -> None:
        await self.transport.inject_text("/status", user_id=9999, chat_id=9999, chat_type="private")
        self.assertEqual(len(self.bot.sent), 0)

        await self.transport.inject_text("/status", user_id=1001, chat_id=-555, chat_type="group")
        self.assertEqual(len(self.bot.sent), 0)

        audit = self.engine.storage.recent_audit(limit=5)
        self.assertEqual(len(audit), 2)
        self.assertTrue(all(row["outcome"] == "unauthorized" for row in audit))

    async def test_duplicate_update_id_is_ignored(self) -> None:
        await self.transport.inject_text("/help", user_id=1001, chat_id=1001, update_id=500)
        first_count = len(self.bot.sent)
        self.assertGreater(first_count, 0)

        await self.transport.inject_text("/help", user_id=1001, chat_id=1001, update_id=500)
        self.assertEqual(len(self.bot.sent), first_count)

    async def test_hard_denied_actions_always_raise_and_audit(self) -> None:
        for action in ("shell_exec", "read_secrets", "delete_workspace_files", "gmail_send"):
            with self.assertRaises(PermissionErrorDenied):
                self.engine.permissions.check(
                    user_id=1001, action=action, level=PermissionLevel.ACTION
                )
        audit = self.engine.storage.recent_audit(limit=10)
        self.assertGreaterEqual(len(audit), 4)
        self.assertEqual(audit[0]["outcome"], "denied")

    async def test_confirmation_single_use_ttl_and_owner_check(self) -> None:
        executed = 0

        async def _op() -> OutgoingMessage:
            nonlocal executed
            executed += 1
            return OutgoingMessage(text="done")

        pending = self.engine.permissions.create_confirmation(
            user_id=1001,
            chat_id=1001,
            action="test_op",
            description="sensitive op",
            callback=_op,
        )

        # Tampered user_id must fail and invalidate token
        tamper_res = await self.engine.permissions.consume_confirmation(
            token=pending.token, user_id=2002, chat_id=1001, approved=True
        )
        self.assertIn("Ошиб", tamper_res.text)
        self.assertEqual(executed, 0)

        # Replaying consumed token must fail
        replay_res = await self.engine.permissions.consume_confirmation(
            token=pending.token, user_id=1001, chat_id=1001, approved=True
        )
        self.assertIn("истёк", replay_res.text)
        self.assertEqual(executed, 0)

        # Fresh token succeeds once, replay fails
        pending2 = self.engine.permissions.create_confirmation(
            user_id=1001,
            chat_id=1001,
            action="test_op2",
            description="sensitive op 2",
            callback=_op,
        )
        ok_res = await self.engine.permissions.consume_confirmation(
            token=pending2.token, user_id=1001, chat_id=1001, approved=True
        )
        self.assertEqual(ok_res.text, "done")
        self.assertEqual(executed, 1)

        second_try = await self.engine.permissions.consume_confirmation(
            token=pending2.token, user_id=1001, chat_id=1001, approved=True
        )
        self.assertIn("истёк", second_try.text)
        self.assertEqual(executed, 1)


if __name__ == "__main__":
    unittest.main()
