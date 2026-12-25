from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from ..http import safe_filename
from .youtube import normalize_digits

log = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
RESERVED_USERNAMES = {
    "addstickers",
    "addemoji",
    "addlist",
    "boost",
    "confirmphone",
    "contact",
    "joinchat",
    "login",
    "proxy",
    "share",
    "socks",
    "telegram",
}


class TelegramError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class TelegramAuthError(TelegramError):
    pass


@dataclass(frozen=True, slots=True)
class ChannelMedia:
    path: Path
    filename: str
    kind: str
    size: int


@dataclass(slots=True)
class ChannelMessage:
    message_id: int
    date: str
    text: str
    media: list[ChannelMedia] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChannelFeed:
    username: str
    title: str
    url: str
    messages: tuple[ChannelMessage, ...]


def parse_channel_url(raw: str) -> str:
    text = raw.strip()
    if not text or len(text) > 300 or any(ord(ch) < 32 for ch in text):
        raise TelegramError("نشانی کانال تلگرام نامعتبر است.")
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"}:
        raise TelegramError("نشانی کانال باید با https://t.me شروع شود.")
    if parts.username is not None or parts.password is not None or parts.port is not None:
        raise TelegramError("نشانی کانال تلگرام نامعتبر است.")
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
        raise TelegramError("فقط نشانی کانال‌های عمومی مثل https://t.me/username پذیرفته می‌شود.")
    if parts.query or parts.fragment:
        raise TelegramError("نشانی کانال نباید پارامتر یا بخش اضافه داشته باشد.")
    path = parts.path.strip("/")
    if not path or "/" in path:
        raise TelegramError("نشانی باید فقط شامل نام کاربری کانال عمومی باشد؛ لینک دعوت یا پیام پشتیبانی نمی‌شود.")
    username = path
    if not USERNAME_RE.fullmatch(username) or username.lower() in RESERVED_USERNAMES:
        raise TelegramError("نام کاربری کانال عمومی در نشانی معتبر نیست.")
    return f"https://t.me/{username}"


def parse_channel_count(raw: object, *, default: int = 10, maximum: int = 50) -> int:
    text = normalize_digits(str(raw if raw is not None else "").strip())
    if not text:
        return max(1, min(default, maximum))
    if not text.isdigit() or int(text) <= 0:
        raise TelegramError(f"تعداد پیام‌ها باید عددی بین 1 تا {maximum} باشد.")
    value = int(text)
    if value > maximum:
        raise TelegramError(f"تعداد پیام‌ها حداکثر {maximum} است.")
    return value


def parse_proxy_url(url: str | None) -> dict[str, Any] | None:
    if not url:
        return None
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in {"socks5", "socks5h", "http", "https"}:
        raise TelegramError("نشانی پروکسی تلگرام باید socks5، socks5h، http یا https باشد.")
    if not parts.hostname or parts.port is None:
        raise TelegramError("نشانی پروکسی تلگرام نامعتبر است.")
    proxy: dict[str, Any] = {
        "proxy_type": "http" if scheme.startswith("http") else "socks5",
        "addr": parts.hostname,
        "port": parts.port,
        "rdns": True,
    }
    if parts.username is not None:
        proxy["username"] = unquote(parts.username)
    if parts.password is not None:
        proxy["password"] = unquote(parts.password)
    return proxy


def _validate_channel(entity: Any, username: str) -> str:
    if entity is None:
        raise TelegramError("کانال عمومی پیدا نشد.")
    if getattr(entity, "broadcast", False) is not True or getattr(entity, "megagroup", False) is True:
        raise TelegramError("این نشانی متعلق به کانال عمومی نیست؛ گروه‌ها و حساب‌های شخصی پشتیبانی نمی‌شوند.")
    entity_username = getattr(entity, "username", None)
    if not isinstance(entity_username, str) or entity_username.lower() != username.lower():
        raise TelegramError("کانال پیدا نشد یا نام کاربری عمومی آن معتبر نیست.")
    title = getattr(entity, "title", None)
    return str(title) if title else username


def _is_auth_error(exc: BaseException) -> bool:
    auth_types = tuple(
        getattr(errors, name)
        for name in (
            "AuthKeyError",
            "AuthKeyInvalidError",
            "AuthKeyPermEmptyError",
            "AuthKeyUnregisteredError",
            "SessionRevokedError",
            "UserDeactivatedError",
            "UserDeactivatedBanError",
            "UnauthorizedError",
        )
        if hasattr(errors, name)
    )
    return isinstance(exc, auth_types)


def _short_date(value: Any) -> str:
    try:
        return value.strftime("%Y-%m-%d %H:%M UTC")
    except (AttributeError, ValueError):
        return ""


def _media_extension(name: str | None, mime: str | None, default: str) -> str:
    for candidate in (name or "", mime or ""):
        lowered = candidate.lower()
        for ext in (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".jpg", ".jpeg", ".png", ".webp"):
            if lowered.endswith(ext):
                return ".jpg" if ext == ".jpeg" else ext
    if mime == "image/jpeg":
        return ".jpg"
    if mime == "image/png":
        return ".png"
    if mime == "image/webp":
        return ".webp"
    if mime == "video/webm":
        return ".webm"
    if mime == "video/quicktime":
        return ".mov"
    return default


class TelegramService:
    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        session: str,
        proxy_url: str | None = None,
        max_messages: int = 50,
        max_media: int = 20,
        max_file_bytes: int = 200_000_000,
        max_batch_bytes: int = 300_000_000,
        download_timeout: float = 900,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.session = session
        self.proxy = parse_proxy_url(proxy_url)
        self.max_messages = max_messages
        self.max_media = max_media
        self.max_file_bytes = max_file_bytes
        self.max_batch_bytes = max_batch_bytes
        self.download_timeout = download_timeout
        self._client_factory = client_factory
        self._client: Any = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._client is not None:
            return
        client: Any = None
        try:
            if self._client_factory is not None:
                client = self._client_factory()
            else:
                client = TelegramClient(
                    StringSession(self.session),
                    self.api_id,
                    self.api_hash,
                    proxy=self.proxy,
                    connection_retries=3,
                    retry_delay=2,
                    timeout=30,
                    auto_reconnect=True,
                    flood_sleep_threshold=30,
                )
            async with asyncio.timeout(45):
                await client.connect()
                authorized = await client.is_user_authorized()
            if not authorized:
                raise TelegramAuthError(
                    "نشست کاربری تلگرام معتبر یا مجاز نیست؛ با scripts/create_telegram_session.py نشست تازه بسازید."
                )
        except TelegramAuthError:
            if client is not None:
                await self._disconnect(client)
            raise
        except (TimeoutError, OSError, ConnectionError) as exc:
            if client is not None:
                await self._disconnect(client)
            raise TelegramError("ارتباط با تلگرام برقرار نشد.", retryable=True) from exc
        except errors.FloodWaitError as exc:
            if client is not None:
                await self._disconnect(client)
            raise TelegramError(
                f"تلگرام موقتاً درخواست را محدود کرده است؛ {int(getattr(exc, 'seconds', 0))} ثانیه دیگر تلاش کنید.",
                retryable=True,
            ) from exc
        except Exception as exc:
            if client is not None:
                await self._disconnect(client)
            if _is_auth_error(exc):
                raise TelegramAuthError("نشست تلگرام منقضی یا لغو شده است.") from exc
            if isinstance(exc, errors.RPCError):
                raise TelegramError("اتصال به حساب کاربری تلگرام ممکن نشد.", retryable=True) from exc
            raise TelegramError("راه‌اندازی سرویس تلگرام ناموفق بود.", retryable=True) from exc
        self._client = client

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await self._disconnect(client)

    @staticmethod
    async def _disconnect(client: Any) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=15)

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
        if self._client is None:
            await self.start()
        client = self._client
        assert client is not None
        directory.mkdir(parents=True, exist_ok=True)

        async with self._lock:
            try:
                async with asyncio.timeout(45):
                    entity = await client.get_entity(username)
            except errors.FloodWaitError as exc:
                raise TelegramError(
                    f"تلگرام موقتاً درخواست را محدود کرده است؛ {int(getattr(exc, 'seconds', 0))} ثانیه دیگر تلاش کنید.",
                    retryable=True,
                ) from exc
            except Exception as exc:
                if _is_auth_error(exc):
                    raise TelegramAuthError("نشست تلگرام منقضی یا لغو شده است.") from exc
                if isinstance(exc, (errors.UsernameNotOccupiedError, errors.UsernameInvalidError)):
                    raise TelegramError("کانال عمومی با این نام کاربری پیدا نشد.") from exc
                if isinstance(exc, errors.ChannelPrivateError):
                    raise TelegramError("این کانال عمومی در دسترس نیست یا خصوصی شده است.") from exc
                if isinstance(exc, (TimeoutError, OSError, ConnectionError)):
                    raise TelegramError("ارتباط با تلگرام برای دریافت کانال برقرار نشد.", retryable=True) from exc
                if isinstance(exc, (errors.RPCError, ValueError)):
                    raise TelegramError("کانال عمومی پیدا نشد یا در دسترس نیست.") from exc
                raise TelegramError("دریافت اطلاعات کانال از تلگرام ناموفق بود.", retryable=True) from exc

            title = _validate_channel(entity, username)
            scan_limit = min(200, max(count * 2, count + 20))
            raw_messages: list[Any] = []
            try:
                async with asyncio.timeout(90):
                    async for message in client.iter_messages(entity, limit=scan_limit):
                        if getattr(message, "action", None) is not None:
                            continue
                        raw_messages.append(message)
                        if len(raw_messages) >= count:
                            break
            except errors.FloodWaitError as exc:
                raise TelegramError(
                    f"تلگرام موقتاً درخواست را محدود کرده است؛ {int(getattr(exc, 'seconds', 0))} ثانیه دیگر تلاش کنید.",
                    retryable=True,
                ) from exc
            except Exception as exc:
                if _is_auth_error(exc):
                    raise TelegramAuthError("نشست تلگرام منقضی یا لغو شده است.") from exc
                if isinstance(exc, (errors.ChannelPrivateError, errors.ChatForbiddenError)):
                    raise TelegramError("دسترسی به این کانال ممکن نیست.") from exc
                if isinstance(exc, (TimeoutError, OSError, ConnectionError, errors.RPCError)):
                    raise TelegramError("دریافت پیام‌های کانال از تلگرام ناموفق بود.", retryable=True) from exc
                raise TelegramError("دریافت پیام‌های کانال از تلگرام ناموفق بود.", retryable=True) from exc

            if not raw_messages:
                raise TelegramError("پیام قابل نمایشی در این کانال پیدا نشد.")

            grouped: list[tuple[Any, list[Any]]] = []
            for message in raw_messages:
                group_id = getattr(message, "grouped_id", None)
                if group_id is not None and grouped and grouped[-1][0] == group_id:
                    grouped[-1][1].append(message)
                else:
                    grouped.append((group_id, [message]))

            media_candidates = 0
            for _, members in grouped:
                for message in members:
                    media_candidates += _media_kind(message) is not None
            if media_candidates > self.max_media:
                raise TelegramError(
                    f"تعداد رسانه‌های این {len(raw_messages)} پیام ({media_candidates}) از سقف {self.max_media} بیشتر است؛ تعداد کمتری درخواست کنید."
                )

            delivered: list[ChannelMessage] = []
            downloaded: list[Path] = []
            total_bytes = 0
            try:
                for _, members in reversed(grouped):
                    texts: list[str] = []
                    notes: list[str] = []
                    media: list[ChannelMedia] = []
                    for message in reversed(members):
                        text = getattr(message, "message", None)
                        if isinstance(text, str) and text.strip() and text not in texts:
                            texts.append(text)
                        kind = _media_kind(message)
                        if kind is None:
                            if getattr(message, "media", None) is not None:
                                notes.append("پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد.")
                            continue
                        if progress is not None:
                            with contextlib.suppress(Exception):
                                result = progress(f"دریافت رسانه پیام {getattr(message, 'id', '?')} از تلگرام…")
                                if asyncio.iscoroutine(result):
                                    await result
                        path, filename, size = await self._download_media(
                            client,
                            message,
                            directory,
                            kind,
                            total_bytes,
                            downloaded,
                        )
                        total_bytes += size
                        downloaded.append(path)
                        media.append(ChannelMedia(path=path, filename=filename, kind=kind, size=size))
                    first = members[0]
                    text_joined = "\n\n".join(texts)
                    if not text_joined and not media and not notes:
                        notes.append("پیام بدون متن یا پیوست قابل نمایش است.")
                    delivered.append(
                        ChannelMessage(
                            message_id=int(getattr(first, "id", 0) or 0),
                            date=_short_date(getattr(first, "date", None)),
                            text=text_joined,
                            media=media,
                            notes=notes,
                        )
                    )
            except BaseException:
                for path in downloaded:
                    with contextlib.suppress(OSError):
                        path.unlink()
                raise
            return ChannelFeed(
                username=username,
                title=title,
                url=canonical,
                messages=tuple(delivered),
            )

    async def _download_media(
        self,
        client: Any,
        message: Any,
        directory: Path,
        kind: str,
        total_bytes: int,
        downloaded: list[Path],
    ) -> tuple[Path, str, int]:
        message_id = int(getattr(message, "id", 0) or 0)
        file_info = getattr(message, "file", None)
        original_name = getattr(file_info, "name", None) if file_info is not None else None
        mime = getattr(file_info, "mime_type", None) if file_info is not None else None
        declared = getattr(file_info, "size", None) if file_info is not None else None
        if kind == "photo":
            filename = f"photo-{message_id}.jpg"
            default_ext = ".jpg"
        else:
            filename = safe_filename(str(original_name) if original_name else "", f"video-{message_id}.mp4")
            default_ext = ".mp4"
            if not Path(filename).suffix:
                filename += _media_extension(None, mime, default_ext)
        filename = safe_filename(filename, f"{kind}-{message_id}{default_ext}")
        declared_size = int(declared) if isinstance(declared, (int, float)) and declared > 0 else None
        if declared_size is not None and declared_size > self.max_file_bytes:
            raise TelegramError("حجم یکی از فایل‌های کانال از سقف مجاز هر فایل بیشتر است.")
        remaining_room = self.max_batch_bytes - total_bytes
        if declared_size is not None and declared_size > remaining_room:
            raise TelegramError("حجم کل رسانه‌های درخواستی از سقف مجاز بیشتر است؛ تعداد پیام کمتری درخواست کنید.")
        target = directory / f"tg-{message_id}-{len(downloaded):02d}{Path(filename).suffix.lower() or default_ext}"
        allowed = min(self.max_file_bytes, remaining_room)

        def guard(current: int, total: int) -> None:
            if current > allowed:
                raise TelegramError("حجم رسانه‌های دریافتی از تلگرام از سقف مجاز بیشتر است.")

        try:
            async with asyncio.timeout(self.download_timeout):
                result = await client.download_media(message, file=target, progress_callback=guard)
        except TelegramError:
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        except errors.FloodWaitError as exc:
            with contextlib.suppress(OSError):
                target.unlink()
            raise TelegramError(
                f"تلگرام موقتاً دانلود را محدود کرده است؛ {int(getattr(exc, 'seconds', 0))} ثانیه دیگر تلاش کنید.",
                retryable=True,
            ) from exc
        except asyncio.CancelledError:
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        except Exception as exc:
            with contextlib.suppress(OSError):
                target.unlink()
            if _is_auth_error(exc):
                raise TelegramAuthError("نشست تلگرام منقضی یا لغو شده است.") from exc
            if isinstance(exc, TimeoutError):
                raise TelegramError("مهلت دانلود رسانه از تلگرام به پایان رسید.", retryable=True) from exc
            if isinstance(exc, (errors.FileReferenceExpiredError, errors.MediaEmptyError)):
                raise TelegramError("رسانه این پیام در دسترس نیست یا منقضی شده است.") from exc
            if isinstance(exc, (errors.ChatForbiddenError, errors.ChannelPrivateError, errors.MessageIdInvalidError)):
                raise TelegramError("دسترسی به رسانه این پیام ممکن نیست یا محافظت‌شده است.") from exc
            if isinstance(exc, (OSError, ConnectionError, errors.RPCError)):
                raise TelegramError("دانلود رسانه از تلگرام ناموفق بود.", retryable=True) from exc
            raise TelegramError("دانلود رسانه از تلگرام ناموفق بود.", retryable=True) from exc
        returned = result if isinstance(result, (str, Path)) else target
        path = Path(returned)
        try:
            resolved_dir = directory.resolve()
            resolved = path.resolve()
            if not resolved.is_file() or not resolved.is_relative_to(resolved_dir):
                raise TelegramError("فایل رسانه دریافتی از تلگرام معتبر نبود.")
            size = resolved.stat().st_size
            if size <= 0:
                raise TelegramError("فایل رسانه دریافتی از تلگرام خالی بود.")
            if size > allowed:
                raise TelegramError("حجم رسانه‌های دریافتی از تلگرام از سقف مجاز بیشتر است.")
            return resolved, filename, size
        except BaseException:
            with contextlib.suppress(OSError):
                path.unlink()
            raise

    async def get_me_id(self) -> int:
        if self._client is None:
            await self.start()
        result = await self._client.get_me()
        return int(getattr(result, "id", 0) or 0)


def _media_kind(message: Any) -> str | None:
    photo = getattr(message, "photo", None)
    if photo is not None:
        return "photo"
    video = getattr(message, "video", None)
    if video is not None:
        return "video"
    document = getattr(message, "document", None)
    if document is not None:
        mime = (getattr(document, "mime_type", None) or "").lower()
        if mime.startswith("video/"):
            return "video"
    return None
