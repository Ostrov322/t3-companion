"""Tests for Linux /proc parsing, PSS aggregation, and ServerMonitorSkill."""

from __future__ import annotations

import unittest

from t3_companion.config import CompanionConfig
from t3_companion.core.engine import build_engine_from_config
from t3_companion.integrations.system_metrics import (
    HostSnapshot,
    ProcessMemoryGroup,
    ServiceStatus,
    parse_cpu_stat_line,
    parse_meminfo,
    parse_smaps_rollup,
)
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class _FakeMetrics:
    def __init__(self, snap: HostSnapshot) -> None:
        self.snap = snap

    async def snapshot(self, watched_services: list[str]) -> HostSnapshot:
        return self.snap

    async def top_processes(self, limit: int = 10) -> list[ProcessMemoryGroup]:
        return [
            ProcessMemoryGroup("firefox-esr", pids=12, pss_kb=1_800_000, rss_kb=4_200_000, used_pss=True),
            ProcessMemoryGroup("t3code", pids=2, pss_kb=620_000, rss_kb=650_000, used_pss=True),
        ][:limit]


class ServerMonitorTests(unittest.IsolatedAsyncioTestCase):
    def test_proc_parsers(self) -> None:
        mem = parse_meminfo("MemTotal: 8192000 kB\nMemAvailable: 2048000 kB\nSwapTotal: 0 kB\n")
        self.assertEqual(mem["MemTotal"], 8192000)
        self.assertEqual(mem["MemAvailable"], 2048000)

        idle, total = parse_cpu_stat_line("cpu  100 20 30 800 50 0 0 0 0 0\n")
        self.assertEqual(idle, 850)
        self.assertEqual(total, 1000)

        pss, rss = parse_smaps_rollup("Rss: 50000 kB\nPss: 18500 kB\n")
        self.assertEqual((pss, rss), (18500, 50000))

    async def test_status_and_processes_commands(self) -> None:
        snap = HostSnapshot(
            cpu_percent=12.4,
            load_avg=(0.15, 0.20, 0.18),
            mem_total_kb=8 * 1024 * 1024,
            mem_available_kb=5 * 1024 * 1024,
            mem_used_kb=3 * 1024 * 1024,
            swap_total_kb=0,
            swap_used_kb=0,
            disk_total_bytes=125 * 1024**3,
            disk_used_bytes=38 * 1024**3,
            disk_free_bytes=87 * 1024**3,
            uptime_seconds=49 * 86400,
            services=[
                ServiceStatus("t3code.service", True, "active"),
                ServiceStatus("cloudflared.service", True, "active"),
            ],
            firefox_running=False,
        )
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        engine = build_engine_from_config(cfg, metrics=_FakeMetrics(snap))
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)
            await engine.transport.inject_text("/status", user_id=1001, chat_id=1001)
            await engine.transport.inject_text("/processes", user_id=1001, chat_id=1001)

            status_msg = engine.bot_client.sent[0].message.text
            self.assertIn("CPU: 12.4%", status_msg)
            self.assertIn("🟢 t3code", status_msg)
            self.assertIn("⚪ Firefox — остановлен", status_msg)

            proc_msg = engine.bot_client.sent[1].message.text
            self.assertIn("firefox-esr", proc_msg)
            self.assertIn("PSS", proc_msg)
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
