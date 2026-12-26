"""Tests for Phase 4 T3 Code read-only adapter and thread status transition alerts."""

from __future__ import annotations

import json
import unittest

from t3_companion.config import CompanionConfig, T3ProjectEntry
from t3_companion.core.engine import build_engine_from_config
from t3_companion.integrations.t3_code import (
    T3ServiceInfo,
    T3ThreadSummary,
    parse_t3_threads_json,
)
from t3_companion.skills.t3_code_skill import T3CodeSkill
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class _FakeT3Adapter:
    def __init__(self, threads: list[T3ThreadSummary]) -> None:
        self.threads = threads

    def configured_projects(self) -> list[T3ProjectEntry]:
        return [
            T3ProjectEntry(name="demo", path="/tmp/demo"),
            T3ProjectEntry(name="other", path="/tmp/other"),
        ]

    async def get_service_info(self) -> T3ServiceInfo:
        return T3ServiceInfo(available=True, version="t3 v0.1.11", connect_enabled=False, lan_enabled=False)

    async def list_threads(
        self, project: T3ProjectEntry, *, limit: int = 10
    ) -> list[T3ThreadSummary]:
        return self.threads[:limit]

    async def list_all_threads(self, *, limit_per_project: int = 10) -> list[T3ThreadSummary]:
        return self.threads[:limit_per_project]


class T3CodeSkillTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_official_cli_json(self) -> None:
        sample = json.dumps(
            [
                {
                    "threadId": "th-1",
                    "projectId": "pr-1",
                    "title": "Fix parser",
                    "status": "running",
                    "providerInstanceId": "antigravity",
                    "model": "gemini-4-neon",
                    "link": "https://app.t3.codes/threads/env/th-1",
                    "settled": False,
                    "blockedOnThreadWait": False,
                    "pendingBackgroundTasks": [],
                    "updatedAt": "2026-12-26T18:50:00Z",
                }
            ]
        )
        parsed = parse_t3_threads_json(sample, "demo")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].thread_id, "th-1")
        self.assertEqual(parsed[0].status, "running")

    async def test_commands_and_completion_notifications(self) -> None:
        running_thread = T3ThreadSummary(
            thread_id="th-1",
            project_name="demo",
            project_id="pr-1",
            title="Build companion",
            status="running",
            provider="antigravity",
            model="gemini-4-neon",
            link="https://app.t3.codes/threads/env/th-1",
            settled=False,
            blocked_on_wait=False,
            pending_background_count=0,
            updated_at="2026-12-26T18:50:00Z",
        )
        adapter = _FakeT3Adapter([running_thread])

        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        engine = build_engine_from_config(cfg, t3_adapter=adapter)
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)
            skill = engine.registry.get_skill("t3_code")
            assert isinstance(skill, T3CodeSkill)

            await engine.transport.inject_text("/projects", user_id=1001, chat_id=1001)
            self.assertIn("demo", engine.bot_client.sent[-1].message.text)

            await engine.transport.inject_text("/agents", user_id=1001, chat_id=1001)
            self.assertIn("Build companion", engine.bot_client.sent[-1].message.text)

            # First poll captures baseline without spamming
            notified0 = await skill.poll_status_transitions()
            self.assertEqual(notified0, [])

            # Transition running -> completed triggers exactly one notification
            adapter.threads = [
                T3ThreadSummary(
                    thread_id="th-1",
                    project_name="demo",
                    project_id="pr-1",
                    title="Build companion",
                    status="completed",
                    provider="antigravity",
                    model="gemini-4-neon",
                    link="https://app.t3.codes/threads/env/th-1",
                    settled=False,
                    blocked_on_wait=False,
                    pending_background_count=0,
                    updated_at="2026-12-26T18:55:00Z",
                )
            ]
            notified1 = await skill.poll_status_transitions()
            self.assertEqual(len(notified1), 1)
            self.assertIn("завершил задачу", engine.bot_client.sent[-1].message.text)

            # Repeating poll with same status & updated_at does NOT re-notify
            notified2 = await skill.poll_status_transitions()
            self.assertEqual(notified2, [])

            # Fast turn on the same thread (completed -> running -> completed between polls) notifies!
            adapter.threads = [
                T3ThreadSummary(
                    thread_id="th-1",
                    project_name="demo",
                    project_id="pr-1",
                    title="Build companion",
                    status="completed",
                    provider="antigravity",
                    model="gemini-4-neon",
                    link="https://app.t3.codes/threads/env/th-1",
                    settled=False,
                    blocked_on_wait=False,
                    pending_background_count=0,
                    updated_at="2026-12-26T18:59:00Z",
                )
            ]
            notified3 = await skill.poll_status_transitions()
            self.assertEqual(len(notified3), 1)

            # Mute ONLY 'demo' project -> 'demo' stops notifying, 'other' still notifies
            await engine.transport.inject_text("/mute demo", user_id=1001, chat_id=1001)
            self.assertIn("заглуш", (await skill.render_projects()).text)

            adapter.threads = [
                T3ThreadSummary(
                    thread_id="th-1",
                    project_name="demo",
                    project_id="pr-1",
                    title="Build companion",
                    status="completed",
                    provider="antigravity",
                    model="gemini-4-neon",
                    link="https://app.t3.codes/threads/env/th-1",
                    settled=False,
                    blocked_on_wait=False,
                    pending_background_count=0,
                    updated_at="2026-12-26T19:01:00Z",
                ),
                T3ThreadSummary(
                    thread_id="th-2",
                    project_name="other",
                    project_id="pr-2",
                    title="Other task",
                    status="running",
                    provider="antigravity",
                    model="gemini-4-neon",
                    link="https://app.t3.codes/threads/env/th-2",
                    settled=False,
                    blocked_on_wait=False,
                    pending_background_count=0,
                    updated_at="2026-12-26T19:00:00Z",
                ),
            ]
            # Capture baseline for th-2, muted update for th-1 suppressed
            notified_muted = await skill.poll_status_transitions()
            self.assertEqual(notified_muted, [])

            # Now th-2 completes while demo is still muted -> ONLY th-2 notifies
            adapter.threads[1] = T3ThreadSummary(
                thread_id="th-2",
                project_name="other",
                project_id="pr-2",
                title="Other task",
                status="completed",
                provider="antigravity",
                model="gemini-4-neon",
                link="https://app.t3.codes/threads/env/th-2",
                settled=False,
                blocked_on_wait=False,
                pending_background_count=0,
                updated_at="2026-12-26T19:02:00Z",
            )
            notified_other = await skill.poll_status_transitions()
            self.assertEqual([t.project_name for t in notified_other], ["other"])

            # Global /mute suppresses even 'other'
            sent_before_mute = len(engine.bot_client.sent)
            await engine.transport.inject_text("/mute", user_id=1001, chat_id=1001)
            self.assertFalse(engine.notifications.is_notifications_enabled())
            self.assertFalse(await engine.notifications.notify("should be muted"))
            # Only the reply to /mute itself was sent
            self.assertEqual(len(engine.bot_client.sent), sent_before_mute + 1)

            # Inline button unmutes 'demo', /unmute restores global notifications
            await engine.transport.inject_callback(
                "t3_code:toggle_mute:demo", user_id=1001, chat_id=1001
            )
            self.assertFalse(skill.is_project_muted("demo"))
            await engine.transport.inject_text("/unmute", user_id=1001, chat_id=1001)
            self.assertTrue(engine.notifications.is_notifications_enabled())
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
