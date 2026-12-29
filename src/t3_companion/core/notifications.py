"""Notification delivery with quiet hours, priorities, deduplication, cooldown, and hysteresis."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from t3_companion.config import NotificationsConfig
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import InlineButton, OutgoingMessage, Priority
from t3_companion.logging_setup import GLOBAL_REDACTOR

DeliverFunc = Callable[[int, OutgoingMessage], Awaitable[None]]

logger = logging.getLogger(__name__)


def _parse_hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


class NotificationManager:
    """Controls proactive user notifications to avoid spam while honoring quiet hours."""

    def __init__(
        self,
        *,
        config: NotificationsConfig,
        timezone: ZoneInfo,
        storage: SQLiteStorage,
        deliver: DeliverFunc,
        default_chat_ids: list[int],
    ) -> None:
        self._config = config
        self._tz = timezone
        self._storage = storage
        self._deliver = deliver
        self._default_chat_ids = list(default_chat_ids)
        self._recent_dedup: dict[str, float] = {}

    def _enabled_since(self, key: str) -> float | None:
        """Return the last enable time, zero by default, or None while disabled."""
        setting = self._storage.get_setting_with_timestamp(key)
        if setting is None:
            return 0.0
        value, updated_at = setting
        return updated_at if value.lower() == "true" else None

    def is_notifications_enabled(self) -> bool:
        return self._enabled_since("notifications_enabled") is not None

    def is_t3_muted(self) -> bool:
        return self._enabled_since("t3_notifications_enabled") is None

    def t3_notifications_enabled_since(self) -> float | None:
        """Both switches must be on; skip events from either pause."""
        t3 = self._enabled_since("t3_notifications_enabled")
        if t3 is None:
            return None
        general = self._enabled_since("notifications_enabled")
        return None if general is None else max(t3, general)

    def is_pr_muted(self) -> bool:
        return self._enabled_since("pr_notifications_enabled") is None

    def pr_notifications_enabled_since(self) -> float | None:
        pr = self._enabled_since("pr_notifications_enabled")
        general = self._enabled_since("notifications_enabled")
        return None if pr is None or general is None else max(pr, general)

    def set_pr_muted(self, muted: bool) -> None:
        if muted != self.is_pr_muted():
            self._storage.set_setting("pr_notifications_enabled", "false" if muted else "true")
            logger.info("PR notifications %s", "muted" if muted else "enabled")

    def set_t3_muted(self, muted: bool) -> None:
        # Repeated /unmute must not move the cutoff for events between polls.
        if muted != self.is_t3_muted():
            self._storage.set_setting("t3_notifications_enabled", "false" if muted else "true")
            logger.info("T3 agent notifications %s", "muted" if muted else "enabled")

    def set_notifications_enabled(self, enabled: bool) -> None:
        if enabled != self.is_notifications_enabled():
            self._storage.set_setting("notifications_enabled", "true" if enabled else "false")
            logger.info("Global notifications %s", "enabled" if enabled else "muted")

    def is_quiet_hours(self, now: datetime | None = None) -> bool:
        """Return True if local time in configured timezone falls inside quiet hours."""
        enabled_override = self._storage.get_setting("quiet_hours_enabled")
        enabled = (
            enabled_override.lower() == "true"
            if enabled_override is not None
            else self._config.quiet_hours_enabled
        )
        if not enabled:
            return False

        start_str = self._storage.get_setting("quiet_hours_start") or self._config.quiet_hours_start
        end_str = self._storage.get_setting("quiet_hours_end") or self._config.quiet_hours_end
        sh, sm = _parse_hhmm(start_str)
        eh, em = _parse_hhmm(end_str)

        local = (now or datetime.now(self._tz)).astimezone(self._tz)
        current_min = local.hour * 60 + local.minute
        start_min = sh * 60 + sm
        end_min = eh * 60 + em

        if start_min == end_min:
            return False
        if start_min < end_min:
            return start_min <= current_min < end_min
        # Overnight window (e.g., 23:00 -> 08:00)
        return current_min >= start_min or current_min < end_min

    async def notify(
        self,
        text: str,
        *,
        category: str = "general",
        priority: Priority = Priority.NORMAL,
        dedup_key: str | None = None,
        buttons: list[list[InlineButton]] | None = None,
        chat_id: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        return await self.notify_result(
            text, category=category, priority=priority, dedup_key=dedup_key, buttons=buttons,
            chat_id=chat_id, now=now,
        ) == "sent"

    async def notify_result(
        self,
        text: str,
        *,
        category: str = "general",
        priority: Priority = Priority.NORMAL,
        dedup_key: str | None = None,
        buttons: list[list[InlineButton]] | None = None,
        chat_id: int | None = None,
        now: datetime | None = None,
    ) -> str:
        """Use the same delivery policy for agent hooks and internal notifications."""
        if category not in {"pr", "t3", "general"}:
            raise ValueError("Unknown notification category")
        if (not self.is_notifications_enabled() or (category == "pr" and self.is_pr_muted())
                or (category == "t3" and self.is_t3_muted())):
            logger.info("Notification suppressed: %s muted", category)
            return "muted"
        if priority != Priority.CRITICAL and self.is_quiet_hours(now):
            logger.info("Notification suppressed by quiet hours (priority=%s)", priority)
            return "quiet_hours"
        targets = [chat_id] if chat_id is not None else self._default_chat_ids
        if not targets:
            logger.info("Notification suppressed: no recipients")
            return "no_recipients"
        if dedup_key:
            key = f"{category}:{dedup_key}"
            ts = time.monotonic()
            cutoff = ts - self._config.dedup_window_seconds
            if len(self._recent_dedup) >= 512:
                self._recent_dedup = {k: v for k, v in self._recent_dedup.items() if v > cutoff}
            if key in self._recent_dedup and self._recent_dedup[key] > cutoff:
                return "deduplicated"
            # Reserve before awaiting delivery; a parallel hook must not repeat this event.
            self._recent_dedup[key] = ts
        try:
            msg = OutgoingMessage(text=GLOBAL_REDACTOR.redact(text), buttons=buttons or [])
            for target in targets:
                await self._deliver(target, msg)
        except BaseException:
            if dedup_key and self._recent_dedup.get(key) == ts:
                self._recent_dedup.pop(key, None)
            raise
        return "sent"

    async def evaluate_threshold_alert(
        self,
        *,
        alert_key: str,
        breached: bool,
        recovered: bool,
        hysteresis_samples: int,
        alert_text: str,
        recovery_text: str,
        priority: Priority = Priority.HIGH,
        cooldown_seconds: int | None = None,
        now_ts: float | None = None,
    ) -> str:
        """Evaluate a stateful alert with debounce, hysteresis, cooldown, and recovery notice.

        Returns one of: 'alerted', 'recovered', 'suppressed', 'idle'.
        """
        ts = now_ts if now_ts is not None else time.time()
        cooldown = (
            cooldown_seconds
            if cooldown_seconds is not None
            else self._config.default_cooldown_seconds
        )
        state = self._storage.get_alert_state(alert_key) or {
            "active": 0,
            "breach_count": 0,
            "last_notified_at": 0.0,
            "last_message": "",
        }
        active = bool(state["active"])
        breach_count = int(state["breach_count"])
        last_notified = float(state["last_notified_at"])

        if breached:
            breach_count += 1
            if not active and breach_count >= hysteresis_samples:
                if (ts - last_notified) >= cooldown:
                    sent = await self.notify(alert_text, priority=priority)
                    self._storage.save_alert_state(
                        alert_key=alert_key,
                        active=True,
                        breach_count=breach_count,
                        last_notified_at=ts if sent else last_notified,
                        last_message=alert_text,
                    )
                    return "alerted" if sent else "suppressed"
                self._storage.save_alert_state(
                    alert_key=alert_key,
                    active=True,
                    breach_count=breach_count,
                    last_notified_at=last_notified,
                    last_message=alert_text,
                )
                return "suppressed"
            self._storage.save_alert_state(
                alert_key=alert_key,
                active=active,
                breach_count=breach_count,
                last_notified_at=last_notified,
                last_message=str(state["last_message"]),
            )
            return "idle"

        if active and recovered:
            sent = await self.notify(recovery_text, priority=Priority.NORMAL)
            self._storage.save_alert_state(
                alert_key=alert_key,
                active=False,
                breach_count=0,
                last_notified_at=ts if sent else last_notified,
                last_message=recovery_text,
            )
            return "recovered" if sent else "suppressed"

        if not active and breach_count > 0:
            self._storage.save_alert_state(
                alert_key=alert_key,
                active=False,
                breach_count=0,
                last_notified_at=last_notified,
                last_message=str(state["last_message"]),
            )
        return "idle"
