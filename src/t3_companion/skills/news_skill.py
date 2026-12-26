"""Opt-in AI News skill: official RSS/Atom/YouTube feeds + optional Official X API v2."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from t3_companion.core.skill import BaseSkill, CommandRequest, SkillRuntime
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

# Official X API v2 pay-per-use reference rate ($0.005 / post read)
_X_USD_PER_POST = 0.005


class NewsSkill(BaseSkill):
    """Aggregates AI updates from official RSS/Atom feeds and optional Official X API v2."""

    name = "news"
    description = "Дайджест AI-новостей (официальные RSS/YouTube + опциональный X API v2)"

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
                "Сводка AI-новостей (RSS + опциональный X API v2)",
                PermissionLevel.READ,
                usage="/news [all|rss|x]",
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

    def _user_tz(self) -> ZoneInfo:
        assert self.runtime is not None
        return ZoneInfo(
            self.runtime.storage.get_setting("timezone") or self.runtime.config.app.timezone
        )

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        mode = req.args[0].lower() if req.args else "all"
        if mode not in {"all", "rss", "x"}:
            mode = "all"
        return await self.build_news_digest(mode=mode, incremental=False)

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        return await self.build_news_digest(mode="all", incremental=False)

    async def build_news_digest(
        self, *, mode: str = "all", incremental: bool = False
    ) -> OutgoingMessage:
        assert self.runtime is not None and self._x_client is not None
        cfg = self.runtime.config.news
        if not cfg.enabled:
            return OutgoingMessage(
                text=(
                    "📰 Модуль AI-новостей отключён (`news.enabled = false`).\n"
                    "Включите RSS-фиды и/или официальный X API v2 в config.toml "
                    "(подробнее в docs/setup-telegram-gmail.md)."
                )
            )

        items: list[NewsItem] = []
        x_used_today: int | None = None

        if mode in {"all", "rss"} and cfg.rss_feeds:
            rss_batches = await asyncio.gather(
                *(self._rss.fetch_feed(feed, max_items=5) for feed in cfg.rss_feeds)
            )
            for batch in rss_batches:
                items.extend(batch)

        if mode in {"all", "x"}:
            if self._x_client.is_configured():
                x_items, x_used_today = await self._x_client.fetch_latest_posts(
                    self.runtime.storage
                )
                items.extend(x_items)
            elif mode == "x":
                return OutgoingMessage(
                    text=(
                        "𝕏 Официальный X API v2 не настроен (`news.x_api_enabled = false` "
                        "или не задан `T3_COMPANION_X_BEARER_TOKEN`).\n"
                        "Инструкция по pay-per-use подключению — в docs/setup-telegram-gmail.md."
                    )
                )

        items.sort(key=lambda i: i.published_at, reverse=True)
        if incremental:
            items = [i for i in items if not self.runtime.storage.is_news_item_seen(i.item_id)]

        selected = items[: cfg.max_items_per_digest]
        if incremental:
            for item in selected:
                self.runtime.storage.record_news_item(
                    item_id=item.item_id,
                    source=item.source,
                    title=item.title,
                    url=item.url,
                )

        if not selected:
            return OutgoingMessage(text="📭 Новых AI-новостей по настроенным источникам нет.")

        tz = self._user_tz()
        today_str = datetime.now(tz).strftime("%d.%m.%Y")
        lines = [f"📰 AI-дайджест за {today_str}\n"]
        buttons: list[list[InlineButton]] = []

        for idx, item in enumerate(selected, start=1):
            icon = "𝕏" if item.kind == "x" else "🌐"
            when = datetime.fromtimestamp(item.published_at, tz=tz).strftime("%d.%m %H:%M")
            lines.append(f"{idx}. {icon} [{when}] {item.source}: {item.title}")
            if len(buttons) < 6:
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
                f"\n𝕏 X API v2 сегодня: {used}/{cfg.x_max_posts_per_day} постов (~${est_cost:.3f})"
            )

        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def _run_daily_digest(self, payload: dict[str, Any]) -> None:
        assert self.runtime is not None
        if not self.runtime.config.news.enabled:
            return
        msg = await self.build_news_digest(mode="all", incremental=True)
        if msg.text.startswith("📭"):
            return
        await self.runtime.notifications.notify(
            msg.text, priority=Priority.NORMAL, buttons=msg.buttons
        )

    async def health_check(self) -> HealthStatus:
        assert self.runtime is not None
        cfg = self.runtime.config.news
        if not cfg.enabled:
            return HealthStatus(name=self.name, ok=True, detail="disabled (opt-in)")
        x_state = (
            "X API v2 ready"
            if (self._x_client and self._x_client.is_configured())
            else "X API off"
        )
        return HealthStatus(
            name=self.name,
            ok=True,
            detail=f"{len(cfg.rss_feeds)} RSS feeds, {x_state}",
        )
