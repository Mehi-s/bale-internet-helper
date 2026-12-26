from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

from .api import BaleAPI, BaleError
from .config import ALLOWED_QUALITIES, Config
from .delivery import Delivery, safe_text
from .jobs import JobManager, Services, parse_count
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
}

STATUS_LABELS = {
    "queued": "در انتظار",
    "running": "در حال اجرا",
    "done": "انجام شد",
    "failed": "ناموفق",
    "cancelled": "لغو شد",
}

_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.DOTALL)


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
        parts = data.split(":") if isinstance(data, str) and len(data) <= 80 else []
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
