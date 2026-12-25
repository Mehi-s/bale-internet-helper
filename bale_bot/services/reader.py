from __future__ import annotations

import codecs
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from bs4 import BeautifulSoup

from ..http import FetchError, fetch_bytes

CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", re.IGNORECASE)
META_CHARSET_RE = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", re.IGNORECASE)
DROP_TAGS = ("script", "style", "noscript", "svg", "canvas", "template", "iframe", "form", "dialog")
BOILERPLATE_TAGS = ("nav", "footer", "aside")
BLOCK_TAGS = (
    "p",
    "div",
    "li",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "section",
    "article",
    "header",
    "main",
    "blockquote",
    "pre",
    "tr",
    "table",
    "figure",
    "figcaption",
)


class ReaderError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class ReaderResult:
    title: str
    text: str
    final_url: str
    content_type: str
    truncated: bool


def _charset(content_type: str, data: bytes) -> str:
    candidates: list[str] = []
    match = CHARSET_RE.search(content_type or "")
    if match:
        candidates.append(match.group(1))
    meta = META_CHARSET_RE.search(data[:4096])
    if meta:
        candidates.append(meta.group(1).decode("ascii", "ignore"))
    for candidate in candidates:
        try:
            return codecs.lookup(candidate).name
        except LookupError:
            continue
    return "utf-8"


def decode_text(data: bytes, content_type: str) -> str:
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", "replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", "replace")
    return data.decode(_charset(content_type, data), "replace")


def _text_from_node(node: object) -> str:
    if hasattr(node, "find_all"):
        for br in node.find_all("br"):
            br.replace_with("\n")
        for block in node.find_all(BLOCK_TAGS):
            block.insert_after("\n")
        raw = node.get_text("")
    else:
        raw = str(node)
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = " ".join(line.split())
        if cleaned:
            lines.append(cleaned)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_article(html: str, *, max_chars: int) -> tuple[str, str, bool]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(DROP_TAGS):
        tag.decompose()
    title = ""
    meta_title = soup.find("meta", attrs={"property": "og:title"})
    if meta_title and isinstance(meta_title.get("content"), str):
        title = meta_title["content"].strip()
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
    container = soup.find("article") or soup.find("main") or soup.body or soup
    if container is None:
        return title, "", False
    for tag in container.find_all(BOILERPLATE_TAGS):
        tag.decompose()
    if not title:
        heading = container.find("h1")
        if heading:
            title = heading.get_text(" ", strip=True)
    text = _text_from_node(container)
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars].rstrip()
    return title or "صفحه بدون عنوان", text, truncated


class ReaderService:
    def __init__(
        self,
        *,
        max_bytes: int = 3_000_000,
        max_chars: int = 60_000,
        timeout: float = 30,
        fetcher: Callable[..., Awaitable[tuple[bytes, str, str]]] | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self.max_chars = max_chars
        self.timeout = timeout
        self._fetcher = fetcher or fetch_bytes

    async def read(self, url: str) -> ReaderResult:
        try:
            data, content_type, final_url = await self._fetcher(url, self.max_bytes, timeout=self.timeout)
        except FetchError as exc:
            raise ReaderError(exc.message, retryable=exc.retryable) from exc
        ctype = (content_type or "").split(";", 1)[0].strip().lower()
        if ctype in {"text/html", "application/xhtml+xml"} or (
            not ctype and data.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html"))
        ):
            decoded = decode_text(data, content_type or "")
            title, text, truncated = extract_article(decoded, max_chars=self.max_chars)
            if not text:
                raise ReaderError("متن قابل خواندنی در این صفحه پیدا نشد.")
            return ReaderResult(title=title, text=text, final_url=final_url, content_type=ctype or "text/html", truncated=truncated)
        if ctype.startswith("text/") and ctype not in {"text/csv", "text/css", "text/javascript"}:
            text = decode_text(data, content_type or "")
            text = "\n".join(line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip())
            truncated = len(text) > self.max_chars
            if truncated:
                text = text[: self.max_chars].rstrip()
            if not text:
                raise ReaderError("صفحه متن قابل خواندنی ندارد.")
            return ReaderResult(title="متن صفحه", text=text, final_url=final_url, content_type=ctype, truncated=truncated)
        raise ReaderError("این نشانی صفحه HTML یا متن ساده نیست و خواندن آن پشتیبانی نمی‌شود.")
