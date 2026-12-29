"""Core skill: /start, /help, /health, /settings, /mute, /unmute, /memory, /cancel (EN/RU)."""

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
    """Provides navigation, self-health, bilingual settings, mute controls, explicit memory, and cancel."""

    name = "core"
    description = "Main menu, help, assistant health, settings (EN/RU), mute controls, and memory"

    def __init__(self) -> None:
        super().__init__()
        self._started_at = time.monotonic()

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec("start", "Open interactive main menu", PermissionLevel.READ),
            CommandSpec("help", "List available commands", PermissionLevel.READ),
            CommandSpec("health", "Assistant self-health and memory usage", PermissionLevel.READ),
            CommandSpec(
                "settings",
                "View and update assistant settings (language, timezone, notifications)",
                PermissionLevel.ACTION,
                usage="lang en|ru | tz <Zone> | notify on|off | quiet on|off | memory on|off | export",
            ),
            CommandSpec(
                "mute",
                "Mute T3 Code agent alerts for all projects or one project",
                PermissionLevel.ACTION,
                usage="[project_name]",
            ),
            CommandSpec(
                "unmute",
                "Unmute T3 Code agent alerts for all projects or one project",
                PermissionLevel.ACTION,
                usage="[project_name]",
            ),
            CommandSpec(
                "memory",
                "Manage explicit assistant memory",
                PermissionLevel.ACTION,
                usage="list | add <text> | search <query> | delete <id> | clear | export",
            ),
            CommandSpec("cancel", "Cancel pending confirmation prompts", PermissionLevel.ACTION),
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
            return await self._handle_mute(req, muted=(req.command == "mute"))
        if req.command == "memory":
            return self._handle_memory(req)
        if req.command == "cancel":
            cancelled = self.runtime.permissions.cancel_all_for_user(req.user_id)
            if cancelled:
                return OutgoingMessage(
                    text=self.t(
                        en=f"✅ Cancelled pending confirmations: {cancelled}.",
                        ru=f"✅ Отменено ожидающих подтверждений: {cancelled}.",
                    )
                )
            return OutgoingMessage(
                text=self.t(
                    en="No active operations awaiting confirmation.",
                    ru="Нет активных операций, ожидающих подтверждения.",
                )
            )
        return OutgoingMessage(
            text=self.t(en="Unknown system command.", ru="Неизвестная системная команда.")
        )

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        if req.action == "cmd":
            resolved = self.runtime.registry.resolve_command(req.payload)
            if resolved is None:
                return OutgoingMessage(
                    text=self.t(en="Command is currently unavailable.", ru="Команда сейчас недоступна.")
                )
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
        if req.action == "toggle_lang":
            next_lang = "ru" if self.lang == "en" else "en"
            self.runtime.storage.set_setting("language", next_lang)
            return self._render_settings()
        if req.action == "toggle_notifications":
            cur = self.runtime.notifications.is_notifications_enabled()
            self.runtime.notifications.set_notifications_enabled(not cur)
            return self._render_settings()
        if req.action == "toggle_pr":
            alerts = self.runtime.notifications
            alerts.set_pr_muted(not alerts.is_pr_muted())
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
            row1.append(
                InlineButton(self.t(en="🖥 VPS Status", ru="🖥 Статус VPS"), callback_data="core:cmd:status")
            )
        if reg.resolve_command("processes"):
            row1.append(
                InlineButton(self.t(en="📊 Processes", ru="📊 Процессы"), callback_data="core:cmd:processes")
            )
        if row1:
            rows.append(row1)

        row2: list[InlineButton] = []
        if reg.resolve_command("mail") and self.runtime.config.gmail.enabled:
            row2.append(
                InlineButton(self.t(en="📬 Mail", ru="📬 Почта"), callback_data="core:cmd:mail")
            )
        if reg.resolve_command("threads"):
            row2.append(
                InlineButton(self.t(en="🤖 T3 Threads", ru="🤖 Треды T3"), callback_data="core:cmd:threads")
            )
        if reg.resolve_command("pr") and self.runtime.config.github_pr.enabled:
            row2.append(InlineButton("🔀 PR", callback_data="core:cmd:pr"))
        if row2:
            rows.append(row2)

        row3: list[InlineButton] = []
        if reg.resolve_command("browser"):
            row3.append(
                InlineButton(self.t(en="🌐 Browser", ru="🌐 Браузер"), callback_data="core:cmd:browser")
            )
        if reg.resolve_command("gemini"):
            row3.append(InlineButton("✨ Gemini", callback_data="core:cmd:gemini"))
        if row3:
            rows.append(row3)

        rows.append(
            [
                InlineButton(self.t(en="⏰ Tasks", ru="⏰ Задачи"), callback_data="core:cmd:tasks"),
                InlineButton(self.t(en="⚙️ Settings", ru="⚙️ Настройки"), callback_data="core:cmd:settings"),
                InlineButton("💚 Health", callback_data="core:cmd:health"),
            ]
        )

        ai_state = (
            self.t(en="enabled", ru="включён")
            if self.runtime.config.ai.enabled
            else self.t(en="disabled (deterministic)", ru="отключён (детерминированный режим)")
        )
        channels = [
            c
            for c, on in (
                ("Telegram", self.runtime.config.telegram.enabled),
                ("Discord", self.runtime.config.discord.enabled),
            )
            if on
        ]
        ch_str = " + ".join(channels) or self.runtime.config.telegram.transport
        text = self.t(
            en=(
                f"👋 T3 Companion v{__version__}\n"
                f"Channels: {ch_str} | Language: EN | AI: {ai_state}\n\n"
                "Choose an action below or send /help for all commands."
            ),
            ru=(
                f"👋 T3 Companion v{__version__}\n"
                f"Каналы: {ch_str} | Язык: RU | AI: {ai_state}\n\n"
                "Выберите действие ниже или отправьте /help для полного списка команд."
            ),
        )
        return OutgoingMessage(text=text, buttons=rows)

    def _render_help(self) -> OutgoingMessage:
        assert self.runtime is not None
        header = self.t(en="📖 Available commands:\n", ru="📖 Доступные команды:\n")
        lines = [header]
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
        skill_lines = [f"{'🟢' if st.ok else '🟡'} {st.name}: {st.detail}" for st in statuses]
        text = self.t(
            en=(
                f"💚 T3 Companion v{__version__} Health\n\n"
                f"PID: {os.getpid()}\n"
                f"Uptime: {hrs}h {mins}m {secs}s\n"
                f"Process RAM (RSS): {rss_mb:.1f} MiB\n"
                f"Active scheduled jobs: {jobs_count}\n"
                f"Pending confirmations: {pending_confirms}\n\n"
                "Modules:\n" + "\n".join(skill_lines)
            ),
            ru=(
                f"💚 Здоровье T3 Companion v{__version__}\n\n"
                f"PID: {os.getpid()}\n"
                f"Uptime: {hrs}ч {mins}м {secs}с\n"
                f"RAM процесса (RSS): {rss_mb:.1f} МиБ\n"
                f"Активных задач планировщика: {jobs_count}\n"
                f"Ожидают подтверждения: {pending_confirms}\n\n"
                "Модули:\n" + "\n".join(skill_lines)
            ),
        )
        return OutgoingMessage(text=text)

    def _render_settings(self) -> OutgoingMessage:
        assert self.runtime is not None
        tz = self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        notify_on = self.runtime.notifications.is_notifications_enabled()
        t3_muted = self.runtime.notifications.is_t3_muted()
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

        muted_projects_str = self.t(en="none", ru="нет")
        raw_muted = self.runtime.storage.get_setting("t3_muted_projects")
        if raw_muted:
            try:
                parsed = json.loads(raw_muted)
                if isinstance(parsed, list) and parsed:
                    muted_projects_str = ", ".join(str(p) for p in parsed)
            except json.JSONDecodeError:
                pass

        ai_str = (
            f"ON ({self.runtime.config.ai.default_provider})"
            if self.runtime.config.ai.enabled
            else self.t(en="OFF", ru="выкл")
        )
        text = self.t(
            en=(
                "⚙️ Assistant Settings\n\n"
                f"• Language: {self.lang.upper()}\n"
                f"• Timezone: {tz}\n"
                f"• Global notifications: {'🔔 ON' if notify_on else '🔕 OFF (/settings notify on)'}\n"
                f"• T3 agent alerts: {'🔕 MUTED (/unmute)' if t3_muted else '🔔 ON (/mute)'}\n"
                f"• Muted T3 projects: {muted_projects_str}\n"
                f"• Quiet hours: {'ON' if quiet else 'OFF'} ({q_start}–{q_end})\n"
                f"• Long-term memory: {'ON' if mem else 'OFF'}\n"
                f"• AI mode: {ai_str}\n\n"
                "Commands:\n"
                "/settings lang en|ru\n"
                "/settings tz Europe/Berlin\n"
                "/settings notify on|off\n"
                "/mute [project] | /unmute [project]\n"
                "/settings quiet on|off\n"
                "/settings memory on|off\n"
                "/settings export"
            ),
            ru=(
                "⚙️ Настройки ассистента\n\n"
                f"• Язык: {self.lang.upper()}\n"
                f"• Часовой пояс: {tz}\n"
                f"• Общие уведомления: {'🔔 вкл' if notify_on else '🔕 выкл (/settings notify on)'}\n"
                f"• Агенты T3: {'🔕 выкл (/unmute)' if t3_muted else '🔔 вкл (/mute)'}\n"
                f"• Заглушенные проекты T3: {muted_projects_str}\n"
                f"• Тихие часы: {'вкл' if quiet else 'выкл'} ({q_start}–{q_end})\n"
                f"• Долговременная память: {'вкл' if mem else 'выкл'}\n"
                f"• Режим AI: {ai_str}\n\n"
                "Команды:\n"
                "/settings lang en|ru\n"
                "/settings tz Europe/Moscow\n"
                "/settings notify on|off\n"
                "/mute [проект] | /unmute [проект]\n"
                "/settings quiet on|off\n"
                "/settings memory on|off\n"
                "/settings export"
            ),
        )
        buttons = [
            [
                InlineButton(
                    f"🌐 {'Language: EN → RU' if self.lang == 'en' else 'Язык: RU → EN'}",
                    callback_data="core:toggle_lang:",
                ),
                InlineButton(
                    self.t(
                        en=f"{'🔔' if notify_on else '🔕'} Alerts: {'ON' if notify_on else 'OFF'}",
                        ru=f"{'🔔' if notify_on else '🔕'} Уведомления: {'ВКЛ' if notify_on else 'ВЫКЛ'}",
                    ),
                    callback_data="core:toggle_notifications:",
                ),
            ],
            [
                InlineButton(
                    self.t(
                        en=f"🌙 Quiet: {'ON' if quiet else 'OFF'}",
                        ru=f"🌙 Тихие часы: {'ВКЛ' if quiet else 'ВЫКЛ'}",
                    ),
                    callback_data="core:toggle_quiet:",
                ),
                InlineButton(
                    self.t(
                        en=f"🧠 Memory: {'ON' if mem else 'OFF'}",
                        ru=f"🧠 Память: {'ВКЛ' if mem else 'ВЫКЛ'}",
                    ),
                    callback_data="core:toggle_memory:",
                ),
                InlineButton(
                    self.t(en="📁 T3 Projects", ru="📁 Проекты T3"),
                    callback_data="core:cmd:projects",
                ),
            ],
        ]
        if self.runtime.config.github_pr.enabled or self.runtime.config.local_notify.enabled:
            muted = self.runtime.notifications.is_pr_muted()
            status = self.t(en="🔕 Muted", ru="🔕 Пауза") if muted else self.t(en="🔔 On", ru="🔔 Вкл")
            text += f"\n\nGitHub PR: {status} — /pr mute | /pr unmute"
            buttons.append([InlineButton(f"GitHub PR: {status}", callback_data="core:toggle_pr:")])
        return OutgoingMessage(text=text, buttons=buttons)

    async def _handle_mute(self, req: CommandRequest, *, muted: bool) -> OutgoingMessage:
        assert self.runtime is not None
        if not req.args:
            self.runtime.notifications.set_t3_muted(muted)
            if muted:
                return OutgoingMessage(
                    text=self.t(
                        en="🔕 T3 agent alerts and polling paused. Resume with /unmute.\nMail and other notifications are unchanged.",
                        ru="🔕 Опрос T3 и уведомления об агентах на паузе. Вернуть: /unmute.\nПочта и другие уведомления не затронуты.",
                    ),
                    buttons=[
                        [
                            InlineButton(
                                self.t(en="🔔 Resume T3 alerts", ru="🔔 Включить уведомления T3"),
                                callback_data="core:cmd:unmute",
                            )
                        ]
                    ],
                )
            if not self.runtime.notifications.is_notifications_enabled():
                return OutgoingMessage(text=self.t(
                    en="T3 unmuted. Global notifications are still off: /settings notify on",
                    ru="Пауза T3 снята. Общие уведомления всё ещё отключены: /settings notify on",
                ))
            return OutgoingMessage(text=self.t(
                en="🔔 T3 agent notifications resumed.",
                ru="🔔 Уведомления об агентах T3 снова включены.",
            ))

        project_arg = req.args_text.strip()
        from t3_companion.skills.t3_code_skill import T3CodeSkill

        t3_skill = self.runtime.registry.get_skill("t3_code")
        if not isinstance(t3_skill, T3CodeSkill):
            return OutgoingMessage(
                text=self.t(
                    en="T3 Code module is not registered.",
                    ru="Модуль T3 Code не зарегистрирован.",
                )
            )
        if not t3_skill.project_allowed(project_arg):
            return OutgoingMessage(text=self.t(
                en="This project is excluded by t3_code.notification_projects. See /projects.",
                ru="Этот проект отключён в t3_code.notification_projects. Список: /projects.",
            ))
        updated = await t3_skill.set_project_muted(project_arg, muted=muted)
        if updated is None:
            return OutgoingMessage(
                text=self.t(
                    en=f"❓ Project '{project_arg}' not found. See /projects.",
                    ru=f"❓ Проект «{project_arg}» не найден. Список: /projects.",
                )
            )
        if muted:
            return OutgoingMessage(
                text=self.t(
                    en=f"🔕 Notifications muted for T3 project '{updated}'.\nRe-enable: /unmute {updated}",
                    ru=f"🔕 Уведомления для проекта T3 «{updated}» отключены.\nВернуть: /unmute {updated}",
                ),
                buttons=[
                    [
                        InlineButton(
                            self.t(en=f"🔔 Unmute {updated}", ru=f"🔔 Включить {updated}"),
                            callback_data=f"t3_code:toggle_mute:{updated}",
                        )
                    ]
                ],
            )
        return OutgoingMessage(
            text=self.t(
                en=f"🔔 Notifications enabled for T3 project '{updated}'.",
                ru=f"🔔 Уведомления для проекта T3 «{updated}» включены.",
            )
        )

    def _handle_settings(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        if not req.args:
            return self._render_settings()
        sub = req.args[0].lower()
        if sub in {"lang", "language"} and len(req.args) >= 2:
            choice = req.args[1].lower()
            if choice not in {"en", "ru"}:
                return OutgoingMessage(
                    text=self.t(
                        en="❌ Supported languages: en, ru. Example: /settings lang en",
                        ru="❌ Поддерживаются языки: en, ru. Пример: /settings lang en",
                    )
                )
            self.runtime.storage.set_setting("language", choice)
            return OutgoingMessage(
                text=(
                    "✅ Language switched to English (EN)."
                    if choice == "en"
                    else "✅ Язык переключён на русский (RU)."
                )
            )
        if sub == "tz" and len(req.args) >= 2:
            tz_name = req.args[1]
            try:
                ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError):
                return OutgoingMessage(
                    text=self.t(
                        en=f"❌ Unknown timezone: {tz_name}. Example: Europe/Berlin",
                        ru=f"❌ Неизвестный часовой пояс: {tz_name}. Пример: Europe/Berlin",
                    )
                )
            self.runtime.storage.set_setting("timezone", tz_name)
            self.runtime.scheduler.change_daily_timezone(tz_name)
            return OutgoingMessage(
                text=self.t(
                    en=f"✅ Timezone updated: {tz_name}",
                    ru=f"✅ Часовой пояс обновлён: {tz_name}",
                )
            )
        if sub in {"notify", "notifications"} and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.notifications.set_notifications_enabled(val == "true")
            return OutgoingMessage(
                text=(
                    self.t(en="🔔 Notifications enabled.", ru="🔔 Уведомления включены.")
                    if val == "true"
                    else self.t(en="🔕 All notifications muted.", ru="🔕 Все уведомления отключены.")
                )
            )
        if sub == "quiet" and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.storage.set_setting("quiet_hours_enabled", val)
            return OutgoingMessage(
                text=(
                    self.t(en="✅ Quiet hours enabled.", ru="✅ Тихие часы включены.")
                    if val == "true"
                    else self.t(en="✅ Quiet hours disabled.", ru="✅ Тихие часы отключены.")
                )
            )
        if sub == "memory" and len(req.args) >= 2 and req.args[1].lower() in {"on", "off"}:
            val = "true" if req.args[1].lower() == "on" else "false"
            self.runtime.storage.set_setting("memory_enabled", val)
            return OutgoingMessage(
                text=(
                    self.t(en="✅ Long-term memory enabled.", ru="✅ Долговременная память включена.")
                    if val == "true"
                    else self.t(en="✅ Long-term memory disabled.", ru="✅ Долговременная память отключена.")
                )
            )
        if sub == "export":
            exported = json.dumps(
                self.runtime.storage.export_user_data(), ensure_ascii=False, indent=2
            )
            return OutgoingMessage(
                text=self.t(
                    en=f"📦 Settings & memory export (secrets excluded):\n\n{exported}",
                    ru=f"📦 Экспорт настроек и памяти (без секретов):\n\n{exported}",
                )
            )
        return self._render_settings()

    def _handle_memory(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        sub = req.args[0].lower() if req.args else "list"
        if sub == "list":
            entries = self.runtime.storage.list_memories(limit=30)
            if not entries:
                return OutgoingMessage(
                    text=self.t(
                        en="🧠 No memory entries yet.\nAdd one: /memory add <text>",
                        ru="🧠 В памяти пока нет записей.\nДобавить: /memory add <текст>",
                    )
                )
            lines = [self.t(en="🧠 Saved memory entries:\n", ru="🧠 Сохранённые записи памяти:\n")]
            for e in entries:
                lines.append(f"#{e.id} [{e.category}] {e.content}")
            lines.append(
                self.t(
                    en="\nDelete: /memory delete <id>\nClear all: /memory clear",
                    ru="\nУдалить запись: /memory delete <id>\nОчистить всё: /memory clear",
                )
            )
            return OutgoingMessage(text="\n".join(lines))

        if sub == "add":
            if not self._is_memory_enabled():
                return OutgoingMessage(
                    text=self.t(
                        en="⚠️ Long-term memory is disabled. Enable via /settings memory on.",
                        ru="⚠️ Долговременная память отключена. Включите через /settings memory on.",
                    )
                )
            content = req.args_text[len(req.args[0]) :].strip()
            if not content:
                return OutgoingMessage(
                    text=self.t(
                        en="Usage: /memory add <what to remember>",
                        ru="Использование: /memory add <что запомнить>",
                    )
                )
            entry = self.runtime.storage.add_memory(content)
            return OutgoingMessage(
                text=self.t(
                    en=f"✅ Saved (#{entry.id}): {entry.content}",
                    ru=f"✅ Запомнил (#{entry.id}): {entry.content}",
                )
            )

        if sub == "search":
            query = req.args_text[len(req.args[0]) :].strip()
            if not query:
                return OutgoingMessage(
                    text=self.t(en="Usage: /memory search <query>", ru="Использование: /memory search <запрос>")
                )
            found = self.runtime.storage.search_memories(query)
            if not found:
                return OutgoingMessage(
                    text=self.t(
                        en=f"No memory entries matched '{query}'.",
                        ru=f"По запросу «{query}» ничего не найдено.",
                    )
                )
            lines = [self.t(en=f"🔎 Matches ({len(found)}):", ru=f"🔎 Найдено в памяти ({len(found)}):")]
            for e in found:
                lines.append(f"#{e.id} [{e.category}] {e.content}")
            return OutgoingMessage(text="\n".join(lines))

        if sub == "delete" and len(req.args) >= 2 and req.args[1].isdigit():
            eid = int(req.args[1])
            ok = self.runtime.storage.delete_memory(eid)
            return OutgoingMessage(
                text=(
                    self.t(en=f"🗑 Entry #{eid} deleted.", ru=f"🗑 Запись #{eid} удалена.")
                    if ok
                    else self.t(en=f"Entry #{eid} not found.", ru=f"Запись #{eid} не найдена.")
                )
            )

        if sub == "clear":
            async def _do_clear() -> OutgoingMessage:
                assert self.runtime is not None
                count = self.runtime.storage.clear_memories()
                return OutgoingMessage(
                    text=self.t(
                        en=f"🗑 Memory cleared (removed {count} entries).",
                        ru=f"🗑 Память очищена (удалено записей: {count}).",
                    )
                )

            pending = self.runtime.permissions.create_confirmation(
                user_id=req.user_id,
                chat_id=req.chat_id,
                action="memory_clear",
                description=self.t(
                    en="Clear all long-term assistant memory",
                    ru="Очистить всю долговременную память ассистента",
                ),
                callback=_do_clear,
            )
            return OutgoingMessage(
                text=self.t(
                    en="⚠️ Confirm clearing all long-term assistant memory.",
                    ru="⚠️ Подтвердите очистку всей долговременной памяти ассистента.",
                ),
                buttons=[
                    [
                        InlineButton(
                            self.t(en="✅ Yes, clear", ru="✅ Да, очистить"),
                            callback_data=f"confirm:yes:{pending.token}",
                        ),
                        InlineButton(
                            self.t(en="❌ Cancel", ru="❌ Отмена"),
                            callback_data=f"confirm:no:{pending.token}",
                        ),
                    ]
                ],
            )

        if sub == "export":
            exported = json.dumps(
                self.runtime.storage.export_user_data(), ensure_ascii=False, indent=2
            )
            return OutgoingMessage(
                text=self.t(
                    en=f"📦 Memory export:\n\n{exported}",
                    ru=f"📦 Экспорт памяти:\n\n{exported}",
                )
            )

        return OutgoingMessage(
            text=self.t(
                en="Usage: /memory [list | add <text> | search <query> | delete <id> | clear | export]",
                ru="Использование: /memory [list | add <текст> | search <запрос> | delete <id> | clear | export]",
            )
        )

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        return await self._render_health()
