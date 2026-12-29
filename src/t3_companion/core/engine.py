"""Main CompanionEngine orchestrating multi-channel transports (Telegram + Discord), auth, permissions, skills, and AI Router."""

from __future__ import annotations

import logging
import shlex

from t3_companion.config import CompanionConfig
from t3_companion.core.event_bus import EventBus
from t3_companion.core.i18n import Lang, resolve_lang, tr
from t3_companion.core.notifications import NotificationManager
from t3_companion.core.permissions import PermissionErrorDenied, PermissionManager
from t3_companion.core.scheduler import Scheduler
from t3_companion.core.skill import (
    CallbackRequest,
    CommandRequest,
    SkillRegistry,
    SkillRuntime,
    request_channel,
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
from t3_companion.integrations.github_pr import GitHubPRClientProtocol
from t3_companion.integrations.gmail_client import GmailClientProtocol
from t3_companion.integrations.news_clients import RSSClientProtocol, XAPIClientProtocol
from t3_companion.integrations.system_metrics import SystemMetricsProvider
from t3_companion.integrations.t3_code import T3CodeAdapterProtocol
from t3_companion.skills import (
    BrowserSkill,
    CoreSkill,
    GmailSkill,
    GitHubPRSkill,
    NewsSkill,
    RemindersSkill,
    ServerMonitorSkill,
    T3CodeSkill,
)
from t3_companion.transport.base import BotClient, TelegramTransport
from t3_companion.transport.discord_api import DiscordAPIClient
from t3_companion.transport.discord_gateway import DiscordGatewayTransport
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
    """Single-process assistant core with multi-channel support and deterministic-first routing."""

    def __init__(
        self,
        *,
        config: CompanionConfig,
        storage: SQLiteStorage,
        bot_client: BotClient,
        transport: TelegramTransport,
        registry: SkillRegistry,
        ai_router: AIRouter | None = None,
        extra_channels: dict[str, tuple[BotClient, TelegramTransport]] | None = None,
        primary_channel: str = "telegram",
    ) -> None:
        self.config = config
        self.storage = storage
        self.bot_client = bot_client
        self.transport = transport
        self.primary_channel = primary_channel
        self.channels: dict[str, tuple[BotClient, TelegramTransport]] = {
            primary_channel: (bot_client, transport)
        }
        if extra_channels:
            self.channels.update(extra_channels)
        for _, incoming in self.channels.values():
            if isinstance(incoming, DiscordGatewayTransport):
                incoming.authorize = lambda user, guild: self._is_authorized(
                    "discord", user, "guild" if guild else "private", guild
                )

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

    def _lang(self) -> Lang:
        return resolve_lang(self.storage, self.config)

    def _client_for(self, channel: str) -> BotClient:
        return self.channels[channel][0]

    async def _deliver_notification(
        self, category: str, channel: str, chat_id: int | None, message: OutgoingMessage
    ) -> bool:
        """Plan one broadcast, or a single private delivery, never both."""
        targets: set[tuple[str, int, bool]] = set()
        for name in self.channels:
            if chat_id is not None and name != channel:
                continue
            cfg = self.config.discord if name == "discord" else self.config.telegram
            if not cfg.enabled:
                continue
            if name == "discord" and chat_id is None and category != "mail":
                discord = self.config.discord
                target = discord.notification_channels.get(category, discord.notify_channel_id)
                if target:
                    targets.add((name, target, False))
                    continue
            users = set(cfg.allowed_user_ids)
            if chat_id is not None:
                users = {chat_id} if chat_id in users or self.config.app.dry_run else set()
            targets.update((name, uid, name == "discord") for uid in users)

        sent = False
        error = None
        for name, recipient, dm in sorted(targets):
            client = self._client_for(name)
            try:
                if isinstance(client, DiscordAPIClient):
                    cid = await client.open_dm_channel(recipient) if dm else recipient
                    await client.send_notification(cid, message, category)
                else:
                    await client.send_message(recipient, message)
                sent = True
            except Exception as exc:
                # A blocked DM must not interrupt delivery to other destinations.
                logger.warning("%s notification delivery failed (%s)", name, type(exc).__name__)
                error = exc
        if not sent and error:
            raise error
        return sent

    async def start(self) -> None:
        if self._started:
            return
        await self.registry.setup_all(self.runtime)
        await self.scheduler.start()
        for name, (_, tr_inst) in self.channels.items():
            await tr_inst.start(self.handle_update)
            logger.info("Started transport channel: %s", name)
        self._started = True
        logger.info(
            "T3 Companion started (env=%s, channels=%s, lang=%s, skills=%d)",
            self.config.app.environment,
            ",".join(self.channels.keys()),
            self._lang(),
            len(self.registry.all_skills()),
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        for _, tr_inst in reversed(list(self.channels.values())):
            await tr_inst.stop()
        await self.scheduler.stop()
        await self.registry.shutdown_all()
        self.storage.prune_processed_updates()
        logger.info("T3 Companion stopped gracefully.")

    def _is_authorized(
        self,
        channel: str,
        user_id: int,
        chat_type: str,
        guild_id: int | None = None,
    ) -> bool:
        if channel == "discord":
            allowed_users = self.config.discord.allowed_user_ids
            if not allowed_users and self.config.app.dry_run:
                return True
            if user_id not in allowed_users:
                return False
            if guild_id is not None:
                return guild_id in self.config.discord.allowed_guild_ids
            return True

        # Default: Telegram authorization policy
        if self.config.telegram.private_chats_only and chat_type != "private":
            return False
        allowed = self.config.telegram.allowed_user_ids
        if not allowed and self.config.app.dry_run:
            return True
        return user_id in allowed

    async def handle_update(self, update: IncomingUpdate) -> None:
        """Process one normalized inbound update with idempotency and auth enforcement."""
        if update.channel not in self.channels:
            return
        if not self.storage.mark_update_processed(update.update_id, update.channel):
            logger.debug("Skipping duplicate update_id=%s", update.update_id)
            return

        event = update.message or update.callback
        if (event and update.channel == "discord" and event.guild_id is not None
                and not event.interaction_token):
            # Plain guild messages have no private response token. Never reply publicly.
            return
        token = request_channel.set(update.channel)
        try:
            if update.message is not None:
                await self._handle_message(update.channel, update.message)
            elif update.callback is not None:
                await self._handle_callback(update.channel, update.callback)
        finally:
            request_channel.reset(token)

    async def _handle_message(self, channel: str, msg: IncomingMessage) -> None:
        if not self._is_authorized(channel, msg.user_id, msg.chat_type, msg.guild_id):
            self.storage.record_audit(
                user_id=msg.user_id,
                action="incoming_message",
                permission=PermissionLevel.DENY.value,
                outcome="unauthorized",
                details={"channel": channel, "chat_type": msg.chat_type, "chat_id": msg.chat_id},
            )
            logger.warning(
                "Rejected unauthorized %s message from user_id=%s chat_type=%s",
                channel,
                msg.user_id,
                msg.chat_type,
            )
            return

        text = msg.text.strip()
        if not text:
            return

        if text.startswith("/"):
            await self._dispatch_command(channel, msg, text)
            return

        await self._dispatch_natural_language(channel, msg, text)

    async def _dispatch_command(self, channel: str, msg: IncomingMessage, text: str) -> None:
        lang = self._lang()
        client = self._client_for(channel)
        head, _, tail = text.partition(" ")
        cmd_name = head[1:].split("@", 1)[0].lower().strip()
        args_text = tail.strip()
        try:
            args = shlex.split(args_text) if args_text else []
        except ValueError:
            args = args_text.split()

        resolved = self.registry.resolve_command(cmd_name)
        if resolved is None:
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en=f"❓ Unknown command /{cmd_name}. Send /help to see available commands.",
                        ru=f"❓ Неизвестная команда /{cmd_name}. Отправьте /help для списка команд.",
                    )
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
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en="⛔ This operation is prohibited by security policy.",
                        ru="⛔ Эта операция запрещена политикой безопасности.",
                    )
                ),
            )
            return

        progress_mid: int | None = None
        # Discord deferred interactions already display a native thinking indicator
        if cmd_name in _PROGRESS_COMMANDS and not msg.interaction_token:
            ids = await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en=f"⏳ Running /{cmd_name}...",
                        ru=f"⏳ Выполняю /{cmd_name}...",
                    )
                ),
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
                details={"channel": channel},
            )
        except Exception as exc:
            logger.exception("Error running command /%s: %s", cmd_name, exc)
            self.storage.record_audit(
                user_id=msg.user_id,
                action=f"cmd:{cmd_name}",
                permission=spec.permission.value,
                outcome="error",
                details={"channel": channel, "error": str(exc)},
            )
            response = OutgoingMessage(
                text=tr(
                    lang,
                    en="⚠️ Could not execute the command. Please try again later.",
                    ru="⚠️ Не удалось выполнить команду. Попробуйте позже.",
                )
            )

        if progress_mid is not None:
            await client.edit_message(msg.chat_id, progress_mid, response)
        else:
            await client.send_message(msg.chat_id, response)

    async def _dispatch_natural_language(
        self, channel: str, msg: IncomingMessage, text: str
    ) -> None:
        lang = self._lang()
        client = self._client_for(channel)
        if not self.ai_router.enabled:
            reply = self._deterministic_nl_hint(text, lang)
            await client.send_message(msg.chat_id, reply)
            return

        tools = self.registry.all_tools()
        try:
            ai_resp = await self.ai_router.route_intent(text, allowed_tools=tools)
        except Exception as exc:
            logger.warning("AI Router unavailable (%s); falling back to commands", exc)
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en="⚠️ AI provider is temporarily unavailable. Direct commands (/status, /mail, /browser, /threads, /help) still work.",
                        ru="⚠️ AI-провайдер временно недоступен. Основные команды (/status, /mail, /browser, /threads, /help) работают напрямую.",
                    )
                ),
            )
            return

        if ai_resp.tool_call is None:
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=ai_resp.text
                    or tr(
                        lang,
                        en="Could not determine an action. Try /help.",
                        ru="Не удалось определить действие. Попробуйте /help.",
                    )
                ),
            )
            return

        resolved = self.registry.resolve_tool(ai_resp.tool_call.tool_name)
        if resolved is None:
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en="⛔ Requested tool is not registered.",
                        ru="⛔ Запрошенный инструмент не зарегистрирован.",
                    )
                ),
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
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en="⛔ This action is prohibited by security policy.",
                        ru="⛔ Это действие запрещено политикой безопасности.",
                    )
                ),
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
                description=f"Run {tool_spec.name}",
                callback=_execute_tool,
            )
            await client.send_message(
                msg.chat_id,
                OutgoingMessage(
                    text=tr(
                        lang,
                        en=f"⚠️ Please confirm action: {tool_spec.name}",
                        ru=f"⚠️ Подтвердите действие: {tool_spec.name}",
                    ),
                    buttons=[
                        [
                            InlineButton(
                                tr(lang, en="✅ Confirm", ru="✅ Подтвердить"),
                                callback_data=f"confirm:yes:{pending.token}",
                            ),
                            InlineButton(
                                tr(lang, en="❌ Cancel", ru="❌ Отмена"),
                                callback_data=f"confirm:no:{pending.token}",
                            ),
                        ]
                    ],
                ),
            )
            return

        try:
            result = await skill.invoke_tool(
                tool_spec.name, ai_resp.tool_call.arguments, chat_id=msg.chat_id, user_id=msg.user_id
            )
        except Exception:
            result = self._action_error(msg.user_id, f"tool:{tool_spec.name}", channel)
            await client.send_message(msg.chat_id, result)
            return
        self.storage.record_audit(
            user_id=msg.user_id,
            action=f"tool:{tool_spec.name}",
            permission=tool_spec.permission.value,
            outcome="ok",
        )
        await client.send_message(msg.chat_id, result)

    @staticmethod
    def _deterministic_nl_hint(text: str, lang: Lang) -> OutgoingMessage:
        lower = text.lower()
        if any(k in lower for k in ("память", "оператив", "ram", "жрёт", "процесс", "memory", "cpu")):
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /status or /processes to inspect VPS resources.",
                    ru="💡 AI отключён. Для проверки ресурсов используйте /status или /processes.",
                )
            )
        if any(k in lower for k in ("почт", "письм", "gmail", "mail", "email")):
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /mail, /digest, or /unread to check Gmail.",
                    ru="💡 AI отключён. Для проверки почты используйте /mail, /digest или /unread.",
                )
            )
        if "gemini" in lower:
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /gemini to launch Gemini Web for manual use.",
                    ru="💡 AI отключён. Чтобы открыть Gemini Web вручную, используйте /gemini.",
                )
            )
        if any(k in lower for k in ("браузер", "browser")):
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /browser or /stopbrowser.",
                    ru="💡 AI отключён. Используйте /browser или /stopbrowser.",
                )
            )
        if any(k in lower for k in ("агент", "тред", "t3", "проект", "agent", "thread")):
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /agents, /threads, or /projects.",
                    ru="💡 AI отключён. Используйте /agents, /threads или /projects.",
                )
            )
        if any(k in lower for k in ("напомн", "задач", "remind", "task")):
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="💡 AI is disabled. Use /remind <when> <text> or /tasks.",
                    ru="💡 AI отключён. Используйте /remind <время> <текст> или /tasks.",
                )
            )
        return OutgoingMessage(
            text=tr(
                lang,
                en="🤖 AI Router is disabled (deterministic mode).\nUse commands from /help or the /start menu.",
                ru="🤖 AI-маршрутизатор сейчас отключён (детерминированный режим).\nИспользуйте команды из /help или меню /start.",
            )
        )

    async def _handle_callback(self, channel: str, cb: IncomingCallback) -> None:
        lang = self._lang()
        client = self._client_for(channel)
        if not self._is_authorized(channel, cb.user_id, cb.chat_type, cb.guild_id):
            self.storage.record_audit(
                user_id=cb.user_id,
                action="callback_query",
                permission=PermissionLevel.DENY.value,
                outcome="unauthorized",
                details={"channel": channel, "chat_type": cb.chat_type},
            )
            return

        await client.answer_callback(cb.callback_id)

        try:
            res = await self._callback_result(cb)
        except Exception:
            res = self._action_error(cb.user_id, "callback_query", channel)
        if res is None:
            res = OutgoingMessage(tr(lang, en="This button is no longer available.",
                                     ru="Эта кнопка больше недоступна."))
        if cb.data.startswith("confirm:") or (channel == "discord" and cb.message_id > 0
                                             and ":toggle_" in cb.data):
            await client.edit_message(cb.chat_id, cb.message_id, res)
        else:
            await client.send_message(cb.chat_id, res)

    def _action_error(self, user_id: int, action: str, channel: str) -> OutgoingMessage:
        logger.exception("Error handling %s via %s", action, channel)
        self.storage.record_audit(user_id=user_id, action=action, permission=PermissionLevel.ACTION.value,
                                  outcome="error", details={"channel": channel})
        return OutgoingMessage(tr(self._lang(), en="Action failed. Please try again later.",
                                  ru="Не удалось выполнить действие. Попробуйте позже."))

    async def _callback_result(self, cb: IncomingCallback) -> OutgoingMessage | None:
        lang = self._lang()
        parts = cb.data.split(":", 2)
        if len(parts) < 2:
            return None
        prefix, action = parts[0], parts[1]
        payload = parts[2] if len(parts) == 3 else ""

        if prefix == "confirm" and action in {"yes", "no"}:
            return await self.permissions.consume_confirmation(
                token=payload,
                user_id=cb.user_id,
                chat_id=cb.chat_id,
                approved=(action == "yes"),
                lang=lang,
            )

        skill = self.registry.get_skill(prefix)
        if skill is None:
            return None
        req = CallbackRequest(
            skill_name=prefix,
            action=action,
            payload=payload,
            chat_id=cb.chat_id,
            user_id=cb.user_id,
            message_id=cb.message_id,
            callback_id=cb.callback_id,
        )
        return await skill.handle_callback(req)


def build_default_registry(
    *,
    metrics: SystemMetricsProvider | None = None,
    gmail_client: GmailClientProtocol | None = None,
    github_client: GitHubPRClientProtocol | None = None,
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
    registry.register(GitHubPRSkill(client=github_client))
    registry.register(NewsSkill(rss_client=rss_client, x_client=x_client))
    return registry


def build_engine_from_config(
    config: CompanionConfig,
    *,
    dry_run_echo: bool = False,
    metrics: SystemMetricsProvider | None = None,
    gmail_client: GmailClientProtocol | None = None,
    github_client: GitHubPRClientProtocol | None = None,
    browser_runtime: BrowserRuntimeProtocol | None = None,
    t3_adapter: T3CodeAdapterProtocol | None = None,
    rss_client: RSSClientProtocol | None = None,
    x_client: XAPIClientProtocol | None = None,
    ai_router: AIRouter | None = None,
) -> CompanionEngine:
    """Construct a complete CompanionEngine wired to all enabled transports (Telegram and/or Discord)."""
    storage = SQLiteStorage(
        ":memory:" if config.app.dry_run and config.app.data_dir == ":memory:" else config.app.db_path,
        max_audit_entries=config.app.max_audit_entries,
    )
    router = ai_router or AIRouter(config.ai)
    registry = build_default_registry(
        metrics=metrics,
        gmail_client=gmail_client,
        github_client=github_client,
        browser_runtime=browser_runtime,
        t3_adapter=t3_adapter,
        rss_client=rss_client,
        x_client=x_client,
        ai_router=router,
    )

    if config.app.dry_run or (config.telegram.enabled and config.telegram.transport == "dry_run"):
        bot_client: BotClient = DryRunBotClient(echo=dry_run_echo)
        transport: TelegramTransport = DryRunTransport()
        return CompanionEngine(
            config=config,
            storage=storage,
            bot_client=bot_client,
            transport=transport,
            registry=registry,
            ai_router=router,
            primary_channel="telegram",
        )

    channels: dict[str, tuple[BotClient, TelegramTransport]] = {}

    if config.telegram.enabled:
        token = config.telegram.get_bot_token()
        tg_client = TelegramAPIClient(
            token, request_timeout=float(config.telegram.request_timeout_seconds)
        )
        tg_transport: TelegramTransport
        if config.telegram.transport == "webhook":
            tg_transport = WebhookTransport(
                host=config.telegram.webhook_listen_host,
                port=config.telegram.webhook_listen_port,
                path=config.telegram.webhook_path,
                secret_token=config.telegram.get_webhook_secret(),
                public_url=config.telegram.webhook_public_url,
                client=tg_client,
                max_body_bytes=config.telegram.webhook_max_body_bytes,
                max_concurrent_updates=config.telegram.max_concurrent_updates,
            )
        else:
            tg_transport = LongPollingTransport(
                tg_client,
                storage,
                poll_timeout=config.telegram.poll_timeout_seconds,
                max_concurrent_updates=config.telegram.max_concurrent_updates,
            )
        channels["telegram"] = (tg_client, tg_transport)

    if config.discord.enabled:
        d_token = config.discord.get_bot_token()
        d_client = DiscordAPIClient(
            d_token,
            base_url=config.discord.api_base_url,
            request_timeout=float(config.discord.request_timeout_seconds),
        )
        d_transport = DiscordGatewayTransport(
            client=d_client,
            bot_token=d_token,
            gateway_url=config.discord.gateway_url,
            commands_to_sync=registry.all_commands(),
            guild_id_for_slash_sync=config.discord.guild_id_for_slash_sync,
            enable_message_content_intent=config.discord.enable_message_content_intent,
        )
        channels["discord"] = (d_client, d_transport)

    primary_name = "telegram" if "telegram" in channels else next(iter(channels.keys()))
    primary_client, primary_transport = channels.pop(primary_name)

    return CompanionEngine(
        config=config,
        storage=storage,
        bot_client=primary_client,
        transport=primary_transport,
        registry=registry,
        ai_router=router,
        extra_channels=channels,
        primary_channel=primary_name,
    )
