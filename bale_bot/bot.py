from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlsplit

from .api import BaleAPI, BaleError
from .config import ALLOWED_QUALITIES, Config
from .delivery import Delivery, format_size, safe_text, safe_url
from .http import safe_filename
from .jobs import JobManager, Services, parse_count
from .menu import (
    BTN_CANCEL_JOB,
    BTN_DOWNLOAD,
    BTN_GITHUB,
    BTN_QUEUE,
    BTN_READ,
    BTN_RSS,
    BTN_SETTINGS,
    BTN_STATUS,
    BTN_TG,
    BTN_WEB_DDG,
    BTN_WEB_GOOGLE,
    BTN_WIKI,
    BTN_YT_AUDIO,
    BTN_YT_SEARCH,
    BTN_YT_VIDEO,
    MAIN_MENU_ROWS,
    MENU_HELP,
    MENU_HOME,
    menu_keyboard,
    reply_keyboard,
    session_keyboard,
)
from .services.github import (
    GitHubError,
    GitHubService,
    Release,
    RepoRef,
    parse_repo_ref,
    split_full_name,
    validate_asset_url,
)
from .services.reader import ReaderService
from .services.rss import RSSService
from .services.search import SearchService
from .services.telegram import (
    TelegramAuthError,
    TelegramError,
    TelegramService,
    parse_channel_count,
    parse_channel_url,
)
from .services.telegram_web import TelegramWebService
from .services.wiki import WikiService
from .services.youtube import YouTubeError, YouTubeService, normalize_video_url, parse_quality
from .state import QueueError, State

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_FATAL = 3
EXIT_TRANSIENT = 4

HOME_TEXT = "منوی اصلی فعال است. یکی از دکمه‌های منوی پایین را انتخاب کنید."

HELP_TEXT = """راهنمای ربات دریافت محتوا

همه امکانات از دکمه‌های منوی پایین انجام می‌شوند؛ نیازی به نوشتن دستور نیست.

دکمه‌های منو:
• جستجوی یوتیوب — عبارت را بفرستید تا ویدیوها و دکمه‌های دانلود ویدیو یا صدا را ببینید
• دانلود ویدیوی یوتیوب — لینک ویدیو و در صورت تمایل کیفیت را بفرستید؛ کیفیت پیش‌فرض 480
• دانلود صدای یوتیوب — لینک ویدیو را بفرستید تا صدا به صورت MP3 دریافت شود
• کانال تلگرام — لینک کانال عمومی و در صورت تمایل تعداد پیام‌ها؛ پیش‌فرض 10 و حداکثر 50
• جستجوی وب (گوگل) و جستجوی وب (DuckDuckGo) — عبارت جستجو را بفرستید
• گیت‌هاب — عبارت جستجو، owner/repo یا لینک github.com را بفرستید؛ جستجوی مخزن، دانلود کد ZIP و دانلود فایل‌های انتشار
• دانلود فایل — لینک مستقیم فایل را بفرستید
• خواندن صفحه وب — لینک صفحه را بفرستید تا متن و فایل متنی دریافت کنید
• ویکی‌پدیا — عبارت را بفرستید تا خلاصه مقاله دریافت کنید
• خوراک RSS — لینک خوراک و در صورت تمایل تعداد تیترها را بفرستید
• وضعیت درخواست‌ها، صف درخواست‌ها و لغو درخواست
• تنظیمات — انتخاب کیفیت پیش‌فرض ویدیوی یوتیوب
• منوی اصلی — بازگشت به همین منو
• راهنما — نمایش همین راهنما

نکته‌ها:
• کیفیت‌های مجاز ویدیو: 144، 240، 360، 480، 720، 1080 و best
• حداکثر حجم هر فایل ورودی 200 مگابایت است.
• فایل‌های بزرگ‌تر از حد ارسال بله، به صورت ZIP و چند بخش ارسال می‌شوند.
• کانال تلگرام باید عمومی باشد و پیش‌نمایش وب آن فعال باشد؛ در حالت پیش‌نمایش وب، ویدیوهای حجیم یا پیوست‌های غیرعکس و غیرویدیو ممکن است در دسترس نباشند.
• دانلود پلی‌لیست، پخش زنده و محتوای کانال خصوصی پشتیبانی نمی‌شود.
• جستجوی گوگل بدون کلید رسمی از Startpage و در صورت خطا از Yahoo یا Bing انجام می‌شود و نام موتور واقعی در پاسخ نوشته می‌شود.
• جستجوی داک‌داک‌گو در صورت خطا از Yahoo یا Bing استفاده می‌کند.
• اگر یوتیوب دانلود مستقیم را روی اجراکننده محدود کند، ربات از مسیر جایگزین (Invidious) استفاده می‌کند؛ در این حالت کیفیت و سرعت ممکن است متفاوت باشد.
• ربات روی GitHub Actions اجرا می‌شود؛ ممکن است بین بخش‌ها کمی تأخیر باشد و در قطعی کامل اینترنت کار نکند.
• این سرویس تضمینی نیست و ممکن است برخی سرویس‌ها موقتاً در دسترس نباشند.

برای دیدن شناسه کاربری خود، دستور /id را بفرستید."""

KIND_LABELS = {
    "yt_search": "جستجوی یوتیوب",
    "youtube": "دانلود یوتیوب",
    "tg": "پیام‌های کانال تلگرام",
    "download": "دانلود فایل از لینک",
    "read": "خواندن صفحه وب",
    "wiki": "ویکی‌پدیا",
    "rss": "خوراک RSS",
    "search": "جستجوی وب",
    "gh_zip": "دانلود کد گیت‌هاب",
    "gh_asset": "دانلود فایل انتشار گیت‌هاب",
}

STATUS_LABELS = {
    "queued": "در انتظار",
    "running": "در حال اجرا",
    "done": "انجام شد",
    "failed": "ناموفق",
    "cancelled": "لغو شد",
}

INPUT_PROMPTS = {
    "yt_search": "عبارت جستجو در یوتیوب را بفرستید.",
    "yt_video": (
        "لینک ویدیوی یوتیوب را به همراه کیفیت دلخواه بفرستید.\n"
        "مثال: https://www.youtube.com/watch?v=example 720\n"
        "اگر کیفیتی ننویسید، کیفیت پیش‌فرض تنظیمات استفاده می‌شود."
    ),
    "yt_audio": (
        "لینک ویدیوی یوتیوب را بفرستید تا صدا به صورت MP3 دریافت شود.\n"
        "مثال: https://youtu.be/example"
    ),
    "search_google": "عبارت جستجو را برای گوگل بفرستید.",
    "search_ddg": "عبارت جستجو را برای DuckDuckGo بفرستید.",
    "tg": (
        "لینک کانال عمومی تلگرام را بفرستید؛ در صورت تمایل تعداد پیام‌ها را هم بعد از آن بنویسید.\n"
        "مثال: https://t.me/examplechannel 20\n"
        "پیش‌فرض 10 و حداکثر 50 پیام."
    ),
    "github": (
        "عبارت جستجو، نام مخزن به شکل owner/repo یا لینک github.com را بفرستید.\n"
        "مثال‌ها: yt-dlp | owner/repo | https://github.com/owner/repo/releases"
    ),
    "download": "لینک مستقیم فایل (http یا https) را بفرستید.",
    "read": "لینک صفحه وب (http یا https) را بفرستید تا متن آن خوانده شود.",
    "wiki": "عبارت مورد جستجو در ویکی‌پدیای فارسی را بفرستید.",
    "rss": (
        "لینک خوراک RSS را بفرستید؛ در صورت تمایل تعداد تیترها را هم بعد از آن بنویسید.\n"
        "مثال: https://example.com/feed 5"
    ),
}

QUALITY_ROWS: tuple[tuple[str, ...], ...] = (
    ("144", "240", "360"),
    ("480", "720", "1080"),
    ("best",),
)

INPUT_BUTTONS = {
    BTN_YT_SEARCH: "yt_search",
    BTN_YT_VIDEO: "yt_video",
    BTN_YT_AUDIO: "yt_audio",
    BTN_WEB_GOOGLE: "search_google",
    BTN_WEB_DDG: "search_ddg",
    BTN_TG: "tg",
    BTN_GITHUB: "github",
    BTN_DOWNLOAD: "download",
    BTN_READ: "read",
    BTN_WIKI: "wiki",
    BTN_RSS: "rss",
}

_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.DOTALL)


def _looks_like_github_ref(text: str) -> bool:
    if any(ch.isspace() for ch in text):
        return False
    lowered = text.lower()
    if lowered.startswith(("http://", "https://")):
        return True
    if lowered.startswith(("github.com/", "www.github.com/", "m.github.com/")):
        return True
    return "/" in text


def _clean_back(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    query = raw.get("query")
    page = raw.get("page", 1)
    if not isinstance(query, str):
        return None
    normalized = " ".join(query.split())
    if not normalized or len(normalized) > 300:
        return None
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 10:
        return None
    return {"query": normalized, "page": page}


def _clean_ref_name(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 200 or any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        return None
    return value


def _unique_label(base: str, used: set[str]) -> str:
    label = " ".join(base.split())[:60].strip() or "گزینه"
    if label in used:
        counter = 2
        while True:
            suffix = f" ({counter})"
            candidate = label[:60 - len(suffix)].rstrip() + suffix
            if candidate not in used:
                label = candidate
                break
            counter += 1
    used.add(label)
    return label


def _parse_command(text: str) -> tuple[str | None, str]:
    match = _COMMAND_RE.match(text.strip())
    if not match:
        return None, ""
    return match.group(1).lower(), (match.group(2) or "").strip()


def _basic_http_url(raw: str) -> str | None:
    url = raw.strip()
    if not url or len(url) > 2048 or any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return url


def _is_private_chat(chat: dict[str, Any], user_id: int, chat_id: int) -> bool:
    chat_type = chat.get("type")
    if isinstance(chat_type, str) and chat_type:
        return chat_type.lower() in {"private", "user"} and chat_id == user_id
    return chat_id == user_id


def build_services(config: Config) -> Services:
    if config.telegram_api_id is not None and config.telegram_api_hash and config.telegram_session:
        telegram: Any = TelegramService(
            api_id=config.telegram_api_id,
            api_hash=config.telegram_api_hash,
            session=config.telegram_session,
            proxy_url=config.telegram_proxy,
            max_messages=config.max_telegram_messages,
            max_media=config.max_telegram_media,
            max_file_bytes=config.max_file_bytes,
            max_batch_bytes=config.max_media_batch_bytes,
        )
    else:
        telegram = TelegramWebService(
            proxy_url=config.telegram_proxy,
            max_messages=config.max_telegram_messages,
            max_media=config.max_telegram_media,
            max_file_bytes=config.max_file_bytes,
            max_batch_bytes=config.max_media_batch_bytes,
        )
    return Services(
        youtube=YouTubeService(
            proxy=config.youtube_proxy,
            cookies=config.youtube_cookies,
            max_duration=config.max_youtube_duration,
            max_bytes=config.max_file_bytes,
        ),
        search=SearchService(
            proxy=config.youtube_proxy,
            region=config.search_region,
            google_api_key=config.google_api_key,
            google_cse_id=config.google_cse_id,
        ),
        telegram=telegram,
        reader=ReaderService(
            max_bytes=config.max_text_page_bytes,
            max_chars=config.max_article_chars,
        ),
        wiki=WikiService(),
        rss=RSSService(max_entries=config.max_rss_entries),
        github=GitHubService(token=config.github_token),
    )


class BotFatalError(Exception):
    pass


class Bot:
    def __init__(
        self,
        config: Config,
        state: State,
        api: BaleAPI,
        delivery: Delivery,
        manager: JobManager,
        services: Services,
    ) -> None:
        self.config = config
        self.state = state
        self.api = api
        self.delivery = delivery
        self.manager = manager
        self.services = services

    async def _reply(
        self,
        chat_id: int,
        text: str,
        *,
        max_chunks: int = 10,
        rows: Any = MAIN_MENU_ROWS,
        markup: dict[str, Any] | None = None,
    ) -> None:
        if markup is None and rows is not None:
            markup = reply_keyboard(rows)
        await self.delivery.send_text(chat_id, text, reply_markup=markup, max_chunks=max_chunks)

    async def _reply_in_session(self, chat_id: int, text: str, session: dict[str, Any] | None) -> None:
        markup = session_keyboard(session["payload"]) if session is not None else menu_keyboard()
        await self._reply(chat_id, text, rows=None, markup=markup)

    async def drain_pending(self, stop_at: float) -> None:
        while True:
            batch = self.state.pending_updates(limit=50)
            if not batch:
                return
            for update_id, payload in batch:
                if self.manager.fatal_error or time.monotonic() >= stop_at - 1.0:
                    return
                await self.handle_update(update_id, payload)
                self.state.mark_processed(update_id)

    async def handle_update(self, update_id: int, update: dict[str, Any]) -> None:
        try:
            message = update.get("message")
            if isinstance(message, dict):
                await self.handle_message(update_id, message)
                return
            callback = update.get("callback_query")
            if isinstance(callback, dict):
                await self.handle_callback(update_id, callback)
                return
        except BotFatalError:
            raise
        except BaleError as exc:
            if exc.code == 401:
                raise BotFatalError("bale_auth") from exc
            log.warning("update %s reply failed: code=%s", update_id, exc.code)
        except Exception:
            log.exception("failed to handle update %s", update_id)

    async def handle_message(self, update_id: int, message: dict[str, Any]) -> None:
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            return
        text = message.get("text")
        command, _ = _parse_command(text) if isinstance(text, str) else (None, "")
        if command == "id":
            await self._reply(
                chat_id,
                f"شناسه کاربری شما: {user_id}\nشناسه گفتگو: {chat_id}",
                rows=None,
            )
            return
        private = _is_private_chat(chat, user_id, chat_id)
        if not private:
            if command in {"start", "help"}:
                await self._reply(chat_id, "لطفاً ربات را در گفتگوی خصوصی با خودتان استفاده کنید.", rows=None)
            return
        if user_id not in self.config.allowed_user_ids:
            await self._reply(
                chat_id,
                f"دسترسی شما به این ربات مجاز نیست.\nشناسه کاربری شما: {user_id}\n"
                "برای دریافت دسترسی، این شناسه را به مدیر ربات بدهید.",
                rows=None,
            )
            return
        if not isinstance(text, str) or not text.strip():
            await self._reply(chat_id, "فقط پیام متنی پشتیبانی می‌شود. از دکمه‌های منوی پایین استفاده کنید.")
            return
        label = " ".join(text.strip().splitlines()).strip()
        if command in {"start", "help"}:
            self.state.clear_session(user_id, chat_id)
            await self._reply(chat_id, HELP_TEXT, max_chunks=5)
            return
        if command is not None:
            await self._reply(chat_id, "دستورهای متنی غیرفعال شده‌اند؛ از دکمه‌های منوی پایین استفاده کنید.")
            return
        if await self._handle_menu_button(label, user_id, chat_id):
            return
        session = self.state.get_session(user_id, chat_id)
        if session is not None:
            payload = session["payload"]
            if session["action"] == "input":
                if await self._handle_input(payload.get("kind"), text.strip(), update_id, user_id, chat_id):
                    return
                self.state.clear_session(user_id, chat_id)
                await self._reply(chat_id, "گزینه‌ای شناسایی نشد. از دکمه‌های منوی پایین استفاده کنید.")
                return
            actions = payload.get("actions")
            op = actions.get(label) if isinstance(actions, dict) else None
            if isinstance(op, dict):
                await self._run_action(op, update_id, user_id, chat_id, session)
                return
            await self._reply(
                chat_id,
                "گزینه نامعتبر است؛ از دکمه‌های منوی پایین استفاده کنید.",
                rows=None,
                markup=session_keyboard(payload),
            )
            return
        await self._reply(chat_id, "گزینه‌ای شناسایی نشد. از دکمه‌های منوی پایین استفاده کنید.")

    async def _handle_menu_button(self, label: str, user_id: int, chat_id: int) -> bool:
        if label == MENU_HOME:
            self.state.clear_session(user_id, chat_id)
            await self._reply(chat_id, HOME_TEXT)
            return True
        if label == MENU_HELP:
            self.state.clear_session(user_id, chat_id)
            await self._reply(chat_id, HELP_TEXT, max_chunks=5)
            return True
        if label == BTN_STATUS:
            self.state.clear_session(user_id, chat_id)
            await self._show_status(user_id, chat_id)
            return True
        if label == BTN_QUEUE:
            self.state.clear_session(user_id, chat_id)
            await self._show_queue(chat_id)
            return True
        if label == BTN_CANCEL_JOB:
            self.state.clear_session(user_id, chat_id)
            await self._cancel_active(user_id, chat_id)
            return True
        if label == BTN_SETTINGS:
            await self._begin_settings(user_id, chat_id)
            return True
        kind = INPUT_BUTTONS.get(label)
        if kind is not None:
            await self._begin_input(kind, user_id, chat_id)
            return True
        return False

    async def _begin_input(self, kind: str, user_id: int, chat_id: int) -> None:
        self.state.set_session(user_id=user_id, chat_id=chat_id, action="input", payload={"kind": kind})
        await self._reply(chat_id, INPUT_PROMPTS[kind])

    async def _begin_settings(self, user_id: int, chat_id: int) -> None:
        current = self.state.get_quality(user_id)
        payload = {"kind": "settings", "keyboard": [list(row) for row in QUALITY_ROWS]}
        self.state.set_session(user_id=user_id, chat_id=chat_id, action="input", payload=payload)
        text = (
            f"کیفیت پیش‌فرض ویدیوی یوتیوب: {current}\n"
            "یکی از کیفیت‌های زیر را از منوی پایین انتخاب کنید؛ "
            f"کیفیت‌های مجاز: {'، '.join(ALLOWED_QUALITIES)}"
        )
        await self._reply(chat_id, text, rows=None, markup=session_keyboard(payload))

    async def _handle_input(
        self,
        kind: object,
        text: str,
        update_id: int,
        user_id: int,
        chat_id: int,
    ) -> bool:
        session = self.state.get_session(user_id, chat_id)
        current_payload = session["payload"] if session is not None else {}
        if kind == "yt_search":
            query = " ".join(text.split())
            if not query:
                await self._reply(chat_id, "عبارت جستجو را بفرستید.")
                return True
            if len(query) > 300:
                await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id, chat_id=chat_id, kind="yt_search", args={"query": query}, update_id=update_id
            )
            return True
        if kind == "yt_video":
            parts = text.split()
            if not parts or len(parts) > 2:
                await self._reply(
                    chat_id,
                    "لینک ویدیوی یوتیوب را به همراه کیفیت دلخواه (حداکثر یک کیفیت) بفرستید.\n"
                    "مثال: https://www.youtube.com/watch?v=example 720",
                )
                return True
            try:
                url = normalize_video_url(parts[0])
                quality = parse_quality(parts[1]) if len(parts) == 2 else self.state.get_quality(user_id, "480")
            except YouTubeError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="youtube",
                args={"url": url, "kind": "video", "quality": quality},
                update_id=update_id,
            )
            return True
        if kind == "yt_audio":
            parts = text.split()
            if len(parts) != 1:
                await self._reply(chat_id, "فقط لینک ویدیوی یوتیوب را بفرستید.\nمثال: https://youtu.be/example")
                return True
            try:
                url = normalize_video_url(parts[0])
            except YouTubeError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="youtube",
                args={"url": url, "kind": "audio", "quality": "best"},
                update_id=update_id,
            )
            return True
        if kind in {"search_google", "search_ddg"}:
            query = " ".join(text.split())
            if not query:
                await self._reply(chat_id, "عبارت جستجو را بفرستید.")
                return True
            if len(query) > 300:
                await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
                return True
            engine = "google" if kind == "search_google" else "duckduckgo"
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="search",
                args={"engine": engine, "query": query},
                update_id=update_id,
            )
            return True
        if kind == "tg":
            parts = text.split()
            if not parts or len(parts) > 2:
                await self._reply(
                    chat_id,
                    "لینک کانال عمومی تلگرام و در صورت تمایل تعداد پیام‌ها را بفرستید.\n"
                    "مثال: https://t.me/examplechannel 20",
                )
                return True
            try:
                url = parse_channel_url(parts[0])
                count = parse_channel_count(
                    parts[1] if len(parts) == 2 else None,
                    default=min(10, self.config.max_telegram_messages),
                    maximum=self.config.max_telegram_messages,
                )
            except TelegramError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id, chat_id=chat_id, kind="tg", args={"url": url, "count": count}, update_id=update_id
            )
            return True
        if kind == "github":
            await self._handle_github_input(text, user_id, chat_id)
            return True
        if kind in {"download", "read"}:
            url = _basic_http_url(text)
            if url is None:
                await self._reply(chat_id, "لطفاً یک لینک معتبر http یا https بفرستید.")
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id, chat_id=chat_id, kind=kind, args={"url": url}, update_id=update_id
            )
            return True
        if kind == "wiki":
            query = " ".join(text.split())
            if not query:
                await self._reply(chat_id, "عبارت مورد جستجو را بفرستید.")
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id, chat_id=chat_id, kind="wiki", args={"query": query[:200]}, update_id=update_id
            )
            return True
        if kind == "rss":
            parts = text.split()
            if not parts or len(parts) > 2:
                await self._reply(
                    chat_id,
                    "لینک خوراک RSS و در صورت تمایل تعداد تیترها را بفرستید.\n"
                    "مثال: https://example.com/feed 5",
                )
                return True
            url = _basic_http_url(parts[0])
            if url is None:
                await self._reply(chat_id, "نشانی خوراک باید یک لینک معتبر http یا https باشد.")
                return True
            try:
                count = parse_count(
                    parts[1] if len(parts) == 2 else None,
                    default=min(10, self.config.max_rss_entries),
                    maximum=self.config.max_rss_entries,
                )
            except ValueError:
                await self._reply(chat_id, f"تعداد آیتم‌ها باید بین ۱ تا {self.config.max_rss_entries} باشد.")
                return True
            self.state.clear_session(user_id, chat_id)
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="rss",
                args={"url": url, "count": count},
                update_id=update_id,
            )
            return True
        if kind == "settings":
            try:
                quality = parse_quality(text.strip())
            except YouTubeError as exc:
                await self._reply(
                    chat_id,
                    safe_text(exc.message, limit=500),
                    rows=None,
                    markup=session_keyboard(current_payload) if current_payload else None,
                )
                return True
            self.state.set_quality(user_id, quality)
            self.state.clear_session(user_id, chat_id)
            await self._reply(chat_id, f"کیفیت پیش‌فرض ویدیوی یوتیوب به {quality} تغییر کرد.")
            return True
        return False

    async def _handle_github_input(self, text: str, user_id: int, chat_id: int) -> None:
        raw = text.strip()
        if not raw:
            await self._reply(chat_id, "عبارت جستجو یا نام مخزن را بفرستید.")
            return
        if len(raw) > 500:
            await self._reply(chat_id, "ورودی بیش از حد طولانی است.")
            return
        if _looks_like_github_ref(raw):
            try:
                ref = parse_repo_ref(raw)
            except GitHubError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return
            self.state.clear_session(user_id, chat_id)
            await self._github_open_ref(ref, user_id, chat_id)
            return
        query = " ".join(raw.split())
        if len(query) > 300:
            await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
            return
        self.state.clear_session(user_id, chat_id)
        await self._github_search_menu(query, 1, user_id, chat_id)

    async def _submit(
        self,
        *,
        user_id: int,
        chat_id: int,
        kind: str,
        args: dict[str, Any],
        update_id: int,
    ) -> str | None:
        try:
            job_id, created = self.manager.enqueue(
                user_id=user_id,
                chat_id=chat_id,
                kind=kind,
                args=args,
                source_update_id=update_id,
            )
        except QueueError as exc:
            await self._reply(chat_id, safe_text(exc.message, limit=500))
            return None
        if created:
            await self._reply(
                chat_id,
                f"درخواست ثبت شد.\nشناسه: {job_id}\n"
                f"برای مشاهده وضعیت، دکمه «{BTN_STATUS}» را از منوی پایین بزنید.",
            )
            return job_id
        await self._reply(chat_id, "این درخواست قبلاً ثبت شده است.")
        return None

    async def _show_status(self, user_id: int, chat_id: int) -> None:
        active = self.state.active_jobs(user_id, limit=3)
        all_active = self.state.active_jobs(None, limit=max(50, self.config.queue_max + 5))
        queued_ids = [str(job["id"]) for job in all_active if job["status"] == "queued"]
        lines: list[str] = []
        if not active:
            lines.append("درخواست فعالی ندارید.")
        else:
            for job in active:
                position = None
                if job["status"] == "queued":
                    with contextlib.suppress(ValueError):
                        position = queued_ids.index(str(job["id"])) + 1
                lines.extend(self._format_job(job, position))
        counts = self.state.queue_counts()
        lines.extend(
            [
                "",
                f"وضعیت کلی صف: در انتظار {counts['queued']} | در حال اجرا {counts['running']}",
            ]
        )
        active_ids = {str(job["id"]) for job in active}
        recent = self.state.recent_jobs(user_id, limit=1)
        if recent and str(recent[0]["id"]) not in active_ids:
            last = recent[0]
            kind_label = KIND_LABELS.get(str(last["kind"]), "درخواست")
            status_label = STATUS_LABELS.get(str(last["status"]), "نامشخص")
            line = f"آخرین درخواست: {kind_label} — {status_label} (شناسه {last['id']})"
            if last["status"] == "failed" and last.get("error"):
                line += f"\nعلت: {safe_text(last['error'], limit=300)}"
            lines.append(line)
        await self._reply(chat_id, "\n".join(lines))

    def _format_job(self, job: dict[str, Any], position: int | None) -> list[str]:
        kind_label = KIND_LABELS.get(str(job["kind"]), "درخواست")
        status_label = STATUS_LABELS.get(str(job["status"]), "نامشخص")
        line = f"شناسه: {job['id']} | نوع: {kind_label} | وضعیت: {status_label}"
        result = [line]
        if position is not None:
            result.append(f"جایگاه در صف: {position}")
        progress = safe_text(job.get("progress") or "", limit=300)
        if progress != "—":
            result.append(f"پیشرفت: {progress}")
        return result

    async def _show_queue(self, chat_id: int) -> None:
        active = self.state.active_jobs(None, limit=max(50, self.config.queue_max + 5))
        if not active:
            await self._reply(chat_id, "صف درخواست‌ها خالی است.")
            return
        running = [job for job in active if job["status"] == "running"]
        queued = [job for job in active if job["status"] == "queued"]
        lines = [f"در حال اجرا: {len(running)} | در انتظار: {len(queued)}", ""]
        for job in running:
            kind_label = KIND_LABELS.get(str(job["kind"]), "درخواست")
            progress = safe_text(job.get("progress") or "", limit=120)
            line = f"در حال اجرا: {kind_label} — شناسه {job['id']}"
            if progress != "—":
                line += f" — {progress}"
            lines.append(line)
        for index, job in enumerate(queued, start=1):
            kind_label = KIND_LABELS.get(str(job["kind"]), "درخواست")
            lines.append(f"{index}. در انتظار: {kind_label} — شناسه {job['id']}")
        lines.extend(["", f"برای لغو درخواست فعال خود، دکمه «{BTN_CANCEL_JOB}» را از منوی پایین بزنید."])
        await self._reply(chat_id, "\n".join(lines))

    async def _cancel_active(self, user_id: int, chat_id: int) -> None:
        status, job_id = self.manager.cancel(user_id, None)
        if status == "cancelled":
            text = f"درخواست {job_id} لغو شد."
        elif status == "none":
            text = "درخواست فعالی برای لغو ندارید."
        elif status == "done":
            text = "این درخواست قبلاً تکمیل شده است."
        elif status == "failed":
            text = "این درخواست قبلاً ناموفق بوده است."
        else:
            text = "این درخواست دیگر فعال نیست."
        await self._reply(chat_id, text)

    async def _reply_screen(
        self,
        *,
        user_id: int,
        chat_id: int,
        action: str,
        actions: dict[str, dict[str, Any]],
        rows: list[list[str]],
        text: str,
        max_chunks: int = 10,
    ) -> None:
        payload = {"actions": actions, "keyboard": rows}
        self.state.set_session(user_id=user_id, chat_id=chat_id, action=action, payload=payload)
        await self._reply(chat_id, text, max_chunks=max_chunks, rows=None, markup=session_keyboard(payload))

    async def _github_failure(
        self,
        exc: GitHubError,
        chat_id: int,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> None:
        await self._reply_in_session(chat_id, safe_text(exc.message, limit=600), fallback)

    async def _github_open_ref(self, ref: RepoRef, user_id: int, chat_id: int) -> None:
        if ref.view == "repo":
            await self._github_repo_menu(ref.full_name, None, user_id, chat_id)
            return
        if ref.view == "releases":
            await self._github_releases_menu(ref.full_name, 1, user_id, chat_id)
            return
        try:
            release = await self.services.github.get_release_by_tag(ref.full_name, ref.tag or "")
        except GitHubError as exc:
            await self._github_failure(exc, chat_id)
            return
        await self._github_release_menu(ref.full_name, release, 1, None, user_id, chat_id)

    async def _github_search_menu(
        self,
        query: str,
        page: int,
        user_id: int,
        chat_id: int,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> None:
        try:
            result = await self.services.github.search_repositories(query, page=page, per_page=8)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, fallback=fallback)
            return
        header = f"جستجوی گیت‌هاب برای: {safe_text(result.query, limit=200)}"
        if result.total_count:
            header += f"\nصفحه {result.page} — حدود {result.total_count} مخزن پیدا شد"
        else:
            header += f"\nصفحه {result.page}"
        lines = [header, ""]
        actions: dict[str, dict[str, Any]] = {}
        rows: list[list[str]] = []
        used: set[str] = set()
        safe_query = " ".join(str(result.query).split())[:300]
        back = _clean_back({"query": safe_query, "page": result.page}) if safe_query else None
        if not result.items:
            lines.append("مخزنی برای این جستجو پیدا نشد. عبارت دیگری را امتحان کنید.")
        else:
            for index, repo in enumerate(result.items, start=1):
                lines.append(f"{index}. `{repo.full_name}`")
                lines.append(f"توضیحات: {safe_text(repo.description, limit=150) if repo.description else 'بدون توضیحات'}")
                details = []
                if repo.language:
                    details.append(f"زبان: {safe_text(repo.language, limit=30)}")
                details.append(f"ستاره: {repo.stars}")
                if repo.updated_at:
                    details.append(f"به‌روزرسانی: {safe_text(repo.updated_at[:10], limit=20)}")
                if repo.archived:
                    details.append("آرشیو شده")
                lines.append(" | ".join(details))
                label = _unique_label(f"{index}. {repo.full_name}", used)
                rows.append([label])
                actions[label] = {"op": "repo", "repo": repo.full_name, "back": back}
                lines.append("")
            lines.append("برای دیدن منوی دانلود هر مخزن، دکمه آن را از منوی پایین انتخاب کنید.")
        nav: list[str] = []
        if result.page > 1 and safe_query:
            label = _unique_label("صفحه قبل", used)
            actions[label] = {"op": "search_page", "query": safe_query, "page": result.page - 1}
            nav.append(label)
        if result.has_next and safe_query:
            label = _unique_label("صفحه بعد", used)
            actions[label] = {"op": "search_page", "query": safe_query, "page": result.page + 1}
            nav.append(label)
        if nav:
            rows.append(nav)
        await self._reply_screen(
            user_id=user_id,
            chat_id=chat_id,
            action="gh_search",
            actions=actions,
            rows=rows,
            text="\n".join(lines),
        )

    async def _github_repo_menu(
        self,
        full_name: str,
        back: object,
        user_id: int,
        chat_id: int,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> None:
        try:
            repo = await self.services.github.get_repo(full_name)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, fallback=fallback)
            return
        if split_full_name(repo.full_name) is None:
            await self._github_failure(GitHubError("نام مخزن گیت‌هاب نامعتبر است."), chat_id, fallback=fallback)
            return
        stored_back = _clean_back(back)
        lines = [f"مخزن `{repo.full_name}`", ""]
        lines.append(f"توضیحات: {safe_text(repo.description, limit=200) if repo.description else 'بدون توضیحات'}")
        stats: list[str] = []
        if repo.language:
            stats.append(f"زبان: {safe_text(repo.language, limit=40)}")
        stats.append(f"ستاره: {repo.stars}")
        stats.append(f"فورک: {repo.forks}")
        lines.append(" | ".join(stats))
        if repo.topics:
            lines.append("موضوع‌ها: " + "، ".join(safe_text(topic, limit=30) for topic in repo.topics[:6]))
        size_line = [f"شاخه پیش‌فرض: {safe_text(repo.default_branch, limit=60)}"]
        if repo.size_kb > 0:
            size_line.append(f"حجم تقریبی: {format_size(repo.size_kb * 1024)}")
        lines.append(" | ".join(size_line))
        dates: list[str] = []
        if repo.updated_at:
            dates.append(f"آخرین به‌روزرسانی: {safe_text(repo.updated_at[:10], limit=20)}")
        if repo.pushed_at:
            dates.append(f"آخرین ارسال: {safe_text(repo.pushed_at[:10], limit=20)}")
        if dates:
            lines.append(" | ".join(dates))
        extra: list[str] = []
        if repo.license_name:
            extra.append(f"مجوز: {safe_text(repo.license_name, limit=40)}")
        if repo.open_issues:
            extra.append(f"مسئله‌های باز: {repo.open_issues}")
        if repo.archived:
            extra.append("این مخزن آرشیو شده است")
        if repo.fork:
            extra.append("فورک است")
        if extra:
            lines.append(" | ".join(extra))
        html_url = safe_url(repo.html_url)
        if html_url:
            lines.append(f"لینک: [مشاهده]({html_url})")
        lines.extend(["", "یکی از گزینه‌های منوی پایین را انتخاب کنید:"])
        used: set[str] = set()
        actions: dict[str, dict[str, Any]] = {}
        rows: list[list[str]] = []
        branch_label = safe_text(repo.default_branch, limit=30)
        zip_label = _unique_label(f"دانلود کد ZIP (شاخه {branch_label})", used)
        rows.append([zip_label])
        actions[zip_label] = {"op": "zip_branch", "repo": repo.full_name, "branch": repo.default_branch}
        releases_label = _unique_label("نسخه‌ها و فایل‌ها", used)
        rows.append([releases_label])
        actions[releases_label] = {"op": "releases", "repo": repo.full_name, "page": 1, "repo_back": stored_back}
        if stored_back is not None:
            back_label = _unique_label("بازگشت به نتایج", used)
            rows.append([back_label])
            actions[back_label] = {
                "op": "search_page",
                "query": stored_back["query"],
                "page": stored_back["page"],
            }
        await self._reply_screen(
            user_id=user_id,
            chat_id=chat_id,
            action="gh_repo",
            actions=actions,
            rows=rows,
            text="\n".join(lines),
        )

    async def _github_releases_menu(
        self,
        full_name: str,
        page: int,
        user_id: int,
        chat_id: int,
        *,
        repo_back: object = None,
        fallback: dict[str, Any] | None = None,
    ) -> None:
        if split_full_name(full_name) is None:
            await self._github_failure(GitHubError("نام مخزن گیت‌هاب نامعتبر است."), chat_id, fallback=fallback)
            return
        if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 50:
            await self._reply_in_session(
                chat_id,
                "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید.",
                None,
            )
            return
        per_page = 6
        try:
            releases = await self.services.github.list_releases(full_name, page=page, per_page=per_page)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, fallback=fallback)
            return
        has_next = len(releases) == per_page
        if page > 1 and not releases:
            await self._reply_in_session(chat_id, "نسخه بیشتری وجود ندارد.", fallback)
            return
        stored_back = _clean_back(repo_back)
        lines = [f"نسخه‌های انتشار `{full_name}`", f"صفحه {page}", ""]
        actions: dict[str, dict[str, Any]] = {}
        rows: list[list[str]] = []
        used: set[str] = set()
        if not releases:
            lines.append("این مخزن هنوز نسخه انتشار (Release) ندارد.")
            lines.append("از دکمه «بازگشت به مخزن» می‌توانید کد ZIP شاخه پیش‌فرض را دانلود کنید.")
        else:
            for index, release in enumerate(releases, start=1):
                lines.append(f"{index}. {safe_text(release.title, limit=100)}")
                details = [f"تگ: {safe_text(release.tag, limit=60)}"]
                if release.published_at:
                    details.append(f"تاریخ: {safe_text(release.published_at[:10], limit=20)}")
                details.append(f"فایل‌ها: {len(release.assets)}")
                if release.prerelease:
                    details.append("پیش‌انتشار")
                lines.append(" | ".join(details))
                label = _unique_label(f"{index}. {safe_text(release.title or release.tag, limit=55)}", used)
                rows.append([label])
                actions[label] = {
                    "op": "release",
                    "repo": full_name,
                    "tag": release.tag,
                    "page": page,
                    "repo_back": stored_back,
                }
            lines.extend(["", "برای دیدن فایل‌ها و دانلود، نسخه مورد نظر را از منوی پایین انتخاب کنید."])
        nav: list[str] = []
        if page > 1:
            label = _unique_label("صفحه قبل", used)
            actions[label] = {"op": "releases", "repo": full_name, "page": page - 1, "repo_back": stored_back}
            nav.append(label)
        if has_next:
            label = _unique_label("صفحه بعد", used)
            actions[label] = {"op": "releases", "repo": full_name, "page": page + 1, "repo_back": stored_back}
            nav.append(label)
        if nav:
            rows.append(nav)
        back_label = _unique_label("بازگشت به مخزن", used)
        rows.append([back_label])
        actions[back_label] = {"op": "repo", "repo": full_name, "back": stored_back}
        await self._reply_screen(
            user_id=user_id,
            chat_id=chat_id,
            action="gh_releases",
            actions=actions,
            rows=rows,
            text="\n".join(lines),
        )

    async def _github_release_menu(
        self,
        repo: str,
        release: Release,
        page: int,
        repo_back: object,
        user_id: int,
        chat_id: int,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> None:
        tag = _clean_ref_name(release.tag)
        if split_full_name(repo) is None or tag is None:
            await self._reply_in_session(
                chat_id,
                "این نسخه دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید.",
                None,
            )
            return
        if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 50:
            page = 1
        stored_back = _clean_back(repo_back)
        title = release.title if isinstance(release.title, str) else ""
        body = release.body if isinstance(release.body, str) else ""
        html_url = safe_url(release.html_url) or safe_url(
            f"https://github.com/{repo}/releases/tag/{quote(tag, safe='/')}"
        )
        assets: list[dict[str, Any]] = []
        for item in release.assets[:50]:
            raw_name = item.name
            name = safe_filename(raw_name if isinstance(raw_name, str) else "", "")
            url = validate_asset_url(item.download_url)
            if not name or not url:
                continue
            raw_size = item.size
            size_value = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
            assets.append({"name": name, "size": max(0, size_value), "url": url})
        lines = [f"نسخه «{safe_text(title or tag, limit=120)}» از `{repo}`", ""]
        meta = [f"تگ: {safe_text(tag, limit=80)}"]
        if release.published_at:
            meta.append(f"تاریخ انتشار: {safe_text(release.published_at[:10], limit=20)}")
        if release.prerelease:
            meta.append("پیش‌انتشار")
        lines.append(" | ".join(meta))
        if html_url:
            lines.append(f"لینک: [مشاهده]({html_url})")
        if body.strip():
            lines.extend(["", "توضیحات:", safe_text(body, limit=700)])
        lines.append("")
        used: set[str] = set()
        actions: dict[str, dict[str, Any]] = {}
        rows: list[list[str]] = []
        if not assets:
            lines.append("این نسخه فایل پیوست ندارد؛ می‌توانید کد منبع همین نسخه را به صورت ZIP دانلود کنید.")
        else:
            downloadable = [asset for asset in assets if asset["size"] <= self.config.max_file_bytes]
            oversized = len(assets) - len(downloadable)
            lines.append(f"فایل‌های پیوست ({len(assets)}):")
            for slot, asset in enumerate(downloadable[:12], start=1):
                lines.append(f"{slot}. {safe_text(asset['name'], limit=100)} — {format_size(asset['size'])}")
                label = _unique_label(f"دانلود {asset['name']} ({format_size(asset['size'])})", used)
                rows.append([label])
                actions[label] = {
                    "op": "asset",
                    "repo": repo,
                    "tag": tag,
                    "name": asset["name"],
                    "url": asset["url"],
                    "size": asset["size"],
                }
            if len(downloadable) > 12:
                lines.append(f"و {len(downloadable) - 12} فایل دیگر که برای دیدن آن‌ها به صفحه گیت‌هاب این نسخه بروید.")
            if oversized:
                lines.append(
                    f"{oversized} فایل بزرگ‌تر از سقف مجاز دانلود "
                    f"({format_size(self.config.max_file_bytes)}) است."
                )
            if not downloadable:
                lines.extend(["", "هیچ‌کدام از فایل‌های پیوست قابل دانلود نیست؛ فقط کد منبع قابل دریافت است."])
        zip_label = _unique_label("دانلود کد منبع این نسخه (ZIP)", used)
        rows.append([zip_label])
        actions[zip_label] = {"op": "zip_tag", "repo": repo, "tag": tag}
        back_label = _unique_label("بازگشت به نسخه‌ها", used)
        rows.append([back_label])
        actions[back_label] = {"op": "releases", "repo": repo, "page": page, "repo_back": stored_back}
        await self._reply_screen(
            user_id=user_id,
            chat_id=chat_id,
            action="gh_release",
            actions=actions,
            rows=rows,
            text="\n".join(lines),
        )

    async def _run_action(
        self,
        op: dict[str, Any],
        update_id: int,
        user_id: int,
        chat_id: int,
        session: dict[str, Any],
    ) -> None:
        kind = op.get("op")
        if kind == "yt":
            await self._action_yt(op, update_id, user_id, chat_id, session)
            return
        if kind == "repo":
            repo = op.get("repo")
            if split_full_name(repo) is None:
                await self._reply_in_session(
                    chat_id, "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید.", None
                )
                return
            assert isinstance(repo, str)
            await self._github_repo_menu(repo, op.get("back"), user_id, chat_id, fallback=session)
            return
        if kind == "search_page":
            back = _clean_back(op)
            if back is None:
                await self._reply_in_session(chat_id, "این گزینه دیگر فعال نیست؛ از منوی پایین استفاده کنید.", None)
                return
            await self._github_search_menu(back["query"], back["page"], user_id, chat_id, fallback=session)
            return
        if kind == "releases":
            repo = op.get("repo")
            page = op.get("page")
            if (
                split_full_name(repo) is None
                or not isinstance(page, int)
                or isinstance(page, bool)
                or not 1 <= page <= 50
            ):
                await self._reply_in_session(
                    chat_id, "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید.", None
                )
                return
            assert isinstance(repo, str)
            await self._github_releases_menu(
                repo, page, user_id, chat_id, repo_back=op.get("repo_back"), fallback=session
            )
            return
        if kind == "release":
            repo = op.get("repo")
            tag = _clean_ref_name(op.get("tag"))
            page = op.get("page")
            if (
                split_full_name(repo) is None
                or tag is None
                or not isinstance(page, int)
                or isinstance(page, bool)
                or not 1 <= page <= 50
            ):
                await self._reply_in_session(
                    chat_id, "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید.", None
                )
                return
            assert isinstance(repo, str)
            try:
                release = await self.services.github.get_release_by_tag(repo, tag)
            except GitHubError as exc:
                await self._github_failure(exc, chat_id, fallback=session)
                return
            await self._github_release_menu(
                repo, release, page, op.get("repo_back"), user_id, chat_id, fallback=session
            )
            return
        if kind in {"zip_branch", "zip_tag"}:
            repo = op.get("repo")
            ref = _clean_ref_name(op.get("branch") if kind == "zip_branch" else op.get("tag"))
            if split_full_name(repo) is None or ref is None:
                await self._reply_in_session(
                    chat_id, "این انتخاب دیگر معتبر نیست؛ دوباره منوی مخزن را باز کنید.", None
                )
                return
            assert isinstance(repo, str)
            if kind == "zip_branch":
                args = {"repo": repo, "ref_type": "branch", "ref": ref}
                label = "کد ZIP"
                title = f"{repo} ({ref})"
            else:
                args = {"repo": repo, "ref_type": "tag", "ref": ref}
                label = "کد ZIP نسخه"
                title = f"{repo} @ {ref}"
            await self._enqueue_github_job(
                update_id=update_id,
                user_id=user_id,
                chat_id=chat_id,
                kind="gh_zip",
                args=args,
                label=label,
                title=title,
                session=session,
            )
            return
        if kind == "asset":
            repo = op.get("repo")
            tag = _clean_ref_name(op.get("tag"))
            url = validate_asset_url(op.get("url"))
            raw_name = op.get("name")
            if (
                split_full_name(repo) is None
                or tag is None
                or not url
                or not isinstance(raw_name, str)
                or not raw_name.strip()
            ):
                await self._reply_in_session(
                    chat_id, "این انتخاب دیگر معتبر نیست؛ دوباره منوی نسخه‌ها را باز کنید.", session
                )
                return
            assert isinstance(repo, str)
            raw_size = op.get("size")
            size = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
            if size > self.config.max_file_bytes:
                await self._reply_in_session(chat_id, "حجم این فایل از سقف مجاز دانلود بیشتر است.", session)
                return
            name = safe_filename(raw_name, "release-asset.bin")
            await self._enqueue_github_job(
                update_id=update_id,
                user_id=user_id,
                chat_id=chat_id,
                kind="gh_asset",
                args={"repo": repo, "tag": tag, "name": name, "url": url, "size": max(0, size)},
                label="فایل انتشار",
                title=f"{name} ({repo} @ {tag})",
                session=session,
            )
            return
        await self._reply_in_session(chat_id, "این گزینه دیگر فعال نیست؛ از منوی پایین استفاده کنید.", None)

    async def _action_yt(
        self,
        op: dict[str, Any],
        update_id: int,
        user_id: int,
        chat_id: int,
        session: dict[str, Any],
    ) -> None:
        cid = op.get("cid")
        mode = op.get("mode")
        if not isinstance(cid, str) or mode not in {"v", "a"}:
            await self._reply_in_session(chat_id, "این گزینه دیگر فعال نیست؛ از منوی پایین استفاده کنید.", session)
            return
        choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
        if choice is None or choice.get("kind") != "yt":
            await self._reply_in_session(
                chat_id,
                "این انتخاب منقضی شده است؛ دوباره «جستجوی یوتیوب» را از منوی پایین بزنید.",
                session,
            )
            return
        value = choice.get("value") if isinstance(choice.get("value"), dict) else {}
        stored_url = value.get("url")
        try:
            if not isinstance(stored_url, str):
                raise YouTubeError("نشانی ویدیو نامعتبر است.")
            url = normalize_video_url(stored_url)
        except YouTubeError:
            self.state.delete_choice(cid)
            await self._reply_in_session(
                chat_id,
                "این انتخاب دیگر معتبر نیست؛ دوباره «جستجوی یوتیوب» را از منوی پایین بزنید.",
                session,
            )
            return
        kind = "video" if mode == "v" else "audio"
        quality = self.state.get_quality(user_id, "480") if kind == "video" else "best"
        try:
            job_id, created = self.manager.enqueue(
                user_id=user_id,
                chat_id=chat_id,
                kind="youtube",
                args={"url": url, "kind": kind, "quality": quality},
                source_update_id=update_id,
            )
        except QueueError as exc:
            await self._reply_in_session(chat_id, safe_text(exc.message, limit=500), session)
            return
        self.state.delete_choice(cid)
        if not created:
            await self._reply_in_session(chat_id, "این درخواست قبلاً ثبت شده است.", session)
            return
        label = "ویدیو" if kind == "video" else "صدا"
        title = safe_text(value.get("title") or "ویدیوی یوتیوب", limit=200)
        await self._reply_in_session(
            chat_id,
            f"دانلود {label} ثبت شد: {title}\nشناسه: {job_id}\n"
            f"برای مشاهده وضعیت، دکمه «{BTN_STATUS}» را از منوی پایین بزنید.",
            session,
        )

    async def _enqueue_github_job(
        self,
        *,
        update_id: int,
        user_id: int,
        chat_id: int,
        kind: str,
        args: dict[str, Any],
        label: str,
        title: str,
        session: dict[str, Any] | None,
    ) -> None:
        try:
            job_id, created = self.manager.enqueue(
                user_id=user_id,
                chat_id=chat_id,
                kind=kind,
                args=args,
                source_update_id=update_id,
            )
        except QueueError as exc:
            await self._reply_in_session(chat_id, safe_text(exc.message, limit=500), session)
            return
        if not created:
            await self._reply_in_session(chat_id, "این درخواست قبلاً ثبت شده است.", session)
            return
        await self._reply_in_session(
            chat_id,
            f"دانلود {label} ثبت شد: {safe_text(title, limit=200)}\n"
            f"شناسه: {job_id}\nبرای مشاهده وضعیت، دکمه «{BTN_STATUS}» را از منوی پایین بزنید.",
            session,
        )

    async def handle_callback(self, update_id: int, callback: dict[str, Any]) -> None:
        callback_id = callback.get("id")
        sender = callback.get("from") if isinstance(callback.get("from"), dict) else {}
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        user_id = sender.get("id")
        chat_id = chat.get("id")

        async def answer(text: str | None = None, *, alert: bool = False) -> None:
            if not isinstance(callback_id, str) or not callback_id:
                return
            with contextlib.suppress(Exception):
                await self.api.answer_callback(callback_id, text, alert=alert)

        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            await answer("این دکمه در دسترس نیست.", alert=True)
            return
        if not _is_private_chat(chat, user_id, chat_id):
            await answer("فقط در گفتگوی خصوصی قابل استفاده است.", alert=True)
            return
        if user_id not in self.config.allowed_user_ids:
            await answer("دسترسی شما مجاز نیست.", alert=True)
            return
        await answer("این دکمه دیگر فعال نیست؛ از دکمه‌های منوی پایین استفاده کنید.", alert=True)


async def _retry_sleep(seconds: float, stop_at: float) -> None:
    remaining = stop_at - time.monotonic()
    if remaining <= 0:
        return
    await asyncio.sleep(min(seconds, remaining))


async def run_bot(
    config: Config,
    *,
    segment_seconds: float = 55 * 60,
    deadline_epoch: float | None = None,
    state: State | None = None,
    api: BaleAPI | None = None,
    delivery: Delivery | None = None,
    services: Services | None = None,
    shutdown_grace: float = 60.0,
) -> int:
    now_wall = time.time()
    remaining_session = (deadline_epoch - now_wall) if deadline_epoch is not None else segment_seconds
    duration = max(0.0, min(segment_seconds, remaining_session))
    if duration <= 1.0:
        log.info("segment skipped: session deadline reached")
        return EXIT_OK
    stop_at = time.monotonic() + duration

    owns_state = state is None
    owns_api = api is None
    own_telegram = services is None
    services = services or build_services(config)
    if state is None:
        state = State(config.state_path)
    state.recover_jobs(config.job_attempt_limit)
    if api is None:
        api = BaleAPI(config.bot_token)
    api_ready = False
    telegram_started = False
    manager: JobManager | None = None
    exit_code = EXIT_OK
    try:
        try:
            await api.start()
            api_ready = True
            me = await api.get_me()
            if not isinstance(me, dict):
                log.error("Bale getMe returned an unexpected response")
                return EXIT_TRANSIENT
        except BaleError as exc:
            log.error("Bale startup failed: code=%s", exc.code)
            return EXIT_FATAL if exc.code in {401, 403} else EXIT_TRANSIENT
        with contextlib.suppress(BaleError):
            await api.delete_commands()

        for attempt in range(2):
            try:
                await services.telegram.start()
                telegram_started = True
                break
            except TelegramAuthError:
                log.error("Telegram session is not authorized; recreate it with scripts/create_telegram_session.py")
                return EXIT_FATAL
            except Exception as exc:
                retryable = bool(getattr(exc, "retryable", False))
                log.error("Telegram startup failed: %s", getattr(exc, "message", type(exc).__name__))
                if not retryable:
                    return EXIT_FATAL
                if attempt == 0 and stop_at - time.monotonic() > 2:
                    await _retry_sleep(3.0, stop_at)
                    continue
                return EXIT_TRANSIENT

        if delivery is None:
            delivery = Delivery(
                api,
                upload_limit=config.upload_limit,
                photo_upload_limit=config.photo_upload_limit,
            )
        manager = JobManager(config, state, delivery, services)
        await manager.start()
        bot = Bot(config, state, api, delivery, manager, services)

        try:
            while True:
                if manager.fatal_error:
                    exit_code = EXIT_FATAL
                    break
                await bot.drain_pending(stop_at)
                if manager.fatal_error:
                    exit_code = EXIT_FATAL
                    break
                remaining = stop_at - time.monotonic()
                if remaining <= 6.0:
                    break
                poll_timeout = max(1, min(25, int(remaining - 5.0)))
                try:
                    updates = await api.get_updates(state.offset, timeout=poll_timeout)
                except BaleError as exc:
                    if exc.code in {401, 403}:
                        log.error("Bale polling authorization failed: code=%s", exc.code)
                        exit_code = EXIT_FATAL
                        break
                    log.warning("Bale polling failed: code=%s", exc.code)
                    await _retry_sleep(5.0, stop_at)
                    continue
                state.store_updates(updates)
        except BotFatalError as exc:
            log.error("Bale authorization failed during update handling: %s", exc)
            exit_code = EXIT_FATAL
        except asyncio.CancelledError:
            log.info("shutdown signal received")
            exit_code = EXIT_OK
        finally:
            if manager is not None:
                grace = shutdown_grace
                if exit_code == EXIT_FATAL:
                    grace = min(grace, 10.0)
                with contextlib.suppress(Exception):
                    await manager.shutdown(grace=grace)
                if manager.fatal_error and exit_code == EXIT_OK:
                    exit_code = EXIT_FATAL
        return exit_code
    except asyncio.CancelledError:
        return EXIT_OK
    finally:
        if telegram_started or own_telegram:
            with contextlib.suppress(Exception):
                await services.telegram.close()
        if api_ready and owns_api:
            with contextlib.suppress(Exception):
                await api.close()
        if owns_state:
            with contextlib.suppress(Exception):
                state.close()
