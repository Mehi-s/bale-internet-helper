from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from ..http import FetchError, fetch_bytes

WIKI_API = "https://fa.wikipedia.org/w/api.php"


class WikiError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class WikiResult:
    title: str
    extract: str
    url: str
    truncated: bool


def _clean_extract(text: str) -> str:
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if not stripped:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if stripped.startswith("==") and stripped.endswith("=="):
            heading = stripped.strip("= ").strip()
            if heading == "جستارهای وابسته" or heading == "پیوند به بیرون":
                break
            if heading:
                lines.append(f"\n{heading}:")
            continue
        lines.append(stripped)
    cleaned = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", cleaned)


class WikiService:
    def __init__(
        self,
        *,
        max_chars: int = 8000,
        timeout: float = 25,
        fetcher: Callable[..., Awaitable[tuple[bytes, str, str]]] | None = None,
    ) -> None:
        self.max_chars = max_chars
        self.timeout = timeout
        self._fetcher = fetcher or fetch_bytes

    async def lookup(self, query: str) -> WikiResult:
        cleaned = " ".join(query.split())
        if not cleaned:
            raise WikiError("عبارت جستجو خالی است.")
        cleaned = cleaned[:200]
        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": cleaned,
            "gsrnamespace": "0",
            "gsrlimit": "1",
            "prop": "extracts|info",
            "inprop": "url",
            "explaintext": "1",
            "exlimit": "1",
            "redirects": "1",
            "format": "json",
            "formatversion": "2",
            "utf8": "1",
        }
        url = f"{WIKI_API}?{urlencode(params)}"
        try:
            data, _, _ = await self._fetcher(url, 2_000_000, timeout=self.timeout)
        except FetchError as exc:
            raise WikiError(exc.message, retryable=exc.retryable) from exc
        try:
            payload = json.loads(data.decode("utf-8", "replace"))
        except ValueError as exc:
            raise WikiError("پاسخ ویکی‌پدیا قابل خواندن نبود.", retryable=True) from exc
        pages = payload.get("query", {}).get("pages") if isinstance(payload, dict) else None
        if not isinstance(pages, list) or not pages:
            raise WikiError("مقاله‌ای در ویکی‌پدیای فارسی برای این عبارت پیدا نشد.")
        page = pages[0] if isinstance(pages[0], dict) else {}
        title = str(page.get("title") or "").strip()
        extract_raw = page.get("extract")
        if not title or page.get("missing") is True or not isinstance(extract_raw, str) or not extract_raw.strip():
            raise WikiError("مقاله‌ای در ویکی‌پدیای فارسی برای این عبارت پیدا نشد.")
        extract = _clean_extract(extract_raw)
        truncated = len(extract) > self.max_chars
        if truncated:
            extract = extract[: self.max_chars].rstrip()
        full_url = page.get("fullurl")
        if not isinstance(full_url, str) or not full_url.startswith("https://fa.wikipedia.org/"):
            full_url = f"https://fa.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe='')}"
        return WikiResult(title=title, extract=extract, url=full_url, truncated=truncated)
