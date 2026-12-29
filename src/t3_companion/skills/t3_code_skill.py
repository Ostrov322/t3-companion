"""Phase 4 T3 Code read-only integration skill: /projects, /threads, /agents, per-project mute (EN/RU)."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest, SkillRuntime
from t3_companion.core.types import (
    CommandSpec,
    Event,
    HealthStatus,
    InlineButton,
    OutgoingMessage,
    PermissionLevel,
    Priority,
    ToolSpec,
)
from t3_companion.integrations.t3_code import (
    PartialThreadList,
    T3CodeAdapterProtocol,
    T3CodeCLIAdapter,
    T3ThreadSummary,
)

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES: frozenset[str] = frozenset({"running", "starting", "preparing", "queued"})
_NOTIFY_STATUSES: frozenset[str] = frozenset({"completed", "failed", "waiting", "interrupted"})


def _status_icon(status: str) -> str:
    return {
        "running": "🟢",
        "starting": "🟡",
        "preparing": "🟡",
        "queued": "⏳",
        "waiting": "❓",
        "completed": "✅",
        "failed": "🔴",
        "interrupted": "🟠",
        "idle": "⚪",
    }.get(status, "⚪")


class T3CodeSkill(BaseSkill):
    """Strictly read-only T3 Code skill backed by the official T3 CLI adapter."""

    name = "t3_code"
    description = "Read-only T3 Code projects, threads, agents, and completion notifications"

    def __init__(self, adapter: T3CodeAdapterProtocol | None = None) -> None:
        super().__init__()
        self._adapter = adapter
        self._last_poll = time.time()

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "projects",
                "Configured T3 Code projects and per-project mute toggles",
                PermissionLevel.READ,
            ),
            CommandSpec("threads", "Recent T3 Code threads", PermissionLevel.READ),
            CommandSpec("agents", "Active and waiting T3 Code agents", PermissionLevel.READ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="list_t3_agents",
                description="List currently running or waiting T3 Code agents (read-only)",
                permission=PermissionLevel.READ,
            ),
            ToolSpec(
                name="list_t3_threads",
                description="List recent T3 Code threads and their completion statuses (read-only)",
                permission=PermissionLevel.READ,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        if self._adapter is None:
            self._adapter = T3CodeCLIAdapter(runtime.config.t3_code)
        runtime.scheduler.register_handler("t3_code.poll_status", self._scheduled_poll)
        cfg = runtime.config.t3_code
        if cfg.enabled and cfg.notifications_enabled and cfg.status_poll_interval_seconds > 0:
            self._last_poll = float(runtime.storage.get_setting("t3_last_poll_start") or self._last_poll)
            runtime.scheduler.schedule_interval(
                job_id="sys:t3_code_poll",
                handler="t3_code.poll_status",
                interval_seconds=cfg.status_poll_interval_seconds,
            )
        else:
            runtime.scheduler.cancel_job("sys:t3_code_poll")

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        if req.command == "projects":
            return await self.render_projects()
        if req.command == "threads":
            return await self.render_threads()
        if req.command == "agents":
            return await self.render_agents()
        return OutgoingMessage(text=self.t(en="Unknown T3 Code command.", ru="Неизвестная команда T3 Code."))

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        if tool_name == "list_t3_agents":
            return await self.render_agents()
        if tool_name == "list_t3_threads":
            return await self.render_threads()
        raise NotImplementedError(tool_name)

    def get_muted_projects(self) -> set[str]:
        assert self.runtime is not None
        raw = self.runtime.storage.get_setting("t3_muted_projects")
        if not raw:
            return set()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(p).lower() for p in parsed}
        except json.JSONDecodeError:
            pass
        return set()

    def is_project_muted(self, project_name: str) -> bool:
        return project_name.lower() in self.get_muted_projects()

    def project_allowed(self, project_name: str) -> bool:
        assert self.runtime is not None
        allowed = self.runtime.config.t3_code.notification_projects
        return not allowed or any(p.strip().casefold() == project_name.casefold() for p in allowed)

    async def set_project_muted(self, project_name: str, muted: bool) -> str | None:
        """Mute or unmute a configured project by name; returns canonical name or None if unknown."""
        assert self.runtime is not None and self._adapter is not None
        match = next(
            (p.name for p in await self._adapter.list_projects() if p.name.lower() == project_name.lower()),
            None,
        )
        if match is None:
            return None
        current = self.get_muted_projects()
        if muted:
            current.add(match.lower())
        else:
            current.discard(match.lower())
        self.runtime.storage.set_setting(
            "t3_muted_projects", json.dumps(sorted(current), ensure_ascii=False)
        )
        return match

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        if req.action == "toggle_mute":
            proj_name = req.payload.strip()
            if not self.project_allowed(proj_name):
                return await self.render_projects()
            was_muted = self.is_project_muted(proj_name)
            updated = await self.set_project_muted(proj_name, muted=not was_muted)
            if updated is None:
                return OutgoingMessage(
                    text=self.t(
                        en=f"❓ Project '{proj_name}' was not found in configuration.",
                        ru=f"❓ Проект «{proj_name}» не найден в конфигурации.",
                    )
                )
            return await self.render_projects()
        return None

    async def render_projects(self) -> OutgoingMessage:
        assert self.runtime is not None and self._adapter is not None
        info = await self._adapter.get_service_info()
        projects = await self._adapter.list_projects()
        notifications = self.runtime.notifications
        if not notifications.is_notifications_enabled():
            alert_status = self.t(en="🔕 OFF (/settings notify on)", ru="🔕 ВЫКЛ (/settings notify on)")
        elif notifications.is_t3_muted():
            alert_status = self.t(en="🔕 PAUSED (/unmute)", ru="🔕 ПАУЗА (/unmute)")
        else:
            alert_status = self.t(en="🔔 ON", ru="🔔 ВКЛ")
        cli_badge = (
            self.t(en="🟢 available", ru="🟢 доступен")
            if info.available
            else self.t(en="🔴 unavailable", ru="🔴 недоступен")
        )
        lines = [
            self.t(
                en=f"📁 T3 Code Projects ({info.version}, CLI: {cli_badge})",
                ru=f"📁 Проекты T3 Code ({info.version}, CLI: {cli_badge})",
            ),
            self.t(
                en=f"T3 agent notifications: {alert_status}\n",
                ru=f"Уведомления об агентах T3: {alert_status}\n",
            ),
        ]
        buttons: list[list[InlineButton]] = []
        if not projects:
            lines.append(
                self.t(
                    en="No projects found. Check T3 discovery or [[t3_code.projects]].",
                    ru="Проектов нет. Проверьте автообнаружение T3 или [[t3_code.projects]].",
                )
            )
        else:
            for p in projects:
                if not self.project_allowed(p.name):
                    label = self.t(en="🔕 excluded by config", ru="🔕 отключено в конфиге")
                    lines.append(f"• {p.name} ({label}) — {p.path}")
                    continue
                muted = self.is_project_muted(p.name)
                bell = (
                    self.t(en="🔕 muted", ru="🔕 заглушен")
                    if muted
                    else self.t(en="allowed", ru="разрешены")
                )
                lines.append(f"• {p.name} ({bell}) — {p.path}")
                if len(buttons) < 5 and len(f"t3_code:toggle_mute:{p.name}".encode()) <= 64:
                    btn_label = (
                        self.t(en=f"🔔 Unmute {p.name}", ru=f"🔔 Включить {p.name}")
                        if muted
                        else self.t(en=f"🔕 Mute {p.name}", ru=f"🔕 Заглушить {p.name}")
                    )
                    buttons.append(
                        [InlineButton(btn_label, callback_data=f"t3_code:toggle_mute:{p.name}")]
                    )
            lines.append(
                self.t(
                    en="\nQuick commands: /mute <project>, /unmute <project>, /mute (all T3 projects)",
                    ru="\nБыстрое управление: /mute <проект>, /unmute <проект>, /mute (все проекты T3)",
                )
            )
        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def render_threads(self, limit: int = 8) -> OutgoingMessage:
        assert self._adapter is not None
        threads = await self._adapter.list_all_threads(limit_per_project=limit)
        if not threads:
            return OutgoingMessage(
                text=self.t(
                    en="📭 No T3 Code threads found (or no projects configured).",
                    ru="📭 Треды T3 Code не найдены (или проекты не настроены).",
                )
            )

        lines = [
            self.t(
                en="🧵 Recent T3 Code Threads (read-only):\n",
                ru="🧵 Последние треды T3 Code (read-only):\n",
            )
        ]
        buttons: list[list[InlineButton]] = []
        for t in threads[:limit]:
            icon = _status_icon(t.status)
            model_part = f" | {t.model}" if t.model else ""
            lines.append(f"{icon} [{t.project_name}] {t.title} — {t.status}{model_part}")
            if t.link and len(buttons) < 5:
                buttons.append([InlineButton(f"🔗 {t.title[:28]}", url=t.link)])
        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def render_agents(self) -> OutgoingMessage:
        assert self._adapter is not None
        threads = await self._adapter.list_all_threads(limit_per_project=15)
        active = [t for t in threads if t.status in _ACTIVE_STATUSES]
        waiting = [t for t in threads if t.status == "waiting" or t.blocked_on_wait]
        recent_done = [t for t in threads if t.status in {"completed", "failed"}][:3]

        lines = [self.t(en="🤖 T3 Code Agents\n", ru="🤖 Агенты T3 Code\n")]
        buttons: list[list[InlineButton]] = []

        if active:
            lines.append(
                self.t(en=f"🟢 Active ({len(active)}):", ru=f"🟢 Активные ({len(active)}):")
            )
            for t in active:
                lines.append(f"• [{t.project_name}] {t.title} ({t.status}, {t.model or t.provider})")
                if t.link and len(buttons) < 5:
                    buttons.append([InlineButton(f"🔗 {t.title[:28]}", url=t.link)])
        else:
            lines.append(
                self.t(en="⚪ No active agents right now.", ru="⚪ Сейчас активных агентов нет.")
            )

        if waiting:
            lines.append(
                self.t(
                    en=f"\n❓ Waiting for input ({len(waiting)}):",
                    ru=f"\n❓ Ожидают ответа ({len(waiting)}):",
                )
            )
            for t in waiting:
                lines.append(f"• [{t.project_name}] {t.title}")
                if t.link and len(buttons) < 5:
                    buttons.append([InlineButton(f"❓ {t.title[:28]}", url=t.link)])

        if recent_done:
            lines.append(self.t(en="\n📌 Recently finished:", ru="\n📌 Недавно завершённые:"))
            for t in recent_done:
                lines.append(f"• {_status_icon(t.status)} [{t.project_name}] {t.title} ({t.status})")

        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def sync_pr_links(self) -> list[T3ThreadSummary]:
        """Explicit /pr check may refresh T3 links even when background polling is muted."""
        assert self.runtime and self._adapter
        threads = await self._adapter.list_all_threads(limit_per_project=None)
        payload = {"threads": threads, "complete": not isinstance(threads, PartialThreadList)}
        await self.runtime.event_bus.publish(Event("t3.snapshot", payload, self.name))
        return threads

    async def _scheduled_poll(self, payload: dict[str, Any]) -> None:
        await self.poll_status_transitions()

    async def poll_status_transitions(self) -> list[T3ThreadSummary]:
        """Detect thread state transitions (completed / failed / waiting) and notify once."""
        assert self.runtime is not None and self._adapter is not None
        enabled_since = self.runtime.notifications.t3_notifications_enabled_since()
        if enabled_since is None:
            return []  # T3 or global mute: no discovery, CLI calls or snapshot updates.
        started = time.time()
        threads = await self.sync_pr_links()
        storage = self.runtime.storage
        prev = storage.get_t3_snapshots()
        notified: list[T3ThreadSummary] = []
        historical = 0
        for t in threads:
            old = prev.get(t.thread_id)
            if old and (old["status"], old["updated_at"], old["run_id"], old["project_name"]) == (
                t.status, t.updated_at, t.run_id, t.project_name
            ):
                continue
            if t.status in _NOTIFY_STATUSES:
                if old is None:
                    changed = True
                elif old["run_id"] and t.run_id:
                    changed = old["status"] != t.status or old["run_id"] != t.run_id
                else:
                    # Legacy CLI versions and snapshots pre-dating run IDs.
                    changed = old["status"] != t.status or bool(
                        t.updated_at and old["updated_at"] != t.updated_at
                    )
                if changed and (old is None or enabled_since > self._last_poll):
                    # Include fast turns after /unmute, but not the backlog from the pause.
                    try:
                        timestamp = t.completed_at if t.status == "completed" else t.updated_at
                        finished = datetime.fromisoformat(timestamp or t.updated_at).timestamp()
                    except ValueError:
                        finished = 0
                    changed = finished >= max(self._last_poll, enabled_since)
                    if not changed:
                        historical += 1
                if changed and await self._notify_transition(t):
                    notified.append(t)
            # Commit after delivery so transient transport failures can be retried.
            storage.save_t3_snapshot(
                thread_id=t.thread_id, project_name=t.project_name, title=t.title,
                status=t.status, link=t.link, updated_at=t.updated_at, run_id=t.run_id,
            )
        if historical:
            logger.info("T3 skipped %d historical thread notifications (baseline)", historical)
        if not isinstance(threads, PartialThreadList):
            self._last_poll = started
            storage.set_setting("t3_last_poll_start", str(started))
        return notified

    async def _notify_transition(self, t: T3ThreadSummary) -> bool:
        assert self.runtime is not None
        # A /mute may have arrived while awaiting the snapshot or an earlier delivery.
        if self.runtime.notifications.is_t3_muted():
            logger.info("T3 notification skipped: T3 muted during poll")
            return False
        if not self.project_allowed(t.project_name):
            logger.info("T3 notification skipped: project %r excluded by config", t.project_name)
            return False
        if self.is_project_muted(t.project_name):
            logger.info("T3 notification skipped: project %r muted", t.project_name)
            return False
        label = {
            "completed": self.t(en="✅ Agent finished task", ru="✅ Агент завершил задачу"),
            "failed": self.t(en="🔴 Agent task failed", ru="🔴 Задача агента завершилась с ошибкой"),
            "waiting": self.t(en="❓ Agent is waiting for your reply", ru="❓ Агент ожидает вашего ответа"),
            "interrupted": self.t(en="🟠 Agent task interrupted", ru="🟠 Задача агента прервана"),
        }.get(
            t.status,
            self.t(en=f"ℹ️ Status changed: {t.status}", ru=f"ℹ️ Статус изменён: {t.status}"),
        )
        prio = Priority.HIGH if t.status in {"failed", "waiting"} else Priority.NORMAL
        btns = (
            [[InlineButton(self.t(en="🔗 Open thread", ru="🔗 Открыть тред"), url=t.link)]]
            if t.link
            else []
        )
        sent = await self.runtime.notifications.notify(
            f"{label}\n[{t.project_name}] {t.title}",
            category="t3",
            priority=prio,
            dedup_key=f"t3:{t.thread_id}:{t.status}:{t.run_id or t.updated_at}",
            buttons=btns,
        )
        logger.info("T3 notification %s: project=%r status=%s",
                    "sent" if sent else "suppressed", t.project_name, t.status)
        return sent

    async def health_check(self) -> HealthStatus:
        if self._adapter is None:
            return HealthStatus(name=self.name, ok=False, detail="adapter missing")
        info = await self._adapter.get_service_info()
        return HealthStatus(
            name=self.name,
            ok=info.available,
            detail=f"{info.version} (read-only CLI)" if info.available else info.detail,
        )
