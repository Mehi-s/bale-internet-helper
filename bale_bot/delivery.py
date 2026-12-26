from __future__ import annotations

import hashlib
import logging
import re
import shutil
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import quote, urlsplit

from .api import BaleAPI, BaleError
from .http import safe_filename

log = logging.getLogger(__name__)

MESSAGE_CHUNK = 3800
CAPTION_LIMIT = 1000
ALREADY_COMPRESSED = {
    ".7z",
    ".avi",
    ".bz2",
    ".flac",
    ".gif",
    ".gz",
    ".jpeg",
    ".jpg",
    ".m4a",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".ogg",
    ".png",
    ".rar",
    ".webm",
    ".webp",
    ".xz",
    ".zip",
}

_MARKDOWN_LOOKALIKES = str.maketrans(
    {
        "*": "∗",
        "_": "＿",
        "`": "ˋ",
        "[": "［",
        "]": "］",
    }
)


def safe_text(value: object, *, limit: int | None = None) -> str:
    """Render untrusted text without triggering Bale's always-on Markdown."""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    cleaned = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    cleaned = cleaned.translate(_MARKDOWN_LOOKALIKES)
    lines = []
    for line in cleaned.split("\n"):
        if line.startswith("/"):
            line = "/\u200b" + line[1:]
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = cleaned.replace("@", "@\u200b").replace("#", "#\u200b")
    cleaned = cleaned.strip()
    if limit is not None and len(cleaned) > limit:
        cleaned = cleaned[: max(1, limit - 1)].rstrip() + "…"
    return cleaned or "—"


def safe_url(value: object) -> str:
    """Percent-encode Markdown-active URL characters for use in a link destination."""
    url = str(value).strip()
    if not url or len(url) > 2048 or any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    encoded = quote(url, safe=":/?#@!$&+,;=%~.-")
    return encoded.replace("_", "%5F")


def format_size(size: int) -> str:
    value = float(max(0, size))
    for unit in ("بایت", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "بایت" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} بایت"


def split_text(text: str, limit: int = MESSAGE_CHUNK) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    if not text.strip():
        return []
    chunks: list[str] = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        chunk = remaining[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()
    return chunks


def media_kind(path: Path, content_type: str = "") -> str:
    suffix = path.suffix.lower()
    mime = content_type.lower().split(";", 1)[0].strip()
    if suffix in {".jpg", ".jpeg", ".png"} or mime in {"image/jpeg", "image/png"}:
        return "photo"
    if suffix in {".mp4", ".m4v", ".mov", ".mkv", ".webm"} or mime.startswith("video/"):
        return "video"
    if suffix in {".mp3", ".m4a", ".oga", ".ogg", ".wav", ".flac", ".opus"} or mime.startswith("audio/"):
        return "audio"
    return "document"


def _ascii_upload_name(name: str, *, default_stem: str = "file") -> str:
    # Bale stores percent-encoded multipart filenames literally (_XX), so uploads use plain ASCII.
    base = Path(name).name
    match = re.match(r"^(.*?)((?:\.[0-9A-Za-z]{1,8})+)?$", base)
    stem = match.group(1) if match else base
    tail = (match.group(2) if match else "") or ""
    cleaned = re.sub(r"[^0-9A-Za-z]+", "-", stem).strip("-")
    if not cleaned:
        digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{default_stem}-{digest}"
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip("-")
    return f"{cleaned}{tail}"


def _is_permission_denied(exc: BaleError) -> bool:
    return exc.code == 403 or "permission_denied" in exc.description.lower()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class Delivery:
    def __init__(
        self,
        api: BaleAPI,
        *,
        upload_limit: int,
        photo_upload_limit: int,
    ) -> None:
        if upload_limit <= 0 or photo_upload_limit <= 0:
            raise ValueError("upload limits must be positive")
        self.api = api
        self.upload_limit = upload_limit
        self.photo_upload_limit = min(photo_upload_limit, upload_limit)

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        max_chunks: int = 20,
    ) -> None:
        chunks = split_text(text)
        if not chunks:
            chunks = ["—"]
        if len(chunks) > max_chunks:
            chunks = chunks[: max_chunks - 1] + [chunks[-1][: MESSAGE_CHUNK - 80].rstrip() + "\n… ادامه پیام حذف شد."]
        for index, chunk in enumerate(chunks):
            markup = reply_markup if index == len(chunks) - 1 else None
            await self.api.send_message(chat_id, chunk, reply_markup=markup)

    async def send_caption(self, chat_id: int, caption: str) -> None:
        clean = " ".join(caption.split())
        await self.send_text(chat_id, safe_text(clean, limit=CAPTION_LIMIT), max_chunks=1)

    async def send_file(
        self,
        chat_id: int,
        path: Path,
        *,
        kind: str | None = None,
        filename: str | None = None,
        caption: str | None = None,
    ) -> list[str]:
        """Send a local file, zipping and splitting it when it exceeds the upload cap."""
        if not path.is_file():
            raise FileNotFoundError(path)
        size = path.stat().st_size
        if size == 0:
            raise ValueError("cannot send an empty file")
        chosen_kind = kind or media_kind(path)
        shown = safe_filename(filename or path.name, "file.bin")
        visible = _ascii_upload_name(shown)
        if size <= self.upload_limit:
            try:
                await self._send_upload(chat_id, path, visible, chosen_kind, caption)
            except BaleError as exc:
                if not _is_permission_denied(exc):
                    raise
                log.warning("Bale denied direct upload (code=%s); retrying as zip", exc.code)
                return await self._send_zipped_fallback(chat_id, path, shown, caption)
            return [visible]

        workdir = Path(tempfile.mkdtemp(prefix=".deliver-", dir=path.parent))
        try:
            if path.suffix.lower() == ".zip" and zipfile.is_zipfile(path):
                archive_name = self._archive_name(shown)
                archive = workdir / archive_name
                shutil.copyfile(path, archive)
            else:
                archive, archive_name = self._make_zip(path, shown, workdir)
            archive_digest = _sha256_file(archive)
            archive_size = archive.stat().st_size
            if archive_size <= self.upload_limit:
                note = (
                    f"فایل «{safe_text(shown, limit=200)}» ({format_size(size)}) برای ارسال، "
                    "به صورت ZIP آماده شد."
                )
                try:
                    await self._send_upload(
                        chat_id,
                        archive,
                        archive_name,
                        "document",
                        caption=note,
                    )
                except BaleError as exc:
                    if not _is_permission_denied(exc):
                        raise
                    log.warning("Bale denied archive upload (code=%s); retrying as zip", exc.code)
                    return await self._send_zipped_fallback(chat_id, archive, archive_name, note)
                return [archive_name]

            parts = self._split_archive(archive, workdir, archive_size)
            total = len(parts)
            sent_names: list[str] = []
            for index, part in enumerate(parts, start=1):
                part_caption = (
                    f"بخش {index} از {total} — «{safe_text(shown, limit=160)}»\n"
                    f"نام بخش: {safe_text(part.name)}\n"
                    "همه بخش‌ها را در یک پوشه ذخیره کنید."
                )
                try:
                    await self._send_upload(chat_id, part, part.name, "document", part_caption)
                except BaleError as exc:
                    if not _is_permission_denied(exc):
                        raise
                    log.warning("Bale denied archive part %s/%s (code=%s)", index, total, exc.code)
                    raise BaleError(
                        f"بله ارسال بخش {index} از {total} فایل «{safe_text(shown, limit=120)}» را نپذیرفت؛ "
                        "ممکن است ارسال این نوع فایل مجاز نباشد.",
                        code=exc.code,
                    ) from exc
                sent_names.append(part.name)
            zip_name = archive_name
            prefix = zip_name.rsplit(".zip", 1)[0]
            instructions = (
                f"فایل «{safe_text(shown, limit=200)}» ({format_size(size)}) در {total} بخش ZIP ارسال شد.\n"
                f"نام فایل اصلی: {safe_text(shown, limit=200)}\n"
                f"نام فایل ZIP پس از پیوستن بخش‌ها: {zip_name}\n"
                f"SHA-256 فایل ZIP: {archive_digest}\n"
                "همه بخش‌ها را در یک پوشه ذخیره کنید؛ با 7-Zip یا WinRAR می‌توانید فایل ‎.001.‎ را مستقیم باز کنید.\n"
                "برای پیوستن و باز کردن بخش‌ها در پوشه دانلودها اجرا کنید:\n"
                "```\n"
                f'python scripts/reassemble.py --prefix "{prefix}" --sha256 {archive_digest} '
                "--extract-to extracted\n"
                "```"
            )
            await self.send_text(chat_id, instructions, max_chunks=1)
            return sent_names
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    async def _send_zipped_fallback(
        self,
        chat_id: int,
        source: Path,
        shown_name: str,
        caption: str | None,
    ) -> list[str]:
        workdir = Path(tempfile.mkdtemp(prefix=".deliver-", dir=source.parent))
        try:
            archive, archive_name = self._make_zip(source, shown_name, workdir)
            note = (
                f"فایل «{safe_text(shown_name, limit=200)}» چون بله ارسال مستقیم آن را نپذیرفت، "
                "به صورت ZIP ارسال شد."
            )
            base = str(caption).strip() if caption else ""
            if len(base) > 700:
                base = base[:699].rstrip() + "…"
            combined = f"{base}\n{note}" if base else note
            try:
                await self._send_upload(chat_id, archive, archive_name, "document", combined)
            except BaleError as exc:
                if _is_permission_denied(exc):
                    raise BaleError(
                        "بله ارسال این فایل را نپذیرفت؛ ممکن است ارسال این نوع فایل مجاز نباشد.",
                        code=exc.code,
                    ) from exc
                raise
            return [archive_name]
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    async def _send_upload(
        self,
        chat_id: int,
        path: Path,
        visible_name: str,
        kind: str,
        caption: str | None,
    ) -> None:
        size = path.stat().st_size
        clean_caption = safe_text(caption, limit=CAPTION_LIMIT) if caption else None
        upload_path = path
        if path.name != visible_name:
            alias_dir = Path(tempfile.mkdtemp(prefix=".name-", dir=path.parent))
            upload_path = alias_dir / visible_name
            try:
                try:
                    upload_path.hardlink_to(path)
                except OSError:
                    shutil.copyfile(path, upload_path)
                await self._dispatch_media(chat_id, upload_path, kind, size, clean_caption)
            finally:
                shutil.rmtree(alias_dir, ignore_errors=True)
            return
        await self._dispatch_media(chat_id, upload_path, kind, size, clean_caption)

    async def _dispatch_media(
        self,
        chat_id: int,
        path: Path,
        kind: str,
        size: int,
        caption: str | None,
    ) -> None:
        suffix = path.suffix.lower()
        if kind == "photo" and suffix in {".jpg", ".jpeg", ".png"} and size <= self.photo_upload_limit:
            await self.api.send_media("sendPhoto", chat_id, "photo", path, caption=caption)
        elif kind == "video" and suffix in {".mp4", ".m4v", ".mov", ".mkv", ".webm"}:
            await self.api.send_media("sendVideo", chat_id, "video", path, caption=caption)
        elif kind == "audio" and suffix in {".mp3", ".m4a", ".oga", ".ogg", ".wav", ".flac", ".opus"}:
            await self.api.send_media("sendAudio", chat_id, "audio", path, caption=caption)
        else:
            await self.api.send_media("sendDocument", chat_id, "document", path, caption=caption)

    @staticmethod
    def _archive_name(shown_name: str) -> str:
        base = re.sub(r"[^0-9A-Za-z]+", "-", Path(shown_name).stem).strip("-")
        if not base:
            digest = hashlib.sha1(shown_name.encode("utf-8")).hexdigest()[:8]
            base = f"file-{digest}"
        if len(base) > 80:
            base = base[:80].rstrip("-")
        return f"{base}.zip"

    def _make_zip(self, source: Path, shown_name: str, workdir: Path) -> tuple[Path, str]:
        archive_name = self._archive_name(shown_name)
        archive = workdir / archive_name
        compression = zipfile.ZIP_STORED if source.suffix.lower() in ALREADY_COMPRESSED else zipfile.ZIP_DEFLATED
        with zipfile.ZipFile(archive, "w", compression=compression, allowZip64=True) as bundle:
            bundle.write(source, arcname=shown_name)
        return archive, archive_name

    def _split_archive(self, archive: Path, workdir: Path, total_size: int) -> list[Path]:
        pieces: list[Path] = []
        limit = self.upload_limit
        with archive.open("rb") as source:
            index = 1
            written = 0
            while written < total_size:
                piece = workdir / f"{archive.name}.{index:03d}"
                remaining = min(limit, total_size - written)
                with piece.open("wb") as output:
                    while remaining > 0:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise OSError("unexpected end of archive while splitting")
                        output.write(chunk)
                        remaining -= len(chunk)
                        written += len(chunk)
                pieces.append(piece)
                index += 1
        if written != total_size:
            raise OSError("archive size changed while splitting")
        return pieces

    async def send_documents(self, chat_id: int, paths: Sequence[Path]) -> None:
        for path in paths:
            await self.send_file(chat_id, path)
