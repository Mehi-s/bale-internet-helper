from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bale_bot.services import youtube
from bale_bot.services.invidious import (
    InvidiousRejected,
    InvidiousStream,
    InvidiousTooLarge,
    InvidiousUnavailable,
    InvidiousVideo,
)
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


class FakeInvidious:
    def __init__(
        self,
        videos: list[Any] | None = None,
        *,
        data: bytes = b"x" * 40,
        stream_chunks: dict[str, list[bytes]] | None = None,
        download_errors: dict[str, Exception] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.videos = list(videos or [])
        self.data = data
        self.stream_chunks = stream_chunks or {}
        self.download_errors = download_errors or {}
        self.delay = delay
        self.fetch_calls: list[tuple[str, set[str]]] = []
        self.download_calls: list[tuple[Any, Path, int]] = []

    async def fetch_video(self, video_id: str, *, exclude: Any = ()) -> Any:
        self.fetch_calls.append((video_id, set(exclude)))
        if not self.videos:
            raise InvidiousUnavailable("no candidates left")
        item = self.videos.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def download_stream(self, stream: Any, destination: Path, *, max_bytes: int, on_chunk: Any = None) -> int:
        self.download_calls.append((stream, destination, max_bytes))
        error = self.download_errors.get(stream.url)
        if error is not None:
            raise error
        if self.delay:
            destination.write_bytes(b"partial")
            await asyncio.sleep(self.delay)
        chunks = self.stream_chunks.get(stream.url, [self.data])
        written = 0
        with destination.open("wb") as handle:
            for chunk in chunks:
                written += len(chunk)
                handle.write(chunk)
                if on_chunk is not None:
                    await on_chunk(written, stream.content_length)
        return written


def inv_stream(
    itag: int,
    *,
    kind: str = "muxed",
    mime: str = "video/mp4",
    height: int | None = 360,
    bitrate: int = 500,
    content_length: int | None = None,
    url: str | None = None,
) -> Any:
    return InvidiousStream(
        url=url or f"https://inv.example/videoplayback?itag={itag}",
        mime=mime,
        kind=kind,
        height=height,
        bitrate=bitrate,
        itag=itag,
        content_length=content_length,
    )


def inv_video(
    *,
    instance: str = "https://inv.example",
    title: str = "Inv Title",
    duration: int = 61,
    muxed: tuple[Any, ...] = (),
    video: tuple[Any, ...] = (),
    audio: tuple[Any, ...] = (),
) -> Any:
    return InvidiousVideo(
        instance=instance,
        video_id="dQw4w9WgXcQ",
        title=title,
        duration=duration,
        uploader="Author",
        muxed=muxed,
        video=video,
        audio=audio,
    )


def install_fake_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict[str, Any]],
    *,
    output_bytes: bytes = b"m" * 30,
    fail: bool = False,
) -> None:
    async def fake_ffmpeg(args: list[str], *, timeout: float) -> None:
        calls.append({"args": args, "timeout": timeout})
        if fail:
            Path(args[-1]).write_bytes(b"broken")
            raise YouTubeError("پردازش نهایی ویدیو با FFmpeg ناموفق بود.", retryable=True)
        Path(args[-1]).write_bytes(output_bytes)

    monkeypatch.setattr(youtube, "_run_ffmpeg", fake_ffmpeg)


async def test_inspect_blocked_falls_back_to_invidious(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = YouTubeService(max_duration=120)
    captured: dict[str, Any] = {}

    async def blocked(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        captured["args"] = args
        return result(returncode=1, stderr="ERROR: Sign in to confirm you're not a bot")

    monkeypatch.setattr(service, "_run_capture", blocked)
    fake = FakeInvidious([inv_video(title="Inv Video", duration=61, muxed=(inv_stream(18),))])
    service._invidious = fake  # type: ignore[assignment]
    info = await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert info == VideoInfo(
        video_id="dQw4w9WgXcQ",
        title="Inv Video",
        duration=61,
        uploader="Author",
        webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    assert "dQw4w9WgXcQ" in service._invidious_ready
    assert fake.fetch_calls == [("dQw4w9WgXcQ", set())]
    assert "--skip-download" in captured["args"]


async def test_inspect_invidious_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def blocked(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(returncode=1, stderr="ERROR: Sign in to confirm you're not a bot")

    service = YouTubeService(max_duration=120)
    monkeypatch.setattr(service, "_run_capture", blocked)
    service._invidious = FakeInvidious([inv_video(duration=121, muxed=(inv_stream(18),))])  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc:
        await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert "مدت" in exc.value.message and exc.value.retryable is False
    assert "dQw4w9WgXcQ" not in service._invidious_ready

    service = YouTubeService(max_duration=120)
    monkeypatch.setattr(service, "_run_capture", blocked)
    service._invidious = FakeInvidious([InvidiousUnavailable("down")])  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc2:
        await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert "مقابله با ربات" in exc2.value.message and exc2.value.retryable is True
    assert "dQw4w9WgXcQ" not in service._invidious_ready

    service = YouTubeService(max_duration=120)
    monkeypatch.setattr(service, "_run_capture", blocked)
    service._invidious = FakeInvidious([InvidiousRejected("پخش زنده و ویدیوی در حال پخش پشتیبانی نمی‌شود.")])  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc3:
        await service.inspect("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt")
    assert "پخش زنده" in exc3.value.message and exc3.value.retryable is False
    assert "dQw4w9WgXcQ" not in service._invidious_ready


async def test_download_blocked_inspect_merges_adaptive_streams_and_reports_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = YouTubeService(max_duration=120, max_bytes=10_000, download_timeout=30)

    async def blocked(args: list[str], *, timeout: float, cwd: Path | None = None) -> SimpleNamespace:
        return result(returncode=1, stderr="ERROR: Sign in to confirm you're not a bot")

    monkeypatch.setattr(service, "_run_capture", blocked)

    async def must_not_use_ytdlp(args: list[str], directory: Path, progress: Any) -> Path:
        raise AssertionError("yt-dlp download should be skipped when inspect fell back")

    monkeypatch.setattr(service, "_download_process", must_not_use_ytdlp)
    video_stream = inv_stream(
        135,
        kind="video",
        mime='video/mp4; codecs="avc1.4d401f"',
        height=480,
        bitrate=500,
        content_length=60,
        url="https://inv.example/video",
    )
    audio_stream = inv_stream(
        140,
        kind="audio",
        mime='audio/mp4; codecs="mp4a.40.2"',
        height=None,
        bitrate=128,
        content_length=40,
        url="https://inv.example/audio",
    )
    video = inv_video(title="Inv: Video?", duration=61, video=(video_stream,), audio=(audio_stream,))
    fake = FakeInvidious(
        [video, video],
        stream_chunks={
            video_stream.url: [b"v" * 30, b"v" * 30],
            audio_stream.url: [b"a" * 20, b"a" * 20],
        },
    )
    service._invidious = fake  # type: ignore[assignment]
    ffmpeg_calls: list[dict[str, Any]] = []
    install_fake_ffmpeg(monkeypatch, ffmpeg_calls, output_bytes=b"m" * 30)
    progress_messages: list[str] = []

    async def progress(text: str) -> None:
        progress_messages.append(text)

    directory = tmp_path / "yt"
    downloaded = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", directory, kind="video", quality="480", progress=progress
    )
    expected = directory / "Inv Video [dQw4w9WgXcQ].mp4"
    assert downloaded == DownloadedVideo(path=expected, title="Inv: Video?", size=30, kind="video")
    assert expected.read_bytes() == b"m" * 30
    assert progress_messages == [
        "دانلود از یوتیوب: 30٪",
        "دانلود از یوتیوب: 60٪",
        "دانلود از یوتیوب: 80٪",
        "دانلود از یوتیوب: 100٪",
    ]
    assert len(ffmpeg_calls) == 1
    args = ffmpeg_calls[0]["args"]
    assert args[0] == "-i" and args[2] == "-i"
    assert args[1].endswith(".mp4.part") and args[3].endswith(".m4a.part")
    assert args[4:10] == ["-map", "0:v:0", "-map", "1:a:0", "-c", "copy"]
    assert "-movflags" in args and "+faststart" in args and args[-1] == str(expected)
    assert [name for name in (entry.name for entry in directory.iterdir()) if name.startswith(".invidious-")] == []
    assert len(fake.fetch_calls) == 2
    assert fake.fetch_calls[1] == ("dQw4w9WgXcQ", set())
    assert [call[2] for call in fake.download_calls] == [10_000, 9_940]
    assert "dQw4w9WgXcQ" not in service._invidious_ready


async def test_download_ytdlp_blocked_falls_back_and_cleans_partial_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = YouTubeService(max_bytes=10_000)
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    async def blocked_download(args: list[str], directory: Path, progress: Any) -> Path:
        (directory / "Title [dQw4w9WgXcQ].mp4.part").write_bytes(b"partial")
        (directory / "fragment.tmp").write_bytes(b"frag")
        raise _human_failure("ERROR: Sign in to confirm you're not a bot")

    monkeypatch.setattr(service, "inspect", fake_inspect)
    monkeypatch.setattr(service, "_download_process", blocked_download)
    stream = inv_stream(18, content_length=70, url="https://inv.example/mux")
    video = inv_video(title="Title", duration=10, muxed=(stream,))
    fake = FakeInvidious([video], data=b"m" * 70)
    service._invidious = fake  # type: ignore[assignment]
    ffmpeg_calls: list[dict[str, Any]] = []
    install_fake_ffmpeg(monkeypatch, ffmpeg_calls)
    directory = tmp_path / "yt"
    directory.mkdir(parents=True)

    downloaded = await service.download("https://youtu.be/dQw4w9WgXcQ", directory, kind="video", quality="480")
    expected = directory / "Title [dQw4w9WgXcQ].mp4"
    assert downloaded == DownloadedVideo(path=expected, title="Title", size=70, kind="video")
    assert expected.read_bytes() == b"m" * 70
    assert ffmpeg_calls == []
    assert not (directory / "Title [dQw4w9WgXcQ].mp4.part").exists()
    assert not (directory / "fragment.tmp").exists()
    assert [name for name in (entry.name for entry in directory.iterdir()) if name.startswith(".invidious-")] == []
    assert fake.fetch_calls == [("dQw4w9WgXcQ", set())]
    assert len(fake.download_calls) == 1


async def test_download_invidious_retries_next_instance_on_stream_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = YouTubeService(download_timeout=30)
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    stream_a = inv_stream(18, content_length=60, url="https://a.example/videoplayback?itag=18")
    stream_b = inv_stream(18, content_length=60, url="https://b.example/videoplayback?itag=18")
    video_a = inv_video(instance="https://a.example", title="Title", duration=10, muxed=(stream_a,))
    video_b = inv_video(instance="https://b.example", title="Title", duration=10, muxed=(stream_b,))
    fake = FakeInvidious(
        [video_a, video_b],
        stream_chunks={stream_b.url: [b"b" * 60]},
        download_errors={stream_a.url: InvidiousUnavailable("stream HTTP 403")},
    )
    service._invidious = fake  # type: ignore[assignment]
    directory = tmp_path / "yt"

    downloaded = await service.download("https://youtu.be/dQw4w9WgXcQ", directory, kind="video", quality="480")
    assert downloaded.path == directory / "Title [dQw4w9WgXcQ].mp4"
    assert downloaded.path.read_bytes() == b"b" * 60
    assert fake.fetch_calls == [("dQw4w9WgXcQ", set()), ("dQw4w9WgXcQ", {"https://a.example"})]
    assert [call[0].url for call in fake.download_calls] == [stream_a.url, stream_b.url]
    leftovers = [entry.name for entry in directory.iterdir() if entry.name.startswith(".invidious-")]
    assert leftovers == []


async def test_download_invidious_unavailable_after_all_instances_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = YouTubeService(download_timeout=30)
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    stream = inv_stream(18, content_length=60, url="https://a.example/videoplayback?itag=18")
    video = inv_video(instance="https://a.example", muxed=(stream,))
    fake = FakeInvidious([video], download_errors={stream.url: InvidiousUnavailable("stream failed")})
    service._invidious = fake  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc:
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="video", quality="480")
    assert exc.value.message == youtube.INVIDIOUS_UNAVAILABLE_MESSAGE
    assert exc.value.retryable is True
    assert fake.fetch_calls == [("dQw4w9WgXcQ", set()), ("dQw4w9WgXcQ", {"https://a.example"})]


async def test_download_invidious_size_limits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    service = YouTubeService(max_bytes=100, download_timeout=30)
    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    big = inv_stream(18, content_length=200, url="https://inv.example/big")
    fake = FakeInvidious([inv_video(muxed=(big,))])
    service._invidious = fake  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc:
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="video", quality="480")
    assert "حجم" in exc.value.message and exc.value.retryable is False
    assert fake.download_calls == []

    service = YouTubeService(max_bytes=100, download_timeout=30)
    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    unknown = inv_stream(18, content_length=None, url="https://inv.example/unknown")
    fake = FakeInvidious([inv_video(muxed=(unknown,))], download_errors={unknown.url: InvidiousTooLarge()})
    service._invidious = fake  # type: ignore[assignment]
    with pytest.raises(YouTubeError) as exc2:
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "yt", kind="video", quality="480")
    assert "حجم" in exc2.value.message and exc2.value.retryable is False


async def test_download_invidious_audio_extracts_mp3_and_handles_ffmpeg_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    service = YouTubeService(download_timeout=30)
    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    audio = inv_stream(
        140,
        kind="audio",
        mime='audio/mp4; codecs="mp4a.40.2"',
        height=None,
        bitrate=128000,
        content_length=40,
        url="https://inv.example/audio",
    )
    video = inv_video(audio=(audio,))
    service._invidious = FakeInvidious([video], data=b"a" * 40)  # type: ignore[assignment]
    ffmpeg_calls: list[dict[str, Any]] = []
    install_fake_ffmpeg(monkeypatch, ffmpeg_calls, output_bytes=b"p" * 12)
    directory = tmp_path / "yt"
    downloaded = await service.download("https://youtu.be/dQw4w9WgXcQ", directory, kind="audio", quality="ignored")
    expected = directory / "Title [dQw4w9WgXcQ].mp3"
    assert downloaded == DownloadedVideo(path=expected, title="Title", size=12, kind="audio")
    assert expected.read_bytes() == b"p" * 12
    args = ffmpeg_calls[0]["args"]
    assert args[0] == "-i"
    assert args[1].endswith(".m4a.part")
    assert args[2:7] == ["-vn", "-c:a", "libmp3lame", "-q:a", "0"]
    assert args[-1] == str(expected)

    service = YouTubeService(download_timeout=30)
    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    video_stream = inv_stream(
        135,
        kind="video",
        mime='video/mp4; codecs="avc1"',
        height=480,
        bitrate=500,
        content_length=60,
        url="https://inv.example/video2",
    )
    audio2 = inv_stream(
        140,
        kind="audio",
        mime='audio/mp4; codecs="mp4a.40.2"',
        height=None,
        bitrate=128,
        content_length=40,
        url="https://inv.example/audio2",
    )
    service._invidious = FakeInvidious(  # type: ignore[assignment]
        [inv_video(video=(video_stream,), audio=(audio2,))],
        data=b"x" * 100,
    )
    failing_calls: list[dict[str, Any]] = []
    install_fake_ffmpeg(monkeypatch, failing_calls, fail=True)
    directory2 = tmp_path / "yt-fail"
    with pytest.raises(YouTubeError) as exc:
        await service.download("https://youtu.be/dQw4w9WgXcQ", directory2, kind="video", quality="480")
    assert "FFmpeg" in exc.value.message
    assert list(directory2.iterdir()) == []


async def test_download_invidious_timeout_cleans_temp_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    info = VideoInfo("dQw4w9WgXcQ", "Title", 10, "Up", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    async def fake_inspect(url: str, directory: Path) -> VideoInfo:
        return info

    service = YouTubeService(download_timeout=0.05)
    monkeypatch.setattr(service, "inspect", fake_inspect)
    service._invidious_ready.add("dQw4w9WgXcQ")
    stream = inv_stream(18, content_length=None, url="https://inv.example/slow")
    service._invidious = FakeInvidious([inv_video(muxed=(stream,))], delay=0.5)  # type: ignore[assignment]
    directory = tmp_path / "yt"
    with pytest.raises(YouTubeError) as exc:
        await service.download("https://youtu.be/dQw4w9WgXcQ", directory, kind="video", quality="480")
    assert "مهلت" in exc.value.message and exc.value.retryable is True
    assert list(directory.iterdir()) == []
    assert "dQw4w9WgXcQ" not in service._invidious_ready


async def test_human_failure_marks_blocked_and_handles_player_response() -> None:
    blocked = _human_failure("ERROR: Sign in to confirm you're not a bot")
    assert blocked.kind == "blocked" and blocked.retryable is True
    player = _human_failure("ERROR: Failed to extract any player response")
    assert player.kind == "blocked" and player.retryable is True
    age = _human_failure("ERROR: Sign in to confirm your age")
    assert age.kind is None and "سنی" in age.message
    private = _human_failure("ERROR: Private video")
    assert private.kind is None
