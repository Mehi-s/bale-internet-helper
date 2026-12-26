from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bale_bot.http import DownloadedFile, FetchError
from bale_bot.services import telegram_web
from bale_bot.services.telegram import ChannelFeed, TelegramError
from bale_bot.services.telegram_web import TelegramWebService, _parse_page

P1 = "https://cdn4.telesco.pe/file/photo-one.jpg"
P2 = "https://cdn1.telesco.pe/file/photo-two.jpg"
V1 = "https://cdn4.telesco.pe/file/video-one.mp4?token=abc"


def post_html(
    username: str,
    msg_id: int,
    *,
    text: str | None = None,
    photos: tuple[str, ...] = (),
    videos: tuple[str, ...] = (),
    time_value: str | None = "2024-01-01T10:00:00+00:00",
    extra: str = "",
    classes: str = "",
) -> str:
    parts: list[str] = []
    for url in photos:
        parts.append(
            f'<a class="tgme_widget_message_photo_wrap" href="https://t.me/{username}/{msg_id}" '
            f"style=\"width:800px;background-image:url('{url}')\"></a>"
        )
    for url in videos:
        parts.append(f'<video class="tgme_widget_message_video" src="{url}"></video>')
    if text is not None:
        parts.append(f'<div class="tgme_widget_message_text js-message_text">{text}</div>')
    parts.append(extra)
    if time_value is not None:
        parts.append(
            '<div class="tgme_widget_message_footer"><a class="tgme_widget_message_date">'
            f'<time datetime="{time_value}">10:00</time></a></div>'
        )
    return (
        '<div class="tgme_widget_message_wrap">'
        f'<div class="tgme_widget_message {classes}" data-post="{username}/{msg_id}">'
        f'<div class="tgme_widget_message_bubble">{"".join(parts)}</div>'
        "</div></div>"
    )


def service_html(username: str, msg_id: int) -> str:
    return f'<div class="tgme_widget_message service_message" data-post="{username}/{msg_id}"></div>'


def page_html(
    username: str = "daya_finance",
    *,
    title: str = "Test Channel",
    posts: tuple[str, ...] = (),
    more: int | None = None,
    info: bool = True,
    counters: tuple[str, ...] = ("subscribers",),
) -> str:
    header = ""
    if info:
        counter_html = "".join(
            '<div class="tgme_channel_info_counter"><span class="counter_value">10</span>'
            f'<span class="counter_type">{name}</span></div>'
            for name in counters
        )
        header = (
            '<div class="tgme_channel_info"><div class="tgme_channel_info_header">'
            f'<div class="tgme_channel_info_header_title"><span dir="auto">{title}</span></div>'
            f"{counter_html}</div></div>"
        )
    more_html = ""
    if more is not None:
        more_html = (
            f'<a class="tme_messages_more js-messages_more" data-before="{more}" '
            f'href="/s/{username}?before={more}"></a>'
        )
    return f"<html><body>{header}{''.join(posts)}{more_html}</body></html>"


class FakePages:
    def __init__(self, pages: dict[str, Any]) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, url: str, max_bytes: int, *, timeout: float = 30, proxy: str | None = None):
        self.calls.append({"url": url, "max_bytes": max_bytes, "timeout": timeout, "proxy": proxy})
        value = self.pages[url]
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, tuple):
            return value
        return value.encode("utf-8"), "text/html; charset=utf-8", url


class FakeDownloads:
    def __init__(self, payloads: dict[str, bytes] | None = None, errors: dict[str, BaseException] | None = None) -> None:
        self.payloads = payloads or {}
        self.errors = errors or {}
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        url: str,
        directory: Path,
        *,
        max_bytes: int,
        timeout: float = 900,
        fallback_name: str = "download.bin",
        proxy: str | None = None,
    ) -> DownloadedFile:
        self.calls.append(
            {
                "url": url,
                "directory": directory,
                "max_bytes": max_bytes,
                "timeout": timeout,
                "fallback_name": fallback_name,
                "proxy": proxy,
            }
        )
        error = self.errors.get(url)
        if error is not None:
            raise error
        payload = self.payloads.get(url, b"data")
        if len(payload) > max_bytes:
            raise FetchError("حجم فایل از سقف مجاز بیشتر است.")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / fallback_name
        path.write_bytes(payload)
        return DownloadedFile(
            path=path,
            filename=fallback_name,
            size=len(payload),
            sha256="0" * 64,
            content_type="application/octet-stream",
        )


def install(monkeypatch: pytest.MonkeyPatch, pages: FakePages, downloads: FakeDownloads | None = None) -> FakeDownloads:
    monkeypatch.setattr(telegram_web, "fetch_bytes", pages)
    if downloads is None:
        downloads = FakeDownloads()
    monkeypatch.setattr(telegram_web, "download_public", downloads)
    return downloads


def test_parse_page_nested_text_and_missing_date() -> None:
    post = post_html(
        "daya_finance",
        5,
        text='<div class="tgme_widget_message_text js-message_text">inner<br/>second</div>',
        time_value=None,
    )
    parsed = _parse_page(page_html(posts=(post,)), "daya_finance")
    assert parsed.title == "Test Channel"
    assert parsed.has_channel_info is True
    assert parsed.posts[0].text == "inner\nsecond"
    assert parsed.posts[0].date == ""

    bad_date = _parse_page(
        page_html(posts=(post_html("daya_finance", 6, text="x", time_value="not-a-date"),)),
        "daya_finance",
    )
    assert bad_date.posts[0].date == ""


async def test_fetch_channel_paginates_orders_and_downloads_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page1 = page_html(
        posts=(
            service_html("daya_finance", 5),
            post_html("daya_finance", 4, text="album caption", photos=(P1, P2)),
            post_html(
                "daya_finance",
                3,
                text="line one<br/>line two",
                extra='<div class="tgme_widget_message_document_wrap">file.pdf</div>',
            ),
            post_html("daya_finance", 2, videos=(V1, V1)),
        ),
        more=2,
    )
    page2 = page_html(
        posts=(
            post_html("daya_finance", 1, text="old<br/><br/><br/>message"),
            service_html("daya_finance", 0),
        )
    )
    pages = FakePages(
        {
            "https://t.me/s/daya_finance": page1,
            "https://t.me/s/daya_finance?before=2": page2,
        }
    )
    payloads = {P1: b"photo1", P2: b"photo22", V1: b"video-bytes"}
    downloads = install(monkeypatch, pages, FakeDownloads(payloads=payloads))
    service = TelegramWebService(proxy_url="http://127.0.0.1:8080", max_messages=10)
    progress: list[str] = []
    directory = tmp_path / "tg"
    feed = await service.fetch_channel("https://t.me/daya_finance", 4, directory, progress=progress.append)

    assert isinstance(feed, ChannelFeed)
    assert feed.username == "daya_finance"
    assert feed.title == "Test Channel"
    assert feed.url == "https://t.me/daya_finance"
    assert [call["url"] for call in pages.calls] == [
        "https://t.me/s/daya_finance",
        "https://t.me/s/daya_finance?before=2",
    ]
    assert all(call["proxy"] == "http://127.0.0.1:8080" for call in pages.calls)
    assert all(call["max_bytes"] == 4_000_000 and call["timeout"] == 30 for call in pages.calls)

    assert [m.message_id for m in feed.messages] == [1, 2, 3, 4]
    m1, m2, m3, m4 = feed.messages
    assert m1.text == "old\n\nmessage"
    assert m1.date == "2024-01-01 10:00 UTC"
    assert m1.media == []
    assert m1.notes == []

    assert m2.text == ""
    assert len(m2.media) == 1
    assert m2.media[0].filename == "video-2.mp4"
    assert m2.media[0].kind == "video"
    assert m2.media[0].size == len(payloads[V1])
    assert m2.media[0].path == directory / "tg-2-00.mp4"
    assert m2.media[0].path.read_bytes() == payloads[V1]
    assert m2.notes == []

    assert m3.text == "line one\nline two"
    assert m3.media == []
    assert m3.notes == ["پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد."]

    assert m4.text == "album caption"
    assert [m.filename for m in m4.media] == ["photo-4-1.jpg", "photo-4-2.jpg"]
    assert [m.kind for m in m4.media] == ["photo", "photo"]
    assert [m.path for m in m4.media] == [directory / "tg-4-00.jpg", directory / "tg-4-01.jpg"]
    assert [m.path.read_bytes() for m in m4.media] == [payloads[P1], payloads[P2]]
    assert m4.notes == []

    assert [call["url"] for call in downloads.calls] == [V1, P1, P2]
    assert [call["fallback_name"] for call in downloads.calls] == ["tg-2-00.mp4", "tg-4-00.jpg", "tg-4-01.jpg"]
    assert all(call["proxy"] == "http://127.0.0.1:8080" for call in downloads.calls)
    assert len(progress) == 3
    assert all("دریافت رسانه پیام" in text for text in progress)
    assert any("2" in text for text in progress) and any("4" in text for text in progress)


async def test_fetch_channel_takes_newest_posts_from_ascending_dom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = page_html(
        posts=tuple(post_html("daya_finance", i, text=f"message {i}") for i in range(1, 21))
    )
    pages = FakePages({"https://t.me/s/daya_finance": page})
    install(monkeypatch, pages)
    service = TelegramWebService(max_messages=25)
    feed = await service.fetch_channel("https://t.me/daya_finance", 10, tmp_path / "tg")
    assert [m.message_id for m in feed.messages] == list(range(11, 21))
    assert [m.text for m in feed.messages] == [f"message {i}" for i in range(11, 21)]
    assert len(pages.calls) == 1


async def test_fetch_channel_newest_posts_span_ascending_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page1 = page_html(
        posts=tuple(post_html("daya_finance", i, text=f"message {i}") for i in range(11, 21)),
        more=11,
    )
    page2 = page_html(
        posts=tuple(post_html("daya_finance", i, text=f"message {i}") for i in range(1, 11)),
        more=1,
    )
    pages = FakePages(
        {
            "https://t.me/s/daya_finance": page1,
            "https://t.me/s/daya_finance?before=11": page2,
        }
    )
    install(monkeypatch, pages)
    service = TelegramWebService(max_messages=25)
    feed = await service.fetch_channel("https://t.me/daya_finance", 13, tmp_path / "tg")
    assert [m.message_id for m in feed.messages] == list(range(8, 21))


async def test_fetch_channel_media_types_and_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = page_html(
        posts=(
            post_html("daya_finance", 8, text="unsafe urls", photos=("http://cdn4.telesco.pe/x.jpg", "https://evil.example/x.jpg")),
            post_html("daya_finance", 7, text="plain text"),
            post_html("daya_finance", 6, photos=(P1,)),
            post_html("daya_finance", 5, videos=(V1,)),
            post_html(
                "daya_finance",
                4,
                text="doc",
                extra='<div class="tgme_widget_message_document_wrap">file.zip</div>',
            ),
            post_html(
                "daya_finance",
                3,
                text="preview only video",
                extra='<a class="tgme_widget_message_video_player"></a>',
            ),
            post_html("daya_finance", 2, extra='<div class="tgme_widget_message_sticker"></div>'),
            post_html("daya_finance", 1),
        )
    )
    pages = FakePages({"https://t.me/s/daya_finance": page})
    downloads = install(monkeypatch, pages, FakeDownloads(payloads={P1: b"p", V1: b"v"}))
    service = TelegramWebService(max_messages=10)
    feed = await service.fetch_channel("https://t.me/daya_finance", 8, tmp_path / "tg")
    by_id = {m.message_id: m for m in feed.messages}
    assert set(by_id) == {1, 2, 3, 4, 5, 6, 7, 8}
    assert by_id[8].media == [] and by_id[8].text == "unsafe urls"
    assert by_id[7].notes == []
    assert [m.kind for m in by_id[6].media] == ["photo"]
    assert by_id[6].media[0].filename == "photo-6.jpg"
    assert [m.kind for m in by_id[5].media] == ["video"]
    assert by_id[5].media[0].filename == "video-5.mp4"
    assert by_id[4].notes == ["پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد."]
    assert by_id[3].media == []
    assert by_id[3].notes == ["ویدیوی این پیام در پیش‌نمایش وب تلگرام در دسترس نیست."]
    assert by_id[2].media == []
    assert by_id[2].notes == ["پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد."]
    assert by_id[1].notes == ["پیام بدون متن یا پیوست قابل نمایش است."]
    assert [call["url"] for call in downloads.calls] == [V1, P1]
    assert all(call["url"] not in {"http://cdn4.telesco.pe/x.jpg", "https://evil.example/x.jpg"} for call in downloads.calls)
    assert pages.calls[0]["proxy"] is None


async def test_fetch_channel_validation_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = FakePages({})
    install(monkeypatch, pages)
    service = TelegramWebService(max_messages=5)
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://evil.example/x", 1, tmp_path / "a")
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://t.me/daya_finance", 0, tmp_path / "a")
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://t.me/daya_finance", 6, tmp_path / "a")
    assert pages.calls == []

    socks = TelegramWebService(proxy_url="socks5://127.0.0.1:1080")
    with pytest.raises(TelegramError) as exc:
        await socks.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "b")
    assert "http" in exc.value.message
    assert pages.calls == []
    await service.start()
    await service.close()


@pytest.mark.parametrize(
    ("error", "fragment", "retryable"),
    [
        (FetchError("gone", code=404), "پیدا نشد", False),
        (FetchError("gone", code=410), "پیدا نشد", False),
        (FetchError("busy", code=503, retryable=True), "ناموفق", True),
        (FetchError("offline", retryable=True), "ناموفق", True),
        (FetchError("bad request", code=400), "ناموفق", False),
    ],
)
async def test_fetch_channel_page_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: FetchError,
    fragment: str,
    retryable: bool,
) -> None:
    pages = FakePages({"https://t.me/s/daya_finance": error})
    install(monkeypatch, pages)
    service = TelegramWebService()
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert fragment in exc.value.message
    assert exc.value.retryable is retryable


async def test_fetch_channel_page_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def raises_timeout(url: str, max_bytes: int, *, timeout: float = 30, proxy: str | None = None):
        raise TimeoutError()

    monkeypatch.setattr(telegram_web, "fetch_bytes", raises_timeout)
    service = TelegramWebService()
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert exc.value.retryable is True
    assert "مهلت" in exc.value.message


async def test_fetch_channel_redirect_missing_info_group_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://t.me/s/daya_finance"
    good = page_html(posts=(post_html("daya_finance", 1, text="hi"),))

    pages = FakePages({url: (good.encode(), "text/html", "https://t.me/daya_finance")})
    install(monkeypatch, pages)
    with pytest.raises(TelegramError) as exc_redirect:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 1, tmp_path / "a")
    assert "پیدا نشد" in exc_redirect.value.message

    pages = FakePages({url: page_html(info=False, posts=(post_html("daya_finance", 1, text="hi"),))})
    install(monkeypatch, pages)
    with pytest.raises(TelegramError) as exc_info:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 1, tmp_path / "b")
    assert "پیدا نشد" in exc_info.value.message

    pages = FakePages({url: page_html(counters=("members",), posts=(post_html("daya_finance", 1, text="hi"),))})
    install(monkeypatch, pages)
    with pytest.raises(TelegramError) as exc_group:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 1, tmp_path / "c")
    assert "کانال عمومی نیست" in exc_group.value.message

    pages = FakePages({url: page_html(posts=())})
    install(monkeypatch, pages)
    with pytest.raises(TelegramError) as exc_empty:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 1, tmp_path / "d")
    assert "پیام قابل نمایشی" in exc_empty.value.message


async def test_fetch_channel_title_fallback_and_pagination_loop_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = page_html(title="", posts=(post_html("daya_finance", 5, text="only"),), more=5)
    pages = FakePages(
        {
            "https://t.me/s/daya_finance": page,
            "https://t.me/s/daya_finance?before=5": page,
        }
    )
    install(monkeypatch, pages)
    service = TelegramWebService(max_messages=10)
    feed = await service.fetch_channel("https://t.me/daya_finance", 5, tmp_path / "tg")
    assert feed.title == "daya_finance"
    assert [m.message_id for m in feed.messages] == [5]
    assert len(pages.calls) == 2


async def test_fetch_channel_media_limit_blocks_downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = page_html(
        posts=(
            post_html("daya_finance", 2, photos=(P1, P2)),
            post_html("daya_finance", 1, photos=(P1,)),
        )
    )
    pages = FakePages({"https://t.me/s/daya_finance": page})
    downloads = install(monkeypatch, pages)
    service = TelegramWebService(max_media=2, max_messages=5)
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 2, tmp_path / "tg")
    assert "بیشتر" in exc.value.message
    assert downloads.calls == []


async def test_fetch_channel_download_errors_clean_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = page_html(
        posts=(
            post_html("daya_finance", 2, photos=(P2,)),
            post_html("daya_finance", 1, photos=(P1,)),
        )
    )
    url = "https://t.me/s/daya_finance"

    pages = FakePages({url: page})
    downloads = install(
        monkeypatch,
        pages,
        FakeDownloads(payloads={P1: b"ok"}, errors={P2: FetchError("network", retryable=True)}),
    )
    directory = tmp_path / "a"
    with pytest.raises(TelegramError) as exc_network:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 2, directory)
    assert exc_network.value.retryable is True
    assert "دانلود رسانه" in exc_network.value.message
    assert len(downloads.calls) == 2
    assert not list(directory.glob("tg-*"))

    pages = FakePages({url: page})
    downloads = install(
        monkeypatch,
        pages,
        FakeDownloads(payloads={P1: b"ok"}, errors={P2: FetchError("حجم فایل از سقف مجاز بیشتر است.")}),
    )
    with pytest.raises(TelegramError) as exc_size:
        await TelegramWebService().fetch_channel("https://t.me/daya_finance", 2, tmp_path / "b")
    assert "حجم یکی از فایل‌های کانال" in exc_size.value.message
    assert downloads.calls[-1]["url"] == P2
    assert not list((tmp_path / "b").glob("tg-*"))

    pages = FakePages({url: page})
    downloads = install(monkeypatch, pages, FakeDownloads(payloads={P1: b"ab", P2: b"cd"}))
    service = TelegramWebService(max_batch_bytes=2)
    with pytest.raises(TelegramError) as exc_batch:
        await service.fetch_channel("https://t.me/daya_finance", 2, tmp_path / "c")
    assert "حجم کل" in exc_batch.value.message
    assert [call["url"] for call in downloads.calls] == [P1]
    assert not list((tmp_path / "c").glob("tg-*"))


async def test_fetch_channel_batch_limit_preallocates_allowed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = page_html(posts=(post_html("daya_finance", 1, photos=(P1,)),))
    install(monkeypatch, FakePages({"https://t.me/s/daya_finance": page}), FakeDownloads(payloads={P1: b"12345"}))
    service = TelegramWebService(max_file_bytes=100, max_batch_bytes=3)
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert "حجم یکی از فایل‌های کانال" in exc.value.message
    assert not list((tmp_path / "tg").glob("tg-*"))
