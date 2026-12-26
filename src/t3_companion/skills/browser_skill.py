"""Phase 3 Browser on Demand skill: /browser, /gemini (manual-only), /stopbrowser, real inactivity watcher."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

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
from t3_companion.integrations.browser_runtime import (
    BrowserRuntimeProtocol,
    DryRunBrowserRuntime,
    ManagedFirefoxRuntime,
)


def _validate_safe_url(raw: str) -> str | None:
    candidate = raw.strip()
    if not candidate:
        return None
    if not candidate.startswith(("http://", "https://")):
        candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return candidate


class BrowserSkill(BaseSkill):
    """Browser-on-Demand lifecycle skill integrating with existing protected noVNC.

    Policy guarantees:
    - `/gemini` strictly opens Gemini Web for MANUAL user interaction (no scraping/automation).
    - Never touches unrelated Firefox processes or T3 Code headless Chrome.
    - Auto-shutdown uses real user activity (X11 idle + VNC sockets) with pre-shutdown warning & Extend button.
    """

    name = "browser"
    description = "Запуск браузера по запросу (noVNC), ручной Gemini Web и автозавершение по бездействию"

    def __init__(self, browser_runtime: BrowserRuntimeProtocol | None = None) -> None:
        super().__init__()
        self._browser = browser_runtime

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "browser",
                "Открыть управляемый браузер (опционально URL)",
                PermissionLevel.ACTION,
                usage="/browser [https://...]",
            ),
            CommandSpec(
                "gemini",
                "Открыть Gemini Web в обычном браузере для ручной работы",
                PermissionLevel.ACTION,
            ),
            CommandSpec(
                "stopbrowser",
                "Остановить управляемую сессию браузера",
                PermissionLevel.CONFIRM,
            ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="open_browser",
                description="Launch managed browser session on demand and return protected noVNC link",
                permission=PermissionLevel.ACTION,
                parameters_schema={
                    "type": "object",
                    "properties": {"url": {"type": "string", "description": "Optional https URL"}},
                },
            ),
            ToolSpec(
                name="open_gemini",
                description="Open Gemini Web in the managed browser for manual human interaction",
                permission=PermissionLevel.ACTION,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        if self._browser is None:
            if runtime.config.app.dry_run:
                self._browser = DryRunBrowserRuntime(runtime.config.browser)
            else:
                self._browser = ManagedFirefoxRuntime(runtime.config.browser)

        runtime.scheduler.register_handler("browser.activity_check", self._scheduled_activity_check)
        cfg = runtime.config.browser
        if cfg.enabled and cfg.activity_check_interval_seconds > 0:
            runtime.scheduler.schedule_interval(
                job_id="sys:browser_activity",
                handler="browser.activity_check",
                interval_seconds=cfg.activity_check_interval_seconds,
            )

    async def shutdown(self) -> None:
        if self._browser is not None and self._browser.get_state().running:
            await self._browser.stop()

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None and self._browser is not None
        if not self.runtime.config.browser.enabled:
            return OutgoingMessage(text="Модуль Browser on Demand отключён в конфигурации.")

        if req.command == "browser":
            url: str | None = None
            if req.args_text:
                url = _validate_safe_url(req.args_text)
                if url is None:
                    return OutgoingMessage(
                        text="❌ Некорректный или небезопасный URL (учётные данные в URL запрещены)."
                    )
            return await self._launch_and_reply(url=url, label="Управляемый браузер")

        if req.command == "gemini":
            return await self._launch_and_reply(
                url=self.runtime.config.browser.gemini_url,
                label="Gemini Web (ручной режим)",
            )

        if req.command == "stopbrowser":
            state = self._browser.get_state()
            if not state.running:
                return OutgoingMessage(
                    text="⚪ Управляемая сессия браузера сейчас не запущена (сторонние процессы не затрагиваются)."
                )

            async def _do_stop() -> OutgoingMessage:
                assert self._browser is not None
                stopped = await self._browser.stop()
                if stopped:
                    return OutgoingMessage(
                        text="✅ Управляемая сессия браузера корректно завершена (cookies и профиль сохранены)."
                    )
                return OutgoingMessage(text="⚪ Управляемая сессия браузера уже остановлена.")

            pending = self.runtime.permissions.create_confirmation(
                user_id=req.user_id,
                chat_id=req.chat_id,
                action="browser_stop",
                description=f"Остановить управляемую сессию браузера (PID {state.pid})",
                callback=_do_stop,
            )
            return OutgoingMessage(
                text=(
                    f"⚠️ Активна управляемая сессия браузера (PID {state.pid}).\n"
                    "Подтвердите завершение сессии (профиль и cookies сохранятся):"
                ),
                buttons=[
                    [
                        InlineButton("✅ Остановить", callback_data=f"confirm:yes:{pending.token}"),
                        InlineButton("❌ Оставить", callback_data=f"confirm:no:{pending.token}"),
                    ]
                ],
            )
        return OutgoingMessage(text="Неизвестная команда браузера.")

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        assert self.runtime is not None
        if tool_name == "open_gemini":
            return await self._launch_and_reply(
                url=self.runtime.config.browser.gemini_url,
                label="Gemini Web (ручной режим)",
            )
        if tool_name == "open_browser":
            raw_url = str(arguments.get("url", "")).strip()
            url = _validate_safe_url(raw_url) if raw_url else None
            return await self._launch_and_reply(url=url, label="Управляемый браузер")
        raise NotImplementedError(tool_name)

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None and self._browser is not None
        if req.action == "extend":
            minutes = int(req.payload) if req.payload.isdigit() else self.runtime.config.browser.idle_timeout_minutes
            if not self._browser.get_state().running:
                return OutgoingMessage(text="⚪ Управляемый браузер уже остановлен.")
            self._browser.extend_session(minutes)
            return OutgoingMessage(text=f"⏱ Сессия браузера продлена на {minutes} мин.")
        if req.action == "stop_now":
            stopped = await self._browser.stop()
            return OutgoingMessage(
                text="✅ Управляемый браузер остановлен." if stopped else "⚪ Браузер уже остановлен."
            )
        return None

    async def _launch_and_reply(self, *, url: str | None, label: str) -> OutgoingMessage:
        assert self.runtime is not None and self._browser is not None
        try:
            state = await self._browser.launch(url=url)
        except Exception as exc:
            return OutgoingMessage(text=f"❌ Не удалось запустить браузер: {exc}")

        cfg = self.runtime.config.browser
        timeout_min = cfg.idle_timeout_minutes
        target_line = f"Открыто: {state.last_url}\n" if url else ""
        text = (
            f"🌐 {label} запущен (PID {state.pid}).\n"
            f"{target_line}"
            f"Автозавершение после {timeout_min} мин реального бездействия.\n\n"
            f"Защищённый noVNC: {cfg.novnc_url}"
        )
        buttons = [
            [
                InlineButton("🖥 Открыть noVNC", url=cfg.novnc_url),
                InlineButton("⏱ +30 мин", callback_data="browser:extend:30"),
            ]
        ]
        return OutgoingMessage(text=text, buttons=buttons)

    async def _scheduled_activity_check(self, payload: dict[str, Any]) -> None:
        await self.evaluate_inactivity()

    async def evaluate_inactivity(self) -> str:
        """Check real user activity; warn before auto-shutdown and gracefully stop on timeout."""
        assert self.runtime is not None and self._browser is not None
        state = self._browser.get_state()
        if not state.running:
            return "stopped"

        idle_s = await self._browser.check_idle_seconds()
        if idle_s is None:
            return "stopped"

        cfg = self.runtime.config.browser
        timeout_s = cfg.idle_timeout_minutes * 60
        warn_s = max(60, (cfg.idle_timeout_minutes - cfg.warning_before_shutdown_minutes) * 60)

        if idle_s >= timeout_s:
            await self._browser.stop()
            await self.runtime.notifications.notify(
                f"⚪ Управляемый браузер автоматически завершён после {cfg.idle_timeout_minutes} мин бездействия "
                "(профиль и cookies сохранены).",
                priority=Priority.NORMAL,
            )
            return "auto_stopped"

        if idle_s >= warn_s and not state.warning_sent:
            state.warning_sent = True
            remain_min = max(1, int((timeout_s - idle_s) // 60))
            await self.runtime.notifications.notify(
                f"⏳ Управляемый браузер неактивен и закроется примерно через {remain_min} мин.",
                priority=Priority.NORMAL,
                buttons=[
                    [
                        InlineButton("⏱ Продлить на 30 мин", callback_data="browser:extend:30"),
                        InlineButton("🛑 Закрыть сейчас", callback_data="browser:stop_now:"),
                    ]
                ],
            )
            return "warned"

        if idle_s < warn_s and state.warning_sent:
            state.warning_sent = False
        return "active"

    async def health_check(self) -> HealthStatus:
        if self._browser is None:
            return HealthStatus(name=self.name, ok=False, detail="runtime not initialized")
        st = self._browser.get_state()
        detail = f"managed session running (PID {st.pid})" if st.running else "idle (on-demand)"
        return HealthStatus(name=self.name, ok=True, detail=detail)
