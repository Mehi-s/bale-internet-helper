from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import aiohttp
import feedparser
from bs4 import BeautifulSoup
from ddgs import DDGS
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

GOOGLE_API_URL = "https://www.googleapis.com/customsearch/v1"
BING_RSS_URL = "https://www.bing.com/search"
MAX_BING_BYTES = 2_000_000
EMPTY_RESULTS_MESSAGE = "نتیجه‌ای برای این جستجو پیدا نشد یا موتور جستجو پاسخ معتبری نداد."


class SearchError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    source: str = ""


@dataclass(frozen=True, slots=True)
class SearchResponse:
    engine: str
    label: str
    results: tuple[SearchResult, ...]


def _clean_query(query: str) -> str:
    cleaned = " ".join(query.split())
    if not cleaned:
        raise SearchError("عبارت جستجو خالی است.")
    return cleaned[:300]


def _valid_public_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 2048 or any(ord(ch) < 32 for ch in value):
        return None
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return value


def _unwrap_url(raw: object) -> str | None:
    value = _valid_public_url(raw)
    if value is None:
        return None
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    query = parse_qs(parts.query)
    if host.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        target = query.get("uddg", [])
        if target:
            value = _valid_public_url(unquote(target[0])) or ""
    elif parts.path == "/url" and query.get("q"):
        value = _valid_public_url(query["q"][0]) or ""
    return value or None


def _strip_html(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    return " ".join(text.split())


def _normalize_rows(rows: object, *, limit: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    if not isinstance(rows, list):
        return results
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        url = _unwrap_url(row.get("href") or row.get("url"))
        if not url or url in seen:
            continue
        title = str(row.get("title") or "").strip()
        snippet = str(row.get("body") or row.get("snippet") or row.get("description") or "").strip()
        if not title and not snippet:
            continue
        seen.add(url)
        results.append(
            SearchResult(
                title=title or url,
                url=url,
                snippet=snippet,
                source=str(row.get("source") or "").strip(),
            )
        )
        if len(results) >= limit:
            break
    return results


class SearchService:
    def __init__(
        self,
        *,
        proxy: str | None = None,
        region: str = "ir-fa",
        max_results: int = 8,
        timeout: int = 12,
        google_api_key: str | None = None,
        google_cse_id: str | None = None,
        session_factory: Callable[[], aiohttp.ClientSession] | None = None,
        ddgs_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.proxy = proxy
        self.region = region
        self.max_results = max_results
        self.timeout = timeout
        self.google_api_key = google_api_key
        self.google_cse_id = google_cse_id
        self._session_factory = session_factory
        self._ddgs_factory = ddgs_factory or DDGS

    async def google(self, query: str) -> SearchResponse:
        cleaned = _clean_query(query)
        if self.google_api_key and self.google_cse_id:
            results = await self._google_api(cleaned)
            return SearchResponse("google", "Google", tuple(results))
        return await self._chain(
            cleaned,
            (
                ("google-startpage", "Google (از طریق Startpage)", lambda: self._ddgs(cleaned, "startpage")),
                ("google-yahoo", "Yahoo (جایگزین Google)", lambda: self._ddgs(cleaned, "yahoo")),
                ("google-bing", "Bing (جایگزین Google)", lambda: self._bing_rss(cleaned)),
            ),
        )

    async def duckduckgo(self, query: str) -> SearchResponse:
        cleaned = _clean_query(query)
        return await self._chain(
            cleaned,
            (
                ("duckduckgo", "DuckDuckGo", lambda: self._ddgs(cleaned, "duckduckgo")),
                ("duckduckgo-yahoo", "Yahoo (جایگزین DuckDuckGo)", lambda: self._ddgs(cleaned, "yahoo")),
                ("duckduckgo-bing", "Bing (جایگزین DuckDuckGo)", lambda: self._bing_rss(cleaned)),
            ),
        )

    async def _chain(
        self,
        query: str,
        attempts: Sequence[tuple[str, str, Callable[[], Awaitable[list[SearchResult]]]]],
    ) -> SearchResponse:
        errors: list[SearchError] = []
        for engine, label, fetch in attempts:
            try:
                results = await fetch()
            except SearchError as exc:
                errors.append(exc)
                continue
            if results:
                return SearchResponse(engine, label, tuple(results))
            errors.append(SearchError(EMPTY_RESULTS_MESSAGE))
        empty = next((exc for exc in errors if exc.message == EMPTY_RESULTS_MESSAGE), None)
        if empty is not None:
            raise empty
        if errors:
            raise errors[0]
        raise SearchError("جستجو در موتور جستجو ناموفق بود.", retryable=True)

    async def _bing_rss(self, query: str) -> list[SearchResult]:
        lang = self.region.split("-")[1] if "-" in self.region else "en"
        if not lang.isalpha() or len(lang) > 3:
            lang = "en"
        params = {"format": "rss", "q": query, "setlang": lang}
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            "Accept": "application/rss+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": f"{lang},en;q=0.7",
        }
        if self._session_factory is not None:
            session = self._session_factory()
            own = False
        else:
            session = aiohttp.ClientSession(
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=self.timeout + 5, connect=10, sock_read=self.timeout),
            )
            own = True
        try:
            async with asyncio.timeout(self.timeout + 5):
                async with session.get(
                    BING_RSS_URL,
                    params=params,
                    headers=headers,
                    allow_redirects=True,
                ) as response:
                    if response.status != 200:
                        await response.read()
                        if response.status == 429:
                            raise SearchError(
                                "موتور جستجو موقتاً درخواست‌ها را محدود کرده است؛ کمی بعد دوباره تلاش کنید.",
                                retryable=True,
                            )
                        raise SearchError(
                            "نتیجه‌ای دریافت نشد یا موتور جستجو از این اجراکننده در دسترس نیست.",
                            retryable=True,
                        )
                    body = await response.read()
        except SearchError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            if isinstance(exc, TimeoutError):
                raise SearchError("مهلت جستجو در موتور جستجو به پایان رسید.", retryable=True) from exc
            raise SearchError(
                "نتیجه‌ای دریافت نشد یا موتور جستجو از این اجراکننده در دسترس نیست.", retryable=True
            ) from exc
        finally:
            if own:
                await session.close()
        if len(body) > MAX_BING_BYTES:
            raise SearchError("جستجو در موتور جستجو ناموفق بود.", retryable=True)
        parsed = feedparser.parse(body, resolve_relative_uris=False)
        entries = getattr(parsed, "entries", None)
        if not isinstance(entries, list):
            raise SearchError("جستجو در موتور جستجو ناموفق بود.", retryable=True)
        if not entries and (not parsed.get("version") or getattr(parsed, "bozo", False)):
            raise SearchError("جستجو در موتور جستجو ناموفق بود.", retryable=True)
        rows: list[dict[str, object]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            link = entry.get("link")
            host = ""
            if isinstance(link, str):
                host = (urlsplit(link).hostname or "").lower().removeprefix("www.")
            rows.append(
                {
                    "title": entry.get("title"),
                    "href": link,
                    "body": _strip_html(entry.get("summary") or entry.get("description") or ""),
                    "source": host,
                }
            )
        results = _normalize_rows(rows, limit=self.max_results)
        if not results:
            raise SearchError(EMPTY_RESULTS_MESSAGE)
        return results

    async def _ddgs(self, query: str, backend: str) -> list[SearchResult]:
        def run() -> Any:
            client = self._ddgs_factory(proxy=self.proxy, timeout=self.timeout)
            try:
                return client.text(
                    query,
                    region=self.region,
                    safesearch="moderate",
                    max_results=self.max_results,
                    backend=backend,
                )
            finally:
                close = getattr(client, "close", None)
                if callable(close):
                    close()

        try:
            rows = await asyncio.wait_for(asyncio.to_thread(run), timeout=self.timeout + 8)
        except RatelimitException as exc:
            raise SearchError("موتور جستجو موقتاً درخواست‌ها را محدود کرده است؛ کمی بعد دوباره تلاش کنید.", retryable=True) from exc
        except TimeoutException as exc:
            raise SearchError("مهلت جستجو در موتور جستجو به پایان رسید.", retryable=True) from exc
        except DDGSException as exc:
            raise SearchError(
                "نتیجه‌ای دریافت نشد یا موتور جستجو از این اجراکننده در دسترس نیست.", retryable=True
            ) from exc
        except TimeoutError as exc:
            raise SearchError("مهلت جستجو در موتور جستجو به پایان رسید.", retryable=True) from exc
        except Exception as exc:
            raise SearchError("جستجو در موتور جستجو ناموفق بود.", retryable=True) from exc
        results = _normalize_rows(rows, limit=self.max_results)
        if not results:
            raise SearchError(EMPTY_RESULTS_MESSAGE)
        return results

    async def _google_api(self, query: str) -> list[SearchResult]:
        assert self.google_api_key and self.google_cse_id
        params = {
            "key": self.google_api_key,
            "cx": self.google_cse_id,
            "q": query,
            "num": min(self.max_results, 10),
            "hl": "fa",
            "gl": "ir",
            "safe": "active",
            "fields": "items(title,link,snippet,displayLink)",
        }
        if self._session_factory is not None:
            session = self._session_factory()
            own = False
        else:
            session = aiohttp.ClientSession(
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=self.timeout + 5, connect=10, sock_read=self.timeout),
            )
            own = True
        try:
            async with asyncio.timeout(self.timeout + 5):
                async with session.get(
                    GOOGLE_API_URL,
                    params=params,
                    allow_redirects=False,
                ) as response:
                    if response.status != 200:
                        await response.read()
                        if response.status in {429, 500, 502, 503, 504}:
                            raise SearchError("سرویس جستجوی گوگل موقتاً در دسترس نیست یا سهمیه آن تکمیل شده است.", retryable=True)
                        raise SearchError("کلید یا شناسه موتور جستجوی گوگل نامعتبر است.")
                    payload = await response.json(content_type=None)
        except SearchError:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError, OSError) as exc:
            raise SearchError("ارتباط با سرویس جستجوی گوگل برقرار نشد.", retryable=True) from exc
        finally:
            if own:
                await session.close()
        if not isinstance(payload, dict):
            raise SearchError("پاسخ سرویس جستجوی گوگل نامعتبر بود.", retryable=True)
        rows: list[dict[str, object]] = []
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    rows.append(
                        {
                            "title": item.get("title"),
                            "href": item.get("link"),
                            "body": item.get("snippet"),
                            "source": item.get("displayLink"),
                        }
                    )
        results = _normalize_rows(rows, limit=self.max_results)
        if not results:
            raise SearchError("نتیجه‌ای برای این جستجوی گوگل پیدا نشد.")
        return results
