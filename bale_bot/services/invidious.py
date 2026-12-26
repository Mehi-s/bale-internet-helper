from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

log = logging.getLogger(__name__)

INSTANCES_URL = "https://api.invidious.io/instances.json?sort_by=type,users"
SEED_INSTANCES = ("https://yt.chocolatemoo53.com",)
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MAX_LIST_BYTES = 2_000_000
MAX_API_BYTES = 5_000_000
CHUNK_SIZE = 64 * 1024
LIST_TIMEOUT = 8.0
API_TIMEOUT = 10.0
TOTAL_TIMEOUT = 45.0
MAX_INSTANCES = 6
MAX_STREAM_REDIRECTS = 3
VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")
_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")

_RESOLUTION_PATTERN = re.compile(r"^\s*(\d{2,5})x(\d{2,5})\s*$")
_QUALITY_LABEL_PATTERN = re.compile(r"^\s*(\d{2,5})p", re.IGNORECASE)
_AUDIO_CODEC_HINTS = ("mp4a", "opus", "vorbis", "aac", "mp3")
_VIDEO_CODEC_HINTS = ("avc", "vp8", "vp9", "av01", "hev", "h264", "mp4v")
_ERROR_HINTS = (
    ("private", "این ویدیو خصوصی است و قابل دریافت نیست."),
    ("members-only", "این ویدیو فقط برای اعضای کانال در دسترس است."),
    ("join this channel", "این ویدیو فقط برای اعضای کانال در دسترس است."),
    ("age-restricted", "این ویدیو محدودیت سنی دارد و بدون ورود قابل دریافت نیست."),
    ("confirm your age", "این ویدیو محدودیت سنی دارد و بدون ورود قابل دریافت نیست."),
    ("not available in your country", "این ویدیو در منطقه اجرای ربات در دسترس نیست."),
    ("geo restrict", "این ویدیو در منطقه اجرای ربات در دسترس نیست."),
    ("live", "پخش زنده و ویدیوی در حال پخش پشتیبانی نمی‌شود."),
    ("unavailable", "این ویدیو در دسترس نیست یا حذف شده است."),
    ("not found", "این ویدیو در دسترس نیست یا حذف شده است."),
    ("deleted", "این ویدیو در دسترس نیست یا حذف شده است."),
    ("removed", "این ویدیو در دسترس نیست یا حذف شده است."),
    ("does not exist", "این ویدیو در دسترس نیست یا حذف شده است."),
)
LIVE_MESSAGE = "پخش زنده و ویدیوی در حال پخش پشتیبانی نمی‌شود."
NO_FORMAT_MESSAGE = "قالب مناسبی برای این ویدیو در مسیر جایگزین پیدا نشد."


class InvidiousRejected(Exception):
    """The video itself cannot be served; carries a user-facing Persian message."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvidiousUnavailable(Exception):
    """An instance failed or no instance could serve the request."""


class InvidiousTooLarge(Exception):
    """A stream exceeded the configured byte limit."""


@dataclass(frozen=True, slots=True)
class InvidiousStream:
    url: str
    mime: str
    kind: str
    height: int | None = None
    bitrate: int = 0
    itag: int | None = None
    content_length: int | None = None

    @property
    def container(self) -> str:
        return self.mime.split(";", 1)[0].strip().lower().partition("/")[2]


@dataclass(frozen=True, slots=True)
class InvidiousVideo:
    instance: str
    video_id: str
    title: str
    duration: int
    uploader: str
    muxed: tuple[InvidiousStream, ...] = ()
    video: tuple[InvidiousStream, ...] = ()
    audio: tuple[InvidiousStream, ...] = ()

    @property
    def has_streams(self) -> bool:
        return bool(self.muxed or self.audio or self.video)


@dataclass(frozen=True, slots=True)
class DownloadPlan:
    streams: tuple[InvidiousStream, ...]
    mode: str
    output_ext: str


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer():
        return int(value) if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _duration(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if number != number or number < 0:
        return None
    return int(round(number))


def _valid_proxy(raw: str | None) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError:
        return None
    return value if scheme in {"http", "https"} else None


def _validate_base(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip().rstrip("/")
    if not value or len(value) > 256:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    if parts.port not in (None, 443) or parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or "." not in host or host.endswith(".local") or host.endswith(".internal"):
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return f"https://{host}"
    return None


def _validate_stream_url(raw: object, base: str) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 4000 or any(ord(ch) < 32 for ch in value):
        return None
    try:
        parts = urlsplit(value)
        base_parts = urlsplit(base)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    if parts.port not in (None, 443):
        return None
    if (parts.hostname or "").lower().rstrip(".") != (base_parts.hostname or "").lower():
        return None
    if not parts.path.startswith("/") or parts.fragment:
        return None
    return value


def _same_site_host(base_host: str, host: str) -> bool:
    if not _HOST_PATTERN.fullmatch(host) or "." not in base_host:
        return False
    if host == base_host:
        return True
    parent = ".".join(base_host.split(".")[-2:])
    return host.endswith("." + parent)


def _validate_stream_redirect(raw: object, *, current_url: str, base_host: str) -> str | None:
    if not isinstance(raw, str):
        return None
    location = raw.strip()
    if not location or len(location) > 4000 or any(ord(ch) < 32 for ch in location):
        return None
    try:
        target = urljoin(current_url, location)
        parts = urlsplit(target)
    except ValueError:
        return None
    if len(target) > 4000 or parts.scheme.lower() != "https":
        return None
    if parts.username is not None or parts.password is not None or parts.port not in (None, 443):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not _same_site_host(base_host, host):
        return None
    if not parts.path.startswith("/") or parts.fragment:
        return None
    return target


def _format_height(item: Mapping[str, Any]) -> int | None:
    direct = _positive_int(item.get("height"))
    if direct is not None:
        return direct
    resolution = item.get("resolution")
    if isinstance(resolution, str):
        match = _RESOLUTION_PATTERN.match(resolution)
        if match:
            return int(match.group(2))
    label = item.get("qualityLabel")
    if isinstance(label, str):
        match = _QUALITY_LABEL_PATTERN.match(label)
        if match:
            return int(match.group(1))
    return None


def _format_mime(item: Mapping[str, Any]) -> str:
    raw = item.get("type")
    if isinstance(raw, str) and "/" in raw:
        return raw.strip().lower()
    container = str(item.get("container") or "mp4").strip().lower() or "mp4"
    encoding = str(item.get("encoding") or "").strip().lower()
    if any(hint in encoding for hint in _AUDIO_CODEC_HINTS):
        return f"audio/{container}"
    if any(hint in encoding for hint in _VIDEO_CODEC_HINTS):
        return f"video/{container}"
    return f"video/{container}"


def _parse_formats(items: object, base: str, mode: str) -> list[InvidiousStream]:
    streams: list[InvidiousStream] = []
    if not isinstance(items, list):
        return streams
    for item in items:
        if not isinstance(item, Mapping):
            continue
        url = _validate_stream_url(item.get("url"), base)
        if url is None:
            continue
        mime = _format_mime(item)
        if mode == "muxed":
            if not mime.startswith("video/"):
                continue
            kind = "muxed"
        elif mime.startswith("audio/"):
            kind = "audio"
        elif mime.startswith("video/"):
            kind = "video"
        else:
            continue
        content_length = _positive_int(item.get("contentLength")) or _positive_int(item.get("clen"))
        streams.append(
            InvidiousStream(
                url=url,
                mime=mime,
                kind=kind,
                height=_format_height(item),
                bitrate=_positive_int(item.get("bitrate")) or 0,
                itag=_positive_int(item.get("itag")),
                content_length=content_length,
            )
        )
    return streams


def _rejection_for_error(text: str) -> str | None:
    lowered = text.lower()
    for hint, message in _ERROR_HINTS:
        if hint in lowered:
            return message
    return None


def parse_video_payload(payload: Mapping[str, Any], *, video_id: str, instance: str) -> InvidiousVideo:
    error = payload.get("error")
    if error is not None:
        if isinstance(error, str):
            rejection = _rejection_for_error(error)
            if rejection is not None:
                raise InvidiousRejected(rejection)
        raise InvidiousUnavailable("instance returned an error payload")
    payload_id = payload.get("videoId")
    if isinstance(payload_id, str) and payload_id and payload_id != video_id:
        raise InvidiousUnavailable("video id mismatch")
    if payload.get("liveNow") is True or payload.get("isUpcoming") is True or payload.get("isPostLiveDvr") is True:
        raise InvidiousRejected(LIVE_MESSAGE)
    duration = _duration(payload.get("lengthSeconds"))
    if duration is None:
        raise InvidiousRejected("مدت ویدیوی یوتیوب مشخص نیست؛ دریافت آن مجاز نیست.")
    title_raw = payload.get("title")
    title = str(title_raw).strip() if isinstance(title_raw, str) and title_raw.strip() else "ویدیوی یوتیوب"
    uploader_raw = payload.get("author") or payload.get("uploader") or ""
    uploader = str(uploader_raw).strip() if isinstance(uploader_raw, str) else ""
    muxed = _parse_formats(payload.get("formatStreams"), instance, "muxed")
    adaptive = _parse_formats(payload.get("adaptiveFormats"), instance, "adaptive")
    video_streams = tuple(stream for stream in adaptive if stream.kind == "video")
    audio_streams = tuple(stream for stream in adaptive if stream.kind == "audio")
    return InvidiousVideo(
        instance=instance,
        video_id=video_id,
        title=title,
        duration=duration,
        uploader=uploader,
        muxed=tuple(muxed),
        video=video_streams,
        audio=audio_streams,
    )


def _codec_rank(stream: InvidiousStream) -> int:
    mime = stream.mime.lower()
    if stream.container == "mp4":
        if "avc1" in mime:
            return 3
        if "av01" in mime:
            return 2
        if "hev" in mime or "hvc1" in mime:
            return 1
        return 0
    if "vp9" in mime:
        return 2
    if "vp8" in mime or "av01" in mime:
        return 1
    return 0


def _video_key(stream: InvidiousStream) -> tuple[int, int, int]:
    return (stream.height or 0, _codec_rank(stream), stream.bitrate)


def _select_video(pool: Sequence[InvidiousStream], target: int | None) -> InvidiousStream | None:
    if not pool:
        return None
    mp4 = [stream for stream in pool if stream.container == "mp4"]
    other = [stream for stream in pool if stream.container != "mp4"]
    if target is None:
        return max(mp4, key=_video_key) if mp4 else max(pool, key=_video_key)
    for group in (mp4, other):
        if not group:
            continue
        under = [stream for stream in group if stream.height is not None and stream.height <= target]
        if under:
            return max(under, key=_video_key)
    measured = [stream for stream in (mp4 or pool) if stream.height is not None]
    if measured:
        return min(measured, key=lambda stream: (stream.height or 0, -_codec_rank(stream), -stream.bitrate))
    return max(mp4 or pool, key=_video_key)


def _select_audio(streams: Sequence[InvidiousStream]) -> InvidiousStream | None:
    if not streams:
        return None
    mp4 = [stream for stream in streams if stream.container == "mp4"]
    pool = mp4 or list(streams)
    return max(pool, key=lambda stream: stream.bitrate)


def _smallest_muxed(streams: Sequence[InvidiousStream]) -> InvidiousStream | None:
    if not streams:
        return None
    mp4 = [stream for stream in streams if stream.container == "mp4"]
    pool = mp4 or list(streams)
    return min(pool, key=lambda stream: (stream.height or 0, stream.bitrate))


def select_download_plan(video: InvidiousVideo, *, kind: str, quality: str) -> DownloadPlan:
    if kind == "video":
        target = None if quality == "best" else int(quality)
        selected_video = _select_video(video.video, target)
        selected_audio = _select_audio(video.audio)
        if selected_video is not None and selected_audio is not None:
            ext = ".mp4" if selected_video.container == "mp4" and selected_audio.container == "mp4" else ".mkv"
            return DownloadPlan((selected_video, selected_audio), "merge", ext)
        selected_muxed = _select_video(video.muxed, target)
        if selected_muxed is not None:
            if selected_muxed.container == "mp4":
                ext = ".mp4"
            elif selected_muxed.container == "webm":
                ext = ".webm"
            else:
                ext = ".mkv"
            return DownloadPlan((selected_muxed,), "muxed", ext)
        raise InvidiousRejected(NO_FORMAT_MESSAGE)
    if kind == "audio":
        selected_audio = _select_audio(video.audio)
        if selected_audio is not None:
            return DownloadPlan((selected_audio,), "extract_audio", ".mp3")
        selected_muxed = _smallest_muxed(video.muxed)
        if selected_muxed is not None:
            return DownloadPlan((selected_muxed,), "extract_audio", ".mp3")
        raise InvidiousRejected(NO_FORMAT_MESSAGE)
    raise ValueError("unsupported youtube kind")


def _api_instances(payload: object) -> list[str]:
    entries: list[tuple[object, object]] = []
    if isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                entries.append((entry[0], entry[1]))
    elif isinstance(payload, Mapping):
        items = payload.get("instances")
        if isinstance(items, list):
            for item in items:
                uri = item.get("uri") if isinstance(item, Mapping) else None
                entries.append((uri, item))
    bases: list[str] = []
    for uri, info in entries:
        if not isinstance(info, Mapping):
            continue
        api_flag = info.get("api")
        if api_flag is not True and str(api_flag).lower() != "true":
            continue
        if str(info.get("type") or "https").lower() != "https":
            continue
        base = _validate_base(info.get("uri") or uri)
        if base and base not in bases:
            bases.append(base)
    return bases


class InvidiousClient:
    """Reads video metadata and proxied streams from public Invidious instances."""

    def __init__(
        self,
        *,
        proxy: str | None = None,
        instances: Sequence[str] | None = None,
        list_url: str | None = INSTANCES_URL,
        seed_instances: Sequence[str] = SEED_INSTANCES,
        timeout: float = API_TIMEOUT,
        list_timeout: float = LIST_TIMEOUT,
        total_timeout: float = TOTAL_TIMEOUT,
        max_instances: int = MAX_INSTANCES,
    ) -> None:
        self.proxy = _valid_proxy(proxy)
        self.list_url = list_url
        self.timeout = timeout
        self.list_timeout = list_timeout
        self.total_timeout = total_timeout
        self.max_instances = max_instances
        custom = [base for base in (_validate_base(item) for item in (instances or ())) if base]
        self._custom = list(dict.fromkeys(custom))
        seeds = [base for base in (_validate_base(item) for item in seed_instances) if base]
        self._seeds = list(dict.fromkeys(seeds))
        self._list_cache: list[str] | None = None
        self._preferred: str | None = None

    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=None, connect=8, sock_read=30),
        )

    async def _load_instances(self, session: aiohttp.ClientSession) -> list[str]:
        bases: list[str] = []
        if self.list_url:
            try:
                async with asyncio.timeout(self.list_timeout):
                    async with session.get(
                        self.list_url,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        allow_redirects=False,
                        proxy=self.proxy,
                    ) as response:
                        if response.status == 200:
                            raw = await response.content.read(MAX_LIST_BYTES + 1)
                            if len(raw) <= MAX_LIST_BYTES:
                                payload = json.loads(raw.decode("utf-8", "replace"))
                                bases.extend(_api_instances(payload))
            except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                log.info("Invidious instance list fetch failed: %s", type(exc).__name__)
        for seed in self._seeds:
            if seed not in bases:
                bases.append(seed)
        return bases[: self.max_instances]

    async def _candidate_bases(self, session: aiohttp.ClientSession) -> list[str]:
        if self._custom:
            return list(self._custom)
        if self._list_cache is None:
            self._list_cache = await self._load_instances(session)
        return list(self._list_cache)

    async def _fetch_from(self, session: aiohttp.ClientSession, base: str, video_id: str) -> InvidiousVideo:
        url = f"{base}/api/v1/videos/{video_id}?local=true"
        try:
            async with session.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                allow_redirects=False,
                proxy=self.proxy,
            ) as response:
                if response.status != 200:
                    await response.read()
                    raise InvidiousUnavailable(f"HTTP {response.status}")
                raw = await response.content.read(MAX_API_BYTES + 1)
        except (aiohttp.ClientError, OSError) as exc:
            raise InvidiousUnavailable(type(exc).__name__) from exc
        if len(raw) > MAX_API_BYTES:
            raise InvidiousUnavailable("metadata response too large")
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise InvidiousUnavailable("invalid json") from exc
        if not isinstance(payload, Mapping):
            raise InvidiousUnavailable("invalid payload")
        return parse_video_payload(payload, video_id=video_id, instance=base)

    async def fetch_video(self, video_id: str, *, exclude: Collection[str] = ()) -> InvidiousVideo:
        if not VIDEO_ID_PATTERN.fullmatch(video_id):
            raise InvidiousUnavailable("invalid video id")
        excluded = set(exclude)
        async with self._session() as session:
            try:
                async with asyncio.timeout(self.total_timeout):
                    candidates = await self._candidate_bases(session)
                    ordered = [base for base in candidates if base not in excluded]
                    if self._preferred in ordered:
                        ordered.remove(self._preferred)
                        ordered.insert(0, self._preferred)
                    saw_empty = False
                    for base in ordered:
                        try:
                            async with asyncio.timeout(self.timeout):
                                video = await self._fetch_from(session, base, video_id)
                        except TimeoutError:
                            log.info("Invidious instance %s timed out", base)
                            continue
                        except InvidiousUnavailable as exc:
                            log.info("Invidious instance %s unavailable: %s", base, exc)
                            continue
                        except InvidiousRejected:
                            raise
                        if video.has_streams:
                            self._preferred = base
                            return video
                        saw_empty = True
                    if saw_empty:
                        raise InvidiousRejected(NO_FORMAT_MESSAGE)
                    raise InvidiousUnavailable("no working Invidious instance")
            except TimeoutError as exc:
                raise InvidiousUnavailable("Invidious metadata deadline exceeded") from exc

    async def download_stream(
        self,
        stream: InvidiousStream,
        destination: Path,
        *,
        max_bytes: int,
        on_chunk: Callable[[int, int | None], Awaitable[None]] | None = None,
    ) -> int:
        base_host = (urlsplit(stream.url).hostname or "").lower().rstrip(".")
        if not base_host:
            raise InvidiousUnavailable("invalid stream url")
        url = stream.url
        visited = {url}
        try:
            async with self._session() as session:
                for _ in range(MAX_STREAM_REDIRECTS + 1):
                    async with session.get(
                        url,
                        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
                        allow_redirects=False,
                        proxy=self.proxy,
                    ) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location") or ""
                            await response.content.read(4096)
                            target = _validate_stream_redirect(location, current_url=url, base_host=base_host)
                            if target is None or target in visited:
                                raise InvidiousUnavailable(f"stream redirect HTTP {response.status}")
                            visited.add(target)
                            url = target
                            continue
                        if response.status not in {200, 206}:
                            raise InvidiousUnavailable(f"stream HTTP {response.status}")
                        content_type = (response.headers.get("Content-Type") or "").lower()
                        if content_type.startswith("text/html") or content_type.startswith("application/json"):
                            raise InvidiousUnavailable("stream returned non-media content")
                        total = stream.content_length or response.content_length
                        if total is not None and total < 0:
                            total = None
                        written = 0
                        with destination.open("wb") as handle:
                            async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > max_bytes:
                                    raise InvidiousTooLarge()
                                handle.write(chunk)
                                if on_chunk is not None:
                                    await on_chunk(written, total)
                        if written <= 0:
                            raise InvidiousUnavailable("empty stream")
                        return written
                raise InvidiousUnavailable("too many stream redirects")
        except (InvidiousTooLarge, InvidiousUnavailable):
            raise
        except (aiohttp.ClientError, OSError, ValueError) as exc:
            raise InvidiousUnavailable(f"stream transfer failed: {type(exc).__name__}") from exc
