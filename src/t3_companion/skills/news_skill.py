"""Opt-in AI News skill: official RSS/Atom/YouTube feeds, Official X API v2, and dynamic subscriptions (EN/RU)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from t3_companion.config import NewsFeedEntry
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
from t3_companion.integrations.news_clients import (
    NewsItem,
    OfficialXAPIClient,
    RSSClientProtocol,
    StdlibRSSClient,
    XAPIClientProtocol,
)

_X_USD_PER_POST = 0.005
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def _validate_feed_url(raw: str) -> str | None:
    url = raw.strip()
    if url != raw or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return None
    try:
        parsed = urlparse(url)
        if not parsed.hostname or parsed.port == 0:
            return None
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return url


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


class NewsSkill(BaseSkill):
    """Aggregates AI updates from RSS/Atom feeds and Official X API v2 with /subs and /unsub."""

    name = "news"
    description = "AI news digest, X handle subscriptions (/news @handle, /subs, /unsub), and RSS"

    def __init__(
        self,
        rss_client: RSSClientProtocol | None = None,
        x_client: XAPIClientProtocol | None = None,
    ) -> None:
        super().__init__()
        self._rss = rss_client or StdlibRSSClient()
        self._x_client = x_client

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                "news",
                "AI news digest or quick-subscribe to an X handle / RSS feed",
                PermissionLevel.READ,
                usage="[all|rss|x | @handle | add <@handle|url> [name]]",
            ),
            CommandSpec(
                "subs",
                "List all active X author and RSS/YouTube subscriptions",
                PermissionLevel.READ,
            ),
            CommandSpec(
                "unsub",
                "Unsubscribe from an X author or RSS feed",
                PermissionLevel.ACTION,
                usage="<@handle | url | name>",
            ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="get_ai_news",
                description="Fetch recent AI news from configured official RSS feeds and optional X API v2",
                permission=PermissionLevel.READ,
            ),
            ToolSpec(
                name="list_news_subscriptions",
                description="List active X handles and RSS feeds subscribed for daily AI news",
                permission=PermissionLevel.READ,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        if self._x_client is None:
            self._x_client = OfficialXAPIClient(runtime.config.news)
        runtime.scheduler.register_handler("news.daily_digest", self._run_daily_digest)
        cfg = runtime.config.news
        if cfg.enabled and cfg.daily_digest_enabled:
            tz_name = runtime.storage.get_setting("timezone") or runtime.config.app.timezone
            runtime.scheduler.schedule_daily(
                job_id="sys:news_daily_digest",
                handler="news.daily_digest",
                hhmm=cfg.daily_digest_time,
                timezone=tz_name,
            )
        else:
            runtime.scheduler.cancel_job("sys:news_daily_digest")

    def _user_tz(self) -> ZoneInfo:
        assert self.runtime is not None
        return ZoneInfo(
            self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        )

    def effective_x_handles(self) -> list[str]:
        assert self.runtime is not None
        handles: dict[str, str] = {}
        for h in self.runtime.config.news.x_handles:
            clean = h.lstrip("@").strip()
            if clean:
                handles[clean.lower()] = clean
        for row in self.runtime.storage.list_news_subscriptions(kind="x"):
            key = row["target"].lower()
            if row["state"] == "removed":
                handles.pop(key, None)
            elif row["state"] == "active":
                handles[key] = row["label"].lstrip("@") or row["target"]
        return list(handles.values())

    def effective_rss_feeds(self) -> list[NewsFeedEntry]:
        assert self.runtime is not None
        feeds: dict[str, NewsFeedEntry] = {
            f.url.strip(): f for f in self.runtime.config.news.rss_feeds
        }
        for row in self.runtime.storage.list_news_subscriptions(kind="rss"):
            url = row["target"].strip()
            if row["state"] == "removed":
                feeds.pop(url, None)
            elif row["state"] == "active":
                feeds[url] = NewsFeedEntry(name=row["label"] or url, url=url)
        return list(feeds.values())

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        assert self.runtime is not None
        if req.command == "subs":
            return self.render_subscriptions()

        if req.command == "unsub":
            if not req.args:
                return OutgoingMessage(
                    text=self.t(
                        en="Usage: /unsub @elonmusk (or /unsub <RSS URL or name>).\nView all subscriptions: /subs",
                        ru="Использование: /unsub @elonmusk (или /unsub <URL или название RSS>).\nПосмотреть все подписки: /subs",
                    )
                )
            return self._unsubscribe(req.args_text, user_id=req.user_id)

        if not req.args:
            return await self.build_news_digest(mode="all", incremental=False)

        first = req.args[0].strip()
        lower = first.lower()

        if lower in {"all", "rss", "x"}:
            return await self.build_news_digest(mode=lower, incremental=False)
        if lower in {"list", "subs"}:
            return self.render_subscriptions()
        if lower in {"remove", "del", "unsub"}:
            target = req.args_text[len(first) :].strip()
            if not target:
                return OutgoingMessage(
                    text=self.t(en="Usage: /unsub @handle", ru="Использование: /unsub @handle")
                )
            return self._unsubscribe(target, user_id=req.user_id)
        if first.startswith("@"):
            return self._subscribe_x(first, user_id=req.user_id)
        if lower == "add":
            if len(req.args) < 2:
                return OutgoingMessage(
                    text=self.t(
                        en="Usage:\n• /news @elonmusk\n• /news add @sama\n• /news add https://example.com/rss.xml Blog",
                        ru="Использование:\n• /news @elonmusk\n• /news add @sama\n• /news add https://example.com/rss.xml Название",
                    )
                )
            target = req.args[1].strip()
            if target.startswith(("http://", "https://")):
                label = " ".join(req.args[2:]).strip() or urlparse(target).netloc
                return self._subscribe_rss(target, label, user_id=req.user_id)
            return self._subscribe_x(target, user_id=req.user_id)
        if first.startswith(("http://", "https://")):
            label = " ".join(req.args[1:]).strip() or urlparse(first).netloc
            return self._subscribe_rss(first, label, user_id=req.user_id)

        return OutgoingMessage(
            text=self.t(
                en=(
                    "Unrecognized /news argument.\n\n"
                    "Examples:\n"
                    "• /news — fetch AI digest\n"
                    "• /news @elonmusk — subscribe to X author\n"
                    "• /news add https://example.com/rss.xml Blog — add RSS/YouTube feed\n"
                    "• /subs — list all subscriptions\n"
                    "• /unsub @elonmusk — unsubscribe"
                ),
                ru=(
                    "Не понял аргумент для /news.\n\n"
                    "Примеры:\n"
                    "• /news — сводка новостей\n"
                    "• /news @elonmusk — подписаться на посты автора в X за сутки\n"
                    "• /news add https://example.com/rss.xml Блог — добавить RSS/YouTube\n"
                    "• /subs — список всех подписок\n"
                    "• /unsub @elonmusk — отписаться"
                ),
            )
        )

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime is not None
        if req.action == "unsub_x":
            return self._unsubscribe(f"@{req.payload}", user_id=req.user_id)
        if req.action == "unsub_rss":
            for feed in self.effective_rss_feeds():
                if _short_hash(feed.url) == req.payload:
                    return self._unsubscribe(feed.url, user_id=req.user_id)
            return OutgoingMessage(
                text=self.t(
                    en="This RSS feed subscription was already removed.",
                    ru="Подписка на этот RSS-фид уже удалена.",
                )
            )
        return None

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        if tool_name == "list_news_subscriptions":
            return self.render_subscriptions()
        return await self.build_news_digest(mode="all", incremental=False)

    def _subscribe_x(self, raw_handle: str, *, user_id: int) -> OutgoingMessage:
        assert self.runtime is not None
        self.runtime.permissions.check(
            user_id=user_id, action="news:subscribe_x", level=PermissionLevel.ACTION
        )
        handle = raw_handle.lstrip("@").strip()
        if not _X_HANDLE_RE.match(handle):
            return OutgoingMessage(
                text=self.t(
                    en=f"❌ Invalid X handle: {raw_handle!r}. Use 1–15 letters, digits, or '_'.",
                    ru=f"❌ Некорректный X-ник: {raw_handle!r}. Допустимы 1–15 латинских букв, цифр и «_».",
                )
            )
        self.runtime.storage.upsert_news_subscription(
            kind="x", target=handle.lower(), label=f"@{handle}", state="active"
        )
        self.runtime.storage.record_audit(
            user_id=user_id,
            action="news:subscribe_x",
            permission=PermissionLevel.ACTION.value,
            outcome="ok",
            details={"handle": handle},
        )
        cfg = self.runtime.config.news
        note = ""
        if not cfg.enabled or not cfg.x_api_enabled:
            note = self.t(
                en=(
                    "\n\nℹ️ Note: Official X API v2 is currently disabled in config.toml "
                    "(`news.enabled` / `news.x_api_enabled = false`). "
                    "Subscription is saved and activates once you add a Bearer Token."
                ),
                ru=(
                    "\n\nℹ️ Примечание: сейчас X API v2 отключён в config.toml "
                    "(`news.enabled` / `news.x_api_enabled = false`). "
                    "Подписка сохранена и начнёт работать сразу после подключения Bearer Token."
                ),
            )
        return OutgoingMessage(
            text=self.t(
                en=(
                    f"✅ Subscribed: 𝕏 @{handle}\n"
                    f"New daily posts will appear in /news and the daily digest ({cfg.daily_digest_time})."
                    f"{note}"
                ),
                ru=(
                    f"✅ Подписка добавлена: 𝕏 @{handle}\n"
                    f"Свежие посты за сутки будут попадать в /news и ежедневную сводку ({cfg.daily_digest_time})."
                    f"{note}"
                ),
            ),
            buttons=[
                [
                    InlineButton(
                        self.t(en=f"❌ Unsubscribe @{handle}", ru=f"❌ Отписаться от @{handle}"),
                        callback_data=f"news:unsub_x:{handle.lower()}",
                    )
                ]
            ],
        )

    def _subscribe_rss(self, raw_url: str, label: str, *, user_id: int) -> OutgoingMessage:
        assert self.runtime is not None
        self.runtime.permissions.check(
            user_id=user_id, action="news:subscribe_rss", level=PermissionLevel.ACTION
        )
        url = _validate_feed_url(raw_url)
        if url is None:
            return OutgoingMessage(
                text=self.t(
                    en="❌ Invalid or unsafe feed URL (must be http/https without embedded credentials).",
                    ru="❌ Некорректный или небезопасный URL фида (должен быть http/https без логина/пароля).",
                )
            )
        clean_label = label.strip()[:60] or urlparse(url).netloc
        self.runtime.storage.upsert_news_subscription(
            kind="rss", target=url, label=clean_label, state="active"
        )
        self.runtime.storage.record_audit(
            user_id=user_id,
            action="news:subscribe_rss",
            permission=PermissionLevel.ACTION.value,
            outcome="ok",
            details={"url": url, "label": clean_label},
        )
        return OutgoingMessage(
            text=self.t(
                en=f"✅ RSS/Atom feed added: 🌐 {clean_label}\n{url}",
                ru=f"✅ RSS/Atom-фид добавлен: 🌐 {clean_label}\n{url}",
            ),
            buttons=[
                [
                    InlineButton(
                        self.t(
                            en=f"❌ Unsubscribe ({clean_label[:18]})",
                            ru=f"❌ Отписаться ({clean_label[:18]})",
                        ),
                        callback_data=f"news:unsub_rss:{_short_hash(url)}",
                    )
                ]
            ],
        )

    def _unsubscribe(self, raw_target: str, *, user_id: int) -> OutgoingMessage:
        assert self.runtime is not None
        self.runtime.permissions.check(
            user_id=user_id, action="news:unsubscribe", level=PermissionLevel.ACTION
        )
        cleaned = raw_target.strip()
        if not cleaned:
            return OutgoingMessage(
                text=self.t(
                    en="Specify an @handle or RSS URL/name to unsubscribe.",
                    ru="Укажите @handle или URL/название фида для отписки.",
                )
            )

        if cleaned.startswith("@") or _X_HANDLE_RE.match(cleaned):
            candidate = cleaned.lstrip("@").lower()
            active_x = {h.lower(): h for h in self.effective_x_handles()}
            if candidate in active_x:
                orig = active_x[candidate]
                self.runtime.storage.upsert_news_subscription(
                    kind="x", target=candidate, label=f"@{orig}", state="removed"
                )
                self.runtime.storage.record_audit(
                    user_id=user_id,
                    action="news:unsubscribe_x",
                    permission=PermissionLevel.ACTION.value,
                    outcome="ok",
                    details={"handle": orig},
                )
                return OutgoingMessage(
                    text=self.t(
                        en=f"🗑 Unsubscribed from 𝕏 @{orig}.",
                        ru=f"🗑 Отписал от 𝕏 @{orig}.",
                    )
                )

        for feed in self.effective_rss_feeds():
            if cleaned == feed.url or cleaned.lower() == feed.name.lower():
                self.runtime.storage.upsert_news_subscription(
                    kind="rss", target=feed.url, label=feed.name, state="removed"
                )
                self.runtime.storage.record_audit(
                    user_id=user_id,
                    action="news:unsubscribe_rss",
                    permission=PermissionLevel.ACTION.value,
                    outcome="ok",
                    details={"url": feed.url, "label": feed.name},
                )
                return OutgoingMessage(
                    text=self.t(
                        en=f"🗑 Unsubscribed from RSS feed: 🌐 {feed.name}.",
                        ru=f"🗑 Отписал от RSS-фида: 🌐 {feed.name}.",
                    )
                )

        return OutgoingMessage(
            text=self.t(
                en=f"❓ Subscription '{cleaned}' not found. Check /subs.",
                ru=f"❓ Подписка «{cleaned}» не найдена. Проверьте список через /subs.",
            )
        )

    def render_subscriptions(self) -> OutgoingMessage:
        assert self.runtime is not None
        x_handles = self.effective_x_handles()
        rss_feeds = self.effective_rss_feeds()
        cfg = self.runtime.config.news

        lines = [self.t(en="📌 Active News Subscriptions\n", ru="📌 Активные подписки на новости\n")]
        buttons: list[list[InlineButton]] = []

        if x_handles:
            x_status = (
                self.t(en="ON", ru="вкл")
                if (cfg.enabled and cfg.x_api_enabled)
                else self.t(en="OFF in config.toml", ru="выкл в config.toml")
            )
            lines.append(
                self.t(
                    en=f"𝕏 X Authors ({len(x_handles)}, X API: {x_status}):",
                    ru=f"𝕏 Авторы X ({len(x_handles)}, X API: {x_status}):",
                )
            )
            for h in x_handles:
                lines.append(f"• @{h}")
                if len(buttons) < 5:
                    buttons.append(
                        [
                            InlineButton(
                                self.t(en=f"❌ Unsub @{h}", ru=f"❌ Отписаться @{h}"),
                                callback_data=f"news:unsub_x:{h.lower()}",
                            )
                        ]
                    )
            lines.append("")
        else:
            lines.append(
                self.t(en="𝕏 No X author subscriptions.\n", ru="𝕏 Подписок на авторов X нет.\n")
            )

        if rss_feeds:
            rss_status = (
                self.t(en="ON", ru="вкл")
                if cfg.enabled
                else self.t(en="OFF in config.toml", ru="выкл в config.toml")
            )
            lines.append(
                self.t(
                    en=f"🌐 RSS / YouTube Feeds ({len(rss_feeds)}, module: {rss_status}):",
                    ru=f"🌐 RSS / YouTube фиды ({len(rss_feeds)}, модуль: {rss_status}):",
                )
            )
            for f in rss_feeds:
                lines.append(f"• {f.name} — {f.url}")
                if len(buttons) < 5:
                    buttons.append(
                        [
                            InlineButton(
                                f"❌ {f.name[:24]}",
                                callback_data=f"news:unsub_rss:{_short_hash(f.url)}",
                            )
                        ]
                    )
            lines.append("")
        else:
            lines.append(
                self.t(en="🌐 No RSS feeds added.\n", ru="🌐 RSS-фиды не добавлены.\n")
            )

        lines.append(
            self.t(
                en=(
                    "Subscribe X: /news @elonmusk\n"
                    "Add RSS: /news add https://example.com/rss.xml Name\n"
                    "Unsubscribe: /unsub @elonmusk"
                ),
                ru=(
                    "Добавить автора: /news @elonmusk\n"
                    "Добавить RSS: /news add https://example.com/rss.xml Имя\n"
                    "Отписаться: /unsub @elonmusk"
                ),
            )
        )
        return OutgoingMessage(text="\n".join(lines).strip(), buttons=buttons)

    async def build_news_digest(
        self, *, mode: str = "all", incremental: bool = False
    ) -> OutgoingMessage:
        assert self.runtime is not None and self._x_client is not None
        cfg = self.runtime.config.news
        if not cfg.enabled:
            return OutgoingMessage(
                text=self.t(
                    en=(
                        "📰 AI News module is disabled (`news.enabled = false`).\n"
                        "You can already curate your list via `/news @handle`, `/subs`, and `/unsub @handle`, "
                        "then enable `news.enabled = true` in config.toml."
                    ),
                    ru=(
                        "📰 Модуль AI-новостей отключён (`news.enabled = false`).\n"
                        "Вы уже можете управлять списком авторов через `/news @handle`, `/subs` и `/unsub @handle`, "
                        "а когда включите `news.enabled = true` в config.toml — сводка начнёт работать."
                    ),
                )
            )

        if incremental:
            pending = self.runtime.storage.get_setting("news_pending")
            if pending:
                return self._render_digest([NewsItem(**row) for row in json.loads(pending)], None)
        items: list[NewsItem] = []
        x_used_today: int | None = None
        rss_feeds = self.effective_rss_feeds()
        x_handles = self.effective_x_handles()

        if mode in {"all", "rss"} and rss_feeds:
            rss_batches = await asyncio.gather(
                *(self._rss.fetch_feed(feed, max_items=5) for feed in rss_feeds)
            )
            for batch in rss_batches:
                items.extend(batch)

        if mode in {"all", "x"}:
            if self._x_client.is_configured() and x_handles:
                x_items, x_used_today = await self._x_client.fetch_latest_posts(
                    self.runtime.storage, handles=x_handles
                )
                items.extend(x_items)
            elif mode == "x":
                return OutgoingMessage(
                    text=self.t(
                        en=(
                            "𝕏 Official X API v2 is not configured (`news.x_api_enabled = false` "
                            "or missing `T3_COMPANION_X_BEARER_TOKEN`) or no handles subscribed (/subs)."
                        ),
                        ru=(
                            "𝕏 Официальный X API v2 не настроен (`news.x_api_enabled = false` "
                            "или не задан `T3_COMPANION_X_BEARER_TOKEN`) либо нет подписок (/subs)."
                        ),
                    )
                )

        items.sort(key=lambda i: i.published_at, reverse=True)
        if incremental:
            items = [i for i in items if not self.runtime.storage.is_news_item_seen(i.item_id)]

        selected = items[: cfg.max_items_per_digest]
        if incremental and selected:
            # Keep the batch across a failed delivery; X has already advanced its cursor.
            self.runtime.storage.set_setting("news_pending", json.dumps([asdict(i) for i in selected]))
        return self._render_digest(selected, x_used_today)

    def _render_digest(self, selected: list[NewsItem], x_used_today: int | None) -> OutgoingMessage:
        assert self.runtime
        cfg = self.runtime.config.news
        if not selected:
            return OutgoingMessage(
                text=self.t(
                    en="📭 No new AI news from configured sources.",
                    ru="📭 Новых AI-новостей по настроенным источникам нет.",
                )
            )

        tz = self._user_tz()
        today_str = datetime.now(tz).strftime("%d.%m.%Y")
        lines = [
            self.t(en=f"📰 AI News Digest — {today_str}\n", ru=f"📰 AI-дайджест за {today_str}\n")
        ]
        buttons: list[list[InlineButton]] = []

        for idx, item in enumerate(selected, start=1):
            icon = "𝕏" if item.kind == "x" else "🌐"
            when = datetime.fromtimestamp(item.published_at, tz=tz).strftime("%d.%m %H:%M")
            lines.append(f"{idx}. {icon} [{when}] {item.source}: {item.title}")
            if len(buttons) < 5 and len(item.url) <= 512 and _validate_feed_url(item.url):
                buttons.append([InlineButton(f"🔗 {idx}. {item.source[:22]}", url=item.url)])

        if cfg.x_api_enabled:
            today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
            used = (
                x_used_today
                if x_used_today is not None
                else self.runtime.storage.get_x_daily_posts_read(today_utc)
            )
            est_cost = used * _X_USD_PER_POST
            lines.append(
                self.t(
                    en=f"\n𝕏 X API v2 today: {used}/{cfg.x_max_posts_per_day} posts (~${est_cost:.3f})",
                    ru=f"\n𝕏 X API v2 сегодня: {used}/{cfg.x_max_posts_per_day} постов (~${est_cost:.3f})",
                )
            )

        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def _run_daily_digest(self, payload: dict[str, Any]) -> None:
        assert self.runtime is not None
        cfg = self.runtime.config.news
        alerts = self.runtime.notifications
        if (not cfg.enabled or not cfg.daily_digest_enabled
                or not alerts.is_notifications_enabled() or alerts.is_quiet_hours()):
            return
        msg = await self.build_news_digest(mode="all", incremental=True)
        pending = self.runtime.storage.get_setting("news_pending")
        if not pending:
            return
        if await alerts.notify(msg.text, category="news", priority=Priority.NORMAL, buttons=msg.buttons):
            for item in json.loads(pending):
                self.runtime.storage.record_news_item(item_id=item["item_id"], source=item["source"],
                                                      title=item["title"], url=item["url"])
            self.runtime.storage.set_setting("news_pending", "")

    async def health_check(self) -> HealthStatus:
        assert self.runtime is not None
        cfg = self.runtime.config.news
        x_count = len(self.effective_x_handles())
        rss_count = len(self.effective_rss_feeds())
        if not cfg.enabled:
            return HealthStatus(
                name=self.name,
                ok=True,
                detail=f"disabled (opt-in; {x_count} X, {rss_count} RSS saved)",
            )
        x_state = (
            f"{x_count} X (API ready)"
            if (self._x_client and self._x_client.is_configured())
            else f"{x_count} X (API off)"
        )
        return HealthStatus(
            name=self.name,
            ok=True,
            detail=f"{rss_count} RSS feeds, {x_state}",
        )
