"""Tests for NewsSkill: RSS/Atom/YouTube parsing and Official X API v2 cache + daily cost cap."""

from __future__ import annotations

import unittest
from typing import Any

from t3_companion.config import CompanionConfig, ConfigError, NewsConfig, NewsFeedEntry
from t3_companion.core.engine import build_engine_from_config
from t3_companion.core.storage import SQLiteStorage
from t3_companion.integrations.news_clients import (
    NewsItem,
    OfficialXAPIClient,
    parse_rss_or_atom,
    parse_x_tweets_response,
)
from t3_companion.skills.news_skill import NewsSkill
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport


class _FakeRSSClient:
    def __init__(self, items: list[NewsItem]) -> None:
        self._items = items

    async def fetch_feed(self, feed: NewsFeedEntry, *, max_items: int = 8) -> list[NewsItem]:
        return [i for i in self._items if i.source == feed.name][:max_items]


class _MockOfficialXClient(OfficialXAPIClient):
    """Subclasses OfficialXAPIClient overriding only HTTP `_get_json` to test real caching & budget logic."""

    def __init__(self, config: NewsConfig, responses: dict[str, dict[str, Any]]) -> None:
        super().__init__(config)
        self._responses = responses
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def is_configured(self) -> bool:
        return self._config.x_api_enabled and bool(self._config.x_handles)

    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        self.calls.append((path, params))
        return self._responses.get(path, {})


class NewsSkillTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_rss_and_atom_youtube_feeds(self) -> None:
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>OpenAI</title>
          <item>
            <title>Introducing &lt;b&gt;New Model&lt;/b&gt;</title>
            <link>https://openai.com/index/new-model</link>
            <guid>guid-1</guid>
            <pubDate>Sat, 26 Dec 2026 12:00:00 GMT</pubDate>
          </item>
        </channel></rss>"""
        rss_items = parse_rss_or_atom(rss_xml, "OpenAI News")
        self.assertEqual(len(rss_items), 1)
        self.assertEqual(rss_items[0].title, "Introducing New Model")
        self.assertEqual(rss_items[0].kind, "rss")

        atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>YouTube Channel</title>
          <entry>
            <id>yt:video:abc123</id>
            <title>AI Coding Update</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=abc123"/>
            <author><name>Creator</name></author>
            <published>2026-12-26T15:30:00Z</published>
          </entry>
        </feed>"""
        atom_items = parse_rss_or_atom(atom_xml, "YouTube")
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0].author, "Creator")
        self.assertEqual(atom_items[0].url, "https://www.youtube.com/watch?v=abc123")

    def test_parse_x_api_v2_response_and_config_validation(self) -> None:
        items = parse_x_tweets_response(
            "@OpenAI",
            {
                "data": [
                    {
                        "id": "1900000001",
                        "text": "New release today https://openai.com",
                        "created_at": "2026-12-26T16:00:00Z",
                    }
                ]
            },
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://x.com/OpenAI/status/1900000001")
        self.assertEqual(items[0].kind, "x")

        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [1]
        cfg.news.x_handles = ["bad handle!"]
        with self.assertRaises(ConfigError):
            cfg.validate()

        cfg.news.x_handles = ["OpenAI"]
        cfg.news.x_max_results_per_user = 2  # below X API min 5
        with self.assertRaises(ConfigError):
            cfg.validate()

    async def test_x_api_user_cache_since_id_and_hard_daily_budget(self) -> None:
        store = SQLiteStorage(":memory:")
        try:
            news_cfg = NewsConfig(
                enabled=True,
                x_api_enabled=True,
                x_handles=["OpenAI", "AnthropicAI"],
                x_exclude_replies=True,
                x_exclude_retweets=True,
                x_max_posts_per_day=6,  # Hard cap: after 5 posts from OpenAI, remaining=1 (<5) -> stops before 2nd handle!
                x_max_results_per_user=5,
            )
            responses: dict[str, dict[str, Any]] = {
                "users/by/username/OpenAI": {"data": {"id": "111"}},
                "users/111/tweets": {
                    "data": [
                        {"id": str(100 + i), "text": f"Announcement {i}", "created_at": "2026-12-26T16:00:00Z"}
                        for i in range(5)
                    ]
                },
                "users/by/username/AnthropicAI": {"data": {"id": "222"}},
                "users/222/tweets": {
                    "data": [{"id": "201", "text": "Should not be fetched today", "created_at": "2026-12-26T16:00:00Z"}]
                },
            }
            client = _MockOfficialXClient(news_cfg, responses)

            # Day 1: fetches OpenAI (5 posts), hits daily cap (remaining=1 < 5), skips AnthropicAI
            posts1, used1 = await client.fetch_latest_posts(store, day_utc="2026-12-26")
            self.assertEqual(len(posts1), 5)
            self.assertEqual(used1, 5)
            called_paths = [p for p, _ in client.calls]
            self.assertIn("users/by/username/OpenAI", called_paths)
            self.assertNotIn("users/by/username/AnthropicAI", called_paths)

            # Verify exclude=replies,retweets was sent
            timeline_params = client.calls[1][1]
            assert timeline_params is not None
            self.assertEqual(timeline_params["exclude"], "replies,retweets")

            # Day 2: OpenAI user_id is cached (NO repeat profile lookup!) and since_id=104 is sent
            client.calls.clear()
            responses["users/111/tweets"] = {"data": []}
            posts2, used2 = await client.fetch_latest_posts(store, day_utc="2026-12-27")
            self.assertEqual(len(posts2), 1)  # AnthropicAI now fetched within fresh day budget
            self.assertEqual(used2, 1)
            called_paths2 = [p for p, _ in client.calls]
            self.assertNotIn("users/by/username/OpenAI", called_paths2)
            openai_params = client.calls[0][1]
            assert openai_params is not None
            self.assertEqual(openai_params["since_id"], "104")
        finally:
            store.close()

    async def test_news_command_and_incremental_dedup(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        cfg.news.enabled = True
        cfg.news.x_api_enabled = True
        cfg.news.x_handles = ["OpenAI"]
        cfg.news.rss_feeds = [NewsFeedEntry(name="OpenAI News", url="https://openai.com/news/rss.xml")]

        rss = _FakeRSSClient(
            [
                NewsItem(
                    item_id="rss:1",
                    source="OpenAI News",
                    author="OpenAI",
                    title="Blog post about reasoning",
                    url="https://openai.com/news/1",
                    published_at=1798300000.0,
                    kind="rss",
                )
            ]
        )
        x_client = _MockOfficialXClient(
            cfg.news,
            {
                "users/by/username/OpenAI": {"data": {"id": "111"}},
                "users/111/tweets": {
                    "data": [
                        {
                            "id": "9001",
                            "text": "Live launch thread",
                            "created_at": "2026-12-26T17:00:00Z",
                        }
                    ]
                },
            },
        )

        engine = build_engine_from_config(cfg, rss_client=rss, x_client=x_client)
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)

            await engine.transport.inject_text("/news", user_id=1001, chat_id=1001)
            msg = engine.bot_client.sent[-1].message.text
            self.assertIn("Blog post about reasoning", msg)
            self.assertIn("Live launch thread", msg)
            self.assertIn("X API v2 сегодня: 1/25", msg)

            # Incremental daily digest deduplicates after first delivery
            skill = engine.registry.get_skill("news")
            assert isinstance(skill, NewsSkill)
            first = await skill.build_news_digest(mode="rss", incremental=True)
            self.assertIn("Blog post about reasoning", first.text)
            self.assertFalse(engine.storage.is_news_item_seen("rss:1"))
            cfg.news.daily_digest_enabled = True
            engine.notifications.set_notifications_enabled(False)
            await skill._run_daily_digest({})
            self.assertFalse(engine.storage.is_news_item_seen("rss:1"))
            engine.notifications.set_notifications_enabled(True)
            await skill._run_daily_digest({})
            self.assertTrue(engine.storage.is_news_item_seen("rss:1"))
            second = await skill.build_news_digest(mode="rss", incremental=True)
            self.assertIn("Новых AI-новостей", second.text)
        finally:
            await engine.stop()
            engine.storage.close()

    async def test_dynamic_subscribe_list_and_unsubscribe_commands(self) -> None:
        cfg = CompanionConfig()
        cfg.app.dry_run = True
        cfg.app.data_dir = ":memory:"
        cfg.telegram.transport = "dry_run"
        cfg.telegram.allowed_user_ids = [1001]
        cfg.news.enabled = False  # Subscriptions must work even before enabling news billing
        cfg.news.x_handles = ["OpenAI"]

        engine = build_engine_from_config(cfg)
        await engine.start()
        try:
            assert isinstance(engine.transport, DryRunTransport)
            assert isinstance(engine.bot_client, DryRunBotClient)

            # /news @elonmusk subscribes dynamically
            await engine.transport.inject_text("/news @elonmusk", user_id=1001, chat_id=1001)
            sub_reply = engine.bot_client.sent[-1].message.text
            self.assertIn("@elonmusk", sub_reply)
            self.assertIn("Подписка добавлена", sub_reply)

            # Invalid handle rejected cleanly
            await engine.transport.inject_text("/news @bad!handle", user_id=1001, chat_id=1001)
            self.assertIn("Некорректный", engine.bot_client.sent[-1].message.text)

            # Add an RSS feed dynamically
            await engine.transport.inject_text(
                "/news add https://example.com/ai.xml AI Blog", user_id=1001, chat_id=1001
            )
            self.assertIn("AI Blog", engine.bot_client.sent[-1].message.text)

            # /subs lists both config and dynamic subscriptions
            await engine.transport.inject_text("/subs", user_id=1001, chat_id=1001)
            subs_text = engine.bot_client.sent[-1].message.text
            self.assertIn("@OpenAI", subs_text)
            self.assertIn("@elonmusk", subs_text)
            self.assertIn("AI Blog", subs_text)

            # /unsub removes even a config-defined handle without touching config.toml
            await engine.transport.inject_text("/unsub @OpenAI", user_id=1001, chat_id=1001)
            self.assertIn("Отписал от 𝕏 @OpenAI", engine.bot_client.sent[-1].message.text)

            # Inline button callback unsubscribes @elonmusk
            await engine.transport.inject_callback(
                "news:unsub_x:elonmusk", user_id=1001, chat_id=1001
            )
            self.assertIn("Отписал от 𝕏 @elonmusk", engine.bot_client.sent[-1].message.text)

            # /unsub removes RSS feed by name
            await engine.transport.inject_text("/unsub AI Blog", user_id=1001, chat_id=1001)
            self.assertIn("Отписал от RSS-фида", engine.bot_client.sent[-1].message.text)

            # /subs now shows empty lists
            await engine.transport.inject_text("/subs", user_id=1001, chat_id=1001)
            final_subs = engine.bot_client.sent[-1].message.text
            self.assertIn("Подписок на авторов X нет", final_subs)
            self.assertIn("RSS-фиды не добавлены", final_subs)
        finally:
            await engine.stop()
            engine.storage.close()


if __name__ == "__main__":
    unittest.main()
