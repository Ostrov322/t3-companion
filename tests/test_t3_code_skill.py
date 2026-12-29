"""Tests for Phase 4 T3 Code read-only adapter and thread status transition alerts."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

from t3_companion.config import CompanionConfig, ConfigError, T3CodeConfig, T3ProjectEntry
from t3_companion.core.engine import build_engine_from_config
from t3_companion.integrations.t3_code import (
    PartialThreadList,
    T3CodeCLIAdapter,
    T3ServiceInfo,
    T3ThreadSummary,
    parse_t3_threads_json,
)
from t3_companion.skills.t3_code_skill import T3CodeSkill
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class _FakeT3Adapter:
    def __init__(self, threads: list[T3ThreadSummary]) -> None:
        self.threads = threads

    async def list_projects(self) -> list[T3ProjectEntry]:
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

    async def list_all_threads(self, *, limit_per_project: int | None = 10) -> list[T3ThreadSummary]:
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

    def test_validate_discovery_options(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [1001]
        cfg.validate()
        for field, value in [("notification_projects", "demo"), ("notification_projects", [""]),
                             ("auto_discover_projects", "false"), ("api_port", 65536)]:
            with self.subTest(field=field), self.assertRaises(ConfigError):
                cfg.t3_code = T3CodeConfig(**{field: value})
                cfg.validate()

    async def test_read_only_snapshot_refresh_and_cli_fallback(self) -> None:
        cfg = T3CodeConfig(projects=[T3ProjectEntry("alias", "/tmp/a")])
        adapter = T3CodeCLIAdapter(cfg)
        snapshot = {
            "projects": [{"id": "a", "workspaceRoot": "/tmp/a", "title": "A"}],
            "threads": [],
        }
        adapter._run_cli = AsyncMock(return_value=(0, "fake-read-session", ""))
        adapter._local_get = Mock(side_effect=[
            {"environmentId": "env", "orchestrationProtocolVersion": 2}, snapshot, snapshot,
            PermissionError(), OSError(),
        ])
        self.assertEqual(await adapter.list_projects(), cfg.projects)
        snapshot["projects"].append({"id": "b", "workspaceRoot": "/other/b", "title": "New"})
        snapshot["threads"].extend([
            {"id": "t", "projectId": "b", "latestRunId": "run", "status": "completed"},
            {"id": "old", "projectId": "a", "archivedAt": "yesterday"},
            {"id": "child", "projectId": "b", "lineage": {"relationshipToParent": "subagent"}},
        ])
        threads = await adapter.list_all_threads()
        self.assertEqual([(t.project_name, t.run_id) for t in threads], [("New", "run")])
        self.assertEqual(threads[0].link, "https://app.t3.codes/threads/env/t")
        adapter._run_cli.assert_awaited_once()
        args = adapter._run_cli.await_args.args
        self.assertEqual(args[args.index("--scope") + 1], "orchestration:read")
        self.assertEqual(args.count("--scope"), 1)
        with self.assertLogs(level="WARNING"):
            self.assertEqual(await adapter.list_projects(), cfg.projects)
        cfg.auto_discover_projects = False
        adapter._run_cli.return_value = (0, '[{"threadId":"cli"}]', "")
        self.assertEqual((await adapter.list_all_threads())[0].thread_id, "cli")

    async def test_partial_cli_snapshot(self):
        cfg = T3CodeConfig(projects=[T3ProjectEntry("one", "/tmp/a"), T3ProjectEntry("two", "/tmp/b")])
        adapter = T3CodeCLIAdapter(cfg)
        adapter._snapshot = AsyncMock(return_value=None)
        adapter._run_cli = AsyncMock(side_effect=[(1, "", "offline"), (0, '[{"threadId":"ok"}]', "")])
        threads = await adapter.list_all_threads(limit_per_project=None)
        self.assertIsInstance(threads, PartialThreadList)
        self.assertEqual([t.thread_id for t in threads], ["ok"])

    async def test_retry_expired_session_then_reject_missing_discovery(self):
        adapter = T3CodeCLIAdapter(T3CodeConfig())
        meta = {"environmentId": "env", "orchestrationProtocolVersion": 2}
        adapter._run_cli = AsyncMock(return_value=(0, "test-session", ""))
        adapter._local_get = Mock(side_effect=[meta, PermissionError(), meta,
                                              {"projects": [], "threads": []}, OSError()])
        self.assertEqual(await adapter.list_all_threads(), [])
        self.assertEqual(adapter._run_cli.await_count, 2)
        with self.assertRaises(ConnectionError):
            await adapter.list_all_threads()

    async def test_first_turn_between_polls_and_allowlist(self) -> None:
        old = parse_t3_threads_json(json.dumps([{
            "threadId": "old", "status": "completed", "latestRunId": "r1",
            "updatedAt": "2001-01-01T00:00:00Z",
        }]), "demo")[0]
        adapter = _FakeT3Adapter([old])
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.allowed_user_ids = [1001]
        engine = build_engine_from_config(cfg, t3_adapter=adapter)
        await engine.start()
        try:
            skill = engine.registry.get_skill("t3_code")
            assert isinstance(skill, T3CodeSkill)
            self.assertEqual(await skill.poll_status_transitions(), [])
            now = datetime.now(UTC).isoformat()
            fresh = replace(old, thread_id="new", updated_at=now, completed_at=now)
            # Old thread metadata changes must not repeat a completion.
            adapter.threads = [replace(old, updated_at=now), fresh]
            self.assertEqual(await skill.poll_status_transitions(), [fresh])
            self.assertEqual(await skill.poll_status_transitions(), [])
            waiting = replace(old, thread_id="waiting", status="waiting", completed_at=old.updated_at,
                              updated_at=datetime.now(UTC).isoformat())
            adapter.threads = [waiting]
            self.assertEqual(await skill.poll_status_transitions(), [waiting])
            cfg.t3_code.notification_projects = ["DEMO"]
            again = replace(fresh, run_id="r2")
            other = replace(fresh, project_name="other", thread_id="other",
                            completed_at=datetime.now(UTC).isoformat())
            adapter.threads = [again, other]
            with self.assertLogs(level="INFO") as logs:
                self.assertEqual(await skill.poll_status_transitions(), [again])
            self.assertIn("excluded by config", str(logs.output))
            self.assertIn("отключено в конфиге", (await skill.render_projects()).text)
            cfg.t3_code.notification_projects = []
            self.assertEqual(await skill.poll_status_transitions(), [])
            engine.storage.set_setting("notifications_enabled", "false")
            adapter.threads = [replace(other, run_id="r3")]
            self.assertEqual(await skill.poll_status_transitions(), [])
        finally:
            await engine.stop()
            engine.storage.close()

    async def test_t3_mute_pauses_polling_without_replaying_completions(self) -> None:
        running = parse_t3_threads_json('[{"threadId":"known","status":"running"}]', "demo")[0]
        adapter = _FakeT3Adapter([running])
        poll = AsyncMock(wraps=adapter.list_all_threads)
        adapter.list_all_threads = poll
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.allowed_user_ids = [1001]
        engine = build_engine_from_config(cfg, t3_adapter=adapter)
        await engine.start()
        try:
            skill = engine.registry.get_skill("t3_code")
            assert isinstance(skill, T3CodeSkill)
            assert isinstance(engine.transport, DryRunTransport)
            async def command(text: str) -> None:
                await engine.transport.inject_text(text, user_id=1001, chat_id=1001)

            await command("/mute demo")
            await skill._scheduled_poll({})
            poll.assert_awaited_once()
            await command("/unmute demo")
            await command("/mute")
            poll.reset_mock()
            done = replace(running, status="completed", completed_at=datetime.now(UTC).isoformat())
            adapter.threads = [done, replace(done, thread_id="during-pause")]
            await skill._scheduled_poll({})
            await skill._scheduled_poll({})
            poll.assert_not_awaited()
            self.assertEqual(engine.storage.get_t3_snapshots()["known"]["status"], "running")
            await command("/threads")
            poll.assert_awaited_once()
            await command("/unmute")
            fresh = replace(done, thread_id="after-pause", completed_at=datetime.now(UTC).isoformat())
            adapter.threads.append(fresh)
            await command("/unmute")
            self.assertEqual(await skill.poll_status_transitions(), [fresh])
            self.assertEqual(await skill.poll_status_transitions(), [])
            await command("/settings notify off")
            poll.reset_mock()
            await skill._scheduled_poll({})
            poll.assert_not_awaited()
            await engine.transport.inject_callback("core:toggle_notifications:", user_id=1001, chat_id=1001)
            await skill._scheduled_poll({})
            poll.assert_awaited_once()
        finally:
            await engine.stop()
            engine.storage.close()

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

            # /mute pauses all T3 projects, not other proactive messages.
            await engine.transport.inject_text("/mute", user_id=1001, chat_id=1001)
            resume = engine.bot_client.sent[-1].message.buttons[0][0].callback_data
            self.assertTrue(engine.notifications.is_t3_muted())
            self.assertTrue(engine.notifications.is_notifications_enabled())
            self.assertTrue(await engine.notifications.notify("server alert"))
            self.assertIn("/unmute", (await skill.render_projects()).text)

            # The project, T3-wide, and global switches are independent.
            await engine.transport.inject_callback(
                "t3_code:toggle_mute:demo", user_id=1001, chat_id=1001
            )
            self.assertFalse(skill.is_project_muted("demo"))
            self.assertTrue(engine.notifications.is_t3_muted())
            await engine.transport.inject_text("/settings notify off", user_id=1001, chat_id=1001)
            await engine.transport.inject_text("/settings notify on", user_id=1001, chat_id=1001)
            self.assertTrue(engine.notifications.is_t3_muted())
            await engine.transport.inject_callback(resume, user_id=1001, chat_id=1001)
            self.assertFalse(engine.notifications.is_t3_muted())
            self.assertTrue(engine.notifications.is_notifications_enabled())
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
