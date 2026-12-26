"""Core skill: /start, /help, /health, /settings, /memory, /cancel."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from t3_companion import __version__
from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest
from t3_companion.core.types import CommandSpec, InlineButton, OutgoingMessage, PermissionLevel


def _read_self_rss_mb() -> float:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        pass
    return 0.0


class CoreSkill(BaseSkill):
    """Provides navigation, self-health, settings, explicit user memory, and confirmation cancel."""

    name = "core"
    description = "Главное меню, справка, здоровье ассистента, настройки и память"

    def __init__(self) -> None:
        super().__init__()
        self._started_at = time.monotonic()

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec("start", "Главное меню ассистента", PermissionLevel.READ),
            CommandSpec("help", "Список доступных команд", PermissionLevel.READ),
            CommandSpec("health", "Здоровье самого ассистента", PermissionLevel.READ),
            CommandSpec(
                "settings",
                "Просмотр и изменение настроек",
                PermissionLevel.ACTION,
                usage="/settings [tz <Zone> | notify on|off | quiet on|off | memory on|off | export]",
            ),
            CommandSpec(
                "mute",
                "Отключить все уведомления или только для выбранного проекта T3",
                PermissionLevel.ACTION,
                usage="/mute [имя_проекта]",
            ),
            CommandSpec(
                "unmute",
                "Включить все уведомления или для выбранного проекта T3",
                PermissionLevel.ACTION,
                usage="/unmute [имя_проекта]",
            ),
            CommandSpec(
                "memory",
                "Управление памятью ассистента",
                PermissionLevel.ACTION,
                usage="/memory [list | add <текст> | search <запрос> | delete <id> | clear | export]",
            ),
            CommandSpec("cancel", "Отменить ожидающие подтверждения", PermissionLevel.ACTION),
        ]

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        if req.command == "start":
            return self._render_menu()
        if req.command == "help":
            return self._render_help()
        if req.command == "health":
            return await self._render_health()
        if req.command == "settings":
            return self._handle_settings(req)
        if req.command in {"mute", "unmute"}:
            return self._handle_mute(req, muted=(req.command == "mute"))
        if req.command == "memory":
            return self._handle_memory(req)
        if req.command == "cancel":
            cancelled = self.runtime.permissions.cancel_all_for_user(req.user_id)
            if cancelled:
                return OutgoingMessage(text=f"✅ Отменено ожидающих подтверждений: {cancelled}.")
            return OutgoingMessage(text="Нет активных операций, ожидающих подтверждения.")
        return OutgoingMessage(text="Неизвестная системная команда.")

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        if req.action == "cmd":
            resolved = self.runtime.registry.resolve_command(req.payload)
            if resolved is None:
                return OutgoingMessage(text="Команда сейчас недоступна.")
            skill, spec = resolved
            self.runtime.permissions.check(
                user_id=req.user_id, action=f"cmd:{spec.name}", level=spec.permission
            )
            fake_req = CommandRequest(
                command=req.payload,
                args_text="",
                args=[],
                chat_id=req.chat_id,
                user_id=req.user_id,
                username="",
                message_id=req.message_id,
            )
            return await skill.handle_command(fake_req)
        if req.action == "toggle_notifications":
            cur = self.runtime.notifications.is_notifications_enabled()
            self.runtime.storage.set_setting("notifications_enabled", "false" if cur else "true")
            return self._render_settings()
        if req.action == "toggle_quiet":
            cur = self._is_quiet_enabled()
            self.runtime.storage.set_setting("quiet_hours_enabled", "false" if cur else "true")
            return self._render_settings()
        if req.action == "toggle_memory":
            cur = self._is_memory_enabled()
            self.runtime.storage.set_setting("memory_enabled", "false" if cur else "true")
            return self._render_settings()
        return None

    def _is_quiet_enabled(self) -> bool:
        assert self.runtime is not None
        val = self.runtime.storage.get_setting("quiet_hours_enabled")
        if val is not None:
            return val.lower() == "true"
        return self.runtime.config.notifications.quiet_hours_enabled

    def _is_memory_enabled(self) -> bool:
        assert self.runtime is not None
        val = self.runtime.storage.get_setting("memory_enabled")
        if val is not None:
            return val.lower() == "true"
        return self.runtime.config.app.memory_enabled

    def _render_menu(self) -> OutgoingMessage:
        assert self.runtime is not None
        reg = self.runtime.registry
        rows: list[list[InlineButton]] = []
        row1: list[InlineButton] = []
        if reg.resolve_command("status"):
            row1.append(InlineButton("🖥 Статус VPS", callback_data="core:cmd:status"))
        if reg.resolve_command("processes"):
            row1.append(InlineButton("📊 Процессы", callback_data="core:cmd:processes"))
        if row1:
            rows.append(row1)

        row2: list[InlineButton] = []
        if reg.resolve_command("mail") and self.runtime.config.gmail.enabled:
            row2.append(InlineButton("📬 Почта", callback_data="core:cmd:mail"))
        if reg.resolve_command("threads"):
            row2.append(InlineButton("🤖 Треды T3", callback_data="core:cmd:threads"))
        if row2:
            rows.append(row2)

        row3: list[InlineButton] = []
        if reg.resolve_command("browser"):
            row3.append(InlineButton("🌐 Браузер", callback_data="core:cmd:browser"))
        if reg.resolve_command("gemini"):
            row3.append(InlineButton("✨ Gemini", callback_data="core:cmd:gemini"))
        if row3:
            rows.append(row3)

        rows.append(
            [
                InlineButton("⏰ Задачи", callback_data="core:cmd:tasks"),
                InlineButton("⚙️ Настройки", callback_data="core:cmd:settings"),
                InlineButton("💚 Health", callback_data="core:cmd:health"),
            ]
        )

        ai_state = "включён" if self.runtime.config.ai.enabled else "отключён (детерминированный режим)"
        text = (
            f"👋 T3 Companion v{__version__}\n"
            f"Транспорт: {self.runtime.config.telegram.transport} | AI: {ai_state}\n\n"
            "Выберите действие ниже или отправьте /help для полного списка команд."
        )
        return OutgoingMessage(text=text, buttons=rows)

    def _render_help(self) -> OutgoingMessage:
        assert self.runtime is not None
        lines = ["📖 Доступные команды:\n"]
        for spec in self.runtime.registry.all_commands():
            if spec.hidden:
                continue
            usage = f" ({spec.usage})" if spec.usage else ""
            lines.append(f"/{spec.name} — {spec.description} [{spec.permission.value}]{usage}")
        return OutgoingMessage(text="\n".join(lines))

    async def _render_health(self) -> OutgoingMessage:
        assert self.runtime is not None
        uptime_s = int(time.monotonic() - self._started_at)
        hrs, rem = divmod(uptime_s, 3600)
        mins, secs = divmod(rem, 60)
        rss_mb = _read_self_rss_mb()
        jobs_count = len(self.runtime.scheduler.list_jobs())
        pending_confirms = self.runtime.permissions.pending_count

        statuses = await self.runtime.registry.health_all()
        skill_lines = [
            f"{'🟢' if st.ok else '🟡'} {st.name}: {st.detail}" for st in statuses
        ]
        text = (
            f"💚 Здоровье T3 Companion v{__version__}\n\n"
            f"PID: {os.getpid()}\n"
            f"Uptime: {hrs}ч {mins}м {secs}с\n"
            f"RAM процесса (RSS): {rss_mb:.1f} МиБ\n"
            f"Активных задач планировщика: {jobs_count}\n"
            f"Ожидают подтверждения: {pending_confirms}\n\n"
            "Модули:\n" + "\n".join(skill_lines)
        )
        return OutgoingMessage(text=text)

    def _render_settings(self) -> OutgoingMessage:
        assert self.runtime is not None
        tz = self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        notify_on = self.runtime.notifications.is_notifications_enabled()
        quiet = self._is_quiet_enabled()
        q_start = (
            self.runtime.storage.get_setting("quiet_hours_start")
            or self.runtime.config.notifications.quiet_hours_start
        )
        q_end = (
            self.runtime.storage.get_setting("quiet_hours_end")
            or self.runtime.config.notifications.quiet_hours_end
        )
        mem = self._is_memory_enabled()

        muted_projects_str = "нет"
        raw_muted = self.runtime.storage.get_setting("t3_muted_projects")
        if raw_muted:
            try:
                parsed = json.loads(raw_muted)
                if isinstance(parsed, list) and parsed:
                    muted_projects_str = ", ".join(str(p) for p in parsed)
            except json.JSONDecodeError:
                pass

        text = (
            "⚙️ Настройки ассистента\n\n"
            f"• Часовой пояс: {tz}\n"
            f"• Все уведомления: {'🔔 вкл' if notify_on else '🔕 отключены (/unmute)'}\n"
            f"• Заглушенные проекты T3: {muted_projects_str}\n"
            f"• Тихие часы: {'вкл' if quiet else 'выкл'} ({q_start}–{q_end})\n"
            f"• Долговременная память: {'вкл' if mem else 'выкл'}\n"
            f"• Транспорт Telegram: {self.runtime.config.telegram.transport}\n"
            f"• Режим AI: {'вкл (' + self.runtime.config.ai.default_provider + ')' if self.runtime.config.ai.enabled else 'выкл'}\n\n"
            "Команды:\n"
            "/mute [проект] — отключить уведомления (все или в проекте)\n"
            "/unmute [проект] — включить уведомления\n"
            "/projects — переключение уведомлений по проектам кнопками\n"
            "/settings tz Europe/Moscow\n"
            "/settings notify on|off\n"
            "/settings quiet on|off\n"
            "/settings memory on|off\n"
            "/settings export"
        )
        buttons = [
            [
                InlineButton(
                    f"{'🔔' if notify_on else '🔕'} Уведомления: {'ВКЛ' if notify_on else 'ВЫКЛ'}",
                    callback_data="core:toggle_notifications:",
                ),
                InlineButton("📁 Проекты T3", callback_data="core:cmd:projects"),
            ],
            [
                InlineButton(
                    f"🌙 Тихие часы: {'ВКЛ' if quiet else 'ВЫКЛ'}",
                    callback_data="core:toggle_quiet:",
                ),
                InlineButton(
                    f"🧠 Память: {'ВКЛ' if mem else 'ВЫКЛ'}",
                    callback_data="core:toggle_memory:",
                ),
            ],
        ]
        return OutgoingMessage(text=text, buttons=buttons)

    def _handle_mute(self, req: CommandRequest, *, muted: bool) -> OutgoingMessage:
        assert self.runtime is not None
        if not req.args:
            self.runtime.storage.set_setting("notifications_enabled", "false" if muted else "true")
            if muted:
                return OutgoingMessage(
                    text="🔕 Все проактивные уведомления бота отключены.\n"
                    "Ручные команды продолжают работать. Вернуть уведомления: /unmute",
                    buttons=[
                        [InlineButton("🔔 Включить уведомления", callback_data="core:toggle_notifications:")]
                    ],
                )
            return OutgoingMessage(text="🔔 Проактивные уведомления бота снова включены.")

        project_arg = req.args_text.strip()
        from t3_companion.skills.t3_code_skill import T3CodeSkill

        t3_skill = self.runtime.registry.get_skill("t3_code")
        if not isinstance(t3_skill, T3CodeSkill):
            return OutgoingMessage(text="Модуль T3 Code не зарегистрирован.")
        updated = t3_skill.set_project_muted(project_arg, muted=muted)
        if updated is None:
            names = ", ".join(p.name for p in self.runtime.config.t3_code.projects) or "нет"
            return OutgoingMessage(
                text=f"❓ Проект «{project_arg}» не найден.\nДоступные проекты: {names}\n"
                "Список с кнопками: /projects"
            )
        if muted:
            return OutgoingMessage(
                text=f"🔕 Уведомления для проекта T3 «{updated}» отключены.\n"
                f"Вернуть: /unmute {updated}",
                buttons=[[InlineButton(f"🔔 Включить {updated}", callback_data=f"t3_code:toggle_mute:{updated}")]],
            )
        return OutgoingMessage(text=f"🔔 Уведомления для проекта T3 «{updated}» включены.")

    def _handle_settings(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        if not req.args:
            return self._render_settings()
        sub = req.args[0].lower()
        if sub == "tz" and len(req.args) >= 2:
            tz_name = req.args[1]
            try:
                ZoneInfo(tz_name)
            except ZoneInfoNotFoundError:
                return OutgoingMessage(
                    text=f"❌ Неизвестный часовой пояс: {tz_name}. Пример: Europe/Berlin"
                )
            self.runtime.storage.set_setting("timezone", tz_name)
            return OutgoingMessage(text=f"✅ Часовой пояс обновлён: {tz_name}")
        if sub in {"notify", "notifications"} and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.storage.set_setting("notifications_enabled", val)
            return OutgoingMessage(
                text=f"{'🔔 Уведомления включены.' if val == 'true' else '🔕 Все уведомления отключены.'}"
            )
        if sub == "quiet" and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.storage.set_setting("quiet_hours_enabled", val)
            return OutgoingMessage(
                text=f"✅ Тихие часы {'включены' if val == 'true' else 'отключены'}."
            )
        if sub == "memory" and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.storage.set_setting("memory_enabled", val)
            return OutgoingMessage(
                text=f"✅ Долговременная память {'включена' if val == 'true' else 'отключена'}."
            )
        if sub == "export":
            exported = json.dumps(
                self.runtime.storage.export_user_data(), ensure_ascii=False, indent=2
            )
            return OutgoingMessage(text=f"📦 Экспорт настроек и памяти (без секретов):\n\n{exported}")
        return self._render_settings()

    def _handle_memory(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        sub = req.args[0].lower() if req.args else "list"
        if sub == "list":
            entries = self.runtime.storage.list_memories(limit=30)
            if not entries:
                return OutgoingMessage(
                    text="🧠 В памяти пока нет записей.\nДобавить: /memory add <текст>"
                )
            lines = ["🧠 Сохранённые записи памяти:\n"]
            for e in entries:
                lines.append(f"#{e.id} [{e.category}] {e.content}")
            lines.append("\nУдалить запись: /memory delete <id>\nОчистить всё: /memory clear")
            return OutgoingMessage(text="\n".join(lines))

        if sub == "add":
            if not self._is_memory_enabled():
                return OutgoingMessage(
                    text="⚠️ Долговременная память отключена. Включите через /settings memory on."
                )
            content = req.args_text[len(req.args[0]) :].strip()
            if not content:
                return OutgoingMessage(text="Использование: /memory add <что запомнить>")
            entry = self.runtime.storage.add_memory(content)
            return OutgoingMessage(text=f"✅ Запомнил (#{entry.id}): {entry.content}")

        if sub == "search":
            query = req.args_text[len(req.args[0]) :].strip()
            if not query:
                return OutgoingMessage(text="Использование: /memory search <запрос>")
            found = self.runtime.storage.search_memories(query)
            if not found:
                return OutgoingMessage(text=f"По запросу «{query}» ничего не найдено.")
            lines = [f"🔎 Найдено в памяти ({len(found)}):"]
            for e in found:
                lines.append(f"#{e.id} [{e.category}] {e.content}")
            return OutgoingMessage(text="\n".join(lines))

        if sub == "delete" and len(req.args) >= 2 and req.args[1].isdigit():
            eid = int(req.args[1])
            ok = self.runtime.storage.delete_memory(eid)
            return OutgoingMessage(
                text=f"🗑 Запись #{eid} удалена." if ok else f"Запись #{eid} не найдена."
            )

        if sub == "clear":
            async def _do_clear() -> OutgoingMessage:
                assert self.runtime is not None
                count = self.runtime.storage.clear_memories()
                return OutgoingMessage(text=f"🗑 Память очищена (удалено записей: {count}).")

            pending = self.runtime.permissions.create_confirmation(
                user_id=req.user_id,
                chat_id=req.chat_id,
                action="memory_clear",
                description="Очистить всю долговременную память ассистента",
                callback=_do_clear,
            )
            return OutgoingMessage(
                text="⚠️ Подтвердите очистку всей долговременной памяти ассистента.",
                buttons=[
                    [
                        InlineButton("✅ Да, очистить", callback_data=f"confirm:yes:{pending.token}"),
                        InlineButton("❌ Отмена", callback_data=f"confirm:no:{pending.token}"),
                    ]
                ],
            )

        if sub == "export":
            exported = json.dumps(
                self.runtime.storage.export_user_data(), ensure_ascii=False, indent=2
            )
            return OutgoingMessage(text=f"📦 Экспорт памяти:\n\n{exported}")

        return OutgoingMessage(
            text="Использование: /memory [list | add <текст> | search <запрос> | delete <id> | clear | export]"
        )

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        return await self._render_health()
