"""Phase 4 T3 Code read-only integration skill: /projects, /threads, /agents, per-project mute (EN/RU)."""

from __future__ import annotations

import json
from typing import Any

from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest, SkillRuntime
from t3_companion.core.types import (
    CommandSpec,
    HealthStatus,
    InlineButton,
    OutgoingMessage,
    PermissionLevel,
    Priority,
    ToolSpec,
)
from t3_companion.integrations.t3_code import (
    T3CodeAdapterProtocol,
    T3CodeCLIAdapter,
    T3ThreadSummary,
)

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
            runtime.scheduler.schedule_interval(
                job_id="sys:t3_code_poll",
                handler="t3_code.poll_status",
                interval_seconds=cfg.status_poll_interval_seconds,
            )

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

    def set_project_muted(self, project_name: str, muted: bool) -> str | None:
        """Mute or unmute a configured project by name; returns canonical name or None if unknown."""
        assert self.runtime is not None and self._adapter is not None
        match = next(
            (p.name for p in self._adapter.configured_projects() if p.name.lower() == project_name.lower()),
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
            was_muted = self.is_project_muted(proj_name)
            updated = self.set_project_muted(proj_name, muted=not was_muted)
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
        projects = self._adapter.configured_projects()
        global_on = self.runtime.notifications.is_notifications_enabled()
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
                en=f"Global notifications: {'🔔 ON' if global_on else '🔕 MUTED (/unmute)'}\n",
                ru=f"Общие уведомления: {'🔔 ВКЛ' if global_on else '🔕 ВЫКЛ (/unmute)'}\n",
            ),
        ]
        buttons: list[list[InlineButton]] = []
        if not projects:
            lines.append(
                self.t(
                    en="No projects configured. Add [[t3_code.projects]] in config.toml.",
                    ru="Проекты не настроены. Добавьте [[t3_code.projects]] в config.toml.",
                )
            )
        else:
            for p in projects:
                muted = self.is_project_muted(p.name)
                bell = (
                    self.t(en="🔕 muted", ru="🔕 заглушен")
                    if muted
                    else self.t(en="🔔 alerts on", ru="🔔 уведомления вкл")
                )
                lines.append(f"• {p.name} ({bell}) — {p.path}")
                if len(buttons) < 5:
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
                    en="\nQuick commands: /mute <project>, /unmute <project>, /mute (all)",
                    ru="\nБыстрое управление: /mute <проект>, /unmute <проект>, /mute (все)",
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

    async def _scheduled_poll(self, payload: dict[str, Any]) -> None:
        await self.poll_status_transitions()

    async def poll_status_transitions(self) -> list[T3ThreadSummary]:
        """Detect thread state transitions (completed / failed / waiting) and notify once."""
        assert self.runtime is not None and self._adapter is not None
        threads = await self._adapter.list_all_threads(limit_per_project=15)
        prev = self.runtime.storage.get_t3_snapshots()
        notified: list[T3ThreadSummary] = []

        for t in threads:
            old = prev.get(t.thread_id)
            old_status = old["status"] if old else None
            old_updated_at = old["updated_at"] if old else None
            self.runtime.storage.save_t3_snapshot(
                thread_id=t.thread_id,
                project_name=t.project_name,
                title=t.title,
                status=t.status,
                link=t.link,
                updated_at=t.updated_at,
            )
            if old_status is None:
                continue
            status_changed = old_status != t.status and t.status in _NOTIFY_STATUSES
            fast_turn_finished = (
                t.status in {"completed", "failed", "waiting"}
                and bool(t.updated_at)
                and old_updated_at != t.updated_at
            )
            if status_changed or fast_turn_finished:
                if self.is_project_muted(t.project_name):
                    continue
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
                await self.runtime.notifications.notify(
                    f"{label}\n[{t.project_name}] {t.title}",
                    priority=prio,
                    dedup_key=f"t3:{t.thread_id}:{t.status}:{t.updated_at}",
                    buttons=btns,
                )
                notified.append(t)
        return notified

    async def health_check(self) -> HealthStatus:
        if self._adapter is None:
            return HealthStatus(name=self.name, ok=False, detail="adapter missing")
        info = await self._adapter.get_service_info()
        return HealthStatus(
            name=self.name,
            ok=info.available,
            detail=f"{info.version} (read-only CLI)" if info.available else info.detail,
        )
