from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import feedparser
from bs4 import BeautifulSoup

from ..http import FetchError, fetch_bytes


class RSSError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class FeedItem:
    title: str
    url: str
    published: str
    summary: str


@dataclass(frozen=True, slots=True)
class FeedResult:
    title: str
    url: str
    items: tuple[FeedItem, ...]


def _plain(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    text = " ".join(text.split())
    return text[:limit]


def _safe_link(value: object) -> str:
    if not isinstance(value, str):
        return ""
    link = value.strip()
    if not link or len(link) > 2048 or any(ord(ch) < 32 for ch in link):
        return ""
    parts = urlsplit(link)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return link


class RSSService:
    def __init__(
        self,
        *,
        max_entries: int = 20,
        max_bytes: int = 2_000_000,
        timeout: float = 30,
        fetcher: Callable[..., Awaitable[tuple[bytes, str, str]]] | None = None,
    ) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.timeout = timeout
        self._fetcher = fetcher or fetch_bytes

    async def fetch(self, url: str, limit: int | None = None) -> FeedResult:
        count = self.max_entries if limit is None else max(1, min(limit, self.max_entries))
        try:
            data, _, final_url = await self._fetcher(url, self.max_bytes, timeout=self.timeout)
        except FetchError as exc:
            raise RSSError(exc.message, retryable=exc.retryable) from exc
        parsed = feedparser.parse(data, resolve_relative_uris=False)
        entries = parsed.get("entries")
        if not isinstance(entries, list) or not entries:
            raise RSSError("خوراک RSS معتبر یا آیتم قابل نمایشی در این نشانی پیدا نشد.")
        feed = parsed.get("feed") if isinstance(parsed.get("feed"), dict) else {}
        feed_title = _plain(feed.get("title"), 200) or urlsplit(final_url).hostname or "خوراک RSS"
        items: list[FeedItem] = []
        for entry in entries[:count]:
            if not isinstance(entry, dict):
                continue
            title = _plain(entry.get("title"), 300) or "بدون عنوان"
            link = _safe_link(entry.get("link"))
            published = entry.get("published") or entry.get("updated") or ""
            published_clean = re.sub(r"\s+", " ", str(published)).strip()[:80] if published else ""
            summary = _plain(entry.get("summary") or entry.get("description"), 350)
            items.append(FeedItem(title=title, url=link, published=published_clean, summary=summary))
        if not items:
            raise RSSError("آیتم قابل نمایشی در خوراک RSS پیدا نشد.")
        return FeedResult(title=feed_title, url=final_url, items=tuple(items))
