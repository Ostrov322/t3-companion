"""Official news integrations: RSS/Atom/YouTube feeds and Official X API v2 (pay-per-use)."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import html
import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from t3_companion.config import NewsConfig, NewsFeedEntry
from t3_companion.core.storage import SQLiteStorage
from t3_companion.logging_setup import GLOBAL_REDACTOR

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(slots=True, frozen=True)
class NewsItem:
    """Normalized news entry from either an RSS/Atom feed or the Official X API v2."""

    item_id: str
    source: str
    author: str
    title: str
    url: str
    published_at: float
    kind: Literal["rss", "x"]


class RSSClientProtocol(Protocol):
    """Protocol for fetching RSS/Atom/YouTube feeds."""

    async def fetch_feed(self, feed: NewsFeedEntry, *, max_items: int = 8) -> list[NewsItem]: ...


class XAPIClientProtocol(Protocol):
    """Protocol for Official X API v2 read-only timeline client."""

    def is_configured(self) -> bool: ...

    async def fetch_latest_posts(
        self,
        storage: SQLiteStorage,
        *,
        handles: list[str] | None = None,
        day_utc: str | None = None,
    ) -> tuple[list[NewsItem], int]: ...


def _parse_datetime(raw: str) -> float:
    text = raw.strip()
    if not text:
        return time.time()
    # Try RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except Exception:
        pass
    # Try ISO 8601 (Atom / X API created_at)
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except Exception:
        return time.time()


def _clean_text(raw: str, max_len: int = 240) -> str:
    stripped = _HTML_TAG_RE.sub(" ", html.unescape(raw or ""))
    collapsed = " ".join(stripped.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 1].rstrip() + "…"
    return collapsed


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_rss_or_atom(xml_text: str, source_name: str, *, max_items: int = 8) -> list[NewsItem]:
    """Parse RSS 2.0, Atom, or YouTube Atom XML into normalized NewsItem records."""
    root = ET.fromstring(xml_text)
    root_tag = _local_tag(root.tag)
    items: list[NewsItem] = []

    if root_tag == "rss":
        channel = next((c for c in root if _local_tag(c.tag) == "channel"), None)
        if channel is None:
            return []
        for elem in channel:
            if _local_tag(elem.tag) != "item":
                continue
            title = ""
            link = ""
            guid = ""
            pub = ""
            author = source_name
            for child in elem:
                ctag = _local_tag(child.tag)
                val = (child.text or "").strip()
                if ctag == "title":
                    title = val
                elif ctag == "link":
                    link = val
                elif ctag == "guid":
                    guid = val
                elif ctag in {"pubdate", "date"}:
                    pub = val
                elif ctag in {"author", "creator"} and val:
                    author = val
            if not title or not link.startswith(("http://", "https://")):
                continue
            item_key = guid or link
            item_id = f"rss:{hashlib.sha256(item_key.encode('utf-8')).hexdigest()[:16]}"
            items.append(
                NewsItem(
                    item_id=item_id,
                    source=source_name,
                    author=_clean_text(author, 40),
                    title=_clean_text(title, 200),
                    url=link,
                    published_at=_parse_datetime(pub),
                    kind="rss",
                )
            )
            if len(items) >= max_items:
                break
        return items

    if root_tag == "feed":
        for elem in root:
            if _local_tag(elem.tag) != "entry":
                continue
            title = ""
            link = ""
            entry_id = ""
            pub = ""
            author = source_name
            for child in elem:
                ctag = _local_tag(child.tag)
                val = (child.text or "").strip()
                if ctag == "title":
                    title = val
                elif ctag == "id":
                    entry_id = val
                elif ctag in {"published", "updated"} and not pub:
                    pub = val
                elif ctag == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href.startswith(("http://", "https://")) and (not link or rel == "alternate"):
                        link = href
                elif ctag == "author":
                    for sub in child:
                        if _local_tag(sub.tag) == "name" and (sub.text or "").strip():
                            author = (sub.text or "").strip()
            if not title or not link.startswith(("http://", "https://")):
                continue
            item_key = entry_id or link
            item_id = f"atom:{hashlib.sha256(item_key.encode('utf-8')).hexdigest()[:16]}"
            items.append(
                NewsItem(
                    item_id=item_id,
                    source=source_name,
                    author=_clean_text(author, 40),
                    title=_clean_text(title, 200),
                    url=link,
                    published_at=_parse_datetime(pub),
                    kind="rss",
                )
            )
            if len(items) >= max_items:
                break
        return items

    return []


class StdlibRSSClient:
    """Zero-dependency HTTPS RSS/Atom/YouTube feed fetcher."""

    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self._timeout = timeout_seconds
        self._ssl_ctx = ssl.create_default_context()

    def _fetch_sync(self, feed: NewsFeedEntry, max_items: int) -> list[NewsItem]:
        req = urllib.request.Request(
            feed.url,
            headers={
                "User-Agent": "t3-companion/0.1 (+https://github.com/t3-companion; RSS reader)",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
            raw = resp.read(1024 * 1024).decode("utf-8", errors="replace")
        return parse_rss_or_atom(raw, feed.name, max_items=max_items)

    async def fetch_feed(self, feed: NewsFeedEntry, *, max_items: int = 8) -> list[NewsItem]:
        try:
            return await asyncio.to_thread(self._fetch_sync, feed, max_items)
        except Exception as exc:
            logger.warning("Failed to fetch RSS feed '%s': %s", feed.name, exc)
            return []


def parse_x_tweets_response(handle: str, payload: dict[str, Any]) -> list[NewsItem]:
    """Parse Official X API v2 `GET /2/users/:id/tweets` JSON response."""
    clean_handle = handle.lstrip("@").strip()
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    items: list[NewsItem] = []
    for tweet in data:
        if not isinstance(tweet, dict):
            continue
        tid = str(tweet.get("id") or "").strip()
        text = str(tweet.get("text") or "").strip()
        if not tid or not text:
            continue
        created = str(tweet.get("created_at") or "")
        items.append(
            NewsItem(
                item_id=f"x:{tid}",
                source=f"@{clean_handle}",
                author=f"@{clean_handle}",
                title=_clean_text(text, 220),
                url=f"https://x.com/{clean_handle}/status/{tid}",
                published_at=_parse_datetime(created),
                kind="x",
            )
        )
    return items


class OfficialXAPIClient:
    """Official X API v2 pay-per-use read-only client with strict daily post-read cap.

    Cost controls:
    - Caches username -> user_id permanently in SQLite (avoids repeat $0.010 profile lookups).
    - Persists `since_id` per handle so only new posts are fetched.
    - Excludes replies & retweets by default (`exclude=replies,retweets`).
    - Enforces `news.x_max_posts_per_day` in SQLite before every timeline call.
    """

    def __init__(self, config: NewsConfig, *, timeout_seconds: float = 15.0) -> None:
        self._config = config
        self._timeout = timeout_seconds
        self._ssl_ctx = ssl.create_default_context()

    def is_configured(self) -> bool:
        return self._config.x_api_enabled and bool(self._config.get_x_bearer_token())

    def _api_get_sync(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        token = self._config.get_x_bearer_token()
        url = f"{self._config.x_api_base_url.rstrip('/')}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "t3-companion/0.1 (official X API v2 client)",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
                return dict(json.loads(resp.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                GLOBAL_REDACTOR.redact(f"X API HTTP {exc.code}: {exc.reason}")
            ) from None
        except urllib.error.URLError:
            raise RuntimeError("Network request failed") from None

    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(self._api_get_sync, path, params)

    async def fetch_latest_posts(
        self,
        storage: SQLiteStorage,
        *,
        handles: list[str] | None = None,
        day_utc: str | None = None,
    ) -> tuple[list[NewsItem], int]:
        """Fetch latest posts for configured handles up to the strict daily budget.

        Returns `(items, total_posts_read_today)`.
        """
        today = day_utc or datetime.now(UTC).strftime("%Y-%m-%d")
        used_today = storage.get_x_daily_posts_read(today)
        budget = self._config.x_max_posts_per_day
        target_handles = handles if handles is not None else self._config.x_handles
        if not self.is_configured() or not target_handles or used_today >= budget:
            return [], used_today

        collected: list[NewsItem] = []
        excludes: list[str] = []
        if self._config.x_exclude_replies:
            excludes.append("replies")
        if self._config.x_exclude_retweets:
            excludes.append("retweets")

        for raw_handle in target_handles:
            remaining = budget - used_today
            if remaining < 5:
                # X API v2 enforces max_results >= 5; stop cleanly to respect daily cost ceiling
                break
            handle = raw_handle.lstrip("@").strip()
            cached = storage.get_x_user_cache(handle)
            user_id = cached["user_id"] if cached else None
            since_id = cached["last_tweet_id"] if cached else None

            if not user_id:
                try:
                    user_resp = await self._get_json(f"users/by/username/{handle}")
                    user_id = str((user_resp.get("data") or {}).get("id") or "")
                except Exception as exc:
                    logger.warning("X API username lookup failed for @%s: %s", handle, exc)
                    continue
                if not user_id:
                    continue
                storage.save_x_user_cache(handle=handle, user_id=user_id, last_tweet_id=None)

            max_res = max(5, min(self._config.x_max_results_per_user, remaining))
            params: dict[str, str] = {
                "max_results": str(max_res),
                "tweet.fields": "created_at",
            }
            if excludes:
                params["exclude"] = ",".join(excludes)
            if since_id:
                params["since_id"] = since_id

            try:
                resp = await self._get_json(f"users/{user_id}/tweets", params)
            except Exception as exc:
                logger.warning("X API timeline fetch failed for @%s: %s", handle, exc)
                continue

            posts = parse_x_tweets_response(handle, resp)
            if posts:
                # X API bills per returned post resource
                used_today = storage.increment_x_daily_posts_read(today, len(posts))
                newest_id = max(
                    (p.item_id.removeprefix("x:") for p in posts),
                    key=lambda s: int(s) if s.isdigit() else 0,
                )
                storage.save_x_user_cache(
                    handle=handle, user_id=user_id, last_tweet_id=newest_id
                )
                collected.extend(posts)

        collected.sort(key=lambda i: i.published_at, reverse=True)
        return collected, used_today
