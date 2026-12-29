"""Phase 3 Browser on Demand skill: /browser, /gemini (manual-only), /stopbrowser (EN/RU)."""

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
    if not candidate or any(c.isspace() or ord(c) < 32 for c in candidate):
        return None
    if not candidate.startswith(("http://", "https://")):
        if "://" in candidate:
            return None
        candidate = f"https://{candidate}"
    try:
        parsed = urlparse(candidate)
        if not parsed.hostname or parsed.port == 0:
            return None
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return candidate


class BrowserSkill(BaseSkill):
    """Browser-on-Demand lifecycle skill integrating with existing protected noVNC."""

    name = "browser"
    description = "Browser on Demand over noVNC, manual Gemini Web, and real-idle auto-shutdown"

    def __init__(self, browser_runtime: BrowserRuntimeProtocol | None = None) -> None:
        super().__init__()
        self._browser = browser_runtime

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "browser",
                "Launch managed browser session (optional URL)",
                PermissionLevel.ACTION,
                usage="[https://...]",
            ),
            CommandSpec(
                "gemini",
                "Open Gemini Web in managed browser for manual use",
                PermissionLevel.ACTION,
            ),
            CommandSpec(
                "stopbrowser",
                "Stop the managed browser session (requires confirmation)",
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
        else:
            runtime.scheduler.cancel_job("sys:browser_activity")

    async def shutdown(self) -> None:
        if self._browser is not None and self._browser.get_state().running:
            await self._browser.stop()

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None and self._browser is not None
        if not self.runtime.config.browser.enabled:
            return OutgoingMessage(
                text=self.t(
                    en="Browser on Demand module is disabled in configuration.",
                    ru="Модуль Browser on Demand отключён в конфигурации.",
                )
            )

        if req.command == "browser":
            url: str | None = None
            if req.args_text:
                url = _validate_safe_url(req.args_text)
                if url is None:
                    return OutgoingMessage(
                        text=self.t(
                            en="❌ Invalid or unsafe URL (embedded credentials are forbidden).",
                            ru="❌ Некорректный или небезопасный URL (учётные данные в URL запрещены).",
                        )
                    )
            return await self._launch_and_reply(
                url=url,
                label=self.t(en="Managed browser", ru="Управляемый браузер"),
            )

        if req.command == "gemini":
            return await self._launch_and_reply(
                url=self.runtime.config.browser.gemini_url,
                label=self.t(en="Gemini Web (manual mode)", ru="Gemini Web (ручной режим)"),
            )

        if req.command == "stopbrowser":
            state = self._browser.get_state()
            if not state.running:
                return OutgoingMessage(
                    text=self.t(
                        en="⚪ No managed browser session is running (external processes are untouched).",
                        ru="⚪ Управляемая сессия браузера сейчас не запущена (сторонние процессы не затрагиваются).",
                    )
                )

            async def _do_stop() -> OutgoingMessage:
                assert self._browser is not None
                stopped = await self._browser.stop()
                if stopped:
                    return OutgoingMessage(
                        text=self.t(
                            en="✅ Managed browser session stopped gracefully (profile and cookies preserved).",
                            ru="✅ Управляемая сессия браузера корректно завершена (cookies и профиль сохранены).",
                        )
                    )
                return OutgoingMessage(
                    text=self.t(
                        en="⚪ Managed browser session is already stopped.",
                        ru="⚪ Управляемая сессия браузера уже остановлена.",
                    )
                )

            pending = self.runtime.permissions.create_confirmation(
                user_id=req.user_id,
                chat_id=req.chat_id,
                action="browser_stop",
                description=self.t(
                    en=f"Stop managed browser session (PID {state.pid})",
                    ru=f"Остановить управляемую сессию браузера (PID {state.pid})",
                ),
                callback=_do_stop,
            )
            return OutgoingMessage(
                text=self.t(
                    en=(
                        f"⚠️ Managed browser session is active (PID {state.pid}).\n"
                        "Confirm stopping the session (profile and cookies will be preserved):"
                    ),
                    ru=(
                        f"⚠️ Активна управляемая сессия браузера (PID {state.pid}).\n"
                        "Подтвердите завершение сессии (профиль и cookies сохранятся):"
                    ),
                ),
                buttons=[
                    [
                        InlineButton(
                            self.t(en="✅ Stop", ru="✅ Остановить"),
                            callback_data=f"confirm:yes:{pending.token}",
                        ),
                        InlineButton(
                            self.t(en="❌ Keep running", ru="❌ Оставить"),
                            callback_data=f"confirm:no:{pending.token}",
                        ),
                    ]
                ],
            )
        return OutgoingMessage(text=self.t(en="Unknown browser command.", ru="Неизвестная команда браузера."))

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        assert self.runtime is not None
        command = {"open_gemini": "gemini", "open_browser": "browser"}.get(tool_name)
        if not command:
            raise NotImplementedError(tool_name)
        return await self.handle_command(CommandRequest(
            command, str(arguments.get("url", "")).strip(), [], chat_id, user_id, "", 0
        ))

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None and self._browser is not None
        if not self.runtime.config.browser.enabled:
            return None
        if req.action == "extend":
            minutes = (
                int(req.payload)
                if req.payload.isdigit()
                else self.runtime.config.browser.idle_timeout_minutes
            )
            if not self._browser.get_state().running:
                return OutgoingMessage(
                    text=self.t(
                        en="⚪ Managed browser is already stopped.",
                        ru="⚪ Управляемый браузер уже остановлен.",
                    )
                )
            self._browser.extend_session(minutes)
            return OutgoingMessage(
                text=self.t(
                    en=f"⏱ Browser session extended by {minutes} min.",
                    ru=f"⏱ Сессия браузера продлена на {minutes} мин.",
                )
            )
        if req.action == "stop_now":
            self.runtime.permissions.check(user_id=req.user_id, action="cmd:stopbrowser",
                                           level=PermissionLevel.CONFIRM)
            return await self.handle_command(CommandRequest(
                "stopbrowser", "", [], req.chat_id, req.user_id, "", req.message_id
            ))
        return None

    async def _launch_and_reply(self, *, url: str | None, label: str) -> OutgoingMessage:
        assert self.runtime is not None and self._browser is not None
        try:
            state = await self._browser.launch(url=url)
        except Exception:
            return OutgoingMessage(
                text=self.t(
                    en="❌ Could not open the managed browser.",
                    ru="❌ Не удалось открыть управляемый браузер.",
                )
            )

        cfg = self.runtime.config.browser
        timeout_min = cfg.idle_timeout_minutes
        target_line = (
            self.t(en=f"Opened: {state.last_url}\n", ru=f"Открыто: {state.last_url}\n")
            if url
            else ""
        )
        text = self.t(
            en=(
                f"🌐 {label} launched (PID {state.pid}).\n"
                f"{target_line}"
                f"Auto-shutdown after {timeout_min} min of real inactivity.\n\n"
                f"Protected noVNC: {cfg.novnc_url}"
            ),
            ru=(
                f"🌐 {label} запущен (PID {state.pid}).\n"
                f"{target_line}"
                f"Автозавершение после {timeout_min} мин реального бездействия.\n\n"
                f"Защищённый noVNC: {cfg.novnc_url}"
            ),
        )
        buttons = [
            [
                InlineButton(
                    self.t(en="⏱ +30 min", ru="⏱ +30 мин"), callback_data="browser:extend:30"
                ),
            ]
        ]
        if cfg.novnc_url:
            buttons[0].insert(0, InlineButton(self.t(en="🖥 Open noVNC", ru="🖥 Открыть noVNC"),
                                              url=cfg.novnc_url))
        else:
            text = text.split("\n\n")[0]
        return OutgoingMessage(text=text, buttons=buttons)

    async def _scheduled_activity_check(self, payload: dict[str, Any]) -> None:
        assert self.runtime
        cfg = self.runtime.config.browser
        if cfg.enabled and cfg.activity_check_interval_seconds > 0:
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
                self.t(
                    en=f"⚪ Managed browser automatically stopped after {cfg.idle_timeout_minutes} min of inactivity (profile & cookies preserved).",
                    ru=f"⚪ Управляемый браузер автоматически завершён после {cfg.idle_timeout_minutes} мин бездействия (профиль и cookies сохранены).",
                ),
                category="browser", priority=Priority.NORMAL,
            )
            return "auto_stopped"

        if idle_s >= warn_s and not state.warning_sent:
            state.warning_sent = True
            remain_min = max(1, int((timeout_s - idle_s) // 60))
            await self.runtime.notifications.notify(
                self.t(
                    en=f"⏳ Managed browser is inactive and will close in ~{remain_min} min.",
                    ru=f"⏳ Управляемый браузер неактивен и закроется примерно через {remain_min} мин.",
                ),
                category="browser", priority=Priority.NORMAL,
                buttons=[
                    [
                        InlineButton(
                            self.t(en="⏱ Extend 30 min", ru="⏱ Продлить на 30 мин"),
                            callback_data="browser:extend:30",
                        ),
                        InlineButton(
                            self.t(en="🛑 Close now", ru="🛑 Закрыть сейчас"),
                            callback_data="browser:stop_now:",
                        ),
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
