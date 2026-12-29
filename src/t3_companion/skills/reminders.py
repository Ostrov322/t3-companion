"""Reminders and scheduled tasks skill: /remind and /tasks (EN/RU)."""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest, SkillRuntime, request_channel
from t3_companion.core.types import (
    CommandSpec,
    InlineButton,
    OutgoingMessage,
    PermissionLevel,
    Priority,
    ToolSpec,
)

_RELATIVE_RE = re.compile(
    r"^(?:in\s+)?(\d+)\s*(s|sec|m|min|h|hr|d|day|с|сек|м|мин|ч|д)\b(.*)$", re.IGNORECASE | re.DOTALL
)
_TOMORROW_RE = re.compile(r"^(?:tomorrow|завтра)(?:\s+(\d{1,2}):(\d{2}))?\s+(.+)$", re.IGNORECASE | re.DOTALL)
_ISO_DT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{1,2}):(\d{2})\s+(.+)$", re.DOTALL)


def parse_reminder_spec(
    raw: str, tz: ZoneInfo, now_ts: float | None = None
) -> tuple[float, str] | None:
    """Parse reminder argument string into (due_epoch, reminder_text)."""
    text = raw.strip()
    if not text:
        return None
    now_epoch = now_ts if now_ts is not None else time.time()
    now_dt = datetime.fromtimestamp(now_epoch, tz=tz)

    m = _RELATIVE_RE.match(text)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        body = m.group(3).strip()
        if amount <= 0 or not body:
            return None
        mult = {
            "s": 1,
            "sec": 1,
            "с": 1,
            "сек": 1,
            "m": 60,
            "min": 60,
            "м": 60,
            "мин": 60,
            "h": 3600,
            "hr": 3600,
            "ч": 3600,
            "d": 86400,
            "day": 86400,
            "д": 86400,
        }[unit]
        return now_epoch + amount * mult, body

    m = _TOMORROW_RE.match(text)
    if m:
        hour = int(m.group(1)) if m.group(1) else 10
        minute = int(m.group(2)) if m.group(2) else 0
        body = m.group(3).strip()
        if not (0 <= hour <= 23 and 0 <= minute <= 59) or not body:
            return None
        due_dt = (now_dt + timedelta(days=1)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        return due_dt.timestamp(), body

    m = _ISO_DT_RE.match(text)
    if m:
        date_str, h_s, m_s, body = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        try:
            due_dt = datetime.strptime(f"{date_str} {int(h_s):02d}:{int(m_s):02d}", "%Y-%m-%d %H:%M")
            due_dt = due_dt.replace(tzinfo=tz)
        except ValueError:
            return None
        if not body or due_dt.timestamp() <= now_epoch:
            return None
        return due_dt.timestamp(), body

    return None


class RemindersSkill(BaseSkill):
    """Creates, lists, cancels, and fires persistent reminders."""

    name = "reminders"
    description = "One-shot reminders and active scheduler jobs"

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "remind",
                "Create a persistent reminder",
                PermissionLevel.ACTION,
                usage="<10m|2h|3d|tomorrow 10:00|YYYY-MM-DD HH:MM> <text>",
            ),
            CommandSpec("tasks", "List active reminders and scheduled jobs", PermissionLevel.READ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="create_reminder",
                description="Create a reminder at a relative or absolute time",
                permission=PermissionLevel.ACTION,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "when": {"type": "string", "description": "e.g. '30m', '3d', 'tomorrow 10:00'"},
                        "text": {"type": "string", "description": "Reminder message"},
                    },
                    "required": ["when", "text"],
                },
            ),
            ToolSpec(
                name="list_tasks",
                description="List active reminders and scheduled background jobs",
                permission=PermissionLevel.READ,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        runtime.scheduler.register_handler("reminders.fire", self._fire_reminder)

    def _user_tz(self) -> ZoneInfo:
        assert self.runtime is not None
        tz_name = self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        return ZoneInfo(tz_name)

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        if req.command == "remind":
            return self._create_reminder(req.args_text, chat_id=req.chat_id, user_id=req.user_id)
        if req.command == "tasks":
            return self._list_tasks(req.user_id)
        return OutgoingMessage(text=self.t(en="Unknown reminders command.", ru="Неизвестная команда напоминаний."))

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        if req.action == "page" and req.payload.isdigit():
            return self._list_tasks(req.user_id, int(req.payload))
        if req.action == "cancel" and req.payload.isdigit():
            rem_id = int(req.payload)
            rem = self.runtime.storage.get_reminder(rem_id)
            if (rem is None or rem.status != "pending" or rem.user_id != req.user_id
                    or rem.channel != request_channel.get()):
                return OutgoingMessage(
                    text=self.t(
                        en=f"Reminder #{rem_id} was already fired or cancelled.",
                        ru=f"Напоминание #{rem_id} уже выполнено или отменено.",
                    )
                )
            self.runtime.scheduler.cancel_job(rem.job_id)
            self.runtime.storage.update_reminder_status(rem_id, "cancelled")
            return OutgoingMessage(
                text=self.t(
                    en=f"❌ Reminder #{rem_id} cancelled: {rem.text}",
                    ru=f"❌ Напоминание #{rem_id} отменено: {rem.text}",
                )
            )
        return None

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        if tool_name == "create_reminder":
            when = str(arguments.get("when", "")).strip()
            body = str(arguments.get("text", "")).strip()
            return self._create_reminder(f"{when} {body}", chat_id=chat_id, user_id=user_id)
        if tool_name == "list_tasks":
            return self._list_tasks(user_id)
        raise NotImplementedError(tool_name)

    def _create_reminder(self, raw_spec: str, *, chat_id: int, user_id: int) -> OutgoingMessage:
        assert self.runtime is not None
        tz = self._user_tz()
        parsed = parse_reminder_spec(raw_spec, tz)
        if parsed is None:
            return OutgoingMessage(
                text=self.t(
                    en=(
                        "⏰ Could not parse reminder time.\n\n"
                        "Examples:\n"
                        "• /remind 30m Check deployment\n"
                        "• /remind 3d Check VPS invoice\n"
                        "• /remind tomorrow 10:00 Review application\n"
                        "• /remind 2026-12-28 14:00 Sync call"
                    ),
                    ru=(
                        "⏰ Не удалось распознать время напоминания.\n\n"
                        "Примеры:\n"
                        "• /remind 30m Проверить деплой\n"
                        "• /remind 3d Проверить оплату сервера\n"
                        "• /remind завтра 10:00 Проверить статус заявки\n"
                        "• /remind 2026-12-28 14:00 Созвон"
                    ),
                )
            )
        due_at, text = parsed
        job_id = f"rem:{uuid.uuid4().hex[:10]}"
        reminder = self.runtime.storage.add_reminder(
            job_id=job_id, chat_id=chat_id, user_id=user_id, text=text, due_at=due_at,
            channel=request_channel.get(),
        )
        self.runtime.scheduler.schedule_once(
            job_id=job_id,
            handler="reminders.fire",
            run_at=due_at,
            payload={"reminder_id": reminder.id},
        )
        due_str = datetime.fromtimestamp(due_at, tz=tz).strftime("%Y-%m-%d %H:%M (%Z)")
        return OutgoingMessage(
            text=self.t(
                en=f"✅ Reminder #{reminder.id} set for {due_str}:\n“{text}”",
                ru=f"✅ Напоминание #{reminder.id} создано на {due_str}:\n«{text}»",
            ),
            buttons=[
                [
                    InlineButton(
                        self.t(en="🗑 Cancel", ru="🗑 Отменить"),
                        callback_data=f"reminders:cancel:{reminder.id}",
                    )
                ]
            ],
        )

    def _list_tasks(self, user_id: int, page: int = 0) -> OutgoingMessage:
        assert self.runtime is not None
        tz = self._user_tz()
        reminders = [r for r in self.runtime.storage.list_reminders(status="pending")
                     if r.channel == request_channel.get() and r.user_id == user_id]
        jobs = self.runtime.scheduler.list_jobs()
        bg_jobs = [j for j in jobs if not j.id.startswith("rem:")]

        lines: list[str] = [
            self.t(en="📋 Active Tasks & Reminders\n", ru="📋 Текущие задачи и напоминания\n")
        ]
        buttons: list[list[InlineButton]] = []

        if reminders:
            lines.append(self.t(en="⏰ Reminders:", ru="⏰ Напоминания:"))
            page = min(page, (len(reminders) - 1) // 10)
            for r in reminders[page * 10 : page * 10 + 10]:
                due_str = datetime.fromtimestamp(r.due_at, tz=tz).strftime("%Y-%m-%d %H:%M")
                lines.append(f"• #{r.id} [{due_str}] {r.text}")
                buttons.append(
                    [
                        InlineButton(
                            self.t(en=f"❌ Cancel #{r.id}", ru=f"❌ Отменить #{r.id}"),
                            callback_data=f"reminders:cancel:{r.id}",
                        )
                    ]
                )
        else:
            lines.append(self.t(en="⏰ No active reminders.", ru="⏰ Активных напоминаний нет."))

        if len(reminders) > 10:
            nav = []
            if page:
                nav.append(InlineButton("◀", callback_data=f"reminders:page:{page - 1}"))
            if (page + 1) * 10 < len(reminders):
                nav.append(InlineButton("▶", callback_data=f"reminders:page:{page + 1}"))
            buttons.append(nav)

        if bg_jobs:
            lines.append(self.t(en="\n🔁 Background schedules:", ru="\n🔁 Фоновые расписания:"))
            for j in bg_jobs:
                next_str = datetime.fromtimestamp(j.next_run_at, tz=tz).strftime("%Y-%m-%d %H:%M")
                lines.append(
                    self.t(
                        en=f"• {j.id} ({j.kind}) → next run {next_str}",
                        ru=f"• {j.id} ({j.kind}) → след. запуск {next_str}",
                    )
                )
        else:
            lines.append(
                self.t(
                    en="\n🔁 No background schedules active.",
                    ru="\n🔁 Фоновые расписания не активированы.",
                )
            )

        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def _fire_reminder(self, payload: dict[str, Any]) -> None:
        assert self.runtime is not None
        rem_id = int(payload.get("reminder_id", 0))
        reminder = self.runtime.storage.get_reminder(rem_id)
        if not reminder or reminder.status != "pending":
            return
        resume_at = self.runtime.notifications.quiet_until()
        if resume_at and self.runtime.notifications.is_notifications_enabled():
            self.runtime.scheduler.schedule_once(job_id=reminder.job_id, handler="reminders.fire",
                                                 run_at=resume_at, payload={"reminder_id": rem_id})
            return
        text = reminder.text
        sent = await self.runtime.notifications.notify(
            self.t(en=f"⏰ Reminder:\n{text}", ru=f"⏰ Напоминание:\n{text}"),
            priority=Priority.HIGH,
            category="reminder",
            channel=reminder.channel,
            chat_id=reminder.user_id,
        )
        self.runtime.storage.update_reminder_status(rem_id, "fired" if sent else "suppressed")
