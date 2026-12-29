"""Phase 2 Gmail Assistant skill: read-only Gmail API, rule-based filter, daily digest, OTP scrubber (EN/RU)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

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
from t3_companion.integrations.ai_router import AIRouter, contains_injection_attempt
from t3_companion.integrations.gmail_client import (
    GmailClientProtocol,
    GmailMessage,
    OfficialGmailClient,
    scrub_sensitive_text,
)

logger = logging.getLogger(__name__)

_IMPORTANT_KEYWORDS: tuple[str, ...] = (
    "invoice",
    "billing",
    "payment",
    "renewal",
    "security",
    "alert",
    "account",
    "suspended",
    "expiring",
    "счёт",
    "счет",
    "оплата",
    "продление",
    "подписк",
    "безопасност",
)


def classify_message_rules(
    msg: GmailMessage,
    *,
    priority_senders: set[str],
    ignored_senders: set[str],
    spam_keywords: list[str],
) -> str:
    """Deterministic, zero-AI mail classifier returning 'important', 'interesting', or 'filtered'."""
    sender = msg.sender_email.lower()
    domain = sender.split("@", 1)[-1] if "@" in sender else sender
    labels = {lb.upper() for lb in msg.labels}

    if sender in ignored_senders or domain in ignored_senders:
        return "filtered"
    if sender in priority_senders or domain in priority_senders:
        return "important"
    if "SPAM" in labels or "TRASH" in labels or "CATEGORY_PROMOTIONS" in labels:
        return "filtered"

    combined = f"{msg.subject}\n{msg.snippet}".lower()
    if any(kw in combined for kw in _IMPORTANT_KEYWORDS):
        return "important"

    if msg.list_unsubscribe or "CATEGORY_SOCIAL" in labels:
        return "filtered"

    if any(kw.lower() in combined for kw in spam_keywords):
        return "filtered"

    if "IMPORTANT" in labels or "CATEGORY_PERSONAL" in labels or "CATEGORY_UPDATES" in labels:
        return "interesting"
    return "interesting"


class GmailSkill(BaseSkill):
    """Strictly read-only Gmail assistant with rule-based filtering, dedup, and inline triage."""

    name = "gmail"
    description = "Read-only Gmail inbox, filtering, and daily digest"

    def __init__(
        self,
        client: GmailClientProtocol | None = None,
        ai_router: AIRouter | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._ai_router = ai_router
        self._cache: dict[str, GmailMessage] = {}

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "mail",
                "Show latest Gmail messages (configurable count)",
                PermissionLevel.READ,
                usage="[1..50]",
            ),
            CommandSpec("digest", "Generate categorized & filtered email summary", PermissionLevel.READ),
            CommandSpec("unread", "Show unread Gmail messages", PermissionLevel.READ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="check_mail",
                description="Check latest Gmail messages and return a summary (read-only)",
                permission=PermissionLevel.READ,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        if self._client is None:
            self._client = OfficialGmailClient(runtime.config.gmail)
        runtime.scheduler.register_handler("gmail.daily_digest", self._run_daily_digest)
        cfg = runtime.config.gmail
        if cfg.enabled and cfg.daily_digest_enabled:
            tz_name = runtime.storage.get_setting("timezone") or runtime.config.app.timezone
            runtime.scheduler.schedule_daily(
                job_id="sys:gmail_daily_digest",
                handler="gmail.daily_digest",
                hhmm=cfg.daily_digest_time,
                timezone=tz_name,
            )
        else:
            runtime.scheduler.cancel_job("sys:gmail_daily_digest")

    def _sender_sets(self) -> tuple[set[str], set[str]]:
        assert self.runtime is not None
        priority = {s.lower().strip() for s in self.runtime.config.gmail.priority_senders}
        ignored = {s.lower().strip() for s in self.runtime.config.gmail.ignored_senders}
        for pattern, rtype in self.runtime.storage.list_gmail_rules().items():
            if rtype == "priority":
                priority.add(pattern)
                ignored.discard(pattern)
            elif rtype == "ignore":
                ignored.add(pattern)
                priority.discard(pattern)
        return priority, ignored

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        if req.command == "mail":
            limit = self.runtime.config.gmail.latest_messages_limit
            if req.args and req.args[0].isdigit():
                limit = max(1, min(50, int(req.args[0])))
            return await self.list_latest(limit=limit)
        if req.command == "digest":
            return await self.build_digest(incremental=False)
        if req.command == "unread":
            return await self.list_unread()
        return OutgoingMessage(text=self.t(en="Unknown mail command.", ru="Неизвестная почтовая команда."))

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        assert self.runtime is not None
        return await self.list_latest(limit=self.runtime.config.gmail.latest_messages_limit)

    def _user_tz(self) -> ZoneInfo:
        assert self.runtime is not None
        return ZoneInfo(
            self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        )

    @staticmethod
    def _is_unread(msg: GmailMessage) -> bool:
        return any(lb.upper() == "UNREAD" for lb in msg.labels)

    def _read_badge(self, msg: GmailMessage) -> str:
        if self._is_unread(msg):
            return self.t(en="📩 unread", ru="📩 не прочитано")
        return self.t(en="✓ read", ru="✓ прочитано")

    @staticmethod
    def _format_received_at(ts: float, tz: ZoneInfo, *, include_year_always: bool = False) -> str:
        dt = datetime.fromtimestamp(ts, tz=tz)
        now = datetime.now(tz)
        if include_year_always or dt.year != now.year:
            return dt.strftime("%d.%m.%Y %H:%M")
        return dt.strftime("%d.%m %H:%M")

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        msg_id = req.payload
        if req.action == "detail":
            tz = self._user_tz()
            msg = self._cache.get(msg_id)
            if msg is not None:
                safe_subj = scrub_sensitive_text(msg.subject)
                safe_body = scrub_sensitive_text(msg.body_text or msg.snippet)[:1200]
                when_str = self._format_received_at(msg.received_at, tz, include_year_always=True)
                read_str = self._read_badge(msg)
                inj_warn = (
                    self.t(
                        en="\n\n⚠️ Potential prompt-injection instructions detected in email body — displayed strictly as untrusted data.",
                        ru="\n\n⚠️ Обнаружены признаки подозрительных инструкций в тексте письма — текст показан исключительно как данные.",
                    )
                    if contains_injection_attempt(msg.body_text)
                    else ""
                )
                return OutgoingMessage(
                    text=self.t(
                        en=(
                            f"✉️ {safe_subj}\n"
                            f"From: {msg.sender_name} <{msg.sender_email}>\n"
                            f"Received: {when_str} ({tz.key})\n"
                            f"Status: {read_str}\n\n"
                            f"{safe_body}{inj_warn}"
                        ),
                        ru=(
                            f"✉️ {safe_subj}\n"
                            f"От: {msg.sender_name} <{msg.sender_email}>\n"
                            f"Получено: {when_str} ({tz.key})\n"
                            f"Статус: {read_str}\n\n"
                            f"{safe_body}{inj_warn}"
                        ),
                    ),
                    buttons=[
                        [
                            InlineButton(
                                self.t(en="🌐 Open in Gmail", ru="🌐 Открыть в Gmail"),
                                url=msg.gmail_web_url,
                            ),
                        ],
                        [
                            InlineButton(
                                self.t(en="⭐ Mark priority", ru="⭐ В важные"),
                                callback_data=f"gmail:priority:{msg.message_id}",
                            ),
                            InlineButton(
                                self.t(en="🔇 Ignore sender", ru="🔇 Игнорировать"),
                                callback_data=f"gmail:ignore:{msg.message_id}",
                            ),
                        ],
                    ],
                )
            stored = self.runtime.storage.get_gmail_message(msg_id)
            if stored:
                when_str = self._format_received_at(
                    float(stored["received_at"]), tz, include_year_always=True
                )
                return OutgoingMessage(
                    text=self.t(
                        en=(
                            f"✉️ {scrub_sensitive_text(str(stored['subject']))}\n"
                            f"From: {stored['sender']}\n"
                            f"Received: {when_str} ({tz.key})\n\n"
                            f"{scrub_sensitive_text(str(stored['snippet']))}"
                        ),
                        ru=(
                            f"✉️ {scrub_sensitive_text(str(stored['subject']))}\n"
                            f"От: {stored['sender']}\n"
                            f"Получено: {when_str} ({tz.key})\n\n"
                            f"{scrub_sensitive_text(str(stored['snippet']))}"
                        ),
                    ),
                    buttons=[[
                        InlineButton(self.t(en="⭐ Mark priority", ru="⭐ В важные"),
                                     callback_data=f"gmail:priority:{msg_id}"),
                        InlineButton(self.t(en="🔇 Ignore sender", ru="🔇 Игнорировать"),
                                     callback_data=f"gmail:ignore:{msg_id}"),
                    ]],
                )
            return OutgoingMessage(
                text=self.t(
                    en="Message is no longer available in local cache.",
                    ru="Письмо больше недоступно в локальном кэше.",
                )
            )

        if req.action in {"ignore", "priority"}:
            msg = self._cache.get(msg_id)
            sender = msg.sender_email if msg else ""
            if not sender:
                stored = self.runtime.storage.get_gmail_message(msg_id)
                sender = str(stored["sender"]) if stored else ""
            if not sender:
                return OutgoingMessage(
                    text=self.t(
                        en="Could not determine sender address.",
                        ru="Не удалось определить отправителя.",
                    )
                )
            self.runtime.storage.set_gmail_rule(sender, req.action)
            if req.action == "ignore":
                return OutgoingMessage(
                    text=self.t(
                        en=f"✅ Sender {sender} added to ignored list 🔇.",
                        ru=f"✅ Отправитель {sender} добавлен в игнорируемые 🔇.",
                    )
                )
            return OutgoingMessage(
                text=self.t(
                    en=f"✅ Sender {sender} added to priority list ⭐.",
                    ru=f"✅ Отправитель {sender} добавлен в важные ⭐.",
                )
            )
        return None

    def _remember(self, m: GmailMessage, category: str, *, seen: bool = False) -> None:
        assert self.runtime
        self._cache.pop(m.message_id, None)
        self._cache[m.message_id] = m
        if len(self._cache) > 150:
            self._cache.pop(next(iter(self._cache)))
        self.runtime.storage.record_gmail_message(
            message_id=m.message_id, thread_id=m.thread_id, sender=m.sender_email,
            subject=scrub_sensitive_text(m.subject), category=category, received_at=m.received_at,
            snippet=scrub_sensitive_text(m.snippet), digest_seen=seen,
            notified=seen and category in {"important", "interesting"},
        )

    async def list_latest(self, *, limit: int = 10) -> OutgoingMessage:
        """Show the latest N messages regardless of read state or previous syncs."""
        assert self.runtime is not None and self._client is not None
        if not self._client.is_configured():
            return OutgoingMessage(
                text=self.t(
                    en=(
                        "📬 Gmail API is not configured yet.\n"
                        "Set up OAuth 2.0 (`gmail.readonly`) following docs/setup-telegram-gmail.md "
                        "and run `t3-companion gmail-auth`."
                    ),
                    ru=(
                        "📬 Gmail API ещё не подключён.\n"
                        "Настройте OAuth 2.0 (`gmail.readonly`) по инструкции в docs/setup-telegram-gmail.md "
                        "и выполните `t3-companion gmail-auth`."
                    ),
                )
            )
        raw_msgs = await self._client.list_recent_messages(
            after_epoch=None,
            max_results=max(limit, 15),
        )
        if not raw_msgs:
            return OutgoingMessage(
                text=self.t(en="📭 No messages found in inbox.", ru="📭 Писем в ящике не найдено.")
            )

        by_thread: dict[str, GmailMessage] = {}
        for m in sorted(raw_msgs, key=lambda x: x.received_at):
            by_thread[m.thread_id] = m
        latest = sorted(by_thread.values(), key=lambda x: x.received_at, reverse=True)[:limit]

        tz = self._user_tz()
        priority_set, ignored_set = self._sender_sets()
        spam_kw = self.runtime.config.gmail.spam_keywords

        lines: list[str] = [
            self.t(en=f"📬 Latest {len(latest)} emails\n", ru=f"📬 Последние {len(latest)} писем\n")
        ]
        buttons: list[list[InlineButton]] = []
        for idx, m in enumerate(latest, start=1):
            cat = classify_message_rules(
                m,
                priority_senders=priority_set,
                ignored_senders=ignored_set,
                spam_keywords=spam_kw,
            )
            cat_icon = {"important": "🔴", "interesting": "🟡", "filtered": "⚪"}.get(cat, "⚪")
            self._remember(m, cat)
            when_str = self._format_received_at(m.received_at, tz)
            read_str = self._read_badge(m)
            summary = await self._summarize_one(m)
            lines.append(f"{idx}. {cat_icon} [{when_str} | {read_str}] {m.sender_name} — {summary}")
            if len(buttons) < 5:
                buttons.append(
                    [
                        InlineButton(
                            f"🔎 {idx}. {m.sender_name[:16]}",
                            callback_data=f"gmail:detail:{m.message_id}",
                        ),
                        InlineButton("🌐 Gmail", url=m.gmail_web_url),
                        InlineButton("🔇", callback_data=f"gmail:ignore:{m.message_id}"),
                    ]
                )

        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def list_unread(self) -> OutgoingMessage:
        assert self.runtime is not None and self._client is not None
        if not self._client.is_configured():
            return OutgoingMessage(
                text=self.t(
                    en=(
                        "📬 Gmail API is not configured yet.\n"
                        "Set up OAuth 2.0 (`gmail.readonly`) following docs/setup-telegram-gmail.md "
                        "and run `t3-companion gmail-auth`."
                    ),
                    ru=(
                        "📬 Gmail API ещё не подключён.\n"
                        "Настройте OAuth 2.0 (`gmail.readonly`) по инструкции в docs/setup-telegram-gmail.md "
                        "и выполните `t3-companion gmail-auth`."
                    ),
                )
            )
        msgs = await self._client.list_unread_messages(
            max_results=self.runtime.config.gmail.max_messages_per_sync
        )
        if not msgs:
            return OutgoingMessage(
                text=self.t(en="📭 No unread messages.", ru="📭 Непрочитанных писем нет.")
            )
        return await self._format_messages_digest(
            msgs,
            title=self.t(en="📬 Unread Emails", ru="📬 Непрочитанные письма"),
            record_seen=False,
        )

    async def build_digest(self, *, incremental: bool = True) -> OutgoingMessage:
        assert self.runtime is not None and self._client is not None
        if not self._client.is_configured():
            return OutgoingMessage(
                text=self.t(
                    en=(
                        "📬 Gmail API is disabled or not configured (`gmail.enabled = false`).\n"
                        "Set up OAuth 2.0 (`gmail.readonly`) via docs/setup-telegram-gmail.md."
                    ),
                    ru=(
                        "📬 Gmail API не настроен или отключён (`gmail.enabled = false`).\n"
                        "Подключите OAuth 2.0 (`gmail.readonly`) по инструкции в docs/setup-telegram-gmail.md."
                    ),
                )
            )
        last_sync_str = self.runtime.storage.get_setting("gmail_last_sync_epoch")
        after_epoch = int(float(last_sync_str)) if (incremental and last_sync_str) else None
        raw_msgs = await self._client.list_recent_messages(
            after_epoch=after_epoch,
            max_results=self.runtime.config.gmail.max_messages_per_sync,
        )
        new_msgs = [
            m
            for m in raw_msgs
            if not (incremental and self.runtime.storage.is_gmail_message_seen(m.message_id))
        ]
        if incremental and raw_msgs:
            newest_ts = max(m.received_at for m in raw_msgs)
            self.runtime.storage.set_setting("gmail_last_sync_epoch", str(int(newest_ts)))

        if not new_msgs:
            return OutgoingMessage(
                text=self.t(
                    en="📭 No new important emails since the last check.",
                    ru="📭 Новых важных писем с момента последней проверки нет.",
                )
            )

        tz = self._user_tz()
        today = datetime.now(tz).strftime("%d.%m.%Y")
        return await self._format_messages_digest(
            new_msgs,
            title=self.t(en=f"📬 Mail Digest — {today}", ru=f"📬 Почта за {today}"),
            record_seen=incremental,
        )

    async def _format_messages_digest(
        self, msgs: list[GmailMessage], *, title: str, record_seen: bool
    ) -> OutgoingMessage:
        assert self.runtime is not None
        priority_set, ignored_set = self._sender_sets()
        spam_kw = self.runtime.config.gmail.spam_keywords

        by_thread: dict[str, GmailMessage] = {}
        for m in sorted(msgs, key=lambda x: x.received_at):
            by_thread[m.thread_id] = m
        deduped = sorted(by_thread.values(), key=lambda x: x.received_at, reverse=True)
        tz = self._user_tz()

        important: list[GmailMessage] = []
        interesting: list[GmailMessage] = []
        filtered_count = 0

        for m in deduped:
            cat = classify_message_rules(
                m,
                priority_senders=priority_set,
                ignored_senders=ignored_set,
                spam_keywords=spam_kw,
            )
            self._remember(m, cat, seen=record_seen)
            if cat == "important":
                important.append(m)
            elif cat == "interesting":
                interesting.append(m)
            else:
                filtered_count += 1

        if not important and not interesting:
            return OutgoingMessage(
                text=self.t(
                    en=f"📭 No important emails. Filtered out {filtered_count} low-priority messages.",
                    ru=f"📭 Важных писем нет. Отфильтровано несущественных писем: {filtered_count}.",
                )
            )

        lines: list[str] = [title, ""]
        buttons: list[list[InlineButton]] = []

        if important:
            lines.append(self.t(en="🔴 Important", ru="🔴 Важное"))
            for m in important[:8]:
                summary = await self._summarize_one(m)
                when_str = self._format_received_at(m.received_at, tz)
                read_str = self._read_badge(m)
                lines.append(f"• [{when_str} | {read_str}] {m.sender_name} — {summary}")
                if len(buttons) < 5:
                    buttons.append(
                        [
                            InlineButton(
                                f"🔎 {m.sender_name[:18]}",
                                callback_data=f"gmail:detail:{m.message_id}",
                            ),
                            InlineButton("🌐 Gmail", url=m.gmail_web_url),
                            InlineButton("🔇", callback_data=f"gmail:ignore:{m.message_id}"),
                        ]
                    )
            lines.append("")

        if interesting:
            lines.append(self.t(en="🟡 Interesting", ru="🟡 Интересное"))
            for m in interesting[:8]:
                summary = await self._summarize_one(m)
                when_str = self._format_received_at(m.received_at, tz)
                read_str = self._read_badge(m)
                lines.append(f"• [{when_str} | {read_str}] {m.sender_name} — {summary}")
                if len(buttons) < 5:
                    buttons.append(
                        [
                            InlineButton(
                                f"🔎 {m.sender_name[:18]}",
                                callback_data=f"gmail:detail:{m.message_id}",
                            ),
                            InlineButton("⭐", callback_data=f"gmail:priority:{m.message_id}"),
                            InlineButton("🔇", callback_data=f"gmail:ignore:{m.message_id}"),
                        ]
                    )
            lines.append("")

        if filtered_count > 0:
            lines.append(
                self.t(
                    en=f"Filtered out {filtered_count} low-priority messages.",
                    ru=f"Отфильтровано несущественных писем: {filtered_count}.",
                )
            )

        return OutgoingMessage(text="\n".join(lines).strip(), buttons=buttons)

    async def _summarize_one(self, msg: GmailMessage) -> str:
        assert self.runtime is not None
        safe_subject = scrub_sensitive_text(msg.subject)
        if (
            self.runtime.config.gmail.allow_ai_summary
            and self._ai_router is not None
            and self._ai_router.enabled
        ):
            try:
                raw = f"From: {msg.sender_name}\nSubject: {safe_subject}\nBody: {scrub_sensitive_text(msg.snippet)}"
                ai_sum = await self._ai_router.summarize_untrusted(label="gmail_message", content=raw)
                if ai_sum:
                    return scrub_sensitive_text(ai_sum)
            except Exception:
                pass
        return safe_subject

    async def _run_daily_digest(self, payload: dict[str, Any]) -> None:
        assert self.runtime is not None and self._client is not None
        if not self._client.is_configured():
            logger.info("Gmail daily mail skipped: client not configured")
            return
        limit = self.runtime.config.gmail.latest_messages_limit
        msg = await self.list_latest(limit=limit)
        sent = await self.runtime.notifications.notify(
            msg.text, category="mail", priority=Priority.NORMAL, buttons=msg.buttons
        )
        logger.info("Gmail daily mail %s (limit=%d)", "sent" if sent else "suppressed", limit)

    async def health_check(self) -> HealthStatus:
        if self._client and self._client.is_configured():
            return HealthStatus(name=self.name, ok=True, detail="OAuth configured (read-only)")
        return HealthStatus(name=self.name, ok=True, detail="disabled / awaiting OAuth setup")
