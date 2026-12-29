"""Persistent async scheduler supporting one-shot, interval, and daily TZ jobs."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from t3_companion.core.storage import ScheduledJobRecord, SQLiteStorage
from t3_companion.logging_setup import GLOBAL_REDACTOR

JobHandler = Callable[[dict[str, Any]], Awaitable[None]]

logger = logging.getLogger(__name__)


def compute_next_daily_timestamp(hhmm: str, tz_name: str, now_ts: float | None = None) -> float:
    """Return the next UTC epoch timestamp for HH:MM in the specified IANA timezone."""
    tz = ZoneInfo(tz_name)
    hour_s, min_s = hhmm.split(":")
    hour, minute = int(hour_s), int(min_s)
    now_dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=tz)
    candidate = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_dt:
        candidate = candidate + timedelta(days=1)
    return candidate.timestamp()


class Scheduler:
    """SQLite-backed scheduler with restart recovery, retry backoff, and zero busy polling."""

    def __init__(self, storage: SQLiteStorage, *, max_sleep_seconds: float = 15.0) -> None:
        self._storage = storage
        self._max_sleep = max_sleep_seconds
        self._handlers: dict[str, JobHandler] = {}
        self._task: asyncio.Task[None] | None = None
        self._wakeup = asyncio.Event()
        self._stopping = False

    def register_handler(self, name: str, handler: JobHandler) -> None:
        self._handlers[name] = handler

    def schedule_once(
        self,
        *,
        job_id: str,
        handler: str,
        run_at: float,
        payload: dict[str, Any] | None = None,
        max_retries: int = 3,
    ) -> ScheduledJobRecord:
        job = ScheduledJobRecord(
            id=job_id,
            kind="once",
            handler=handler,
            payload=payload or {},
            next_run_at=run_at,
            interval_seconds=None,
            daily_hhmm=None,
            timezone=None,
            enabled=True,
            retry_count=0,
            max_retries=max_retries,
            last_error=None,
        )
        self._storage.upsert_job(job)
        self._wakeup.set()
        return job

    def schedule_interval(
        self,
        *,
        job_id: str,
        handler: str,
        interval_seconds: int,
        payload: dict[str, Any] | None = None,
        run_immediately: bool = False,
        max_retries: int = 3,
    ) -> ScheduledJobRecord:
        existing = self._storage.get_job(job_id)
        now = time.time()
        next_run = now if run_immediately else (now + interval_seconds)
        if existing and existing.enabled and existing.interval_seconds == interval_seconds:
            next_run = existing.next_run_at
        job = ScheduledJobRecord(
            id=job_id,
            kind="interval",
            handler=handler,
            payload=payload or {},
            next_run_at=next_run,
            interval_seconds=interval_seconds,
            daily_hhmm=None,
            timezone=None,
            enabled=True,
            retry_count=0,
            max_retries=max_retries,
            last_error=None,
        )
        self._storage.upsert_job(job)
        self._wakeup.set()
        return job

    def schedule_daily(
        self,
        *,
        job_id: str,
        handler: str,
        hhmm: str,
        timezone: str,
        payload: dict[str, Any] | None = None,
        max_retries: int = 3,
    ) -> ScheduledJobRecord:
        next_run = compute_next_daily_timestamp(hhmm, timezone)
        job = ScheduledJobRecord(
            id=job_id,
            kind="daily",
            handler=handler,
            payload=payload or {},
            next_run_at=next_run,
            interval_seconds=None,
            daily_hhmm=hhmm,
            timezone=timezone,
            enabled=True,
            retry_count=0,
            max_retries=max_retries,
            last_error=None,
        )
        self._storage.upsert_job(job)
        self._wakeup.set()
        return job

    def change_daily_timezone(self, timezone: str) -> None:
        for job in self.list_jobs():
            if job.kind == "daily" and job.daily_hhmm and job.timezone != timezone:
                self.schedule_daily(job_id=job.id, handler=job.handler, hhmm=job.daily_hhmm,
                                    timezone=timezone, payload=job.payload, max_retries=job.max_retries)

    def cancel_job(self, job_id: str) -> bool:
        removed = self._storage.delete_job(job_id)
        if removed:
            self._wakeup.set()
        return removed

    def list_jobs(self) -> list[ScheduledJobRecord]:
        return self._storage.list_jobs(enabled_only=True)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="t3-companion-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        self._wakeup.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                self._task.cancel()
            self._task = None

    async def run_due_once(self, now_ts: float | None = None) -> int:
        """Execute all currently due jobs once (also used directly in deterministic tests)."""
        now = now_ts if now_ts is not None else time.time()
        jobs = self._storage.list_jobs(enabled_only=True)
        executed = 0
        for job in jobs:
            if job.next_run_at > now or self._storage.get_job(job.id) != job:
                continue
            handler = self._handlers.get(job.handler)
            if handler is None:
                logger.warning("Scheduler job '%s' references unknown handler '%s'", job.id, job.handler)
                self._storage.upsert_job(replace(job, enabled=False, last_error="Unknown handler"))
                continue
            executed += 1
            try:
                await handler(dict(job.payload))
                if self._storage.get_job(job.id) == job:
                    self._advance_after_success(job, now)
            except Exception as exc:
                logger.error("Scheduled job '%s' failed: %s", job.id, exc)
                if self._storage.get_job(job.id) == job:
                    self._reschedule_after_failure(job, GLOBAL_REDACTOR.redact(str(exc)), now)
        return executed

    def _advance_after_success(self, job: ScheduledJobRecord, now: float) -> None:
        if job.kind == "once":
            self._storage.delete_job(job.id)
            return
        if job.kind == "interval" and job.interval_seconds:
            next_run = max(now + job.interval_seconds, job.next_run_at + job.interval_seconds)
            self._storage.upsert_job(
                ScheduledJobRecord(
                    id=job.id,
                    kind=job.kind,
                    handler=job.handler,
                    payload=job.payload,
                    next_run_at=next_run,
                    interval_seconds=job.interval_seconds,
                    daily_hhmm=None,
                    timezone=None,
                    enabled=True,
                    retry_count=0,
                    max_retries=job.max_retries,
                    last_error=None,
                )
            )
            return
        if job.kind == "daily" and job.daily_hhmm and job.timezone:
            next_run = compute_next_daily_timestamp(job.daily_hhmm, job.timezone, now_ts=now + 1)
            self._storage.upsert_job(
                ScheduledJobRecord(
                    id=job.id,
                    kind=job.kind,
                    handler=job.handler,
                    payload=job.payload,
                    next_run_at=next_run,
                    interval_seconds=None,
                    daily_hhmm=job.daily_hhmm,
                    timezone=job.timezone,
                    enabled=True,
                    retry_count=0,
                    max_retries=job.max_retries,
                    last_error=None,
                )
            )

    def _reschedule_after_failure(self, job: ScheduledJobRecord, error: str, now: float) -> None:
        retries = job.retry_count + 1
        if retries <= job.max_retries:
            backoff = min(300, 15 * (2 ** (retries - 1)))
            self._storage.upsert_job(
                ScheduledJobRecord(
                    id=job.id,
                    kind=job.kind,
                    handler=job.handler,
                    payload=job.payload,
                    next_run_at=now + backoff,
                    interval_seconds=job.interval_seconds,
                    daily_hhmm=job.daily_hhmm,
                    timezone=job.timezone,
                    enabled=True,
                    retry_count=retries,
                    max_retries=job.max_retries,
                    last_error=error[:300],
                )
            )
            return

        # Max retries exhausted: disable once-jobs, advance recurring jobs to next regular slot
        if job.kind == "once":
            self._storage.upsert_job(replace(job, enabled=False, retry_count=retries, last_error=error[:300]))
            if job.handler == "reminders.fire" and isinstance(job.payload.get("reminder_id"), int):
                self._storage.update_reminder_status(job.payload["reminder_id"], "failed")
        else:
            self._advance_after_success(job, now)

    async def _loop(self) -> None:
        while not self._stopping:
            self._wakeup.clear()
            await self.run_due_once()
            jobs = self._storage.list_jobs(enabled_only=True)
            if jobs:
                delay = max(0.05, min(self._max_sleep, jobs[0].next_run_at - time.time()))
            else:
                delay = self._max_sleep
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=delay)
            except TimeoutError:
                continue
