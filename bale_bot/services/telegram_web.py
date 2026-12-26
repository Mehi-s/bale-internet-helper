from __future__ import annotations

import asyncio
import contextlib
import html as html_lib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..http import FetchError, download_public, fetch_bytes
from .telegram import (
    ChannelFeed,
    ChannelMedia,
    ChannelMessage,
    TelegramError,
    parse_channel_url,
)

log = logging.getLogger(__name__)

MAX_PAGES = 12
MAX_PAGE_BYTES = 4_000_000
PAGE_TIMEOUT = 30
TOTAL_PAGE_TIMEOUT = 180
UNSUPPORTED_MEDIA_SELECTOR = ", ".join(
    (
        ".tgme_widget_message_document_wrap",
        ".tgme_widget_message_voice",
        ".tgme_widget_message_location_wrap",
        ".tgme_widget_message_poll",
        ".tgme_widget_message_contact_wrap",
        ".tgme_widget_message_invoice",
        ".tgme_widget_message_game",
    )
)
TELEGRAM_MEDIA_SUFFIXES = (".telesco.pe", ".telegram-cdn.org", ".cdn-telegram.org")
TELEGRAM_PAGE_HOSTS = {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}


@dataclass(frozen=True, slots=True)
class _WebMedia:
    kind: str
    url: str
    filename: str
    ext: str


@dataclass(slots=True)
class _WebPost:
    message_id: int
    date: str
    text: str
    media: list[_WebMedia] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _ParsedPage:
    title: str
    has_channel_info: bool
    counter_types: set[str]
    posts: list[_WebPost]
    more_before: int | None


def _format_date(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _clean_text(node: Any) -> str:
    if node is None:
        return ""
    for br in node.find_all("br"):
        br.replace_with("\n")
    raw = node.get_text("", strip=False)
    lines = [line.strip() for line in raw.splitlines()]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _style_url(style: str | None) -> str | None:
    match = re.search(
        r"background-image\s*:\s*url\(\s*(['\"]?)(.*?)\1\s*\)",
        style or "",
        re.IGNORECASE | re.DOTALL,
    )
    return html_lib.unescape(match.group(2)).strip() if match else None


def _media_url(raw: str | None) -> str | None:
    if not raw:
        return None
    value = html_lib.unescape(raw.strip())
    if value.startswith("//"):
        value = f"https:{value}"
    absolute = urljoin("https://t.me/", value)
    parts = urlsplit(absolute)
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not any(host.endswith(suffix) for suffix in TELEGRAM_MEDIA_SUFFIXES):
        return None
    return absolute


def _parse_page(html: str, username: str) -> _ParsedPage:
    soup = BeautifulSoup(html, "lxml")
    info = soup.select_one(".tgme_channel_info")
    title_node = soup.select_one(".tgme_channel_info_header_title span")
    if title_node is None:
        title_node = soup.select_one(".tgme_channel_info_header_title")
    title = _clean_text(title_node)
    counter_types = {
        _clean_text(node).lower()
        for node in soup.select(".tgme_channel_info_counter .counter_type")
        if _clean_text(node)
    }
    more_before: int | None = None
    more = soup.select_one(".tme_messages_more")
    if more is not None:
        raw_before = str(more.get("data-before") or "").strip()
        if not raw_before:
            href = str(more.get("href") or "")
            match = re.search(r"[?&]before=(\d+)", href)
            raw_before = match.group(1) if match else ""
        if raw_before.isdigit() and int(raw_before) > 0:
            more_before = int(raw_before)

    posts: list[_WebPost] = []
    for node in soup.select("div.tgme_widget_message"):
        if node.find_parent("div", class_="tgme_widget_message") is not None:
            continue
        classes = node.get("class") or []
        if "service_message" in classes:
            continue
        data_post = str(node.get("data-post") or "")
        if "/" not in data_post:
            continue
        post_channel, raw_id = data_post.rsplit("/", 1)
        if post_channel.lower() != username.lower() or not raw_id.isdigit():
            continue
        message_id = int(raw_id)
        time_node = node.select_one("time")
        date = _format_date(str(time_node.get("datetime") or "") if time_node is not None else None)
        text = _clean_text(node.select_one(".tgme_widget_message_text"))
        notes: list[str] = []
        media: list[_WebMedia] = []

        photo_urls: list[str] = []
        for wrap in node.select(".tgme_widget_message_photo_wrap"):
            url = _media_url(_style_url(str(wrap.get("style") or "")))
            if url is not None:
                photo_urls.append(url)

        video_urls: list[str] = []
        for video in node.select("video"):
            raw_src = video.get("src")
            if not raw_src:
                source = video.select_one("source")
                raw_src = source.get("src") if source is not None else None
            url = _media_url(str(raw_src) if raw_src else None)
            if url is not None and url not in video_urls:
                video_urls.append(url)

        total_photos = len(photo_urls)
        total_videos = len(video_urls)
        for index, url in enumerate(photo_urls, start=1):
            name = f"photo-{message_id}.jpg" if total_photos == 1 and not total_videos else f"photo-{message_id}-{index}.jpg"
            media.append(_WebMedia(kind="photo", url=url, filename=name, ext=".jpg"))
        for index, url in enumerate(video_urls, start=1):
            name = f"video-{message_id}.mp4" if total_videos == 1 and not total_photos else f"video-{message_id}-{index}.mp4"
            media.append(_WebMedia(kind="video", url=url, filename=name, ext=".mp4"))

        if not video_urls and node.select_one(".tgme_widget_message_video_player") is not None:
            notes.append("ویدیوی این پیام در پیش‌نمایش وب تلگرام در دسترس نیست.")
        unsupported = node.select_one(UNSUPPORTED_MEDIA_SELECTOR) is not None
        if not video_urls and node.select_one(".tgme_widget_message_sticker") is not None:
            unsupported = True
        if unsupported:
            notes.append("پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد.")
        if not text and not media and not notes:
            notes.append("پیام بدون متن یا پیوست قابل نمایش است.")
        posts.append(_WebPost(message_id=message_id, date=date, text=text, media=media, notes=notes))

    return _ParsedPage(
        title=title,
        has_channel_info=info is not None,
        counter_types=counter_types,
        posts=posts,
        more_before=more_before,
    )


def _validate_final_url(final_url: str, username: str) -> None:
    parts = urlsplit(final_url)
    host = (parts.hostname or "").lower().rstrip(".")
    expected_path = f"/s/{username}".lower()
    if (
        host not in TELEGRAM_PAGE_HOSTS
        or parts.scheme.lower() != "https"
        or parts.path.rstrip("/").lower() != expected_path
    ):
        raise TelegramError("کانال عمومی پیدا نشد یا نمایش عمومی آن در دسترس نیست.")


def _page_error(exc: FetchError) -> TelegramError:
    if exc.code in {404, 410}:
        return TelegramError("کانال عمومی پیدا نشد یا نمایش عمومی آن در دسترس نیست.")
    return TelegramError("دریافت پیش‌نمایش کانال از تلگرام ناموفق بود.", retryable=exc.retryable)


class TelegramWebService:
    """Reads public channel previews from t.me/s/ without any Telegram account or API credentials."""

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        max_messages: int = 50,
        max_media: int = 20,
        max_file_bytes: int = 200_000_000,
        max_batch_bytes: int = 300_000_000,
        download_timeout: float = 300,
    ) -> None:
        self.proxy = (proxy_url or "").strip() or None
        self.max_messages = max_messages
        self.max_media = max_media
        self.max_file_bytes = max_file_bytes
        self.max_batch_bytes = max_batch_bytes
        self.download_timeout = download_timeout
        self._proxy_error: str | None = None
        if self.proxy is not None:
            scheme = urlsplit(self.proxy).scheme.lower()
            if scheme not in {"http", "https"}:
                self._proxy_error = (
                    "دریافت وب تلگرام فقط با پروکسی http یا https کار می‌کند؛ TELEGRAM_PROXY را اصلاح کنید."
                )

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_channel(
        self,
        url: str,
        count: int,
        directory: Path,
        *,
        progress: Callable[[str], Any] | None = None,
    ) -> ChannelFeed:
        canonical = parse_channel_url(url)
        username = canonical.rsplit("/", 1)[-1]
        if not 1 <= count <= self.max_messages:
            raise TelegramError(f"تعداد پیام‌ها باید بین 1 تا {self.max_messages} باشد.")
        if self._proxy_error is not None:
            raise TelegramError(self._proxy_error)
        directory.mkdir(parents=True, exist_ok=True)

        selected: list[_WebPost] = []
        seen: set[int] = set()
        seen_before: set[int] = set()
        before: int | None = None
        title = ""
        try:
            async with asyncio.timeout(TOTAL_PAGE_TIMEOUT):
                for page_index in range(MAX_PAGES):
                    page_url = f"https://t.me/s/{username}" + (f"?before={before}" if before else "")
                    try:
                        page_bytes, _content_type, final_url = await fetch_bytes(
                            page_url, MAX_PAGE_BYTES, timeout=PAGE_TIMEOUT, proxy=self.proxy
                        )
                    except FetchError as exc:
                        raise _page_error(exc) from exc
                    if page_index == 0:
                        _validate_final_url(final_url, username)
                    page = _parse_page(page_bytes.decode("utf-8", errors="replace"), username)
                    if page_index == 0:
                        if not page.has_channel_info:
                            raise TelegramError("کانال عمومی پیدا نشد یا نمایش عمومی آن در دسترس نیست.")
                        if "members" in page.counter_types and "subscribers" not in page.counter_types:
                            raise TelegramError(
                                "این نشانی متعلق به کانال عمومی نیست؛ گروه‌ها و حساب‌های شخصی پشتیبانی نمی‌شوند."
                            )
                        title = page.title or username
                    added = 0
                    for post in sorted(page.posts, key=lambda item: item.message_id, reverse=True):
                        if post.message_id in seen:
                            continue
                        seen.add(post.message_id)
                        selected.append(post)
                        added += 1
                        if len(selected) >= count:
                            break
                    if len(selected) >= count:
                        break
                    if page.more_before is None or page.more_before in seen_before or page.more_before == before:
                        break
                    if page_index > 0 and added == 0:
                        break
                    seen_before.add(page.more_before)
                    before = page.more_before
        except TimeoutError as exc:
            raise TelegramError(
                "مهلت دریافت پیام‌های کانال از تلگرام به پایان رسید.", retryable=True
            ) from exc

        if not selected:
            raise TelegramError("پیام قابل نمایشی در این کانال پیدا نشد.")
        media_candidates = sum(len(post.media) for post in selected)
        if media_candidates > self.max_media:
            raise TelegramError(
                f"تعداد رسانه‌های این {len(selected)} پیام ({media_candidates}) از سقف {self.max_media} بیشتر است؛ تعداد کمتری درخواست کنید."
            )

        delivered: list[ChannelMessage] = []
        downloaded: list[Path] = []
        total_bytes = 0
        try:
            for post in sorted(selected, key=lambda item: item.message_id):
                media_items: list[ChannelMedia] = []
                for index, item in enumerate(post.media):
                    if progress is not None:
                        with contextlib.suppress(Exception):
                            result = progress(f"دریافت رسانه پیام {post.message_id} از تلگرام…")
                            if asyncio.iscoroutine(result):
                                await result
                    remaining_room = self.max_batch_bytes - total_bytes
                    if remaining_room <= 0:
                        raise TelegramError(
                            "حجم کل رسانه‌های درخواستی از سقف مجاز بیشتر است؛ تعداد پیام کمتری درخواست کنید."
                        )
                    allowed = min(self.max_file_bytes, remaining_room)
                    fallback = f"tg-{post.message_id}-{index:02d}{item.ext}"
                    try:
                        result_file = await download_public(
                            item.url,
                            directory,
                            max_bytes=allowed,
                            timeout=self.download_timeout,
                            fallback_name=fallback,
                            proxy=self.proxy,
                        )
                    except FetchError as exc:
                        if "حجم" in exc.message:
                            raise TelegramError("حجم یکی از فایل‌های کانال از سقف مجاز بیشتر است.") from exc
                        raise TelegramError(
                            "دانلود رسانه از تلگرام ناموفق بود.", retryable=exc.retryable
                        ) from exc
                    total_bytes += result_file.size
                    downloaded.append(result_file.path)
                    media_items.append(
                        ChannelMedia(
                            path=result_file.path,
                            filename=item.filename,
                            kind=item.kind,
                            size=result_file.size,
                        )
                    )
                delivered.append(
                    ChannelMessage(
                        message_id=post.message_id,
                        date=post.date,
                        text=post.text,
                        media=media_items,
                        notes=list(post.notes),
                    )
                )
        except BaseException:
            for path in downloaded:
                with contextlib.suppress(OSError):
                    path.unlink()
            raise
        return ChannelFeed(username=username, title=title, url=canonical, messages=tuple(delivered))
