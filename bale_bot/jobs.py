from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .api import BaleError
from .config import Config
from .delivery import Delivery, format_size, safe_text, safe_url
from .http import FetchError, download_public, safe_filename
from .menu import menu_keyboard, session_keyboard
from .services.github import GitHubError
from .services.reader import ReaderError
from .services.rss import RSSError
from .services.search import SearchError
from .services.telegram import TelegramAuthError, TelegramError, parse_channel_count
from .services.wiki import WikiError
from .services.youtube import YouTubeError, parse_quality
from .state import State

log = logging.getLogger(__name__)

SERVICE_ERRORS = (
    YouTubeError,
    TelegramError,
    SearchError,
    ReaderError,
    WikiError,
    RSSError,
    GitHubError,
    FetchError,
)


@dataclass(slots=True)
class Services:
    youtube: Any
    search: Any
    telegram: Any
    reader: Any
    wiki: Any
    rss: Any
    github: Any


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return "نامشخص"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_count(raw: object, *, default: int, maximum: int) -> int:
    if raw is None or str(raw).strip() == "":
        return max(1, min(default, maximum))
    text = str(raw).strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not text.isascii() or not text.isdigit():
        raise ValueError("count")
    value = int(text)
    if value < 1 or value > maximum:
        raise ValueError("count")
    return value


class JobManager:
    def __init__(
        self,
        config: Config,
        state: State,
        delivery: Delivery,
        services: Services,
        *,
        retry_delay: float = 3.0,
    ) -> None:
        self.config = config
        self.state = state
        self.delivery = delivery
        self.services = services
        self.retry_delay = retry_delay
        self.fatal_error: str | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._workers: list[asyncio.Task[None]] = []
        self._running: dict[str, asyncio.Task[None]] = {}

    @property
    def temp_root(self) -> Path:
        return self.config.temp_root

    async def start(self) -> None:
        if self._workers:
            return
        self._stopping = False
        for index in range(max(1, self.config.worker_count)):
            self._workers.append(asyncio.create_task(self._worker_loop(), name=f"worker-{index}"))
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _set_fatal(self, reason: str) -> None:
        if self.fatal_error is None:
            self.fatal_error = reason
        self._stopping = True
        self._wake.set()

    async def _worker_loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            job_id = self._claim_next()
            if job_id is None:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=2.0)
                except TimeoutError:
                    pass
                continue
            task = asyncio.create_task(self._run_job(job_id), name=f"job-{job_id}")
            self._running[job_id] = task
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                raise
            finally:
                if self._running.get(job_id) is task:
                    self._running.pop(job_id, None)
                with contextlib.suppress(BaseException):
                    task.result()
            if self.fatal_error is not None:
                return

    def _claim_next(self) -> str | None:
        if self._stopping:
            return None
        for job_id in self.state.queued_ids(limit=20):
            if self.state.claim_job(job_id):
                return job_id
        return None

    async def shutdown(self, grace: float = 60.0) -> None:
        self._stopping = True
        self._wake.set()
        running = [task for task in self._running.values() if not task.done()]
        if running:
            _, pending = await asyncio.wait(running, timeout=max(0.0, grace))
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        workers = [worker for worker in self._workers if not worker.done()]
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()
        self._running.clear()

    def cancel(self, user_id: int, job_id: str | None = None) -> tuple[str, str | None]:
        target = job_id
        if target is None:
            active = self.state.active_jobs(user_id, limit=1)
            if not active:
                return "none", None
            target = str(active[0]["id"])
        status = self.state.cancel_job(user_id, target)
        if status == "cancelled":
            task = self._running.get(target)
            if task is not None and not task.done():
                task.cancel()
        return status, target

    def enqueue(
        self,
        *,
        user_id: int,
        chat_id: int,
        kind: str,
        args: dict[str, Any],
        source_update_id: int | None = None,
    ) -> tuple[str, bool]:
        job_id, created = self.state.enqueue(
            user_id=user_id,
            chat_id=chat_id,
            kind=kind,
            args=args,
            queue_max=self.config.queue_max,
            hourly_limit=self.config.hourly_job_limit,
            source_update_id=source_update_id,
        )
        if created:
            self._wake.set()
        return job_id, created

    async def _run_job(self, job_id: str) -> None:
        job = self.state.get_job(job_id)
        if job is None or job.get("status") != "running":
            return
        workdir = self.temp_root / f"job-{job_id}"
        try:
            shutil.rmtree(workdir, ignore_errors=True)
            if job["kind"] == "tg":
                (workdir / "telegram").mkdir(parents=True, exist_ok=True)
            else:
                workdir.mkdir(parents=True, exist_ok=True)
            await self._execute_with_retries(job, workdir)
        except asyncio.CancelledError:
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    async def _execute_with_retries(self, job: dict[str, Any], workdir: Path) -> None:
        job_id = str(job["id"])
        attempt_limit = max(1, self.config.job_attempt_limit)
        while True:
            current = self.state.get_job(job_id)
            if current is None or current.get("status") != "running":
                return
            try:
                await self._execute(current, workdir)
            except asyncio.CancelledError:
                raise
            except TelegramAuthError as exc:
                message = safe_text(exc.message)
                self.state.fail_job(job_id, message)
                await self._notify_failure(current, message)
                self._set_fatal("telegram_auth")
                return
            except BaleError as exc:
                message = safe_text(exc.description)
                self.state.fail_job(job_id, message)
                if exc.code == 401:
                    self._set_fatal("bale_auth")
                    return
                if exc.code != 429:
                    # Delivery errors are not retried because a request may already have reached Bale.
                    log.warning("job %s delivery failed: code=%s", job_id, exc.code)
                return
            except SERVICE_ERRORS as exc:
                message = safe_text(exc.message)
                attempts = int(current.get("attempts") or 0)
                if exc.retryable and attempts < attempt_limit and self.state.begin_attempt(job_id):
                    self.state.set_progress(job_id, "تلاش دوباره پس از خطای موقت…")
                    await asyncio.sleep(min(self.retry_delay * attempts, 10.0))
                    continue
                self.state.fail_job(job_id, message)
                await self._notify_failure(current, message)
                return
            except Exception:
                log.exception("job %s failed unexpectedly", job_id)
                message = "خطای داخلی هنگام انجام درخواست رخ داد."
                self.state.fail_job(job_id, message)
                await self._notify_failure(current, message)
                return
            else:
                self.state.complete_job(job_id)
                return

    async def _notify_failure(self, job: dict[str, Any], message: str) -> None:
        text = f"انجام درخواست ناموفق بود:\n{safe_text(message, limit=1500)}"
        try:
            await self.delivery.send_text(int(job["chat_id"]), text, reply_markup=menu_keyboard())
        except BaleError as exc:
            if exc.code == 401:
                self._set_fatal("bale_auth")
            log.warning("could not send failure notice: code=%s", exc.code)
        except Exception:
            log.warning("could not send failure notice")

    async def _execute(self, job: dict[str, Any], workdir: Path) -> None:
        kind = str(job["kind"])
        args = job.get("args") if isinstance(job.get("args"), dict) else {}
        handler = getattr(self, f"_job_{kind}", None)
        if handler is None:
            raise ValueError(f"unsupported job kind: {kind}")
        await handler(job, args, workdir)

    async def _job_yt_search(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        query = " ".join(str(args.get("query") or "").split())
        items = await self.services.youtube.search(query)
        if not items:
            raise YouTubeError("نتیجه‌ای برای این جستجو پیدا نشد.")
        lines = [f"نتایج جستجوی یوتیوب برای: {safe_text(query, limit=200)}", ""]
        rows: list[list[str]] = []
        actions: dict[str, dict[str, str]] = {}
        for index, item in enumerate(items[:8], start=1):
            url = safe_url(item.url)
            lines.append(f"{index}. {safe_text(item.title, limit=200)}")
            details = []
            if item.uploader:
                details.append(f"کانال: {safe_text(item.uploader, limit=100)}")
            details.append(f"مدت: {_format_duration(item.duration)}")
            lines.append(" | ".join(details))
            lines.append(f"لینک: [مشاهده]({url})" if url else f"لینک: {safe_text(item.url)}")
            lines.append("")
            choice_id = self.state.add_choice(
                user_id=int(job["user_id"]),
                chat_id=int(job["chat_id"]),
                kind="yt",
                value={"url": item.url, "title": item.title},
            )
            video_label = f"ویدیو {index}"
            audio_label = f"صدا {index}"
            rows.append([video_label, audio_label])
            actions[video_label] = {"op": "yt", "cid": choice_id, "mode": "v"}
            actions[audio_label] = {"op": "yt", "cid": choice_id, "mode": "a"}
        lines.append("برای دانلود، دکمه ویدیو یا صدا را از منوی پایین انتخاب کنید.")
        payload = {"actions": actions, "keyboard": rows}
        self.state.set_session(
            user_id=int(job["user_id"]),
            chat_id=int(job["chat_id"]),
            action="yt_results",
            payload=payload,
        )
        await self.delivery.send_text(
            int(job["chat_id"]),
            "\n".join(lines),
            reply_markup=session_keyboard(payload) if rows else menu_keyboard(),
        )

    async def _job_youtube(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        kind = str(args.get("kind") or "video")
        if kind not in {"video", "audio"}:
            raise YouTubeError("نوع دانلود یوتیوب نامعتبر است.")
        quality = str(args.get("quality") or "480")
        parse_quality(quality)
        job_id = str(job["id"])

        async def on_progress(text: str) -> None:
            self.state.set_progress(job_id, text)

        result = await self.services.youtube.download(
            str(args.get("url") or ""),
            workdir / "youtube",
            kind=kind,
            quality=quality,
            progress=on_progress,
        )
        label = "ویدیو" if kind == "video" else "صدا"
        caption = (
            f"{label}: {safe_text(result.title, limit=400)}\n"
            f"نام فایل: {safe_text(result.path.name, limit=180)}\n"
            f"حجم: {format_size(result.size)}"
        )
        await self.delivery.send_file(
            int(job["chat_id"]),
            result.path,
            kind=kind,
            filename=result.path.name,
            caption=caption,
        )

    async def _job_tg(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        job_id = str(job["id"])
        count = parse_channel_count(
            args.get("count"),
            default=min(10, self.config.max_telegram_messages),
            maximum=self.config.max_telegram_messages,
        )

        async def on_progress(text: str) -> None:
            self.state.set_progress(job_id, text)

        feed = await self.services.telegram.fetch_channel(
            str(args.get("url") or ""),
            count,
            workdir / "telegram",
            progress=on_progress,
        )
        header = [
            f"کانال: {safe_text(feed.title, limit=200)}",
        ]
        channel_url = safe_url(feed.url)
        if channel_url:
            header.append(f"لینک: [مشاهده]({channel_url})")
        header.append(f"تعداد پیام‌ها: {len(feed.messages)}")
        header.append("ترتیب ارسال: از قدیمی به جدید")
        await self.delivery.send_text(int(job["chat_id"]), "\n".join(header))
        for message in feed.messages:
            parts: list[str] = []
            if message.date:
                parts.append(f"تاریخ: {safe_text(message.date, limit=80)}")
            if message.text:
                parts.append(safe_text(message.text))
            for note in message.notes:
                parts.append(f"یادداشت: {safe_text(note, limit=300)}")
            if message.media:
                parts.append(f"تعداد پیوست‌ها: {len(message.media)}")
            if parts:
                await self.delivery.send_text(int(job["chat_id"]), "\n".join(parts))
            for media in message.media:
                await self.delivery.send_file(
                    int(job["chat_id"]),
                    media.path,
                    kind=media.kind,
                    filename=media.filename,
                )

    async def _job_gh_zip(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        job_id = str(job["id"])
        full_name = str(args.get("repo") or "")
        ref_type = str(args.get("ref_type") or "branch")
        ref = str(args.get("ref") or "")
        if ref_type not in {"branch", "tag"}:
            raise GitHubError("نوع مرجع گیت‌هاب نامعتبر است.")

        def on_progress(size: int) -> None:
            self.state.set_progress(job_id, f"دانلود کد ZIP: {format_size(size)}")

        result = await self.services.github.download_archive(
            full_name,
            ref_type=ref_type,
            ref=ref,
            directory=workdir / "github",
            max_bytes=self.config.max_file_bytes,
            progress=on_progress,
        )
        label = "شاخه" if ref_type == "branch" else "تگ"
        caption = (
            f"کد ZIP مخزن: {safe_text(full_name, limit=120)}\n"
            f"{label}: {safe_text(ref, limit=100)}\n"
            f"نام فایل: {safe_text(result.filename, limit=160)}\n"
            f"حجم: {format_size(result.size)}"
        )
        await self.delivery.send_file(
            int(job["chat_id"]),
            result.path,
            kind="document",
            filename=result.filename,
            caption=caption,
        )

    async def _job_gh_asset(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        job_id = str(job["id"])
        full_name = str(args.get("repo") or "")
        tag = str(args.get("tag") or "")
        url = str(args.get("url") or "")
        name = str(args.get("name") or "")

        def on_progress(size: int) -> None:
            self.state.set_progress(job_id, f"دانلود فایل انتشار: {format_size(size)}")

        result = await self.services.github.download_asset(
            url,
            workdir / "github",
            filename=name,
            max_bytes=self.config.max_file_bytes,
            progress=on_progress,
        )
        caption = (
            f"فایل انتشار {safe_text(tag, limit=80)} از {safe_text(full_name, limit=120)}\n"
            f"نام فایل: {safe_text(result.filename, limit=160)}\n"
            f"حجم: {format_size(result.size)}\n"
            f"SHA-256: {result.sha256}"
        )
        await self.delivery.send_file(
            int(job["chat_id"]),
            result.path,
            kind="document",
            filename=result.filename,
            caption=caption,
        )

    async def _job_download(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        url = str(args.get("url") or "").strip()
        result = await download_public(
            url,
            workdir / "download",
            max_bytes=self.config.max_file_bytes,
            timeout=900,
        )
        source_url = safe_url(url)
        lines = [
            "فایل دریافت شد:",
            f"نام: {safe_text(result.filename, limit=150)}",
            f"حجم: {format_size(result.size)}",
            f"SHA-256: {result.sha256}",
        ]
        if source_url:
            lines.append(f"منبع: {source_url}")
        await self.delivery.send_file(
            int(job["chat_id"]),
            result.path,
            filename=result.filename,
            caption="\n".join(lines),
        )

    async def _job_read(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        result = await self.services.reader.read(str(args.get("url") or ""))
        heading = f"عنوان: {safe_text(result.title, limit=300)}"
        source_url = safe_url(result.final_url)
        if source_url:
            heading += f"\nلینک: [مشاهده]({source_url})"
        excerpt_source = result.text[:3000].rstrip()
        out = [heading]
        if excerpt_source:
            out.extend(["", safe_text(excerpt_source)])
        if result.truncated or len(result.text) > len(excerpt_source):
            out.extend(["", "متن کامل‌تر به صورت فایل متنی ارسال می‌شود."])
        else:
            out.extend(["", "متن کامل به صورت فایل متنی ارسال می‌شود."])
        await self.delivery.send_text(int(job["chat_id"]), "\n".join(out))
        file_path = workdir / "article.txt"
        file_path.write_text(
            f"{result.title}\n{result.final_url}\n\n{result.text}",
            encoding="utf-8",
            errors="replace",
        )
        file_name = safe_filename(f"{result.title[:80]}.txt", "article.txt")
        caption = f"متن کامل: {safe_text(result.title, limit=140)}"
        await self.delivery.send_file(
            int(job["chat_id"]),
            file_path,
            kind="document",
            filename=file_name,
            caption=caption,
        )

    async def _job_wiki(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        query = " ".join(str(args.get("query") or "").split())
        result = await self.services.wiki.lookup(query)
        out = [f"ویکی‌پدیا: {safe_text(result.title, limit=200)}", "", safe_text(result.extract)]
        if result.truncated:
            out.extend(["", "متن به دلیل طولانی بودن کوتاه شده است."])
        wiki_url = safe_url(result.url)
        if wiki_url:
            out.extend(["", f"لینک: [مشاهده]({wiki_url})"])
        await self.delivery.send_text(int(job["chat_id"]), "\n".join(out))

    async def _job_rss(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        try:
            count = parse_count(args.get("count"), default=min(10, self.config.max_rss_entries),
                                maximum=self.config.max_rss_entries)
        except ValueError as exc:
            raise RSSError(f"تعداد آیتم‌ها باید بین ۱ تا {self.config.max_rss_entries} باشد.") from exc
        feed = await self.services.rss.fetch(str(args.get("url") or "").strip(), limit=count)
        lines = [f"خوراک: {safe_text(feed.title, limit=200)}", f"تعداد آیتم‌ها: {len(feed.items)}", ""]
        for index, item in enumerate(feed.items, start=1):
            lines.append(f"{index}. {safe_text(item.title, limit=300)}")
            if item.published:
                lines.append(f"تاریخ: {safe_text(item.published, limit=80)}")
            if item.summary:
                lines.append(safe_text(item.summary, limit=500))
            item_url = safe_url(item.url)
            if item_url:
                lines.append(f"لینک: [مشاهده]({item_url})")
            lines.append("")
        await self.delivery.send_text(int(job["chat_id"]), "\n".join(lines))

    async def _job_search(self, job: dict[str, Any], args: dict[str, Any], workdir: Path) -> None:
        query = " ".join(str(args.get("query") or "").split())
        engine = str(args.get("engine") or "duckduckgo")
        if engine == "google":
            response = await self.services.search.google(query)
        elif engine == "duckduckgo":
            response = await self.services.search.duckduckgo(query)
        else:
            raise SearchError("موتور جستجوی انتخاب‌شده پشتیبانی نمی‌شود.")
        lines = [
            f"جستجو در {safe_text(response.label)} برای: {safe_text(query, limit=200)}",
            "",
        ]
        for index, item in enumerate(response.results, start=1):
            lines.append(f"{index}. {safe_text(item.title, limit=200)}")
            if item.source:
                lines.append(f"منبع: {safe_text(item.source, limit=120)}")
            if item.snippet:
                lines.append(safe_text(item.snippet, limit=500))
            item_url = safe_url(item.url)
            if item_url:
                lines.append(f"لینک: [مشاهده]({item_url})")
            lines.append("")
        await self.delivery.send_text(int(job["chat_id"]), "\n".join(lines))


__all__ = ["JobManager", "Services"]
