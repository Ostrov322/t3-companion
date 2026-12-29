"""Tests for Scheduler (recovery, backoff, daily TZ) and NotificationManager (quiet hours, hysteresis)."""

from __future__ import annotations

import time
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from t3_companion.config import NotificationsConfig
from t3_companion.core.notifications import NotificationManager
from t3_companion.core.scheduler import Scheduler, compute_next_daily_timestamp
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import OutgoingMessage, Priority


class SchedulerAndAlertsTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_once_retry_backoff_and_recovery(self) -> None:
        store = SQLiteStorage(":memory:")
        sched = Scheduler(store)
        attempts = 0

        async def flaky(payload: dict[str, object]) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient error")

        sched.register_handler("test.flaky", flaky)
        now = 1_700_000_000.0
        sched.schedule_once(job_id="j1", handler="test.flaky", run_at=now - 1, max_retries=2)

        # First attempt fails and reschedules with backoff
        ran1 = await sched.run_due_once(now_ts=now)
        self.assertEqual(ran1, 1)
        self.assertEqual(attempts, 1)
        job = store.get_job("j1")
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.retry_count, 1)
        self.assertGreater(job.next_run_at, now)

        # Second attempt after backoff succeeds and deletes one-shot job
        ran2 = await sched.run_due_once(now_ts=job.next_run_at + 1)
        self.assertEqual(ran2, 1)
        self.assertEqual(attempts, 2)
        self.assertIsNone(store.get_job("j1"))
        store.close()

    def test_daily_schedule_uses_explicit_timezone(self) -> None:
        # 2026-12-26 08:30 UTC == 09:30 Europe/Berlin -> next 10:00 Berlin is 09:00 UTC same day
        base = datetime(2026, 12, 26, 8, 30, tzinfo=ZoneInfo("UTC")).timestamp()
        next_ts = compute_next_daily_timestamp("10:00", "Europe/Berlin", now_ts=base)
        next_dt = datetime.fromtimestamp(next_ts, tz=ZoneInfo("Europe/Berlin"))
        self.assertEqual((next_dt.year, next_dt.month, next_dt.day, next_dt.hour, next_dt.minute), (2026, 12, 26, 10, 0))

    async def test_quiet_hours_and_hysteresis_with_recovery(self) -> None:
        store = SQLiteStorage(":memory:")
        delivered: list[tuple[str, str]] = []

        async def _deliver(category: str, channel: str, chat_id: int | None, msg: OutgoingMessage) -> bool:
            delivered.append((category, msg.text))
            return True

        cfg = NotificationsConfig(
            quiet_hours_enabled=True,
            quiet_hours_start="23:00",
            quiet_hours_end="08:00",
            default_cooldown_seconds=600,
            dedup_window_seconds=300,
        )
        tz = ZoneInfo("Europe/Berlin")
        nm = NotificationManager(
            config=cfg, timezone=tz, storage=store, deliver=_deliver
        )

        # Inside overnight quiet hours (02:00): NORMAL suppressed, CRITICAL delivered
        night = datetime(2026, 12, 26, 2, 0, tzinfo=tz)
        self.assertFalse(await nm.notify("low priority", priority=Priority.NORMAL, now=night))
        self.assertTrue(await nm.notify("critical alert", priority=Priority.CRITICAL, now=night))
        self.assertEqual(len(delivered), 1)

        # Disable quiet hours and test hysteresis (3 consecutive breaches required)
        store.set_setting("quiet_hours_enabled", "false")
        base_ts = time.time()
        r1 = await nm.evaluate_threshold_alert(
            alert_key="ram",
            breached=True,
            recovered=False,
            hysteresis_samples=3,
            alert_text="LOW RAM",
            recovery_text="RAM OK",
            now_ts=base_ts,
        )
        r2 = await nm.evaluate_threshold_alert(
            alert_key="ram",
            breached=True,
            recovered=False,
            hysteresis_samples=3,
            alert_text="LOW RAM",
            recovery_text="RAM OK",
            now_ts=base_ts + 60,
        )
        r3 = await nm.evaluate_threshold_alert(
            alert_key="ram",
            breached=True,
            recovered=False,
            hysteresis_samples=3,
            alert_text="LOW RAM",
            recovery_text="RAM OK",
            now_ts=base_ts + 120,
        )
        # 4th breach while already active must NOT spam
        r4 = await nm.evaluate_threshold_alert(
            alert_key="ram",
            breached=True,
            recovered=False,
            hysteresis_samples=3,
            alert_text="LOW RAM",
            recovery_text="RAM OK",
            now_ts=base_ts + 180,
        )
        # Recovery sends exactly one recovery message
        r5 = await nm.evaluate_threshold_alert(
            alert_key="ram",
            breached=False,
            recovered=True,
            hysteresis_samples=3,
            alert_text="LOW RAM",
            recovery_text="RAM OK",
            now_ts=base_ts + 240,
        )
        self.assertEqual([r1, r2, r3, r4, r5], ["idle", "idle", "alerted", "idle", "recovered"])
        self.assertEqual(delivered[-2], ("monitor", "LOW RAM"))
        self.assertEqual(delivered[-1][1], "RAM OK")
        store.close()


if __name__ == "__main__":
    unittest.main()
