from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeAPI

from bale_bot.api import BaleError
from bale_bot.delivery import Delivery
from bale_bot.http import DownloadedFile
from bale_bot.jobs import JobManager, Services, parse_count
from bale_bot.services.github import GitHubError
from bale_bot.services.reader import ReaderResult
from bale_bot.services.rss import FeedItem, FeedResult
from bale_bot.services.search import SearchError, SearchResponse, SearchResult
from bale_bot.services.telegram import (
    ChannelFeed,
    ChannelMedia,
    ChannelMessage,
    TelegramAuthError,
    TelegramError,
)
from bale_bot.services.wiki import WikiResult
from bale_bot.services.youtube import DownloadedVideo, SearchItem, YouTubeError
from bale_bot.state import State


class FakeYouTube:
    def __init__(self) -> None:
        self.search_items: list[SearchItem] = []
        self.search_error: BaseException | None = None
        self.search_calls: list[str] = []
        self.search_wait: asyncio.Event | None = None
        self.search_started: asyncio.Event | None = None
        self.download_result: DownloadedVideo | None = None
        self.download_error: BaseException | None = None
        self.download_calls: list[dict[str, Any]] = []

    async def search(self, query: str) -> list[SearchItem]:
        self.search_calls.append(query)
        if self.search_started is not None:
            self.search_started.set()
        if self.search_wait is not None:
            await self.search_wait.wait()
        if self.search_error is not None:
            raise self.search_error
        return self.search_items

    async def download(self, url: str, directory: Path, *, kind: str, quality: str, progress: Any) -> DownloadedVideo:
        self.download_calls.append({"url": url, "directory": directory, "kind": kind, "quality": quality})
        if progress is not None:
            await progress("در حال دریافت از یوتیوب")
        if self.download_error is not None:
            raise self.download_error
        assert self.download_result is not None
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / self.download_result.path.name
        target.write_bytes(b"v" * self.download_result.size)
        return DownloadedVideo(path=target, title=self.download_result.title, size=self.download_result.size, kind=self.download_result.kind)


class FakeTelegram:
    def __init__(self) -> None:
        self.feed: ChannelFeed | None = None
        self.error: BaseException | None = None
        self.calls: list[dict[str, Any]] = []
        self.started = False
        self.closed = False
        self.start_attempts = 0
        self.start_error: BaseException | None = None

    async def start(self) -> None:
        self.start_attempts += 1
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    async def close(self) -> None:
        self.closed = True

    async def fetch_channel(self, url: str, count: int, directory: Path, *, progress: Any = None) -> ChannelFeed:
        self.calls.append({"url": url, "count": count, "directory": directory})
        if progress is not None:
            await progress("دریافت پیام‌ها از تلگرام…")
        if self.error is not None:
            raise self.error
        assert self.feed is not None
        directory.mkdir(parents=True, exist_ok=True)
        media_path = directory / "tg-1-00.jpg"
        media_path.write_bytes(b"image")
        messages = []
        for message in self.feed.messages:
            media = []
            for item in message.media:
                path = directory / item.path.name
                path.write_bytes(b"m")
                media.append(ChannelMedia(path=path, filename=item.filename, kind=item.kind, size=path.stat().st_size))
            messages.append(
                ChannelMessage(
                    message_id=message.message_id,
                    date=message.date,
                    text=message.text,
                    media=media,
                    notes=list(message.notes),
                )
            )
        return ChannelFeed(username=self.feed.username, title=self.feed.title, url=self.feed.url, messages=tuple(messages))


class FakeSearch:
    def __init__(self) -> None:
        self.google_response: SearchResponse | None = None
        self.ddg_response: SearchResponse | None = None
        self.error: BaseException | None = None
        self.calls: list[tuple[str, str]] = []

    async def google(self, query: str) -> SearchResponse:
        self.calls.append(("google", query))
        if self.error is not None:
            raise self.error
        assert self.google_response is not None
        return self.google_response

    async def duckduckgo(self, query: str) -> SearchResponse:
        self.calls.append(("duckduckgo", query))
        if self.error is not None:
            raise self.error
        assert self.ddg_response is not None
        return self.ddg_response


class FakeReader:
    def __init__(self) -> None:
        self.result: ReaderResult | None = None
        self.error: BaseException | None = None
        self.calls: list[str] = []

    async def read(self, url: str) -> ReaderResult:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class FakeWiki:
    def __init__(self) -> None:
        self.result: WikiResult | None = None
        self.error: BaseException | None = None
        self.calls: list[str] = []

    async def lookup(self, query: str) -> WikiResult:
        self.calls.append(query)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class FakeRSS:
    def __init__(self) -> None:
        self.result: FeedResult | None = None
        self.error: BaseException | None = None
        self.calls: list[dict[str, Any]] = []

    async def fetch(self, url: str, limit: int | None = None) -> FeedResult:
        self.calls.append({"url": url, "limit": limit})
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class FakeGitHub:
    def __init__(self) -> None:
        self.search_pages: dict[tuple[str, int], Any] = {}
        self.search_result: Any = None
        self.search_error: BaseException | None = None
        self.search_calls: list[dict[str, Any]] = []
        self.repo_result: Any = None
        self.repo_map: dict[str, Any] = {}
        self.repo_error: BaseException | None = None
        self.repo_calls: list[str] = []
        self.releases_pages: dict[int, tuple[Any, ...]] = {}
        self.releases: tuple[Any, ...] = ()
        self.release_error: BaseException | None = None
        self.release_calls: list[dict[str, Any]] = []
        self.tag_result: Any = None
        self.tag_error: BaseException | None = None
        self.tag_calls: list[tuple[str, str]] = []
        self.archive_calls: list[dict[str, Any]] = []
        self.archive_error: BaseException | None = None
        self.archive_content: bytes = b"PK\x03\x04zip"
        self.archive_name: str = "repo-main.zip"
        self.asset_calls: list[dict[str, Any]] = []
        self.asset_error: BaseException | None = None
        self.asset_content: bytes = b"asset-bytes"
        self.asset_name: str = "tool.tar.gz"

    async def search_repositories(self, query: str, *, page: int = 1, per_page: int = 8) -> Any:
        self.search_calls.append({"query": query, "page": page, "per_page": per_page})
        if self.search_error is not None:
            raise self.search_error
        if (query, page) in self.search_pages:
            return self.search_pages[(query, page)]
        assert self.search_result is not None
        return self.search_result

    async def get_repo(self, full_name: str) -> Any:
        self.repo_calls.append(full_name)
        if self.repo_error is not None:
            raise self.repo_error
        if full_name in self.repo_map:
            return self.repo_map[full_name]
        assert self.repo_result is not None
        return self.repo_result

    async def list_releases(self, full_name: str, *, page: int = 1, per_page: int = 6) -> tuple[Any, ...]:
        self.release_calls.append({"repo": full_name, "page": page, "per_page": per_page})
        if self.release_error is not None:
            raise self.release_error
        if page in self.releases_pages:
            return self.releases_pages[page]
        if page == 1:
            return self.releases
        return ()

    async def get_release_by_tag(self, full_name: str, tag: str) -> Any:
        self.tag_calls.append((full_name, tag))
        if self.tag_error is not None:
            raise self.tag_error
        assert self.tag_result is not None
        return self.tag_result

    async def download_archive(
        self,
        full_name: str,
        *,
        ref_type: str,
        ref: str,
        directory: Path,
        max_bytes: int,
        timeout: float = 900,
        progress: Any = None,
    ) -> Any:
        self.archive_calls.append(
            {
                "repo": full_name,
                "ref_type": ref_type,
                "ref": ref,
                "directory": directory,
                "max_bytes": max_bytes,
                "timeout": timeout,
            }
        )
        if progress is not None:
            progress(len(self.archive_content))
        if self.archive_error is not None:
            raise self.archive_error
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / self.archive_name
        path.write_bytes(self.archive_content)
        return DownloadedFile(
            path=path,
            filename=self.archive_name,
            size=len(self.archive_content),
            sha256="a" * 64,
            content_type="application/zip",
        )

    async def download_asset(
        self,
        url: str,
        directory: Path,
        *,
        filename: str,
        max_bytes: int,
        timeout: float = 900,
        progress: Any = None,
    ) -> Any:
        self.asset_calls.append(
            {
                "url": url,
                "directory": directory,
                "filename": filename,
                "max_bytes": max_bytes,
                "timeout": timeout,
            }
        )
        if progress is not None:
            progress(len(self.asset_content))
        if self.asset_error is not None:
            raise self.asset_error
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / self.asset_name
        path.write_bytes(self.asset_content)
        return DownloadedFile(
            path=path,
            filename=self.asset_name,
            size=len(self.asset_content),
            sha256="b" * 64,
            content_type="application/octet-stream",
        )


class Env:
    def __init__(self, make_config: Any, **overrides: Any) -> None:
        self.config = make_config(**overrides)
        self.state = State(self.config.state_path)
        self.api = FakeAPI()
        self.delivery = Delivery(
            self.api, upload_limit=self.config.upload_limit, photo_upload_limit=self.config.photo_upload_limit
        )
        self.youtube = FakeYouTube()
        self.search = FakeSearch()
        self.telegram = FakeTelegram()
        self.reader = FakeReader()
        self.wiki = FakeWiki()
        self.rss = FakeRSS()
        self.github = FakeGitHub()
        self.services = Services(
            youtube=self.youtube,
            search=self.search,
            telegram=self.telegram,
            reader=self.reader,
            wiki=self.wiki,
            rss=self.rss,
            github=self.github,
        )
        self.manager = JobManager(self.config, self.state, self.delivery, self.services, retry_delay=0.0)


@pytest.fixture
def env(make_config: Any):
    environment = Env(make_config)
    yield environment
    environment.state.close()


async def wait_job(state: State, job_id: str, *, timeout: float = 3.0) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        job = state.get_job(job_id)
        if job is not None and job["status"] in {"done", "failed", "cancelled"}:
            return job
        await asyncio.sleep(0.005)
    raise AssertionError(f"job {job_id} did not finish")


async def wait_until(predicate: Any, *, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


def test_parse_count() -> None:
    assert parse_count(None, default=10, maximum=20) == 10
    assert parse_count("", default=10, maximum=20) == 10
    assert parse_count("   ", default=10, maximum=20) == 10
    assert parse_count(None, default=50, maximum=20) == 20
    assert parse_count(None, default=0, maximum=20) == 1
    assert parse_count(5, default=10, maximum=20) == 5
    assert parse_count(" 7 ", default=10, maximum=20) == 7
    assert parse_count("۱۲", default=10, maximum=20) == 12
    assert parse_count("٢٠", default=10, maximum=20) == 20
    for bad in ("0", "-1", "21", "abc", "1.5", "12a"):
        with pytest.raises(ValueError):
            parse_count(bad, default=10, maximum=20)


async def test_yt_search_job_builds_keyboard_and_choices(env: Env) -> None:
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    env.youtube.search_items = [
        SearchItem(video_id="dQw4w9WgXcQ", title="Title *star*", duration=61, uploader="Chan_x", url=url),
        SearchItem(video_id="abcdefghijk", title="Second", duration=None, uploader="", url="https://www.youtube.com/watch?v=abcdefghijk"),
    ]
    job_id, created = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "python"}, source_update_id=1)
    assert created is True
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.youtube.search_calls == ["python"]
    message = env.api.messages[-1]
    assert message.chat_id == 1001
    text = message.text
    assert "نتایج جستجوی یوتیوب برای: python" in text
    assert "1. Title ∗star∗" in text
    assert "کانال: Chan＿x | مدت: 1:01" in text
    assert f"لینک: [مشاهده]({url})" in text
    assert "2. Second" in text
    assert "مدت: نامشخص" in text
    assert "برای دانلود، دکمه ویدیو یا صدا را از منوی پایین انتخاب کنید." in text
    keyboard = message.reply_markup["keyboard"]
    assert len(keyboard) == 3
    assert [button["text"] for button in keyboard[0]] == ["ویدیو 1", "صدا 1"]
    assert [button["text"] for button in keyboard[1]] == ["ویدیو 2", "صدا 2"]
    assert keyboard[2] == [{"text": "منوی اصلی"}]
    session = env.state.get_session(1001, 1001)
    assert session is not None
    assert session["action"] == "yt_results"
    assert session["payload"]["keyboard"] == [
        ["ویدیو 1", "صدا 1"],
        ["ویدیو 2", "صدا 2"],
    ]
    first_action = session["payload"]["actions"]["ویدیو 1"]
    choice_id = first_action["cid"]
    assert first_action == {"op": "yt", "cid": choice_id, "mode": "v"}
    assert session["payload"]["actions"]["صدا 1"] == {"op": "yt", "cid": choice_id, "mode": "a"}
    choice = env.state.get_choice(choice_id, user_id=1001, chat_id=1001)
    assert choice is not None
    assert (choice["id"], choice["kind"], choice["value"]) == (
        choice_id,
        "yt",
        {"url": url, "title": "Title *star*"},
    )
    assert not (env.config.temp_root / f"job-{job_id}").exists()


async def test_yt_search_retries_retryable_and_fails(env: Env) -> None:
    env.youtube.search_error = YouTubeError("موقت", retryable=True)
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert job["attempts"] == 2
    assert len(env.youtube.search_calls) == 2
    assert "انجام درخواست ناموفق بود" in env.api.texts[-1]
    assert "موقت" in env.api.texts[-1]


async def test_yt_search_nonretryable_fails_once(env: Env) -> None:
    env.youtube.search_error = YouTubeError("بدون نتیجه", retryable=False)
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert job["attempts"] == 1
    assert len(env.youtube.search_calls) == 1


async def test_youtube_video_job_sends_file(env: Env) -> None:
    env.youtube.download_result = DownloadedVideo(
        path=Path("Video title [dQw4w9WgXcQ].mp4"), title="Video *title*", size=12, kind="video"
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="youtube",
        args={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "kind": "video", "quality": "720"},
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    call = env.youtube.download_calls[0]
    assert call["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert call["kind"] == "video" and call["quality"] == "720"
    assert call["directory"] == env.config.temp_root / f"job-{job_id}" / "youtube"
    media = env.api.media[-1]
    assert media.method == "sendVideo"
    assert media.field_name == "video"
    assert media.chat_id == 1001
    assert media.filename == "Video-title-dQw4w9WgXcQ.mp4"
    assert "ویدیو: Video ∗title∗" in media.caption
    assert "حجم: 12 بایت" in media.caption


async def test_youtube_audio_job_and_argument_validation(env: Env) -> None:
    env.youtube.download_result = DownloadedVideo(path=Path("Clip.mp3"), title="Clip", size=9, kind="audio")
    job_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="youtube",
        args={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "audio", "quality": "best"},
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.youtube.download_calls[0]["kind"] == "audio"
    assert env.api.media[-1].method == "sendAudio"
    assert "صدا: Clip" in env.api.media[-1].caption

    env.youtube.download_calls.clear()
    bad_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="youtube",
        args={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "gif", "quality": "480"},
    )
    await env.manager.start()
    bad_job = await wait_job(env.state, bad_id)
    await env.manager.shutdown()
    assert bad_job["status"] == "failed"
    assert env.youtube.download_calls == []
    assert "نامعتبر" in env.api.texts[-1]

    bad_quality_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="youtube",
        args={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "video", "quality": "999"},
    )
    await env.manager.start()
    bad_quality = await wait_job(env.state, bad_quality_id)
    await env.manager.shutdown()
    assert bad_quality["status"] == "failed"
    assert env.youtube.download_calls == []


async def test_tg_job_sends_header_messages_and_media(env: Env) -> None:
    env.telegram.feed = ChannelFeed(
        username="daya_finance",
        title="Channel *Title*",
        url="https://t.me/daya_finance",
        messages=(
            ChannelMessage(
                message_id=10,
                date="2024-01-01 10:00 UTC",
                text="Hello _world_",
                media=[ChannelMedia(path=Path("tg-10-00.jpg"), filename="photo-10.jpg", kind="photo", size=5)],
                notes=["یادداشت تست"],
            ),
            ChannelMessage(message_id=9, date="", text="", media=[], notes=[]),
        ),
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="tg",
        args={"url": "https://t.me/daya_finance", "count": 3},
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    call = env.telegram.calls[0]
    assert call["url"] == "https://t.me/daya_finance"
    assert call["count"] == 3
    assert call["directory"] == env.config.temp_root / f"job-{job_id}" / "telegram"
    texts = env.api.texts
    assert len(texts) == 2
    assert "کانال: Channel ∗Title∗" in texts[0]
    assert "لینک: [مشاهده](https://t.me/daya%5Ffinance)" in texts[0]
    assert "تعداد پیام‌ها: 2" in texts[0]
    assert "ترتیب ارسال: از قدیمی به جدید" in texts[0]
    assert "تاریخ: 2024-01-01 10:00 UTC" in texts[1]
    assert "Hello ＿world＿" in texts[1]
    assert "یادداشت: یادداشت تست" in texts[1]
    assert "تعداد پیوست‌ها: 1" in texts[1]
    media = env.api.media[-1]
    assert media.method == "sendPhoto"
    assert media.filename == "photo-10.jpg"
    assert media.caption is None
    assert media.data == b"m"


async def test_tg_job_default_count_and_auth_fatal(env: Env) -> None:
    env.telegram.feed = ChannelFeed(
        username="daya_finance", title="T", url="https://t.me/daya_finance",
        messages=(ChannelMessage(message_id=1, date="", text="hi", media=[], notes=[]),),
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="tg", args={"url": "https://t.me/daya_finance"}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.telegram.calls[0]["count"] == 10

    env.telegram.error = TelegramAuthError("نشست منقضی شده")
    env.telegram.calls.clear()
    fatal_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="tg", args={"url": "https://t.me/daya_finance", "count": 2}
    )
    await env.manager.start()
    fatal_job = await wait_job(env.state, fatal_id)
    await wait_until(lambda: all(worker.done() for worker in env.manager._workers))
    await env.manager.shutdown()
    assert fatal_job["status"] == "failed"
    assert env.manager.fatal_error == "telegram_auth"
    assert fatal_job["attempts"] == 1
    assert "نشست منقضی شده" in env.api.texts[-1]
    assert not (env.config.temp_root / f"job-{fatal_id}").exists()


async def test_tg_job_rejects_invalid_count(env: Env) -> None:
    env.telegram.feed = ChannelFeed(
        username="daya_finance", title="T", url="https://t.me/daya_finance",
        messages=(ChannelMessage(message_id=1, date="", text="hi", media=[], notes=[]),),
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="tg", args={"url": "https://t.me/daya_finance", "count": 999}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert env.telegram.calls == []
    assert "حداکثر" in env.api.texts[-1]

    retry_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="tg", args={"url": "https://t.me/daya_finance", "count": 2}
    )
    env.telegram.error = TelegramError("موقت", retryable=True)
    await env.manager.start()
    retry_job = await wait_job(env.state, retry_id)
    await env.manager.shutdown()
    assert retry_job["status"] == "failed"
    assert retry_job["attempts"] == 2
    assert len(env.telegram.calls) == 2


async def test_download_job_success_and_retry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_download(url: str, directory: Path, *, max_bytes: int, timeout: float) -> Any:
        calls.append({"url": url, "directory": directory, "max_bytes": max_bytes, "timeout": timeout})
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "report.pdf"
        target.write_bytes(b"%PDF-data")
        return SimpleNamespace(filename="report.pdf", path=target, size=9, sha256="a" * 64)

    monkeypatch.setattr("bale_bot.jobs.download_public", fake_download)
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="download", args={"url": "  https://example.com/a_b.pdf  "}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert calls[0]["url"] == "https://example.com/a_b.pdf"
    assert calls[0]["max_bytes"] == env.config.max_file_bytes
    assert calls[0]["timeout"] == 900
    assert calls[0]["directory"] == env.config.temp_root / f"job-{job_id}" / "download"
    media = env.api.media[-1]
    assert media.method == "sendDocument"
    assert media.filename == "report.pdf"
    assert "فایل دریافت شد:" in media.caption
    assert "نام: report.pdf" in media.caption
    assert "حجم: 9 بایت" in media.caption
    assert f"SHA-256: {'a' * 64}" in media.caption
    assert "منبع: https://example.com/a%5Fb.pdf" in media.caption


async def test_download_job_failure(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from bale_bot.http import FetchError

    calls = 0

    async def fake_download(url: str, directory: Path, *, max_bytes: int, timeout: float) -> Any:
        nonlocal calls
        calls += 1
        raise FetchError("حجم زیاد", retryable=True)

    monkeypatch.setattr("bale_bot.jobs.download_public", fake_download)
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="download", args={"url": "https://example.com/big.bin"}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert calls == 2
    assert "حجم زیاد" in env.api.texts[-1]


async def test_read_job_sends_excerpt_and_document(env: Env) -> None:
    env.reader.result = ReaderResult(
        title="Page *Title*",
        text="line1\nline2",
        final_url="https://example.com/page",
        content_type="text/html",
        truncated=False,
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="read", args={"url": "https://example.com/page"}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.reader.calls == ["https://example.com/page"]
    text = env.api.texts[-1]
    assert "عنوان: Page ∗Title∗" in text
    assert "لینک: [مشاهده](https://example.com/page)" in text
    assert "line1\nline2" in text
    assert "متن کامل به صورت فایل متنی ارسال می‌شود." in text
    media = env.api.media[-1]
    assert media.method == "sendDocument"
    assert media.filename.endswith(".txt")
    assert media.filename == "Page-Title.txt"
    body = media.data.decode("utf-8").replace("\r\n", "\n")
    assert body.startswith("Page *Title*\nhttps://example.com/page\n\n")
    assert "line1\nline2" in body
    assert "متن کامل: Page ∗Title∗" == media.caption

    env.reader.result = ReaderResult(
        title="Long",
        text="x" * 3500,
        final_url="https://example.com/long",
        content_type="text/html",
        truncated=True,
    )
    long_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="read", args={"url": "https://example.com/long"}
    )
    await env.manager.start()
    long_job = await wait_job(env.state, long_id)
    await env.manager.shutdown()
    assert long_job["status"] == "done"
    assert "متن کامل‌تر به صورت فایل متنی ارسال می‌شود." in env.api.texts[-1]


async def test_wiki_job_formats_result(env: Env) -> None:
    env.wiki.result = WikiResult(
        title="عنوان مقاله",
        extract="متن *مقاله*",
        url="https://fa.wikipedia.org/wiki/X",
        truncated=True,
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="wiki", args={"query": "  موضوع   تست "}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.wiki.calls == ["موضوع تست"]
    text = env.api.texts[-1]
    assert "ویکی‌پدیا: عنوان مقاله" in text
    assert "متن ∗مقاله∗" in text
    assert "متن به دلیل طولانی بودن کوتاه شده است." in text
    assert "لینک: [مشاهده](https://fa.wikipedia.org/wiki/X)" in text


async def test_rss_job_formats_items_and_invalid_count(env: Env) -> None:
    env.rss.result = FeedResult(
        title="Feed *X*",
        url="https://example.com/feed",
        items=(
            FeedItem(title="T*1", url="https://example.com/1", published="2024-01-01", summary="S_1"),
            FeedItem(title="T2", url="javascript:alert(1)", published="", summary=""),
        ),
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="rss", args={"url": "https://example.com/feed", "count": 2}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.rss.calls == [{"url": "https://example.com/feed", "limit": 2}]
    text = env.api.texts[-1]
    assert "خوراک: Feed ∗X∗" in text
    assert "تعداد آیتم‌ها: 2" in text
    assert "1. T∗1" in text
    assert "تاریخ: 2024-01-01" in text
    assert "S＿1" in text
    assert "لینک: [مشاهده](https://example.com/1)" in text
    assert "2. T2" in text
    assert "javascript" not in text

    bad_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="rss", args={"url": "https://example.com/feed", "count": "abc"}
    )
    await env.manager.start()
    bad_job = await wait_job(env.state, bad_id)
    await env.manager.shutdown()
    assert bad_job["status"] == "failed"
    assert len(env.rss.calls) == 1
    assert "تعداد آیتم‌ها" in env.api.texts[-1]


async def test_search_job_google_ddg_and_unknown_engine(env: Env) -> None:
    env.search.google_response = SearchResponse(
        engine="google-startpage",
        label="Google (از طریق Startpage)",
        results=(
            SearchResult(title="R*1", url="https://example.com/a_b", snippet="Snip_1", source="example.com"),
        ),
    )
    env.search.ddg_response = SearchResponse(
        engine="duckduckgo",
        label="DuckDuckGo",
        results=(SearchResult(title="Duck", url="https://duck.example/x", snippet="", source=""),),
    )
    job_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="search", args={"engine": "google", "query": "  hello   world "}
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert env.search.calls == [("google", "hello world")]
    text = env.api.texts[-1]
    assert "جستجو در Google (از طریق Startpage) برای: hello world" in text
    assert "1. R∗1" in text
    assert "منبع: example.com" in text
    assert "Snip＿1" in text
    assert "لینک: [مشاهده](https://example.com/a%5Fb)" in text

    ddg_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="search", args={"engine": "duckduckgo", "query": "q"}
    )
    await env.manager.start()
    ddg_job = await wait_job(env.state, ddg_id)
    await env.manager.shutdown()
    assert ddg_job["status"] == "done"
    assert "جستجو در DuckDuckGo برای: q" in env.api.texts[-1]
    assert "منبع:" not in env.api.texts[-1]

    unknown_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="search", args={"engine": "bing", "query": "q"}
    )
    await env.manager.start()
    unknown_job = await wait_job(env.state, unknown_id)
    await env.manager.shutdown()
    assert unknown_job["status"] == "failed"
    assert "پشتیبانی نمی‌شود" in env.api.texts[-1]

    env.search.error = SearchError("موقت", retryable=True)
    err_id, _ = env.manager.enqueue(
        user_id=1001, chat_id=1001, kind="search", args={"engine": "duckduckgo", "query": "q"}
    )
    await env.manager.start()
    err_job = await wait_job(env.state, err_id)
    await env.manager.shutdown()
    assert err_job["status"] == "failed" and err_job["attempts"] == 2


async def test_bale_auth_error_is_fatal_without_notice(env: Env) -> None:
    env.youtube.search_error = BaleError("denied", code=401)
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await wait_until(lambda: all(worker.done() for worker in env.manager._workers))
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert job["error"] == "denied"
    assert env.manager.fatal_error == "bale_auth"
    assert env.api.texts == []
    assert job["attempts"] == 1


async def test_bale_other_error_fails_without_retry_or_fatal(env: Env) -> None:
    env.youtube.search_error = BaleError("bad request", code=400)
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert env.manager.fatal_error is None
    assert env.api.texts == []


async def test_unexpected_error_hides_details(env: Env) -> None:
    env.youtube.search_error = RuntimeError("SECRET internal detail")
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert job["error"] == "خطای داخلی هنگام انجام درخواست رخ داد."
    assert "SECRET" not in env.api.texts[-1]
    assert "خطای داخلی" in env.api.texts[-1]


async def test_unsupported_job_kind_fails(env: Env) -> None:
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="unknown_kind", args={})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert "خطای داخلی" in env.api.texts[-1]


async def test_cancel_running_and_queued_jobs(env: Env) -> None:
    env.youtube.search_wait = asyncio.Event()
    env.youtube.search_started = asyncio.Event()
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    await asyncio.wait_for(env.youtube.search_started.wait(), timeout=2)
    status, target = env.manager.cancel(1001, job_id)
    assert (status, target) == ("cancelled", job_id)
    job = await wait_job(env.state, job_id)
    assert job["status"] == "cancelled"
    await wait_until(lambda: job_id not in env.manager._running)
    assert not (env.config.temp_root / f"job-{job_id}").exists()
    assert env.manager.cancel(1001, job_id) == ("cancelled", job_id)

    queued_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "y"})
    status2, target2 = env.manager.cancel(1001)
    assert (status2, target2) == ("cancelled", queued_id)
    assert env.manager.cancel(1001) == ("none", None)
    assert env.manager.cancel(1001, "unknown") == ("missing", "unknown")
    await env.manager.shutdown()


async def test_cancel_other_user_is_missing(env: Env) -> None:
    job_id, _ = env.state.enqueue(
        user_id=2002,
        chat_id=2002,
        kind="wiki",
        args={"query": "x"},
        queue_max=5,
        hourly_limit=5,
    )
    assert env.manager.cancel(1001, job_id) == ("missing", job_id)
    assert env.manager.cancel(1001) == ("none", None)
    assert env.state.get_job(job_id)["status"] == "queued"


async def test_shutdown_cancels_pending_jobs_for_recovery(env: Env) -> None:
    env.youtube.search_wait = asyncio.Event()
    env.youtube.search_started = asyncio.Event()
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    await asyncio.wait_for(env.youtube.search_started.wait(), timeout=2)
    await env.manager.shutdown(grace=0.02)
    assert env.manager._workers == []
    assert env.manager._running == {}
    job = env.state.get_job(job_id)
    assert job["status"] == "running"
    assert not (env.config.temp_root / f"job-{job_id}").exists()


async def test_shutdown_waits_for_finishing_job(env: Env) -> None:
    env.youtube.search_wait = asyncio.Event()
    env.youtube.search_started = asyncio.Event()
    env.youtube.search_items = [
        SearchItem(video_id="dQw4w9WgXcQ", title="T", duration=1, uploader="U", url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    ]
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    await asyncio.wait_for(env.youtube.search_started.wait(), timeout=2)
    env.youtube.search_wait.set()
    await env.manager.shutdown(grace=2.0)
    assert env.state.get_job(job_id)["status"] == "done"


async def test_worker_recovers_queued_job_and_continue_after_cancel(env: Env) -> None:
    env.youtube.search_wait = asyncio.Event()
    env.youtube.search_started = asyncio.Event()
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    await asyncio.wait_for(env.youtube.search_started.wait(), timeout=2)
    assert env.manager.cancel(1001, job_id)[0] == "cancelled"
    await wait_job(env.state, job_id)
    env.youtube.search_wait = None
    env.youtube.search_started = None
    env.youtube.search_items = [
        SearchItem(video_id="dQw4w9WgXcQ", title="T", duration=1, uploader="U", url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    ]
    next_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "next"})
    job = await wait_job(env.state, next_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    assert "نتایج جستجوی یوتیوب" in env.api.texts[-1]


async def test_gh_zip_job_downloads_branch_and_tag(env: Env) -> None:
    job_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="gh_zip",
        args={"repo": "owner/repo", "ref_type": "branch", "ref": "main"},
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    call = env.github.archive_calls[0]
    assert call["repo"] == "owner/repo"
    assert call["ref_type"] == "branch" and call["ref"] == "main"
    assert call["directory"] == env.config.temp_root / f"job-{job_id}" / "github"
    assert call["max_bytes"] == env.config.max_file_bytes
    media = env.api.media[-1]
    assert media.method == "sendDocument"
    assert media.chat_id == 1001
    assert media.field_name == "document"
    assert media.data == b"PK\x03\x04zip"
    assert "کد ZIP مخزن: owner/repo" in media.caption
    assert "شاخه: main" in media.caption
    assert "نام فایل: repo-main.zip" in media.caption
    assert f"حجم: {len(env.github.archive_content)} بایت" in media.caption
    assert not (env.config.temp_root / f"job-{job_id}").exists()

    tag_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="gh_zip",
        args={"repo": "owner/repo", "ref_type": "tag", "ref": "v1.2.3"},
    )
    await env.manager.start()
    tag_job = await wait_job(env.state, tag_id)
    await env.manager.shutdown()
    assert tag_job["status"] == "done"
    assert env.github.archive_calls[1]["ref_type"] == "tag"
    assert env.github.archive_calls[1]["ref"] == "v1.2.3"
    assert "تگ: v1.2.3" in env.api.media[-1].caption


async def test_gh_zip_job_rejects_bad_ref_type_and_retries(env: Env) -> None:
    bad_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="gh_zip",
        args={"repo": "owner/repo", "ref_type": "commit", "ref": "abc"},
    )
    await env.manager.start()
    bad_job = await wait_job(env.state, bad_id)
    await env.manager.shutdown()
    assert bad_job["status"] == "failed"
    assert env.github.archive_calls == []
    assert "نامعتبر" in env.api.texts[-1]

    env.github.archive_error = GitHubError("موقت", retryable=True)
    retry_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="gh_zip",
        args={"repo": "owner/repo", "ref_type": "branch", "ref": "main"},
    )
    await env.manager.start()
    retry_job = await wait_job(env.state, retry_id)
    await env.manager.shutdown()
    assert retry_job["status"] == "failed"
    assert retry_job["attempts"] == 2
    assert len(env.github.archive_calls) == 2


async def test_gh_asset_job_downloads_and_formats_caption(env: Env) -> None:
    url = "https://github.com/owner/repo/releases/download/v1.0/tool.tar.gz"
    job_id, _ = env.manager.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="gh_asset",
        args={"repo": "owner/repo", "tag": "v1.0", "name": "tool.tar.gz", "url": url, "size": 11},
    )
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await env.manager.shutdown()
    assert job["status"] == "done"
    call = env.github.asset_calls[0]
    assert call["url"] == url
    assert call["filename"] == "tool.tar.gz"
    assert call["directory"] == env.config.temp_root / f"job-{job_id}" / "github"
    assert call["max_bytes"] == env.config.max_file_bytes
    media = env.api.media[-1]
    assert media.method == "sendDocument"
    assert media.data == b"asset-bytes"
    assert "فایل انتشار v1.0 از owner/repo" in media.caption
    assert "نام فایل: tool.tar.gz" in media.caption
    assert "SHA-256: " + "b" * 64 in media.caption
    assert not (env.config.temp_root / f"job-{job_id}").exists()


async def test_notify_failure_suppresses_delivery_errors(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken_send_text(chat_id: int, text: str, **kwargs: Any) -> None:
        raise BaleError("denied", code=401)

    env.youtube.search_error = YouTubeError("خطا", retryable=False)
    monkeypatch.setattr(env.delivery, "send_text", broken_send_text)
    job_id, _ = env.manager.enqueue(user_id=1001, chat_id=1001, kind="yt_search", args={"query": "x"})
    await env.manager.start()
    job = await wait_job(env.state, job_id)
    await wait_until(lambda: all(worker.done() for worker in env.manager._workers))
    await env.manager.shutdown()
    assert job["status"] == "failed"
    assert env.manager.fatal_error == "bale_auth"
