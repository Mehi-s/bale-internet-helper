from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..config import ALLOWED_QUALITIES
from .invidious import (
    InvidiousClient,
    InvidiousRejected,
    InvidiousTooLarge,
    InvidiousUnavailable,
    InvidiousVideo,
    select_download_plan,
)

log = logging.getLogger(__name__)

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
INVIDIOUS_UNAVAILABLE_MESSAGE = (
    "مسیر جایگزین یوتیوب در دسترس نیست یا این ویدیو از طریق آن قابل دریافت نیست؛ کمی بعد دوباره تلاش کنید."
)


class YouTubeError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, kind: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.kind = kind


@dataclass(frozen=True, slots=True)
class VideoInfo:
    video_id: str
    title: str
    duration: int
    uploader: str
    webpage_url: str


@dataclass(frozen=True, slots=True)
class SearchItem:
    video_id: str
    title: str
    duration: int | None
    uploader: str
    url: str


@dataclass(frozen=True, slots=True)
class DownloadedVideo:
    path: Path
    title: str
    size: int
    kind: str


def normalize_digits(value: str) -> str:
    return value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))


def normalize_video_url(raw: str) -> str:
    text = raw.strip()
    if not text or len(text) > 500 or any(ord(ch) < 32 for ch in text):
        raise YouTubeError("نشانی ویدیو نامعتبر است.")
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"}:
        raise YouTubeError("فقط نشانی‌های یوتیوب پذیرفته می‌شوند.")
    if parts.username is not None or parts.password is not None or parts.port is not None:
        raise YouTubeError("نشانی ویدیو نامعتبر است.")
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_HOSTS:
        raise YouTubeError("فقط نشانی‌های یوتیوب پذیرفته می‌شوند.")
    video_id = ""
    path = parts.path.rstrip("/")
    if host == "youtu.be":
        segments = [segment for segment in path.split("/") if segment]
        if len(segments) == 1:
            video_id = segments[0]
    elif path == "/watch":
        values = parse_qs(parts.query).get("v", [])
        if values:
            video_id = values[0]
    else:
        for prefix in ("/shorts/", "/embed/", "/live/"):
            if path.startswith(prefix):
                remainder = path[len(prefix) :]
                if remainder and "/" not in remainder:
                    video_id = remainder
                break
    if not VIDEO_ID.fullmatch(video_id):
        raise YouTubeError("شناسه ویدیوی یوتیوب در نشانی پیدا نشد.")
    return f"https://www.youtube.com/watch?v={video_id}"


def parse_quality(raw: str | None, default: str = "480") -> str:
    value = normalize_digits((raw or "").strip().lower()).removesuffix("p")
    if not value:
        value = default
    if value not in ALLOWED_QUALITIES:
        raise YouTubeError("کیفیت باید یکی از 144، 240، 360، 480، 720، 1080 یا best باشد.")
    return value


def video_format_selector(quality: str) -> str:
    if quality == "best":
        return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
    height = int(quality)
    return (
        f"bv*[height<=?{height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<=?{height}]+ba/b[height<=?{height}]/b"
    )


def _human_failure(stderr: str, *, timeout: bool = False) -> YouTubeError:
    text = stderr.lower()
    if timeout:
        return YouTubeError("مهلت دریافت از یوتیوب به پایان رسید.", retryable=True)
    if "private video" in text or "video is private" in text:
        return YouTubeError("این ویدیو خصوصی است و قابل دریافت نیست.")
    if "age-restricted" in text or "confirm your age" in text or "inappropriate" in text:
        return YouTubeError("این ویدیو محدودیت سنی دارد و بدون ورود قابل دریافت نیست.")
    if "members-only" in text or "join this channel" in text:
        return YouTubeError("این ویدیو فقط برای اعضای کانال در دسترس است.")
    if "not available in your country" in text or "geo restrict" in text:
        return YouTubeError("این ویدیو در منطقه اجرای ربات در دسترس نیست.")
    if "ffmpeg" in text and ("not found" in text or "not installed" in text):
        return YouTubeError("FFmpeg روی اجراکننده نصب نیست.")
    if "cookie" in text and ("invalid" in text or "expired" in text or "could not" in text):
        return YouTubeError("کوکی یوتیوب معتبر نیست.")
    if (
        "sign in to confirm" in text
        or "not a bot" in text
        or "failed to bypass" in text
        or "failed to extract any player response" in text
        or "login_required" in text
    ):
        return YouTubeError(
            "یوتیوب این درخواست را به تأیید ورود یا مقابله با ربات محدود کرده است؛ بعداً تلاش کنید.",
            retryable=True,
            kind="blocked",
        )
    if "timed out" in text or "timeout" in text:
        return YouTubeError("ارتباط با یوتیوب با مهلت زمانی قطع شد.", retryable=True)
    if "video unavailable" in text or "has been removed" in text or "this video is unavailable" in text:
        return YouTubeError("این ویدیو در دسترس نیست یا حذف شده است.")
    return YouTubeError("دریافت از یوتیوب ناموفق بود.", retryable=True)


def _safe_stem(title: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > 100:
        cleaned = cleaned[:100].rstrip(" .")
    return cleaned or "ویدیوی یوتیوب"


async def _run_ffmpeg(args: list[str], *, timeout: float) -> None:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
    except FileNotFoundError as exc:
        raise YouTubeError("FFmpeg روی اجراکننده نصب نیست.") from exc
    try:
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            await _terminate(proc)
            raise YouTubeError("مهلت پردازش نهایی ویدیو در مسیر جایگزین به پایان رسید.", retryable=True) from exc
    except BaseException:
        await _terminate(proc)
        raise
    if proc.returncode != 0:
        lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
        if lines:
            log.warning("ffmpeg failed rc=%s: %s", proc.returncode, lines[-1][:200])
        raise YouTubeError("پردازش نهایی ویدیو با FFmpeg ناموفق بود.", retryable=True)


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, TimeoutError, ProcessLookupError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    with contextlib.suppress(TimeoutError, ProcessLookupError):
        await asyncio.wait_for(proc.wait(), timeout=5)


@dataclass(frozen=True, slots=True)
class _CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


class YouTubeService:
    def __init__(
        self,
        *,
        proxy: str | None = None,
        cookies: str | None = None,
        max_duration: int = 7200,
        max_bytes: int = 200_000_000,
        search_limit: int = 8,
        download_timeout: float = 1500,
        info_timeout: float = 90,
        search_timeout: float = 60,
        python_command: Sequence[str] | None = None,
    ) -> None:
        self.proxy = proxy
        self.cookies = cookies
        self.max_duration = max_duration
        self.max_bytes = max_bytes
        self.search_limit = search_limit
        self.download_timeout = download_timeout
        self.info_timeout = info_timeout
        self.search_timeout = search_timeout
        self.python_command = tuple(python_command or (sys.executable, "-m", "yt_dlp"))
        self._cookie_file: Path | None = None
        self._invidious = InvidiousClient(proxy=proxy)
        self._invidious_ready: set[str] = set()

    def _base(self) -> list[str]:
        args = [*self.python_command, "--ignore-config", "--no-color", "--encoding", "utf-8"]
        if self.proxy:
            args.extend(["--proxy", self.proxy])
        if self._cookie_file is not None:
            args.extend(["--cookies", str(self._cookie_file)])
        return args

    def _prepare_cookies(self, directory: Path) -> None:
        if not self.cookies:
            return
        self._cookie_file = directory / ".youtube-cookies.txt"
        self._cookie_file.write_text(self.cookies, encoding="utf-8")
        with contextlib.suppress(OSError):
            self._cookie_file.chmod(0o600)

    def _clear_cookies(self) -> None:
        if self._cookie_file is not None:
            with contextlib.suppress(OSError):
                self._cookie_file.unlink()
        self._cookie_file = None

    async def _run_capture(self, args: list[str], *, timeout: float, cwd: Path | None = None) -> _CommandResult:
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd else None,
            **kwargs,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            await _terminate(proc)
            raise YouTubeError("مهلت ارتباط با یوتیوب به پایان رسید.", retryable=True) from exc
        except BaseException:
            await _terminate(proc)
            raise
        return _CommandResult(int(proc.returncode or 0), stdout, stderr)

    async def search(self, query: str) -> list[SearchItem]:
        cleaned = " ".join(query.split())
        if not cleaned:
            raise YouTubeError("عبارت جستجو خالی است.")
        if len(cleaned) > 200:
            cleaned = cleaned[:200]
        limit = self.search_limit
        args = [
            *self._base(),
            "--flat-playlist",
            "--skip-download",
            "--dump-single-json",
            "--playlist-end",
            str(limit),
            f"ytsearch{limit}:{cleaned}",
        ]
        result = await self._run_capture(args, timeout=self.search_timeout)
        if result.returncode != 0:
            raise _human_failure(result.stderr.decode("utf-8", "replace"))
        try:
            payload = json.loads(result.stdout.decode("utf-8", "replace"))
        except ValueError as exc:
            raise YouTubeError("پاسخ جستجوی یوتیوب قابل خواندن نبود.") from exc
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise YouTubeError("نتیجه‌ای برای جستجوی یوتیوب دریافت نشد.")
        items: list[SearchItem] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            video_id = entry.get("id")
            if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or video_id in seen:
                continue
            seen.add(video_id)
            title = entry.get("title")
            uploader = entry.get("channel") or entry.get("uploader") or ""
            duration_raw = entry.get("duration")
            duration = int(duration_raw) if isinstance(duration_raw, (int, float)) and duration_raw >= 0 else None
            items.append(
                SearchItem(
                    video_id=video_id,
                    title=str(title) if title else "بدون عنوان",
                    duration=duration,
                    uploader=str(uploader),
                    url=f"https://www.youtube.com/watch?v={video_id}",
                )
            )
            if len(items) >= limit:
                break
        if not items:
            raise YouTubeError("نتیجه‌ای برای جستجوی یوتیوب پیدا نشد.")
        return items

    async def inspect(self, url: str, directory: Path) -> VideoInfo:
        canonical = normalize_video_url(url)
        video_id = canonical.rsplit("=", 1)[-1]
        directory.mkdir(parents=True, exist_ok=True)
        try:
            return await self._inspect_ytdlp(canonical, directory)
        except YouTubeError as exc:
            if exc.kind != "blocked":
                raise
            log.info("yt-dlp inspect blocked; falling back to Invidious")
            info, _video = await self._inspect_invidious(video_id, exc)
            self._invidious_ready.add(video_id)
            return info

    async def _inspect_ytdlp(self, canonical: str, directory: Path) -> VideoInfo:
        args = [
            *self._base(),
            "--no-playlist",
            "--skip-download",
            "--dump-single-json",
            "--",
            canonical,
        ]
        result = await self._run_capture(args, timeout=self.info_timeout, cwd=directory)
        if result.returncode != 0:
            raise _human_failure(result.stderr.decode("utf-8", "replace"))
        try:
            payload = json.loads(result.stdout.decode("utf-8", "replace"))
        except ValueError as exc:
            raise YouTubeError("اطلاعات ویدیوی یوتیوب قابل خواندن نبود.") from exc
        if not isinstance(payload, dict):
            raise YouTubeError("اطلاعات ویدیوی یوتیوب نامعتبر بود.")
        if payload.get("_type") == "playlist":
            raise YouTubeError("فقط یک ویدیوی تکی قابل دریافت است؛ فهرست پخش پشتیبانی نمی‌شود.")
        expected_id = canonical.rsplit("=", 1)[-1]
        if payload.get("id") != expected_id:
            raise YouTubeError("ویدیوی یوتیوب با نشانی درخواستی مطابقت ندارد.")
        live_status = str(payload.get("live_status") or "").lower()
        if payload.get("is_live") is True or live_status in {"is_live", "is_upcoming", "post_live"}:
            raise YouTubeError("پخش زنده و ویدیوی در حال پخش پشتیبانی نمی‌شود.")
        duration_raw = payload.get("duration")
        if not isinstance(duration_raw, (int, float)) or duration_raw < 0:
            raise YouTubeError("مدت ویدیوی یوتیوب مشخص نیست؛ دریافت آن مجاز نیست.")
        duration = int(round(duration_raw))
        if duration > self.max_duration:
            raise YouTubeError(
                f"مدت ویدیو بیش از سقف مجاز ({self.max_duration // 60} دقیقه) است."
            )
        title = payload.get("title")
        uploader = payload.get("channel") or payload.get("uploader") or ""
        return VideoInfo(
            video_id=expected_id,
            title=str(title) if title else "ویدیوی یوتیوب",
            duration=duration,
            uploader=str(uploader),
            webpage_url=canonical,
        )

    async def _inspect_invidious(self, video_id: str, original: YouTubeError) -> tuple[VideoInfo, InvidiousVideo]:
        try:
            video = await self._invidious.fetch_video(video_id)
        except InvidiousRejected as exc:
            raise YouTubeError(exc.message) from exc
        except InvidiousUnavailable as exc:
            raise original from exc
        if video.duration > self.max_duration:
            raise YouTubeError(f"مدت ویدیو بیش از سقف مجاز ({self.max_duration // 60} دقیقه) است.")
        info = VideoInfo(
            video_id=video_id,
            title=video.title or "ویدیوی یوتیوب",
            duration=video.duration,
            uploader=video.uploader,
            webpage_url=f"https://www.youtube.com/watch?v={video_id}",
        )
        return info, video

    async def download(
        self,
        url: str,
        directory: Path,
        *,
        kind: str,
        quality: str,
        progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> DownloadedVideo:
        if kind not in {"video", "audio"}:
            raise ValueError("unsupported youtube kind")
        chosen_quality = parse_quality(quality) if kind == "video" else "best"
        canonical = normalize_video_url(url)
        video_id = canonical.rsplit("=", 1)[-1]
        directory.mkdir(parents=True, exist_ok=True)
        self._prepare_cookies(directory)
        try:
            info = await self.inspect(canonical, directory)
            if video_id in self._invidious_ready:
                return await self._download_invidious(
                    video_id, info, directory, kind=kind, quality=chosen_quality, progress=progress
                )
            try:
                return await self._download_ytdlp(
                    canonical, info, directory, kind=kind, quality=chosen_quality, progress=progress
                )
            except YouTubeError as exc:
                if exc.kind != "blocked":
                    raise
                log.info("yt-dlp download blocked; falling back to Invidious")
                return await self._download_invidious(
                    video_id, info, directory, kind=kind, quality=chosen_quality, progress=progress
                )
        finally:
            self._invidious_ready.discard(video_id)
            self._clear_cookies()

    async def _download_ytdlp(
        self,
        canonical: str,
        info: VideoInfo,
        directory: Path,
        *,
        kind: str,
        quality: str,
        progress: Callable[[str], Awaitable[None]] | None,
    ) -> DownloadedVideo:
        existing = {entry.name for entry in directory.iterdir()}
        args = [
            *self._base(),
            "--no-playlist",
            "--quiet",
            "--no-simulate",
            "--newline",
            "--progress",
            "--progress-template",
            "download:PROGRESS %(progress._percent_str)s|%(progress.downloaded_bytes)s|%(progress.total_bytes_estimate)s",
            "--print",
            "after_move:filepath",
            "--max-filesize",
            str(self.max_bytes),
            "--retries",
            "3",
            "--fragment-retries",
            "5",
            "--socket-timeout",
            "30",
            "--js-runtimes",
            "deno",
            "--paths",
            str(directory),
            "--output",
            "%(title).120B [%(id)s].%(ext)s",
        ]
        if kind == "video":
            args.extend(
                [
                    "--format",
                    video_format_selector(quality),
                    "--merge-output-format",
                    "mp4",
                ]
            )
        else:
            args.extend(["--format", "ba/b", "--extract-audio", "--audio-format", "mp3", "--audio-quality", "0"])
        args.extend(["--", canonical])
        try:
            final_path = await self._download_process(args, directory, progress)
        except YouTubeError as exc:
            if exc.kind == "blocked":
                for entry in directory.iterdir():
                    if entry.name in existing or entry.name.startswith(".youtube-cookies"):
                        continue
                    with contextlib.suppress(OSError):
                        if entry.is_file() or entry.is_symlink():
                            entry.unlink()
            raise
        size = final_path.stat().st_size
        if size <= 0:
            raise YouTubeError("فایل دریافتی از یوتیوب خالی بود.")
        if size > self.max_bytes:
            raise YouTubeError("حجم ویدیو از سقف مجاز بیشتر است.")
        return DownloadedVideo(path=final_path, title=info.title, size=size, kind=kind)

    async def _download_invidious(
        self,
        video_id: str,
        info: VideoInfo,
        directory: Path,
        *,
        kind: str,
        quality: str,
        progress: Callable[[str], Awaitable[None]] | None,
    ) -> DownloadedVideo:
        try:
            async with asyncio.timeout(self.download_timeout):
                return await self._download_invidious_loop(
                    video_id, info, directory, kind=kind, quality=quality, progress=progress
                )
        except TimeoutError as exc:
            raise YouTubeError("مهلت دریافت از یوتیوب به پایان رسید.", retryable=True) from exc
        except InvidiousRejected as exc:
            raise YouTubeError(exc.message) from exc
        except InvidiousTooLarge as exc:
            raise YouTubeError("حجم ویدیو از سقف مجاز بیشتر است.") from exc
        except InvidiousUnavailable as exc:
            raise YouTubeError(INVIDIOUS_UNAVAILABLE_MESSAGE, retryable=True) from exc

    async def _download_invidious_loop(
        self,
        video_id: str,
        info: VideoInfo,
        directory: Path,
        *,
        kind: str,
        quality: str,
        progress: Callable[[str], Awaitable[None]] | None,
    ) -> DownloadedVideo:
        tried: set[str] = set()
        while True:
            video = await self._invidious.fetch_video(video_id, exclude=tried)
            tried.add(video.instance)
            try:
                return await self._finalize_invidious(
                    video, info, directory, kind=kind, quality=quality, progress=progress
                )
            except InvidiousUnavailable as exc:
                log.info("Invidious instance %s download failed: %s", video.instance, exc)
                continue

    async def _finalize_invidious(
        self,
        video: InvidiousVideo,
        info: VideoInfo,
        directory: Path,
        *,
        kind: str,
        quality: str,
        progress: Callable[[str], Awaitable[None]] | None,
    ) -> DownloadedVideo:
        plan = select_download_plan(video, kind=kind, quality=quality)
        streams = plan.streams
        if all(stream.content_length for stream in streams):
            estimated = sum(stream.content_length or 0 for stream in streams)
            if estimated > self.max_bytes:
                raise YouTubeError("حجم ویدیو از سقف مجاز بیشتر است.")
        final_path = directory / f"{_safe_stem(info.title)} [{info.video_id}]{plan.output_ext}"
        temps: list[Path] = []
        created = False
        offset = 0
        last_percent = -10.0
        last_update = 0.0
        estimates = [stream.content_length for stream in streams]
        all_known = bool(streams) and all(estimates)
        known_total = sum(estimate or 0 for estimate in estimates)

        async def on_chunk(written: int, total: int | None) -> None:
            nonlocal last_percent, last_update
            if progress is None:
                return
            if all_known and known_total > 0:
                percent = (offset + written) * 100.0 / known_total
            elif total:
                percent = written * 100.0 / total
            else:
                return
            now = time.monotonic()
            if percent >= last_percent + 5 or now - last_update >= 8:
                last_percent = percent
                last_update = now
                with contextlib.suppress(Exception):
                    await progress(f"دانلود از یوتیوب: {min(int(percent), 100)}٪")

        try:
            stream_paths: list[Path] = []
            for index, stream in enumerate(streams):
                if stream.kind == "audio" and stream.container == "mp4":
                    suffix = ".m4a"
                elif stream.container == "mp4":
                    suffix = ".mp4"
                elif stream.container == "webm":
                    suffix = ".webm"
                else:
                    suffix = ".bin"
                temp = directory / f".invidious-{info.video_id}-{index}{suffix}.part"
                temps.append(temp)
                remaining = self.max_bytes - offset
                if remaining <= 0:
                    raise YouTubeError("حجم ویدیو از سقف مجاز بیشتر است.")
                size = await self._invidious.download_stream(
                    stream, temp, max_bytes=remaining, on_chunk=on_chunk
                )
                offset += size
                stream_paths.append(temp)
            ffmpeg_timeout = min(max(120.0, float(self.download_timeout)), 1200.0)
            if plan.mode == "muxed":
                created = True
                stream_paths[0].replace(final_path)
            elif plan.mode == "merge":
                created = True
                args = [
                    "-i",
                    str(stream_paths[0]),
                    "-i",
                    str(stream_paths[1]),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c",
                    "copy",
                ]
                if final_path.suffix == ".mp4":
                    args.extend(["-movflags", "+faststart"])
                args.append(str(final_path))
                await _run_ffmpeg(args, timeout=ffmpeg_timeout)
            else:
                created = True
                await _run_ffmpeg(
                    ["-i", str(stream_paths[0]), "-vn", "-c:a", "libmp3lame", "-q:a", "0", str(final_path)],
                    timeout=ffmpeg_timeout,
                )
            if not final_path.is_file():
                raise YouTubeError("فایل خروجی یوتیوب ساخته نشد.")
            size = final_path.stat().st_size
            if size <= 0:
                raise YouTubeError("فایل دریافتی از یوتیوب خالی بود.")
            if size > self.max_bytes:
                raise YouTubeError("حجم ویدیو از سقف مجاز بیشتر است.")
            if progress is not None and last_percent < 100:
                with contextlib.suppress(Exception):
                    await progress("دانلود از یوتیوب: 100٪")
            return DownloadedVideo(path=final_path, title=info.title, size=size, kind=kind)
        except BaseException:
            if created:
                with contextlib.suppress(OSError):
                    final_path.unlink()
            raise
        finally:
            for temp in temps:
                with contextlib.suppress(OSError):
                    temp.unlink()

    async def _download_process(
        self,
        args: list[str],
        directory: Path,
        progress: Callable[[str], Awaitable[None]] | None,
    ) -> Path:
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(directory),
            **kwargs,
        )
        assert proc.stdout is not None and proc.stderr is not None
        stdout_lines: list[str] = []
        stderr_tail: list[str] = []
        last_update = 0.0
        last_percent = -10.0

        async def read_stdout() -> None:
            nonlocal last_update, last_percent
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("PROGRESS "):
                    if progress is None:
                        continue
                    match = re.search(r"(\d+(?:\.\d+)?)%", line)
                    if not match:
                        continue
                    percent = float(match.group(1))
                    now = time.monotonic()
                    if percent >= last_percent + 5 or now - last_update >= 8:
                        last_percent = percent
                        last_update = now
                        with contextlib.suppress(Exception):
                            await progress(f"دانلود از یوتیوب: {int(percent)}٪")
                    continue
                if len(stdout_lines) < 20:
                    stdout_lines.append(line)

        async def read_stderr() -> None:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    stderr_tail.append(line[:500])
                    if len(stderr_tail) > 30:
                        del stderr_tail[0]

        out_task = asyncio.create_task(read_stdout())
        err_task = asyncio.create_task(read_stderr())
        timed_out = False
        try:
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.download_timeout)
            except TimeoutError:
                timed_out = True
                await _terminate(proc)
        except BaseException:
            await _terminate(proc)
            raise
        finally:
            for task in (out_task, err_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
        if timed_out:
            raise _human_failure("\n".join(stderr_tail), timeout=True)
        if proc.returncode != 0:
            raise _human_failure("\n".join(stderr_tail))
        resolved_dir = directory.resolve()
        candidates: list[Path] = []
        for line in stdout_lines:
            try:
                candidate = Path(line).resolve()
            except (OSError, ValueError):
                continue
            if candidate.is_file() and candidate.is_relative_to(resolved_dir):
                candidates.append(candidate)
        if not candidates:
            for candidate in sorted(directory.rglob("*")):
                if not candidate.is_file():
                    continue
                if candidate.name.startswith(".") or candidate.suffix.lower() in {".part", ".ytdl", ".temp"}:
                    continue
                candidates.append(candidate.resolve())
        if len(candidates) != 1:
            raise YouTubeError("فایل خروجی یوتیوب به‌طور قطعی مشخص نشد.")
        chosen = candidates[0]
        if not chosen.is_relative_to(resolved_dir):
            raise YouTubeError("مسیر فایل خروجی یوتیوب نامعتبر بود.")
        return chosen
