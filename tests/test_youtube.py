from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bale_bot.services import youtube
from bale_bot.services.youtube import (
    DownloadedVideo,
    SearchItem,
    VideoInfo,
    YouTubeError,
    YouTubeService,
    _human_failure,
    normalize_digits,
    normalize_video_url,
    parse_quality,
    video_format_selector,
)


def result(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout.encode(), stderr=stderr.encode())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("http://youtube.com/watch?v=dQw4w9WgXcQ&t=10", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ/", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ/", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ("HTTPS://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ],
)
def test_normalize_video_url_valid(raw: str, expected: str) -> None:
    assert normalize_video_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "javascript:alert(1)",
        "ftp://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://evil.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
        "https://user@youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com:8443/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/",
        "https://youtu.be/short",
        "https://youtu.be/dQw4w9WgXcQ/extra",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ1",
        "https://www.youtube.com/channel/dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=PL1",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ/extra",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ\x00",
        "https://www.youtube.com/watch?v=" + "a" * 500,
    ],
)
def test_normalize_video_url_rejects(raw: str) -> None:
    with pytest.raises(YouTubeError):
        normalize_video_url(raw)


def test_parse_quality_and_digits() -> None:
    assert normalize_digits("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩") == "01234567890123456789"
    assert parse_quality(None) == "480"
    assert parse_quality("") == "480"
    assert parse_quality("720") == "720"
    assert parse_quality("720p") == "720"
    assert parse_quality("۷۲۰") == "720"
    assert parse_quality(" BEST ") == "best"
    for bad in ("240p!", "4k", "361", "1080p60", "x"):
        with pytest.raises(YouTubeError):
            parse_quality(bad)


def test_video_format_selector() -> None:
    assert video_format_selector("best") == "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
    selector = video_format_selector("720")
    assert "bv*[height<=?720][ext=mp4]+ba[ext=m4a]" in selector
    assert "b[height<=?720]" in selector


@pytest.mark.parametrize(
    ("stderr", "timeout", "retryable", "fragment"),
    [
        ("", True, True, "مهلت"),
        ("Sign in to confirm you're not a bot", False, True, "مقابله با ربات"),
        ("ERROR: Private video", False, False, "خصوصی"),
        ("Age-restricted content", False, False, "سنی"),
        ("Join this channel to get access", False, False, "اعضای"),
        ("Not available in your country", False, False, "منطقه"),
        ("ffmpeg not found", False, False, "FFmpeg"),
        ("cookies are invalid", False, False, "کوکی"),
        ("connection timed out", False, True, "مهلت"),
        ("Video unavailable", False, False, "در دسترس نیست"),
        ("something odd", False, True, "ناموفق"),
    ],
)
def test_human_failure(stderr: str, timeout: bool, retryable: bool, fragment: str) -> None:
    err = _human_failure(stderr, timeout=timeout)
    assert err.retryable is retryable
    assert fragment in err.message


async def test_search_builds_args_and_filters_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService(proxy="http://proxy:8080")
    captured: dict[str, Any] = {}

    async def fake_run(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        captured["args"] = args
        captured["timeout"] = timeout
        captured["cwd"] = cwd
        payload = {
            "entries": [
                {"id": "dQw4w9WgXcQ", "title": "First", "channel": "Chan", "duration": 61.5},
                {"id": "dQw4w9WgXcQ", "title": "Duplicate"},
                {"id": "short", "title": "Bad"},
                "junk",
                {"id": "abcdefghijk", "title": "", "uploader": "Uploader", "duration": -1},
            ]
        }
        return result(stdout=json.dumps(payload))

    monkeypatch.setattr(service, "_run_capture", fake_run)
    items = await service.search("  python   tutorial  ")
    assert items == [
        SearchItem(
            video_id="dQw4w9WgXcQ",
            title="First",
            duration=61,
            uploader="Chan",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        ),
        SearchItem(
            video_id="abcdefghijk",
            title="بدون عنوان",
            duration=None,
            uploader="Uploader",
            url="https://www.youtube.com/watch?v=abcdefghijk",
        ),
    ]
    args = captured["args"]
    assert "ytsearch8:python tutorial" in args
    assert "--flat-playlist" in args and "--skip-download" in args and "--dump-single-json" in args
    assert args[args.index("--playlist-end") + 1] == "8"
    assert args[args.index("--proxy") + 1] == "http://proxy:8080"
    assert captured["cwd"] is None
    assert captured["timeout"] == service.search_timeout


async def test_search_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    service = YouTubeService()
    with pytest.raises(YouTubeError):
        await service.search("   ")

    async def fail(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(returncode=1, stderr="ERROR: Sign in to confirm you're not a bot")

    monkeypatch.setattr(service, "_run_capture", fail)
    with pytest.raises(YouTubeError) as exc:
        await service.search("query")
    assert exc.value.retryable is True

    async def bad_json(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(stdout="not json")

    monkeypatch.setattr(service, "_run_capture", bad_json)
    with pytest.raises(YouTubeError) as exc2:
        await service.search("query")
    assert exc2.value.retryable is False

    async def empty(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(stdout=json.dumps({"entries": []}))

    monkeypatch.setattr(service, "_run_capture", empty)
    with pytest.raises(YouTubeError):
        await service.search("query")


def info_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "dQw4w9WgXcQ",
        "title": "A Video",
        "channel": "A Channel",
        "duration": 61.4,
        "live_status": "not_live",
        "is_live": False,
    }
    payload.update(overrides)
    return payload


async def test_inspect_valid_and_invalid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService(max_duration=120)
    captured: dict[str, Any] = {}

    async def fake_run(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        captured["args"] = args
        captured["cwd"] = cwd
        return result(stdout=json.dumps(info_payload()))

    monkeypatch.setattr(service, "_run_capture", fake_run)
    info = await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert info == VideoInfo(
        video_id="dQw4w9WgXcQ",
        title="A Video",
        duration=61,
        uploader="A Channel",
        webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    assert captured["cwd"] == tmp_path / "yt"
    assert captured["args"][-2:] == ["--", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
    assert "--no-playlist" in captured["args"] and "--skip-download" in captured["args"]

    cases = [
        (info_payload(_type="playlist"), False),
        (info_payload(id="wrongwrong1"), False),
        (info_payload(is_live=True), False),
        (info_payload(live_status="is_upcoming"), False),
        (info_payload(live_status="post_live"), False),
        (info_payload(duration=None), False),
        (info_payload(duration=-1), False),
        (info_payload(duration=121), False),
    ]
    for payload, _ in cases:
        async def fake_case(args: list[str], *, timeout: float, cwd: Path | None = None, p=payload) -> SimpleNamespace:
            return result(stdout=json.dumps(p))

        monkeypatch.setattr(service, "_run_capture", fake_case)
        with pytest.raises(YouTubeError):
            await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")

    async def bad_json(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(stdout="[broken")

    monkeypatch.setattr(service, "_run_capture", bad_json)
    with pytest.raises(YouTubeError):
        await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")

    async def fail(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(returncode=1, stderr="ERROR: Private video")

    monkeypatch.setattr(service, "_run_capture", fail)
    with pytest.raises(YouTubeError) as exc:
        await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert exc.value.retryable is False


async def test_download_video_args_cookies_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService(proxy="http://proxy:8080", cookies="COOKIE-DATA", max_bytes=1000)
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        assert url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        return info

    captured: dict[str, Any] = {}

    async def fake_download_process(args: list[str], directory: Path, progress: Any) -> Path:
        captured["args"] = args
        assert service._cookie_file is not None and service._cookie_file.exists()
        assert service._cookie_file.read_text(encoding="utf-8") == "COOKIE-DATA"
        assert str(service._cookie_file) in args
        target = directory / "Title [dQw4w9WgXcQ].mp4"
        target.write_bytes(b"v" * 100)
        return target

    monkeypatch.setattr(service, "inspect", fake_inspect)
    monkeypatch.setattr(service, "_download_process", fake_download_process)
    directory = tmp_path / "yt"
    progress_messages: list[str] = []

    async def progress(text: str) -> None:
        progress_messages.append(text)

    result_video = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", directory, kind="video", quality="720", progress=progress
    )
    assert result_video == DownloadedVideo(
        path=directory / "Title [dQw4w9WgXcQ].mp4", title="Title", size=100, kind="video"
    )
    args = captured["args"]
    assert args[args.index("--format") + 1] == video_format_selector("720")
    assert args[args.index("--merge-output-format") + 1] == "mp4"
    assert args[args.index("--js-runtimes") + 1] == "deno"
    assert args[args.index("--max-filesize") + 1] == "1000"
    assert args[args.index("--paths") + 1] == str(directory)
    assert args[args.index("--proxy") + 1] == "http://proxy:8080"
    assert args[-2:] == ["--", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
    assert "--cookies" in args
    assert service._cookie_file is None
    assert not (directory / ".youtube-cookies.txt").exists()


async def test_download_audio_args_and_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService(max_bytes=50)
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    captured: dict[str, Any] = {}

    async def fake_download_process(args: list[str], directory: Path, progress: Any) -> Path:
        captured["args"] = args
        target = directory / "audio.mp3"
        target.write_bytes(b"a" * 20)
        return target

    monkeypatch.setattr(service, "inspect", fake_inspect)
    monkeypatch.setattr(service, "_download_process", fake_download_process)
    result_audio = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="audio", quality="ignored"
    )
    assert result_audio.kind == "audio" and result_audio.size == 20
    args = captured["args"]
    assert args[args.index("--format") + 1] == "ba/b"
    assert "--extract-audio" in args
    assert args[args.index("--audio-format") + 1] == "mp3"
    assert args[args.index("--audio-quality") + 1] == "0"
    assert "--merge-output-format" not in args

    with pytest.raises(ValueError):
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="gif", quality="480")

    async def too_big(args: list[str], directory: Path, progress: Any) -> Path:
        target = directory / "big.mp4"
        target.write_bytes(b"x" * 51)
        return target

    monkeypatch.setattr(service, "_download_process", too_big)
    with pytest.raises(YouTubeError) as exc:
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="video", quality="480")
    assert "حجم" in exc.value.message

    async def empty(args: list[str], directory: Path, progress: Any) -> Path:
        target = directory / "empty.mp4"
        target.write_bytes(b"")
        return target

    monkeypatch.setattr(service, "_download_process", empty)
    with pytest.raises(YouTubeError):
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="video", quality="480")


class FakeStream:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = list(lines)

    async def readline(self) -> bytes:
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else b""


class FakeProc:
    def __init__(self, stdout_lines: list[bytes], stderr_lines: list[bytes], returncode: int) -> None:
        self.pid = 12345
        self.returncode: int | None = None
        self._final_returncode = returncode
        self.stdout = FakeStream(stdout_lines)
        self.stderr = FakeStream(stderr_lines)

    async def wait(self) -> int:
        for _ in range(500):
            await asyncio.sleep(0)
            if not self.stdout.lines and not self.stderr.lines:
                break
        if self.returncode is None:
            self.returncode = self._final_returncode
        return self.returncode


async def test_download_process_parses_progress_and_filepath(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "out.mp4"
    target.write_bytes(b"video")
    stdout_lines = [
        b"PROGRESS  10.0%|10|100\n",
        b"PROGRESS  20.0%|20|100\n",
        b"PROGRESS  30.0%|30|100\n",
        b"PROGRESS  31.0%|31|100\n",
        b"PROGRESS  40.0%|40|100\n",
        (str(target) + "\n").encode(),
    ]
    proc = FakeProc(stdout_lines, [], 0)
    captured: dict[str, Any] = {}

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProc:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return proc

    monkeypatch.setattr(youtube.asyncio, "create_subprocess_exec", fake_exec)
    service = YouTubeService()
    progress_messages: list[str] = []

    async def progress(text: str) -> None:
        progress_messages.append(text)

    chosen = await service._download_process(["yt-dlp", "url"], tmp_path, progress)
    assert chosen == target.resolve()
    assert progress_messages == [
        "دانلود از یوتیوب: 10٪",
        "دانلود از یوتیوب: 20٪",
        "دانلود از یوتیوب: 30٪",
        "دانلود از یوتیوب: 40٪",
    ]
    assert captured["kwargs"]["cwd"] == str(tmp_path)


async def test_download_process_failures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService()
    proc = FakeProc([], [b"ERROR: Sign in to confirm you're not a bot\n"], 1)

    async def fake_exec_fail(*args: str, **kwargs: Any) -> FakeProc:
        return proc

    monkeypatch.setattr(youtube.asyncio, "create_subprocess_exec", fake_exec_fail)
    with pytest.raises(YouTubeError) as exc:
        await service._download_process(["yt-dlp"], tmp_path, None)
    assert exc.value.retryable is True

    proc2 = FakeProc([b"no file mentioned\n"], [], 0)

    async def fake_exec_none(*args: str, **kwargs: Any) -> FakeProc:
        return proc2

    monkeypatch.setattr(youtube.asyncio, "create_subprocess_exec", fake_exec_none)
    with pytest.raises(YouTubeError) as exc2:
        await service._download_process(["yt-dlp"], tmp_path, None)
    assert "مشخص نشد" in exc2.value.message

    (tmp_path / "one.mp4").write_bytes(b"1")
    (tmp_path / "two.mp4").write_bytes(b"2")
    proc3 = FakeProc([b"no file mentioned\n"], [], 0)

    async def fake_exec_ambiguous(*args: str, **kwargs: Any) -> FakeProc:
        return proc3

    monkeypatch.setattr(youtube.asyncio, "create_subprocess_exec", fake_exec_ambiguous)
    with pytest.raises(YouTubeError):
        await service._download_process(["yt-dlp"], tmp_path, None)
