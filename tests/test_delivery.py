from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest
from conftest import FakeAPI

from bale_bot.api import BaleError
from bale_bot.delivery import Delivery, format_size, media_kind, safe_text, safe_url, split_text
from scripts import reassemble


class RejectingMediaAPI(FakeAPI):
    def __init__(self, error: BaleError, rejected: set[str] | None = None) -> None:
        super().__init__()
        self.error = error
        self.rejected = rejected
        self.attempts: list[str] = []

    async def send_media(
        self,
        method: str,
        chat_id: int,
        field_name: str,
        path: Path,
        *,
        caption: str | None = None,
        extra: dict | None = None,
    ) -> dict:
        self.attempts.append(path.name)
        if self.rejected is None or path.name in self.rejected:
            raise self.error
        return await super().send_media(method, chat_id, field_name, path, caption=caption, extra=extra)


def test_safe_text_neutralizes_markdown_and_controls() -> None:
    assert safe_text("a*b_c`d[e]f") == "a∗b＿cˋd［e］f"
    assert safe_text("/start") == "/\u200bstart"
    assert safe_text("@user #tag") == "@\u200buser #\u200btag"
    assert safe_text("line\x00one\r\ntwo\x07") == "lineone\ntwo"
    assert safe_text("   ") == "—"
    assert safe_text("") == "—"
    assert safe_text("abcdef", limit=4) == "abc…"
    assert safe_text("سلام دنیا", limit=5) == "سلام…"
    assert safe_text("  trim  ") == "trim"


def test_safe_url_encodes_markdown_characters() -> None:
    assert safe_url("https://example.com/a_b(c)?x=1&y=2#z") == (
        "https://example.com/a%5Fb%28c%29?x=1&y=2#z"
    )
    assert safe_url("http://example.com/فایل") == "http://example.com/%D9%81%D8%A7%DB%8C%D9%84"
    for bad in (
        "javascript:alert(1)",
        "ftp://example.com/x",
        "https://user:pass@example.com/",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "http://[::1",
        "",
        "https://example.com/" + "a" * 2100,
    ):
        assert safe_url(bad) == ""


def test_format_size() -> None:
    assert format_size(0) == "0 بایت"
    assert format_size(512) == "512 بایت"
    assert format_size(1024) == "1.0 KB"
    assert format_size(19_000_000) == "18.1 MB"
    assert format_size(1024**3) == "1.0 GB"
    assert format_size(-5) == "0 بایت"


def test_split_text() -> None:
    assert split_text("   \n ") == []
    assert split_text("short") == ["short"]
    assert split_text("a" * 12, limit=5) == ["aaaaa", "aaaaa", "aa"]
    assert split_text("hello world foo", limit=8) == ["hello", "world", "foo"]
    assert split_text("line1\nline2\nline3\nline4", limit=12) == ["line1\nline2", "line3\nline4"]
    assert split_text("line1\nline2\nline3\nline4", limit=7) == ["line1", "line2", "line3", "line4"]
    assert all(len(chunk) <= 20 for chunk in split_text("کلمه " * 50, limit=20))


def test_media_kind() -> None:
    assert media_kind(Path("a.jpg")) == "photo"
    assert media_kind(Path("a.bin"), "image/png") == "photo"
    assert media_kind(Path("a.mp4")) == "video"
    assert media_kind(Path("a.bin"), "video/webm") == "video"
    assert media_kind(Path("a.mp3")) == "audio"
    assert media_kind(Path("a.bin"), "audio/ogg") == "audio"
    assert media_kind(Path("a.pdf")) == "document"


async def test_send_text_chunks_and_markup() -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    await delivery.send_text(5, "a" * 12, reply_markup={"k": 1})
    # Default chunk size 3800: single message.
    assert len(api.messages) == 1
    assert api.messages[0].reply_markup == {"k": 1}
    assert api.messages[0].chat_id == 5

    api2 = FakeAPI()
    delivery2 = Delivery(api2, upload_limit=1000, photo_upload_limit=500)
    text = "\n".join(f"line-{i} " + "x" * 3700 for i in range(4))
    await delivery2.send_text(7, text, reply_markup={"k": 2})
    assert len(api2.messages) >= 2
    assert all(msg.reply_markup is None for msg in api2.messages[:-1])
    assert api2.messages[-1].reply_markup == {"k": 2}

    api3 = FakeAPI()
    delivery3 = Delivery(api3, upload_limit=1000, photo_upload_limit=500)
    await delivery3.send_text(8, "x" * 3800 * 5, max_chunks=2)
    assert len(api3.messages) == 2
    assert "ادامه پیام حذف شد" in api3.texts[-1]

    api4 = FakeAPI()
    delivery4 = Delivery(api4, upload_limit=1000, photo_upload_limit=500)
    await delivery4.send_text(9, "\x00  ")
    assert api4.texts == ["—"]


async def test_send_caption_and_limits_validation() -> None:
    with pytest.raises(ValueError):
        Delivery(FakeAPI(), upload_limit=0, photo_upload_limit=10)
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=2000, photo_upload_limit=2500)
    assert delivery.photo_upload_limit == 2000
    await delivery.send_caption(1, "  hello   world  ")
    assert api.texts == ["hello world"]


async def test_send_file_direct_dispatch_and_alias_cleanup(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    photo = tmp_path / "pic.jpg"
    photo.write_bytes(b"j" * 100)
    await delivery.send_file(1, photo, kind="photo", filename="my photo?.jpg", caption="cap *x*")
    assert api.media[-1].method == "sendPhoto"
    assert api.media[-1].field_name == "photo"
    assert api.media[-1].filename == "my-photo.jpg"
    assert api.media[-1].data == b"j" * 100
    assert api.media[-1].caption == "cap ∗x∗"
    assert not list(tmp_path.glob(".name-*"))

    big_photo = tmp_path / "big.jpg"
    big_photo.write_bytes(b"j" * 600)
    await delivery.send_file(1, big_photo, kind="photo")
    assert api.media[-1].method == "sendDocument"

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"v" * 10)
    await delivery.send_file(1, video)
    assert api.media[-1].method == "sendVideo"
    assert api.media[-1].field_name == "video"

    audio = tmp_path / "sound.mp3"
    audio.write_bytes(b"a" * 10)
    await delivery.send_file(1, audio)
    assert api.media[-1].method == "sendAudio"
    assert api.media[-1].field_name == "audio"

    document = tmp_path / "notes.pdf"
    document.write_bytes(b"d" * 10)
    await delivery.send_file(1, document, caption=None)
    assert api.media[-1].method == "sendDocument"
    assert api.media[-1].field_name == "document"
    assert api.media[-1].caption is None


async def test_send_file_permission_denied_retries_as_zip(tmp_path: Path) -> None:
    api = RejectingMediaAPI(BaleError("Forbidden: permission_denied", code=403), {"tool.exe"})
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "tool.exe"
    content = b"MZ" + b"payload" * 10
    original.write_bytes(content)
    sent = await delivery.send_file(1, original, filename="tool.exe", caption="cap")
    assert sent == ["tool.zip"]
    assert api.attempts == ["tool.exe", "tool.zip"]
    assert len(api.media) == 1
    media = api.media[0]
    assert media.method == "sendDocument"
    assert media.field_name == "document"
    assert media.filename == "tool.zip"
    assert media.caption is not None and "cap" in media.caption and "ZIP" in media.caption
    with zipfile.ZipFile(io.BytesIO(media.data)) as bundle:
        assert bundle.namelist() == ["tool.exe"]
        assert bundle.read("tool.exe") == content
    assert not list(tmp_path.glob(".deliver-*"))
    assert not list(tmp_path.glob(".name-*"))


async def test_send_file_non_permission_error_is_not_retried(tmp_path: Path) -> None:
    api = RejectingMediaAPI(BaleError("Bad Request: invalid", code=400))
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "tool.exe"
    original.write_bytes(b"MZdata")
    with pytest.raises(BaleError):
        await delivery.send_file(1, original)
    assert api.attempts == ["tool.exe"]
    assert api.media == []
    assert not list(tmp_path.glob(".deliver-*"))


async def test_send_file_permission_denied_fallback_failure_is_readable(tmp_path: Path) -> None:
    api = RejectingMediaAPI(BaleError("Forbidden: permission_denied", code=403))
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "tool.exe"
    original.write_bytes(b"MZdata")
    with pytest.raises(BaleError) as exc:
        await delivery.send_file(1, original)
    assert exc.value.code == 403
    assert "بله" in exc.value.description
    assert api.attempts == ["tool.exe", "tool.zip"]
    assert api.media == []
    assert not list(tmp_path.glob(".deliver-*"))
    assert not list(tmp_path.glob(".name-*"))


async def test_send_file_apk_fallback_is_deflated(tmp_path: Path) -> None:
    api = RejectingMediaAPI(BaleError("Forbidden: permission_denied", code=403), {"app.apk"})
    delivery = Delivery(api, upload_limit=5000, photo_upload_limit=2000)
    original = tmp_path / "app.apk"
    content = b"APK" + b"A" * 4000
    original.write_bytes(content)
    sent = await delivery.send_file(1, original, filename="app.apk", caption="apk")
    assert sent == ["app.zip"]
    assert api.attempts == ["app.apk", "app.zip"]
    with zipfile.ZipFile(io.BytesIO(api.media[0].data)) as bundle:
        info = bundle.getinfo("app.apk")
        assert info.compress_type == zipfile.ZIP_DEFLATED
        assert bundle.read("app.apk") == content


async def test_send_file_large_apk_is_deflated_and_not_split(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "big.apk"
    original.write_bytes(b"APK" + b"A" * 200_000)
    sent = await delivery.send_file(1, original)
    assert sent == ["big.zip"]
    assert len(api.media) == 1
    with zipfile.ZipFile(io.BytesIO(api.media[0].data)) as bundle:
        assert bundle.getinfo("big.apk").compress_type == zipfile.ZIP_DEFLATED
        assert bundle.read("big.apk") == b"APK" + b"A" * 200_000


async def test_send_file_split_part_permission_denied_is_readable(tmp_path: Path) -> None:
    api = RejectingMediaAPI(BaleError("Forbidden: permission_denied", code=403))
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "my_report.txt"
    original.write_bytes(os.urandom(2500))
    with pytest.raises(BaleError) as exc:
        await delivery.send_file(1, original)
    assert exc.value.code == 403
    assert "بخش 1 از 3" in exc.value.description
    assert "بله" in exc.value.description
    assert api.attempts == ["my-report.zip.001"]
    assert api.media == []
    assert not list(tmp_path.glob(".deliver-*"))
    assert not list(tmp_path.glob(".name-*"))


async def test_send_file_rejects_empty_and_missing(tmp_path: Path) -> None:
    delivery = Delivery(FakeAPI(), upload_limit=1000, photo_upload_limit=500)
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        await delivery.send_file(1, empty)
    with pytest.raises(FileNotFoundError):
        await delivery.send_file(1, tmp_path / "missing.txt")


async def test_send_file_large_creates_split_zip_and_reassembles(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "my_report.txt"
    content = os.urandom(2500)
    original.write_bytes(content)
    sent = await delivery.send_file(1, original, caption="unused")
    assert sent == ["my-report.zip.001", "my-report.zip.002", "my-report.zip.003"]
    assert [m.method for m in api.media] == ["sendDocument"] * 3
    assert [m.filename for m in api.media] == sent
    assert all(len(m.data) <= 1000 for m in api.media)
    assert all("بخش" in (m.caption or "") for m in api.media)
    assert "my＿report.txt" in (api.media[0].caption or "")
    assert "my-report.zip.001" in (api.media[0].caption or "")

    archive_bytes = b"".join(m.data for m in api.media)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as bundle:
        assert bundle.namelist() == ["my_report.txt"]
        assert bundle.read("my_report.txt") == content
    digest = hashlib.sha256(archive_bytes).hexdigest()

    instructions = api.texts[-1]
    assert "my＿report.txt" in instructions
    assert "2.4 KB" in instructions or "2.5 KB" in instructions or "2.6 KB" in instructions
    assert "my-report.zip" in instructions
    assert digest in instructions
    assert "```" in instructions
    assert f'python scripts/reassemble.py --prefix "my-report" --sha256 {digest} --extract-to extracted' in instructions
    assert not list(tmp_path.glob(".deliver-*"))

    parts_dir = tmp_path / "parts"
    parts_dir.mkdir()
    for media in api.media:
        (parts_dir / media.filename).write_bytes(media.data)
    assert reassemble.main(
        [
            "--prefix",
            "my-report",
            "--sha256",
            digest,
            "--parts-dir",
            str(parts_dir),
            "--extract-to",
            str(tmp_path / "extracted"),
        ]
    ) == 0
    assert (tmp_path / "extracted" / "my_report.txt").read_bytes() == content
    assert (parts_dir / "my-report.zip").read_bytes() == archive_bytes


async def test_send_file_large_compressible_gets_single_zip(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    original = tmp_path / "big-text.txt"
    original.write_bytes(b"A" * 200_000)
    sent = await delivery.send_file(1, original)
    assert sent == ["big-text.zip"]
    assert len(api.media) == 1
    media = api.media[0]
    assert media.method == "sendDocument"
    assert media.filename == "big-text.zip"
    assert media.caption is not None and "ZIP آماده شد" in media.caption
    assert "big-text.txt" in media.caption
    with zipfile.ZipFile(io.BytesIO(media.data)) as bundle:
        assert bundle.read("big-text.txt") == b"A" * 200_000
    assert not list(tmp_path.glob(".deliver-*"))


async def test_send_file_large_existing_zip_is_split_without_recompression(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=800, photo_upload_limit=500)
    original = tmp_path / "bundle_source.zip"
    with zipfile.ZipFile(original, "w", compression=zipfile.ZIP_STORED) as bundle:
        bundle.writestr("payload.bin", os.urandom(1200))
    original_bytes = original.read_bytes()
    assert len(original_bytes) > 800
    sent = await delivery.send_file(1, original, filename="bundle.zip")
    assert sent[0] == "bundle.zip.001"
    assert len(sent) == 2
    assert b"".join(m.data for m in api.media) == original_bytes


def test_archive_name_sanitization() -> None:
    assert Delivery._archive_name("my_report?.txt") == "my-report.zip"
    persian = f"file-{hashlib.sha1('فایل_گزارش.txt'.encode()).hexdigest()[:8]}.zip"
    assert Delivery._archive_name("فایل_گزارش.txt") == persian
    dots = f"file-{hashlib.sha1(b'....txt').hexdigest()[:8]}.zip"
    assert Delivery._archive_name("....txt") == dots
    assert Delivery._archive_name("x" * 200 + ".txt") == ("x" * 80) + ".zip"


async def test_send_file_persian_video_uses_ascii_part_names(tmp_path: Path) -> None:
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=1000, photo_upload_limit=500)
    title = "شُل کن_ترین وسایل دنیا رو امتحان کردیم!!! [OeBkm37F2uI].mp4"
    original = tmp_path / "video.mp4"
    content = os.urandom(2500)
    original.write_bytes(content)
    sent = await delivery.send_file(1, original, kind="video", filename=title)
    assert sent == ["OeBkm37F2uI.zip.001", "OeBkm37F2uI.zip.002", "OeBkm37F2uI.zip.003"]
    assert [m.filename for m in api.media] == sent
    assert all(m.filename and m.filename.isascii() and " " not in m.filename for m in api.media)
    archive_bytes = b"".join(m.data for m in api.media)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as bundle:
        assert bundle.namelist() == [title]
        assert bundle.read(title) == content
    instructions = api.texts[-1]
    assert "OeBkm37F2uI.zip" in instructions
    assert "7-Zip" in instructions
    assert 'python scripts/reassemble.py --prefix "OeBkm37F2uI"' in instructions


async def test_ascii_upload_name() -> None:
    from bale_bot.delivery import _ascii_upload_name

    assert _ascii_upload_name("my photo_.jpg") == "my-photo.jpg"
    assert _ascii_upload_name("Page _Title_.txt") == "Page-Title.txt"
    assert _ascii_upload_name("شُل کن [OeBkm37F2uI].mp4") == "OeBkm37F2uI.mp4"
    assert _ascii_upload_name("report.tar.gz") == "report.tar.gz"
    fallback = _ascii_upload_name("فقط فارسی.pdf")
    assert fallback.startswith("file-") and fallback.endswith(".pdf")
    long_name = _ascii_upload_name("a" * 120 + ".zip.001")
    assert len(long_name) <= 88 and long_name.endswith(".zip.001")
