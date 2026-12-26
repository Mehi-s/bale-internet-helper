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

COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "نمایش راهنما"),
    ("help", "راهنمای ربات"),
    ("id", "نمایش شناسه کاربری"),
    ("ytsearch", "جستجوی ویدیو در یوتیوب"),
    ("yt", "دانلود ویدیوی یوتیوب"),
    ("audio", "دانلود صدای یوتیوب"),
    ("google", "جستجوی وب با گوگل"),
    ("ddg", "جستجوی وب با DuckDuckGo"),
    ("search", "جستجوی وب با DuckDuckGo"),
    ("tg", "دریافت آخرین پیام‌های کانال عمومی تلگرام"),
    ("github", "جستجو و دانلود از گیت‌هاب"),
    ("download", "دانلود فایل از لینک مستقیم"),
    ("read", "خواندن متن صفحه وب"),
    ("wiki", "جستجو در ویکی‌پدیای فارسی"),
    ("rss", "خواندن خوراک RSS"),
    ("status", "وضعیت درخواست‌های شما"),
    ("queue", "وضعیت صف"),
    ("cancel", "لغو درخواست"),
    ("settings", "تنظیمات کیفیت"),
)

HELP_TEXT = """راهنمای ربات دریافت محتوا

قابلیت‌ها:
• جستجو و دانلود از یوتیوب
• جستجوی وب با گوگل و DuckDuckGo
• دریافت آخرین پیام‌های کانال عمومی تلگرام (متن، عکس، ویدیو) بدون نیاز به ورود حساب تلگرام
• جستجوی مخزن‌های گیت‌هاب و دانلود کد ZIP و فایل‌های انتشار آن‌ها
• دانلود فایل از لینک مستقیم
• خواندن متن صفحه وب، جستجو در ویکی‌پدیای فارسی و خوراک RSS

دستورها:
/start یا /help — نمایش همین راهنما
/id — نمایش شناسه کاربری و گفتگو
/ytsearch عبارت — جستجوی ویدیو در یوتیوب
/yt لینک (کیفیت) — دانلود ویدیوی یوتیوب؛ کیفیت پیش‌فرض 480
/audio لینک — دانلود صدای یوتیوب به صورت MP3
/google عبارت — جستجوی وب با گوگل
/ddg عبارت — جستجوی وب با DuckDuckGo
/search عبارت — مثل /ddg
/tg لینک‌کانال (تعداد) — آخرین پیام‌های کانال عمومی تلگرام؛ پیش‌فرض 10 و حداکثر 50
/github عبارت یا owner/repo یا لینک — جستجو در گیت‌هاب و منوی دانلود کد ZIP و نسخه‌ها
/download لینک — دانلود فایل از لینک مستقیم
/read لینک — متن قابل خواندن صفحه به همراه فایل متنی
/wiki عبارت — خلاصه مقاله ویکی‌پدیای فارسی
/rss لینک (تعداد) — تیترهای خوراک RSS
/status — وضعیت درخواست‌های شما
/queue — وضعیت صف
/cancel (شناسه) — لغو درخواست در حال انجام یا در انتظار
/settings (کیفیت) — مشاهده یا تغییر کیفیت پیش‌فرض ویدیو

نمونه‌ها:
/ytsearch آموزش پایتون
/yt https://www.youtube.com/watch?v=example 720
/audio https://youtu.be/example
/tg https://t.me/examplechannel 20
/google قیمت دلار
/github yt-dlp
/download https://example.com/file.pdf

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
• این سرویس تضمینی نیست و ممکن است برخی سرویس‌ها موقتاً در دسترس نباشند."""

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

GITHUB_HELP = """گیت‌هاب — جستجو و دانلود

• /github عبارت — جستجوی مخزن در گیت‌هاب
• /github owner/repo — باز کردن منوی یک مخزن
• /github لینک مخزن — باز کردن منو با لینک github.com
• /github لینک releases — نمایش مستقیم نسخه‌های انتشار

در منوی هر مخزن می‌توانید کد ZIP شاخه پیش‌فرض یا کد منبع هر نسخه را دانلود کنید.
در بخش نسخه‌ها می‌توانید فایل‌های پیوست هر انتشار را ببینید و دانلود کنید.
از /gh هم می‌توانید به عنوان میانبر استفاده کنید."""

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


def _is_page(value: object, low: int, high: int) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 3 and low <= int(value) <= high


def _clean_back(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    cid = raw.get("cid")
    page = raw.get("page", 1)
    if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", cid):
        return None
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 10:
        return None
    return {"cid": cid, "page": page}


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

    async def _reply(self, chat_id: int, text: str, *, max_chunks: int = 10) -> None:
        await self.delivery.send_text(chat_id, text, max_chunks=max_chunks)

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
        command, args = _parse_command(text) if isinstance(text, str) else (None, "")
        if command == "id":
            await self._reply(
                chat_id,
                f"شناسه کاربری شما: {user_id}\nشناسه گفتگو: {chat_id}",
            )
            return
        private = _is_private_chat(chat, user_id, chat_id)
        if not private:
            if command in {"start", "help"}:
                await self._reply(chat_id, "لطفاً ربات را در گفتگوی خصوصی با خودتان استفاده کنید.")
            return
        if user_id not in self.config.allowed_user_ids:
            await self._reply(
                chat_id,
                f"دسترسی شما به این ربات مجاز نیست.\nشناسه کاربری شما: {user_id}\n"
                "برای دریافت دسترسی، این شناسه را به مدیر ربات بدهید.",
            )
            return
        if not isinstance(text, str) or not text.strip():
            await self._reply(chat_id, "فقط پیام متنی و دستورها پشتیبانی می‌شوند. برای راهنما /help را بفرستید.")
            return
        if command is None:
            await self._reply(chat_id, "دستور شناسایی نشد. برای راهنما /help را بفرستید.")
            return
        await self._dispatch_command(command, args, update_id, user_id, chat_id)

    async def _dispatch_command(
        self,
        command: str,
        args: str,
        update_id: int,
        user_id: int,
        chat_id: int,
    ) -> None:
        if command in {"start", "help"}:
            await self._reply(chat_id, HELP_TEXT, max_chunks=5)
            return
        if command == "status":
            await self._cmd_status(user_id, chat_id)
            return
        if command == "queue":
            await self._cmd_queue(chat_id)
            return
        if command == "cancel":
            await self._cmd_cancel(args, user_id, chat_id)
            return
        if command == "settings":
            await self._cmd_settings(args, user_id, chat_id)
            return
        if command == "ytsearch":
            query = " ".join(args.split())
            if not query:
                await self._reply(chat_id, "استفاده: /ytsearch عبارت")
                return
            if len(query) > 300:
                await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
                return
            await self._submit(user_id=user_id, chat_id=chat_id, kind="yt_search", args={"query": query}, update_id=update_id)
            return
        if command == "yt":
            parts = args.split()
            if not parts or len(parts) > 2:
                await self._reply(chat_id, "استفاده: /yt لینک (کیفیت)\nمثال: /yt https://www.youtube.com/watch?v=example 720")
                return
            try:
                url = normalize_video_url(parts[0])
                quality = parse_quality(parts[1]) if len(parts) == 2 else self.state.get_quality(user_id, "480")
            except YouTubeError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="youtube",
                args={"url": url, "kind": "video", "quality": quality},
                update_id=update_id,
            )
            return
        if command == "audio":
            parts = args.split()
            if len(parts) != 1:
                await self._reply(chat_id, "استفاده: /audio لینک")
                return
            try:
                url = normalize_video_url(parts[0])
            except YouTubeError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="youtube",
                args={"url": url, "kind": "audio", "quality": "best"},
                update_id=update_id,
            )
            return
        if command in {"google", "ddg", "search"}:
            query = " ".join(args.split())
            if not query:
                await self._reply(chat_id, f"استفاده: /{command} عبارت")
                return
            if len(query) > 300:
                await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
                return
            engine = "google" if command == "google" else "duckduckgo"
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="search",
                args={"engine": engine, "query": query},
                update_id=update_id,
            )
            return
        if command == "tg":
            parts = args.split()
            if not parts or len(parts) > 2:
                await self._reply(chat_id, "استفاده: /tg لینک‌کانال (تعداد)\nمثال: /tg https://t.me/examplechannel 20")
                return
            try:
                url = parse_channel_url(parts[0])
                count = parse_channel_count(
                    parts[1] if len(parts) == 2 else None,
                    default=min(10, self.config.max_telegram_messages),
                    maximum=self.config.max_telegram_messages,
                )
            except TelegramError as exc:
                await self._reply(chat_id, safe_text(exc.message, limit=500))
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="tg",
                args={"url": url, "count": count},
                update_id=update_id,
            )
            return
        if command in {"github", "gh"}:
            await self._cmd_github(args, user_id, chat_id)
            return
        if command in {"download", "read"}:
            url = _basic_http_url(args)
            if url is None:
                await self._reply(chat_id, f"استفاده: /{command} لینک معتبر http یا https")
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind=command,
                args={"url": url},
                update_id=update_id,
            )
            return
        if command == "wiki":
            query = " ".join(args.split())
            if not query:
                await self._reply(chat_id, "استفاده: /wiki عبارت")
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="wiki",
                args={"query": query[:200]},
                update_id=update_id,
            )
            return
        if command == "rss":
            parts = args.split()
            if not parts or len(parts) > 2:
                await self._reply(chat_id, "استفاده: /rss لینک‌خوراک (تعداد)")
                return
            url = _basic_http_url(parts[0])
            if url is None:
                await self._reply(chat_id, "نشانی خوراک باید یک لینک معتبر http یا https باشد.")
                return
            try:
                count = parse_count(
                    parts[1] if len(parts) == 2 else None,
                    default=min(10, self.config.max_rss_entries),
                    maximum=self.config.max_rss_entries,
                )
            except ValueError:
                await self._reply(chat_id, f"تعداد آیتم‌ها باید بین ۱ تا {self.config.max_rss_entries} باشد.")
                return
            await self._submit(
                user_id=user_id,
                chat_id=chat_id,
                kind="rss",
                args={"url": url, "count": count},
                update_id=update_id,
            )
            return
        await self._reply(chat_id, "دستور ناشناخته است. برای راهنما /help را بفرستید.")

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
                f"درخواست ثبت شد.\nشناسه: {job_id}\nبرای مشاهده وضعیت /status را بفرستید.",
            )
            return job_id
        await self._reply(chat_id, "این درخواست قبلاً ثبت شده است.")
        return None

    async def _cmd_status(self, user_id: int, chat_id: int) -> None:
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

    async def _cmd_queue(self, chat_id: int) -> None:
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
        lines.extend(["", "برای لغو درخواست خودتان: /cancel شناسه"])
        await self._reply(chat_id, "\n".join(lines))

    async def _cmd_cancel(self, args: str, user_id: int, chat_id: int) -> None:
        parts = args.split()
        if len(parts) > 1:
            await self._reply(chat_id, "استفاده: /cancel (شناسه)")
            return
        target = parts[0] if parts else None
        if target is not None and (len(target) > 40 or not target.isascii()):
            await self._reply(chat_id, "شناسه درخواست نامعتبر است.")
            return
        status, job_id = self.manager.cancel(user_id, target)
        if status == "cancelled":
            await self._reply(chat_id, f"درخواست {job_id} لغو شد.")
        elif status == "none":
            await self._reply(chat_id, "درخواست فعالی برای لغو ندارید.")
        elif status == "missing":
            await self._reply(chat_id, "درخواستی با این شناسه پیدا نشد.")
        elif status == "done":
            await self._reply(chat_id, "این درخواست قبلاً تکمیل شده است.")
        elif status == "failed":
            await self._reply(chat_id, "این درخواست قبلاً ناموفق بوده است.")
        else:
            await self._reply(chat_id, "این درخواست دیگر فعال نیست.")

    async def _cmd_settings(self, args: str, user_id: int, chat_id: int) -> None:
        value = args.strip()
        current = self.state.get_quality(user_id)
        if not value:
            await self._reply(
                chat_id,
                f"کیفیت پیش‌فرض ویدیوی یوتیوب: {current}\n"
                f"گزینه‌ها: {'، '.join(ALLOWED_QUALITIES)}\n"
                "برای تغییر مثال: /settings 720",
            )
            return
        try:
            quality = parse_quality(value)
        except YouTubeError as exc:
            await self._reply(chat_id, safe_text(exc.message, limit=500))
            return
        self.state.set_quality(user_id, quality)
        await self._reply(chat_id, f"کیفیت پیش‌فرض ویدیوی یوتیوب به {quality} تغییر کرد.")

    async def _cmd_github(self, args: str, user_id: int, chat_id: int) -> None:
        raw = args.strip()
        if not raw:
            await self._reply(chat_id, GITHUB_HELP, max_chunks=2)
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
            await self._github_open_ref(ref, user_id, chat_id)
            return
        query = " ".join(raw.split())
        if len(query) > 300:
            await self._reply(chat_id, "عبارت جستجو بیش از حد طولانی است.")
            return
        await self._github_search_menu(query, 1, user_id, chat_id, None)

    async def _github_open_ref(self, ref: RepoRef, user_id: int, chat_id: int) -> None:
        if ref.view == "repo":
            await self._github_repo_menu(ref.full_name, None, user_id, chat_id, None)
            return
        if ref.view == "releases":
            await self._github_releases_menu(ref.full_name, None, 1, user_id, chat_id, None)
            return
        try:
            release = await self.services.github.get_release_by_tag(ref.full_name, ref.tag or "")
        except GitHubError as exc:
            await self._reply(chat_id, safe_text(exc.message, limit=500))
            return
        repo_cid = self.state.add_choice(
            user_id=user_id,
            chat_id=chat_id,
            kind="gh",
            value={"repo": ref.full_name, "branch": None, "back": None},
        )
        value = self._release_choice_value(ref.full_name, repo_cid, 1, release)
        rel_cid = self.state.add_choice(user_id=user_id, chat_id=chat_id, kind="gh_release", value=value)
        await self._github_release_menu(rel_cid, value, user_id, chat_id, None)

    async def _show_gh_menu(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        keyboard: list[list[dict[str, Any]]],
    ) -> None:
        markup: dict[str, Any] = {"inline_keyboard": keyboard}
        if message_id is not None:
            try:
                await self.api.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                return
            except BaleError as exc:
                if exc.code == 401:
                    raise BotFatalError("bale_auth") from exc
                if "not modified" in (exc.description or "").lower():
                    return
                log.info("menu edit failed; sending a new message: code=%s", exc.code)
        await self.api.send_message(chat_id, text, reply_markup=markup)

    async def _github_failure(self, exc: GitHubError, chat_id: int, answer: Any) -> None:
        if answer is not None:
            await answer(safe_text(exc.message, limit=180), alert=True)
            return
        await self.api.send_message(chat_id, safe_text(exc.message, limit=600))

    async def _github_search_menu(
        self,
        query: str,
        page: int,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        answer: Any = None,
    ) -> None:
        try:
            result = await self.services.github.search_repositories(query, page=page, per_page=8)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, answer)
            return
        search_cid = self.state.add_choice(
            user_id=user_id, chat_id=chat_id, kind="gh_search", value={"query": result.query}
        )
        header = f"جستجوی گیت‌هاب برای: {safe_text(result.query, limit=200)}"
        if result.total_count:
            header += f"\nصفحه {result.page} — حدود {result.total_count} مخزن پیدا شد"
        else:
            header += f"\nصفحه {result.page}"
        lines = [header, ""]
        keyboard: list[list[dict[str, Any]]] = []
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
                repo_cid = self.state.add_choice(
                    user_id=user_id,
                    chat_id=chat_id,
                    kind="gh",
                    value={"repo": repo.full_name, "branch": None, "back": {"cid": search_cid, "page": result.page}},
                )
                keyboard.append([{"text": f"{index}. {repo.full_name}"[:60], "callback_data": f"gh:o:{repo_cid}"}])
                lines.append("")
            lines.append("برای دیدن منوی دانلود هر مخزن، دکمه آن را انتخاب کنید.")
        nav: list[dict[str, Any]] = []
        if result.page > 1:
            nav.append({"text": "صفحه قبل", "callback_data": f"gh:q:{search_cid}:{result.page - 1}"})
        if result.has_next:
            nav.append({"text": "صفحه بعد", "callback_data": f"gh:q:{search_cid}:{result.page + 1}"})
        if nav:
            keyboard.append(nav)
        await self._show_gh_menu(chat_id, message_id, "\n".join(lines), keyboard)
        if answer is not None:
            await answer()

    async def _github_repo_menu(
        self,
        full_name: str,
        back: dict[str, Any] | None,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        answer: Any = None,
    ) -> None:
        try:
            repo = await self.services.github.get_repo(full_name)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, answer)
            return
        stored_back = _clean_back(back)
        repo_cid = self.state.add_choice(
            user_id=user_id,
            chat_id=chat_id,
            kind="gh",
            value={"repo": repo.full_name, "branch": repo.default_branch, "back": stored_back},
        )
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
        lines.extend(["", "یکی از گزینه‌های زیر را انتخاب کنید:"])
        branch_label = safe_text(repo.default_branch, limit=30)
        keyboard: list[list[dict[str, Any]]] = [
            [
                {
                    "text": f"دانلود کد ZIP (شاخه {branch_label})"[:64],
                    "callback_data": f"gh:z:{repo_cid}",
                    "style": "primary",
                }
            ],
            [{"text": "نسخه‌ها و فایل‌ها", "callback_data": f"gh:l:{repo_cid}:1"}],
        ]
        if stored_back is not None:
            keyboard.append(
                [{"text": "بازگشت به نتایج", "callback_data": f"gh:q:{stored_back['cid']}:{stored_back['page']}"}]
            )
        if html_url:
            keyboard.append([{"text": "باز کردن در گیت‌هاب", "url": html_url}])
        await self._show_gh_menu(chat_id, message_id, "\n".join(lines), keyboard)
        if answer is not None:
            await answer()

    async def _github_releases_menu(
        self,
        full_name: str,
        repo_cid: str | None,
        page: int,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        answer: Any = None,
    ) -> None:
        if split_full_name(full_name) is None:
            await self._github_failure(GitHubError("نام مخزن گیت‌هاب نامعتبر است."), chat_id, answer)
            return
        per_page = 6
        try:
            releases = await self.services.github.list_releases(full_name, page=page, per_page=per_page)
        except GitHubError as exc:
            await self._github_failure(exc, chat_id, answer)
            return
        has_next = len(releases) == per_page
        if page > 1 and not releases:
            if answer is not None:
                await answer("نسخه بیشتری وجود ندارد.")
            return
        if not isinstance(repo_cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", repo_cid):
            repo_cid = self.state.add_choice(
                user_id=user_id,
                chat_id=chat_id,
                kind="gh",
                value={"repo": full_name, "branch": None, "back": None},
            )
        lines = [f"نسخه‌های انتشار `{full_name}`", f"صفحه {page}", ""]
        keyboard: list[list[dict[str, Any]]] = []
        if not releases:
            lines.append("این مخزن هنوز نسخه انتشار (Release) ندارد.")
            lines.append("از منوی مخزن می‌توانید کد ZIP شاخه پیش‌فرض را دانلود کنید.")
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
                value = self._release_choice_value(full_name, repo_cid, page, release)
                rel_cid = self.state.add_choice(user_id=user_id, chat_id=chat_id, kind="gh_release", value=value)
                keyboard.append(
                    [
                        {
                            "text": f"{index}. {safe_text(release.title or release.tag, limit=55)}",
                            "callback_data": f"gh:d:{rel_cid}",
                        }
                    ]
                )
            lines.extend(["", "برای دیدن فایل‌ها و دانلود، نسخه مورد نظر را انتخاب کنید."])
        nav: list[dict[str, Any]] = []
        if page > 1:
            nav.append({"text": "صفحه قبل", "callback_data": f"gh:l:{repo_cid}:{page - 1}"})
        if has_next:
            nav.append({"text": "صفحه بعد", "callback_data": f"gh:l:{repo_cid}:{page + 1}"})
        if nav:
            keyboard.append(nav)
        keyboard.append([{"text": "بازگشت به مخزن", "callback_data": f"gh:o:{repo_cid}"}])
        releases_url = safe_url(f"https://github.com/{full_name}/releases")
        if releases_url:
            keyboard.append([{"text": "صفحه نسخه‌ها در گیت‌هاب", "url": releases_url}])
        await self._show_gh_menu(chat_id, message_id, "\n".join(lines), keyboard)
        if answer is not None:
            await answer()

    @staticmethod
    def _release_choice_value(full_name: str, repo_cid: str, page: int, release: Release) -> dict[str, Any]:
        return {
            "repo": full_name,
            "repo_cid": repo_cid,
            "page": page,
            "tag": release.tag,
            "title": release.title,
            "prerelease": release.prerelease,
            "published_at": release.published_at,
            "html_url": release.html_url,
            "body": release.body[:1200],
            "assets": [
                {"name": asset.name, "size": asset.size, "url": asset.download_url}
                for asset in release.assets[:50]
            ],
        }

    async def _github_release_menu(
        self,
        rel_cid: str,
        value: dict[str, Any],
        user_id: int,
        chat_id: int,
        message_id: int | None,
        answer: Any = None,
    ) -> None:
        repo = value.get("repo")
        tag = value.get("tag")
        if split_full_name(repo) is None or not isinstance(tag, str) or not tag:
            await self._github_failure(
                GitHubError("این انتخاب دیگر معتبر نیست؛ دوباره /github را بفرستید."), chat_id, answer
            )
            return
        assert isinstance(repo, str)
        repo_cid = value.get("repo_cid")
        if not isinstance(repo_cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", repo_cid):
            repo_cid = ""
        page = value.get("page")
        if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 50:
            page = 1
        title = value.get("title") if isinstance(value.get("title"), str) else ""
        body = value.get("body") if isinstance(value.get("body"), str) else ""
        raw_html = value.get("html_url")
        html_url = safe_url(raw_html if isinstance(raw_html, str) else "") or safe_url(
            f"https://github.com/{repo}/releases/tag/{quote(tag, safe='/')}"
        )
        assets: list[dict[str, Any]] = []
        raw_assets = value.get("assets")
        if isinstance(raw_assets, list):
            for item in raw_assets[:50]:
                if not isinstance(item, dict):
                    continue
                name = safe_filename(item.get("name") if isinstance(item.get("name"), str) else "", "")
                url = validate_asset_url(item.get("url"))
                if not name or not url:
                    continue
                size = item.get("size")
                size_value = size if isinstance(size, int) and not isinstance(size, bool) else 0
                assets.append({"name": name, "size": max(0, size_value), "url": url})
        lines = [f"نسخه «{safe_text(title or tag, limit=120)}» از `{repo}`", ""]
        meta = [f"تگ: {safe_text(tag, limit=80)}"]
        published = value.get("published_at")
        if isinstance(published, str) and published:
            meta.append(f"تاریخ انتشار: {safe_text(published[:10], limit=20)}")
        if value.get("prerelease") is True:
            meta.append("پیش‌انتشار")
        lines.append(" | ".join(meta))
        if html_url:
            lines.append(f"لینک: [مشاهده]({html_url})")
        if body.strip():
            lines.extend(["", "توضیحات:", safe_text(body, limit=700)])
        lines.append("")
        keyboard: list[list[dict[str, Any]]] = []
        if not assets:
            lines.append("این نسخه فایل پیوست ندارد؛ می‌توانید کد منبع همین نسخه را به صورت ZIP دانلود کنید.")
        else:
            downloadable = [
                (index, asset) for index, asset in enumerate(assets) if asset["size"] <= self.config.max_file_bytes
            ]
            oversized = len(assets) - len(downloadable)
            lines.append(f"فایل‌های پیوست ({len(assets)}):")
            for slot, (index, asset) in enumerate(downloadable[:12], start=1):
                lines.append(f"{slot}. {safe_text(asset['name'], limit=100)} — {format_size(asset['size'])}")
                label = f"دانلود {asset['name']} ({format_size(asset['size'])})"[:60]
                keyboard.append(
                    [{"text": label, "callback_data": f"gh:a:{rel_cid}:{index}", "style": "primary"}]
                )
            if len(downloadable) > 12:
                lines.append(f"و {len(downloadable) - 12} فایل دیگر که برای دیدن آن‌ها به صفحه گیت‌هاب این نسخه بروید.")
            if oversized:
                lines.append(
                    f"{oversized} فایل بزرگ‌تر از سقف مجاز دانلود "
                    f"({format_size(self.config.max_file_bytes)}) است."
                )
            if not downloadable:
                lines.extend(["", "هیچ‌کدام از فایل‌های پیوست قابل دانلود نیست؛ فقط کد منبع قابل دریافت است."])
        keyboard.append([{"text": "دانلود کد منبع این نسخه (ZIP)", "callback_data": f"gh:s:{rel_cid}"}])
        if repo_cid:
            keyboard.append([{"text": "بازگشت به نسخه‌ها", "callback_data": f"gh:l:{repo_cid}:{page}"}])
        if html_url:
            keyboard.append([{"text": "باز کردن نسخه در گیت‌هاب", "url": html_url}])
        await self._show_gh_menu(chat_id, message_id, "\n".join(lines), keyboard)
        if answer is not None:
            await answer()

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
        answer: Any,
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
            await answer(safe_text(exc.message, limit=180), alert=True)
            await self._reply(chat_id, safe_text(exc.message, limit=500))
            return
        if not created:
            await answer("این درخواست قبلاً ثبت شده است.")
            return
        await answer("دانلود در صف قرار گرفت.")
        await self._reply(
            chat_id,
            f"دانلود {label} ثبت شد: {safe_text(title, limit=200)}\n"
            f"شناسه: {job_id}\nبرای مشاهده وضعیت /status را بفرستید.",
        )

    async def _handle_github_callback(
        self,
        update_id: int,
        parts: list[str],
        user_id: int,
        chat_id: int,
        message_id: int | None,
        answer: Any,
    ) -> None:
        if len(parts) not in {3, 4}:
            await answer("این دکمه دیگر فعال نیست.", alert=True)
            return
        op, cid = parts[1], parts[2]
        extra = parts[3] if len(parts) == 4 else None
        if not cid or len(cid) > 32:
            await answer("این دکمه دیگر فعال نیست.", alert=True)
            return
        expired = "این انتخاب منقضی شده است؛ دوباره /github را بفرستید."
        if op == "q":
            if extra is None or not _is_page(extra, 1, 10):
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh_search" else None
            query = value.get("query") if isinstance(value, dict) else None
            if not isinstance(query, str) or not query:
                await answer(expired, alert=True)
                return
            await self._github_search_menu(query, int(extra), user_id, chat_id, message_id, answer)
            return
        if op == "o":
            if extra is not None:
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh" else None
            repo = value.get("repo") if isinstance(value, dict) else None
            if split_full_name(repo) is None:
                await answer(expired, alert=True)
                return
            assert isinstance(repo, str)
            await self._github_repo_menu(repo, _clean_back(value.get("back")), user_id, chat_id, message_id, answer)
            return
        if op == "l":
            if extra is None or not _is_page(extra, 1, 50):
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh" else None
            repo = value.get("repo") if isinstance(value, dict) else None
            if split_full_name(repo) is None:
                await answer(expired, alert=True)
                return
            assert isinstance(repo, str)
            await self._github_releases_menu(repo, cid, int(extra), user_id, chat_id, message_id, answer)
            return
        if op == "d":
            if extra is not None:
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh_release" else None
            if not isinstance(value, dict):
                await answer(expired, alert=True)
                return
            await self._github_release_menu(cid, value, user_id, chat_id, message_id, answer)
            return
        if op == "z":
            if extra is not None:
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh" else None
            repo = value.get("repo") if isinstance(value, dict) else None
            branch = value.get("branch") if isinstance(value, dict) else None
            if (
                split_full_name(repo) is None
                or not isinstance(branch, str)
                or not branch
                or len(branch) > 200
            ):
                await answer("این انتخاب دیگر معتبر نیست؛ دوباره منوی مخزن را باز کنید.", alert=True)
                return
            assert isinstance(repo, str)
            await self._enqueue_github_job(
                update_id=update_id,
                user_id=user_id,
                chat_id=chat_id,
                kind="gh_zip",
                args={"repo": repo, "ref_type": "branch", "ref": branch},
                label="کد ZIP",
                title=f"{repo} ({branch})",
                answer=answer,
            )
            return
        if op in {"s", "a"}:
            choice = self.state.get_choice(cid, user_id=user_id, chat_id=chat_id)
            value = choice.get("value") if choice and choice.get("kind") == "gh_release" else None
            if not isinstance(value, dict):
                await answer(expired, alert=True)
                return
            repo = value.get("repo")
            tag = value.get("tag")
            if split_full_name(repo) is None or not isinstance(tag, str) or not tag:
                await answer(expired, alert=True)
                return
            assert isinstance(repo, str)
            if op == "s":
                if extra is not None:
                    await answer("این دکمه دیگر فعال نیست.", alert=True)
                    return
                await self._enqueue_github_job(
                    update_id=update_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    kind="gh_zip",
                    args={"repo": repo, "ref_type": "tag", "ref": tag},
                    label="کد ZIP نسخه",
                    title=f"{repo} @ {tag}",
                    answer=answer,
                )
                return
            if extra is None or not _is_page(extra, 0, 49):
                await answer("این دکمه دیگر فعال نیست.", alert=True)
                return
            raw_assets = value.get("assets")
            index = int(extra)
            asset = raw_assets[index] if isinstance(raw_assets, list) and index < len(raw_assets) else None
            if not isinstance(asset, dict):
                await answer(expired, alert=True)
                return
            url = validate_asset_url(asset.get("url"))
            raw_name = asset.get("name")
            if not url or not isinstance(raw_name, str) or not raw_name.strip():
                await answer("این انتخاب دیگر معتبر نیست؛ دوباره منوی نسخه‌ها را باز کنید.", alert=True)
                return
            raw_size = asset.get("size")
            size = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
            if size > self.config.max_file_bytes:
                await answer("حجم این فایل از سقف مجاز دانلود بیشتر است.", alert=True)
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
                answer=answer,
            )
            return
        await answer("این دکمه دیگر فعال نیست.", alert=True)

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
        data = callback.get("data")
        raw_message_id = message.get("message_id")
        message_id = raw_message_id if isinstance(raw_message_id, int) and not isinstance(raw_message_id, bool) else None
        parts = data.split(":") if isinstance(data, str) and data and len(data.encode("utf-8")) <= 64 else []
        if parts and parts[0] == "gh":
            await self._handle_github_callback(update_id, parts, user_id, chat_id, message_id, answer)
            return
        if len(parts) != 3 or parts[0] != "yt" or parts[2] not in {"v", "a"}:
            await answer("این دکمه دیگر فعال نیست.", alert=True)
            return
        choice_id, mode = parts[1], parts[2]
        choice = self.state.get_choice(choice_id, user_id=user_id, chat_id=chat_id)
        if choice is None or choice.get("kind") != "yt":
            await answer("این انتخاب منقضی شده است؛ دوباره /ytsearch بفرستید.", alert=True)
            return
        value = choice.get("value") if isinstance(choice.get("value"), dict) else {}
        stored_url = value.get("url")
        try:
            if not isinstance(stored_url, str):
                raise YouTubeError("نشانی ویدیو نامعتبر است.")
            url = normalize_video_url(stored_url)
        except YouTubeError:
            self.state.delete_choice(choice_id)
            await answer("این انتخاب دیگر معتبر نیست؛ دوباره /ytsearch بفرستید.", alert=True)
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
            message_text = safe_text(exc.message, limit=500)
            await answer(safe_text(exc.message, limit=180), alert=True)
            await self._reply(chat_id, message_text)
            return
        self.state.delete_choice(choice_id)
        if not created:
            await answer("این درخواست قبلاً ثبت شده است.")
            return
        await answer("دانلود در صف قرار گرفت.")
        label = "ویدیو" if kind == "video" else "صدا"
        title = safe_text(value.get("title") or "ویدیوی یوتیوب", limit=200)
        await self._reply(
            chat_id,
            f"دانلود {label} ثبت شد: {title}\nشناسه: {job_id}\nبرای مشاهده وضعیت /status را بفرستید.",
        )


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
            await api.set_commands(COMMANDS)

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
