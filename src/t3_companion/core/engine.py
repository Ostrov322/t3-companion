"""Main CompanionEngine orchestrating transport, auth, dedup, permissions, skills, and AI Router."""

from __future__ import annotations

import logging
import shlex

from t3_companion.config import CompanionConfig
from t3_companion.core.event_bus import EventBus
from t3_companion.core.notifications import NotificationManager
from t3_companion.core.permissions import PermissionErrorDenied, PermissionManager
from t3_companion.core.scheduler import Scheduler
from t3_companion.core.skill import (
    CallbackRequest,
    CommandRequest,
    SkillRegistry,
    SkillRuntime,
)
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import (
    IncomingCallback,
    IncomingMessage,
    IncomingUpdate,
    InlineButton,
    OutgoingMessage,
    PermissionLevel,
)
from t3_companion.integrations.ai_router import AIRouter
from t3_companion.integrations.browser_runtime import BrowserRuntimeProtocol
from t3_companion.integrations.gmail_client import GmailClientProtocol
from t3_companion.integrations.news_clients import RSSClientProtocol, XAPIClientProtocol
from t3_companion.integrations.system_metrics import SystemMetricsProvider
from t3_companion.integrations.t3_code import T3CodeAdapterProtocol
from t3_companion.skills import (
    BrowserSkill,
    CoreSkill,
    GmailSkill,
    NewsSkill,
    RemindersSkill,
    ServerMonitorSkill,
    T3CodeSkill,
)
from t3_companion.transport.base import BotClient, TelegramTransport
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport
from t3_companion.transport.polling import LongPollingTransport
from t3_companion.transport.telegram_api import TelegramAPIClient
from t3_companion.transport.webhook import WebhookTransport

logger = logging.getLogger(__name__)

# Commands that benefit from an interim progress message edited with the final result.
_PROGRESS_COMMANDS: frozenset[str] = frozenset(
    {"mail", "digest", "unread", "threads", "agents", "processes", "news"}
)


class CompanionEngine:
    """Single-process assistant core with strict authorization and deterministic-first routing."""

    def __init__(
        self,
        *,
        config: CompanionConfig,
        storage: SQLiteStorage,
        bot_client: BotClient,
        transport: TelegramTransport,
        registry: SkillRegistry,
        ai_router: AIRouter | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.bot_client = bot_client
        self.transport = transport
        self.registry = registry
        self.ai_router = ai_router or AIRouter(config.ai)

        self.permissions = PermissionManager(
            storage,
            confirmation_ttl_seconds=config.app.confirmation_ttl_seconds,
        )
        self.event_bus = EventBus()
        self.scheduler = Scheduler(storage)
        self.notifications = NotificationManager(
            config=config.notifications,
            timezone=config.app.tz,
            storage=storage,
            deliver=self._deliver_notification,
            default_chat_ids=list(config.telegram.allowed_user_ids),
        )
        self.runtime = SkillRuntime(
            config=config,
            storage=storage,
            permissions=self.permissions,
            event_bus=self.event_bus,
            scheduler=self.scheduler,
            notifications=self.notifications,
            registry=self.registry,
        )
        self._started = False

    async def _deliver_notification(self, chat_id: int, message: OutgoingMessage) -> None:
        await self.bot_client.send_message(chat_id, message)

    async def start(self) -> None:
        if self._started:
            return
        await self.registry.setup_all(self.runtime)
        await self.scheduler.start()
        await self.transport.start(self.handle_update)
        self._started = True
        logger.info(
            "T3 Companion started (env=%s, transport=%s, skills=%d)",
            self.config.app.environment,
            self.config.telegram.transport,
            len(self.registry.all_skills()),
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        await self.transport.stop()
        await self.scheduler.stop()
        await self.registry.shutdown_all()
        self.storage.prune_processed_updates()
        logger.info("T3 Companion stopped gracefully.")

    def _is_authorized(self, user_id: int, chat_type: str) -> bool:
        if self.config.telegram.private_chats_only and chat_type != "private":
            return False
        allowed = self.config.telegram.allowed_user_ids
        if not allowed and self.config.app.dry_run:
            return True
        return user_id in allowed

    async def handle_update(self, update: IncomingUpdate) -> None:
        """Process one normalized Telegram update with idempotency and auth enforcement."""
        if not self.storage.mark_update_processed(update.update_id):
            logger.debug("Skipping duplicate update_id=%s", update.update_id)
            return

        if update.message is not None:
            await self._handle_message(update.message)
        elif update.callback is not None:
            await self._handle_callback(update.callback)

    async def _handle_message(self, msg: IncomingMessage) -> None:
        if not self._is_authorized(msg.user_id, msg.chat_type):
            self.storage.record_audit(
                user_id=msg.user_id,
                action="incoming_message",
                permission=PermissionLevel.DENY.value,
                outcome="unauthorized",
                details={"chat_type": msg.chat_type, "chat_id": msg.chat_id},
            )
            logger.warning(
                "Rejected unauthorized message from user_id=%s chat_type=%s",
                msg.user_id,
                msg.chat_type,
            )
            return

        text = msg.text.strip()
        if not text:
            return

        if text.startswith("/"):
            await self._dispatch_command(msg, text)
            return

        await self._dispatch_natural_language(msg, text)

    async def _dispatch_command(self, msg: IncomingMessage, text: str) -> None:
        head, _, tail = text.partition(" ")
        cmd_name = head[1:].split("@", 1)[0].lower().strip()
        args_text = tail.strip()
        try:
            args = shlex.split(args_text) if args_text else []
        except ValueError:
            args = args_text.split()

        resolved = self.registry.resolve_command(cmd_name)
        if resolved is None:
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=f"❓ Неизвестная команда /{cmd_name}. Отправьте /help для списка команд."
                ),
            )
            return

        skill, spec = resolved
        try:
            self.permissions.check(
                user_id=msg.user_id,
                action=f"cmd:{cmd_name}",
                level=spec.permission,
            )
        except PermissionErrorDenied:
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(text="⛔ Эта операция запрещена политикой безопасности."),
            )
            return

        progress_mid: int | None = None
        if cmd_name in _PROGRESS_COMMANDS:
            ids = await self.bot_client.send_message(
                msg.chat_id, OutgoingMessage(text=f"⏳ Выполняю /{cmd_name}...")
            )
            progress_mid = ids[0] if ids else None

        req = CommandRequest(
            command=cmd_name,
            args_text=args_text,
            args=args,
            chat_id=msg.chat_id,
            user_id=msg.user_id,
            username=msg.username,
            message_id=msg.message_id,
        )
        try:
            response = await skill.handle_command(req)
            self.storage.record_audit(
                user_id=msg.user_id,
                action=f"cmd:{cmd_name}",
                permission=spec.permission.value,
                outcome="ok",
            )
        except Exception as exc:
            logger.exception("Error running command /%s: %s", cmd_name, exc)
            self.storage.record_audit(
                user_id=msg.user_id,
                action=f"cmd:{cmd_name}",
                permission=spec.permission.value,
                outcome="error",
                details={"error": str(exc)},
            )
            response = OutgoingMessage(text=f"⚠️ Ошибка выполнения /{cmd_name}: {exc}")

        if progress_mid is not None:
            await self.bot_client.edit_message(msg.chat_id, progress_mid, response)
        else:
            await self.bot_client.send_message(msg.chat_id, response)

    async def _dispatch_natural_language(self, msg: IncomingMessage, text: str) -> None:
        if not self.ai_router.enabled:
            # Deterministic helpful fallback without spending any LLM tokens
            reply = self._deterministic_nl_hint(text)
            await self.bot_client.send_message(msg.chat_id, reply)
            return

        tools = self.registry.all_tools()
        try:
            ai_resp = await self.ai_router.route_intent(text, allowed_tools=tools)
        except Exception as exc:
            logger.warning("AI Router unavailable (%s); falling back to commands", exc)
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text="⚠️ AI-провайдер временно недоступен. Основные команды (/status, /mail, /browser, /threads, /help) работают напрямую."
                ),
            )
            return

        if ai_resp.tool_call is None:
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(text=ai_resp.text or "Не удалось определить действие. Попробуйте /help."),
            )
            return

        resolved = self.registry.resolve_tool(ai_resp.tool_call.tool_name)
        if resolved is None:
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(text="⛔ Запрошенный инструмент не зарегистрирован."),
            )
            return

        skill, tool_spec = resolved
        try:
            level = self.permissions.check(
                user_id=msg.user_id,
                action=f"tool:{tool_spec.name}",
                level=tool_spec.permission,
                details={"arguments": ai_resp.tool_call.arguments},
            )
        except PermissionErrorDenied:
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(text="⛔ Это действие запрещено политикой безопасности."),
            )
            return

        if level == PermissionLevel.CONFIRM:
            args_copy = dict(ai_resp.tool_call.arguments)

            async def _execute_tool() -> OutgoingMessage:
                return await skill.invoke_tool(
                    tool_spec.name, args_copy, chat_id=msg.chat_id, user_id=msg.user_id
                )

            pending = self.permissions.create_confirmation(
                user_id=msg.user_id,
                chat_id=msg.chat_id,
                action=f"tool:{tool_spec.name}",
                description=f"Выполнить {tool_spec.name}",
                callback=_execute_tool,
            )
            await self.bot_client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=f"⚠️ Подтвердите действие: {tool_spec.name}",
                    buttons=[
                        [
                            InlineButton("✅ Подтвердить", callback_data=f"confirm:yes:{pending.token}"),
                            InlineButton("❌ Отмена", callback_data=f"confirm:no:{pending.token}"),
                        ]
                    ],
                ),
            )
            return

        result = await skill.invoke_tool(
            tool_spec.name, ai_resp.tool_call.arguments, chat_id=msg.chat_id, user_id=msg.user_id
        )
        self.storage.record_audit(
            user_id=msg.user_id,
            action=f"tool:{tool_spec.name}",
            permission=tool_spec.permission.value,
            outcome="ok",
        )
        await self.bot_client.send_message(msg.chat_id, result)

    @staticmethod
    def _deterministic_nl_hint(text: str) -> OutgoingMessage:
        lower = text.lower()
        if any(k in lower for k in ("память", "оператив", "ram", "жрёт", "процесс")):
            return OutgoingMessage(text="💡 AI отключён. Для проверки ресурсов используйте /status или /processes.")
        if any(k in lower for k in ("почт", "письм", "gmail", "mail")):
            return OutgoingMessage(text="💡 AI отключён. Для проверки почты используйте /mail, /digest или /unread.")
        if "gemini" in lower:
            return OutgoingMessage(text="💡 AI отключён. Чтобы открыть Gemini Web вручную, используйте /gemini.")
        if any(k in lower for k in ("браузер", "browser")):
            return OutgoingMessage(text="💡 AI отключён. Используйте /browser или /stopbrowser.")
        if any(k in lower for k in ("агент", "тред", "t3", "проект")):
            return OutgoingMessage(text="💡 AI отключён. Используйте /agents, /threads или /projects.")
        if any(k in lower for k in ("напомн", "задач")):
            return OutgoingMessage(text="💡 AI отключён. Используйте /remind <время> <текст> или /tasks.")
        return OutgoingMessage(
            text="🤖 AI-маршрутизатор сейчас отключён (детерминированный режим).\n"
            "Используйте команды из /help или меню /start."
        )

    async def _handle_callback(self, cb: IncomingCallback) -> None:
        if not self._is_authorized(cb.user_id, cb.chat_type):
            self.storage.record_audit(
                user_id=cb.user_id,
                action="callback_query",
                permission=PermissionLevel.DENY.value,
                outcome="unauthorized",
                details={"chat_type": cb.chat_type},
            )
            return

        await self.bot_client.answer_callback(cb.callback_id)

        parts = cb.data.split(":", 2)
        if len(parts) < 2:
            return
        prefix, action = parts[0], parts[1]
        payload = parts[2] if len(parts) == 3 else ""

        if prefix == "confirm" and action in {"yes", "no"}:
            res = await self.permissions.consume_confirmation(
                token=payload,
                user_id=cb.user_id,
                chat_id=cb.chat_id,
                approved=(action == "yes"),
            )
            await self.bot_client.edit_message(cb.chat_id, cb.message_id, res)
            return

        skill = self.registry.get_skill(prefix)
        if skill is None:
            return
        req = CallbackRequest(
            skill_name=prefix,
            action=action,
            payload=payload,
            chat_id=cb.chat_id,
            user_id=cb.user_id,
            message_id=cb.message_id,
            callback_id=cb.callback_id,
        )
        res = await skill.handle_callback(req)
        if res is not None:
            await self.bot_client.send_message(cb.chat_id, res)


def build_default_registry(
    *,
    metrics: SystemMetricsProvider | None = None,
    gmail_client: GmailClientProtocol | None = None,
    browser_runtime: BrowserRuntimeProtocol | None = None,
    t3_adapter: T3CodeAdapterProtocol | None = None,
    rss_client: RSSClientProtocol | None = None,
    x_client: XAPIClientProtocol | None = None,
    ai_router: AIRouter | None = None,
) -> SkillRegistry:
    """Register all standard T3 Companion skills."""
    registry = SkillRegistry()
    registry.register(CoreSkill())
    registry.register(ServerMonitorSkill(metrics=metrics))
    registry.register(RemindersSkill())
    registry.register(GmailSkill(client=gmail_client, ai_router=ai_router))
    registry.register(BrowserSkill(browser_runtime=browser_runtime))
    registry.register(T3CodeSkill(adapter=t3_adapter))
    registry.register(NewsSkill(rss_client=rss_client, x_client=x_client))
    return registry


def build_engine_from_config(
    config: CompanionConfig,
    *,
    dry_run_echo: bool = False,
    metrics: SystemMetricsProvider | None = None,
    gmail_client: GmailClientProtocol | None = None,
    browser_runtime: BrowserRuntimeProtocol | None = None,
    t3_adapter: T3CodeAdapterProtocol | None = None,
    rss_client: RSSClientProtocol | None = None,
    x_client: XAPIClientProtocol | None = None,
    ai_router: AIRouter | None = None,
) -> CompanionEngine:
    """Construct a complete CompanionEngine wired to the configured transport."""
    storage = SQLiteStorage(
        ":memory:" if config.app.dry_run and config.app.data_dir == ":memory:" else config.app.db_path,
        max_audit_entries=config.app.max_audit_entries,
    )
    router = ai_router or AIRouter(config.ai)
    registry = build_default_registry(
        metrics=metrics,
        gmail_client=gmail_client,
        browser_runtime=browser_runtime,
        t3_adapter=t3_adapter,
        rss_client=rss_client,
        x_client=x_client,
        ai_router=router,
    )

    bot_client: BotClient
    transport: TelegramTransport

    if config.app.dry_run or config.telegram.transport == "dry_run":
        bot_client = DryRunBotClient(echo=dry_run_echo)
        transport = DryRunTransport()
    else:
        token = config.telegram.get_bot_token()
        api_client = TelegramAPIClient(
            token, request_timeout=float(config.telegram.request_timeout_seconds)
        )
        bot_client = api_client
        if config.telegram.transport == "webhook":
            transport = WebhookTransport(
                host=config.telegram.webhook_listen_host,
                port=config.telegram.webhook_listen_port,
                path=config.telegram.webhook_path,
                secret_token=config.telegram.get_webhook_secret(),
                public_url=config.telegram.webhook_public_url,
                client=api_client,
                max_body_bytes=config.telegram.webhook_max_body_bytes,
                max_concurrent_updates=config.telegram.max_concurrent_updates,
            )
        else:
            transport = LongPollingTransport(
                api_client,
                storage,
                poll_timeout=config.telegram.poll_timeout_seconds,
                max_concurrent_updates=config.telegram.max_concurrent_updates,
            )

    return CompanionEngine(
        config=config,
        storage=storage,
        bot_client=bot_client,
        transport=transport,
        registry=registry,
        ai_router=router,
    )
