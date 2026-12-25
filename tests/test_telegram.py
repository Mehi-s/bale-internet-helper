from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors

from bale_bot.services.telegram import (
    ChannelFeed,
    ChannelMessage,
    TelegramAuthError,
    TelegramError,
    TelegramService,
    _validate_channel,
    parse_channel_count,
    parse_channel_url,
    parse_proxy_url,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://t.me/daya_finance", "https://t.me/daya_finance"),
        ("http://www.t.me/daya_finance/", "https://t.me/daya_finance"),
        ("https://telegram.me/daya_finance", "https://t.me/daya_finance"),
        ("https://www.telegram.me/daya_finance", "https://t.me/daya_finance"),
        ("  https://t.me/daya_finance  ", "https://t.me/daya_finance"),
    ],
)
def test_parse_channel_url_valid(raw: str, expected: str) -> None:
    assert parse_channel_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "t.me/daya_finance",
        "ftp://t.me/daya_finance",
        "https://evil.com/daya_finance",
        "https://t.me.evil.com/daya_finance",
        "https://user@t.me/daya_finance",
        "https://t.me:8443/daya_finance",
        "https://t.me/daya_finance?x=1",
        "https://t.me/daya_finance#x",
        "https://t.me/",
        "https://t.me/joinchat/abcdef",
        "https://t.me/+abcdef",
        "https://t.me/daya_finance/123",
        "https://t.me/abc",
        "https://t.me/1daya_finance",
        "https://t.me/daya-finance",
        "https://t.me/daya finance",
        "https://t.me/login",
        "https://t.me/Telegram",
        "https://t.me/daya_finance\x00",
        "https://t.me/" + "a" * 40,
    ],
)
def test_parse_channel_url_rejects(raw: str) -> None:
    with pytest.raises(TelegramError):
        parse_channel_url(raw)


def test_parse_channel_count() -> None:
    assert parse_channel_count(None) == 10
    assert parse_channel_count("") == 10
    assert parse_channel_count("   ") == 10
    assert parse_channel_count(7) == 7
    assert parse_channel_count("7") == 7
    assert parse_channel_count("۱۲") == 12
    assert parse_channel_count("", default=100, maximum=50) == 50
    assert parse_channel_count("", default=0, maximum=50) == 1
    for bad in ("0", -3, "abc", "1.5", "51"):
        with pytest.raises(TelegramError):
            parse_channel_count(bad, maximum=50)


def test_parse_proxy_url() -> None:
    assert parse_proxy_url(None) is None
    assert parse_proxy_url("") is None
    assert parse_proxy_url(" socks5://host:1080 ") == {
        "proxy_type": "socks5",
        "addr": "host",
        "port": 1080,
        "rdns": True,
    }
    assert parse_proxy_url("socks5h://user:p%40ss@1.2.3.4:1080") == {
        "proxy_type": "socks5",
        "addr": "1.2.3.4",
        "port": 1080,
        "rdns": True,
        "username": "user",
        "password": "p@ss",
    }
    assert parse_proxy_url("http://proxy.local:8080") == {
        "proxy_type": "http",
        "addr": "proxy.local",
        "port": 8080,
        "rdns": True,
    }
    assert parse_proxy_url("https://proxy.local:8443")["proxy_type"] == "http"
    for bad in ("socks4://host:1", "http://host", "http://:8080", "not a url", "host:8080"):
        with pytest.raises(TelegramError):
            parse_proxy_url(bad)


def test_validate_channel() -> None:
    entity = SimpleNamespace(broadcast=True, megagroup=False, username="Daya_Finance", title="Daya")
    assert _validate_channel(entity, "daya_finance") == "Daya"
    assert _validate_channel(SimpleNamespace(broadcast=True, username="daya_finance"), "daya_finance") == (
        "daya_finance"
    )
    for bad in (
        None,
        SimpleNamespace(broadcast=False, username="daya_finance", title="x"),
        SimpleNamespace(broadcast=True, megagroup=True, username="daya_finance", title="x"),
        SimpleNamespace(broadcast=True, username="other", title="x"),
        SimpleNamespace(broadcast=True, username=None, title="x"),
    ):
        with pytest.raises(TelegramError):
            _validate_channel(bad, "daya_finance")


def make_message(
    message_id: int,
    *,
    text: str | None = None,
    date: datetime | None = None,
    photo: Any = None,
    video: Any = None,
    document: Any = None,
    media: Any = None,
    grouped_id: int | None = None,
    action: Any = None,
    file: Any = None,
    payload: bytes = b"x",
    error: Exception | None = None,
    progress: tuple[int, int] | None = None,
    return_path: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        message=text,
        date=date or datetime(2024, 1, 1, 10, 0, tzinfo=UTC),
        photo=photo,
        video=video,
        document=document,
        media=media if media is not None else (photo or video or document),
        grouped_id=grouped_id,
        action=action,
        file=file,
        _payload=payload,
        _error=error,
        _progress=progress,
        _return_path=return_path,
    )


class FakeClient:
    def __init__(
        self,
        *,
        entity: Any = None,
        messages: list[Any] | None = None,
        authorized: bool = True,
        connect_error: BaseException | None = None,
        auth_error: BaseException | None = None,
        entity_error: BaseException | None = None,
        iter_error: BaseException | None = None,
    ) -> None:
        self.entity = entity
        self.messages = messages or []
        self.authorized = authorized
        self.connect_error = connect_error
        self.auth_error = auth_error
        self.entity_error = entity_error
        self.iter_error = iter_error
        self.connected = False
        self.disconnected = False
        self.closed = False
        self.entity_calls: list[str] = []
        self.iter_calls: list[dict[str, Any]] = []
        self.download_calls: list[Any] = []
        self.me_calls = 0

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def is_user_authorized(self) -> bool:
        if self.auth_error is not None:
            raise self.auth_error
        return self.authorized

    async def disconnect(self) -> None:
        self.disconnected = True

    async def get_entity(self, username: str) -> Any:
        self.entity_calls.append(username)
        if self.entity_error is not None:
            raise self.entity_error
        return self.entity

    async def iter_messages(self, entity: Any, limit: int | None = None):
        self.iter_calls.append({"entity": entity, "limit": limit})
        if self.iter_error is not None:
            raise self.iter_error
        for message in self.messages[:limit]:
            yield message

    async def download_media(self, message: Any, file: Any = None, progress_callback: Any = None) -> Any:
        self.download_calls.append({"message": message, "file": file})
        if message._error is not None:
            raise message._error
        if progress_callback is not None and message._progress is not None:
            progress_callback(*message._progress)
        if message._return_path is not None:
            outside = Path(message._return_path)
            outside.write_bytes(message._payload)
            return str(outside)
        target = Path(file)
        target.write_bytes(message._payload)
        return str(target)

    async def get_me(self) -> Any:
        self.me_calls += 1
        return SimpleNamespace(id=42)


async def test_start_and_close_lifecycle() -> None:
    client = FakeClient()
    created: list[FakeClient] = []

    def factory() -> FakeClient:
        created.append(client)
        return client

    service = TelegramService(api_id=1, api_hash="h", session="s" * 120, client_factory=factory)
    await service.start()
    await service.start()
    assert created == [client]
    assert client.connected is True
    assert await service.get_me_id() == 42
    await service.close()
    assert client.disconnected is True
    assert service._client is None
    await service.close()
    assert len(created) == 1


async def test_start_failures_disconnect_and_classify() -> None:
    def make(client: FakeClient) -> TelegramService:
        return TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client)

    unauthorized = FakeClient(authorized=False)
    service = make(unauthorized)
    with pytest.raises(TelegramAuthError):
        await service.start()
    assert unauthorized.disconnected is True
    assert service._client is None

    connect_fail = FakeClient(connect_error=OSError("offline"))
    with pytest.raises(TelegramError) as exc:
        await make(connect_fail).start()
    assert exc.value.retryable is True and not isinstance(exc.value, TelegramAuthError)
    assert connect_fail.disconnected is True

    auth_fail = FakeClient(auth_error=errors.AuthKeyUnregisteredError(request=None))
    with pytest.raises(TelegramAuthError):
        await make(auth_fail).start()
    assert auth_fail.disconnected is True

    flood = FakeClient(auth_error=errors.FloodWaitError(request=None, capture=7))
    with pytest.raises(TelegramError) as exc_flood:
        await make(flood).start()
    assert exc_flood.value.retryable is True
    assert "7" in exc_flood.value.message
    assert flood.disconnected is True

    rpc_fail = FakeClient(connect_error=errors.RPCError(request=None, message="boom"))
    with pytest.raises(TelegramError) as exc_rpc:
        await make(rpc_fail).start()
    assert exc_rpc.value.retryable is True
    assert not isinstance(exc_rpc.value, TelegramAuthError)

    odd_fail = FakeClient(connect_error=ValueError("odd"))
    with pytest.raises(TelegramError) as exc_odd:
        await make(odd_fail).start()
    assert exc_odd.value.retryable is True
    assert odd_fail.disconnected is True


async def test_fetch_channel_groups_orders_media_and_notes(tmp_path: Path) -> None:
    date = datetime(2024, 1, 1, 10, 0, tzinfo=UTC)
    messages = [
        make_message(10, text="photo caption", photo=object(), grouped_id=5, payload=b"img1", date=date),
        make_message(9, text="second", photo=object(), grouped_id=5, payload=b"img2", date=date),
        make_message(8, action=object()),
        make_message(7, text="plain text no media", date=date),
        make_message(
            6,
            text="video text",
            document=SimpleNamespace(mime_type="video/mp4"),
            file=SimpleNamespace(name="../../clip?.mp4", mime_type="video/mp4", size=5),
            payload=b"video",
            date=date,
        ),
        make_message(5, media=object(), date=date),
        make_message(4, text="  ", date=date),
    ]
    client = FakeClient(
        entity=SimpleNamespace(broadcast=True, megagroup=False, username="daya_finance", title="My Channel"),
        messages=messages,
    )
    service = TelegramService(
        api_id=1, api_hash="h", session="s", client_factory=lambda: client, max_messages=10, max_media=5
    )
    progress_messages: list[str] = []
    directory = tmp_path / "tg"
    feed = await service.fetch_channel(
        "https://t.me/daya_finance", 6, directory, progress=progress_messages.append
    )
    assert isinstance(feed, ChannelFeed)
    assert feed.username == "daya_finance"
    assert feed.title == "My Channel"
    assert feed.url == "https://t.me/daya_finance"
    assert client.entity_calls == ["daya_finance"]
    assert client.iter_calls[0]["limit"] == 26
    assert [m.message_id for m in feed.messages] == [4, 5, 6, 7, 10]

    m4, m5, m6, m7, album = feed.messages
    assert m4 == ChannelMessage(message_id=4, date="2024-01-01 10:00 UTC", text="", media=[], notes=["پیام بدون متن یا پیوست قابل نمایش است."])
    assert m5.notes == ["پیوست این پیام از نوع پشتیبانی‌نشده است و ارسال نشد."]
    assert m6.text == "video text"
    assert len(m6.media) == 1
    assert m6.media[0].filename == "clip_.mp4"
    assert m6.media[0].kind == "video"
    assert m6.media[0].size == 5
    assert m6.media[0].path == (directory / "tg-6-00.mp4").resolve()
    assert m6.media[0].path.read_bytes() == b"video"
    assert m7.text == "plain text no media"

    assert album.message_id == 10
    assert album.date == "2024-01-01 10:00 UTC"
    assert album.text == "second\n\nphoto caption"
    assert [m.filename for m in album.media] == ["photo-9.jpg", "photo-10.jpg"]
    assert [m.kind for m in album.media] == ["photo", "photo"]
    assert [m.path.name for m in album.media] == ["tg-9-01.jpg", "tg-10-02.jpg"]
    assert [m.path.read_bytes() for m in album.media] == [b"img2", b"img1"]
    assert len(progress_messages) == 3
    assert all("دریافت رسانه پیام" in text for text in progress_messages)


async def test_fetch_channel_auto_starts_and_validates_args(tmp_path: Path) -> None:
    client = FakeClient(
        entity=SimpleNamespace(broadcast=True, username="daya_finance", title="T"),
        messages=[make_message(1, text="hi")],
    )
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client, max_messages=5)
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://t.me/daya_finance", 0, tmp_path / "tg")
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://t.me/daya_finance", 6, tmp_path / "tg")
    with pytest.raises(TelegramError):
        await service.fetch_channel("https://evil.com/x", 1, tmp_path / "tg")
    assert client.connected is False
    feed = await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert client.connected is True
    assert feed.messages[0].text == "hi"


@pytest.mark.parametrize(
    ("error", "auth", "retryable"),
    [
        (errors.UsernameNotOccupiedError(request=None), False, False),
        (errors.ChannelPrivateError(request=None), False, False),
        (errors.AuthKeyUnregisteredError(request=None), True, False),
        (TimeoutError(), False, True),
        (ValueError("bad"), False, False),
        (RuntimeError("odd"), False, True),
    ],
)
async def test_fetch_channel_entity_errors(tmp_path: Path, error: BaseException, auth: bool, retryable: bool) -> None:
    client = FakeClient(entity_error=error)
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client)
    expected = TelegramAuthError if auth else TelegramError
    with pytest.raises(expected) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert exc.value.retryable is retryable


async def test_fetch_channel_entity_flood_and_invalid_channel(tmp_path: Path) -> None:
    client = FakeClient(entity_error=errors.FloodWaitError(request=None, capture=9))
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client)
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert exc.value.retryable is True and "9" in exc.value.message

    bad_client = FakeClient(entity=SimpleNamespace(broadcast=False, username="daya_finance", title="x"))
    service2 = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: bad_client)
    with pytest.raises(TelegramError) as exc2:
        await service2.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert exc2.value.retryable is False


@pytest.mark.parametrize(
    ("error", "auth", "retryable"),
    [
        (errors.ChannelPrivateError(request=None), False, False),
        (errors.ChatForbiddenError(request=None), False, False),
        (TimeoutError(), False, True),
        (errors.RPCError(request=None, message="x"), False, True),
        (errors.AuthKeyUnregisteredError(request=None), True, False),
        (RuntimeError("odd"), False, True),
    ],
)
async def test_fetch_channel_iteration_errors(tmp_path: Path, error: BaseException, auth: bool, retryable: bool) -> None:
    client = FakeClient(
        entity=SimpleNamespace(broadcast=True, username="daya_finance", title="x"), iter_error=error
    )
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client)
    expected = TelegramAuthError if auth else TelegramError
    with pytest.raises(expected) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert exc.value.retryable is retryable


async def test_fetch_channel_no_messages_and_media_limit(tmp_path: Path) -> None:
    entity = SimpleNamespace(broadcast=True, username="daya_finance", title="x")
    empty = FakeClient(entity=entity, messages=[make_message(1, action=object())])
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: empty)
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg")
    assert "پیام قابل نمایشی" in exc.value.message

    many = FakeClient(
        entity=entity,
        messages=[make_message(1, photo=object()), make_message(2, photo=object())],
    )
    service2 = TelegramService(
        api_id=1, api_hash="h", session="s", client_factory=lambda: many, max_media=1
    )
    with pytest.raises(TelegramError) as exc2:
        await service2.fetch_channel("https://t.me/daya_finance", 2, tmp_path / "tg")
    assert "بیشتر" in exc2.value.message
    assert many.download_calls == []


async def test_fetch_channel_download_failure_cleans_up(tmp_path: Path) -> None:
    entity = SimpleNamespace(broadcast=True, username="daya_finance", title="x")
    messages = [
        make_message(2, photo=object(), payload=b"ok"),
        make_message(1, photo=object(), error=errors.FloodWaitError(request=None, capture=6)),
    ]
    client = FakeClient(entity=entity, messages=messages)
    service = TelegramService(
        api_id=1, api_hash="h", session="s", client_factory=lambda: client, max_messages=5, max_media=5
    )
    directory = tmp_path / "tg"
    with pytest.raises(TelegramError) as exc:
        await service.fetch_channel("https://t.me/daya_finance", 2, directory)
    assert exc.value.retryable is True and "6" in exc.value.message
    assert not list(directory.glob("tg-*"))


async def test_fetch_channel_download_guards(tmp_path: Path) -> None:
    entity = SimpleNamespace(broadcast=True, username="daya_finance", title="x")

    def make_service(client: FakeClient, **kwargs: Any) -> TelegramService:
        return TelegramService(
            api_id=1, api_hash="h", session="s", client_factory=lambda: client, max_messages=5, max_media=5, **kwargs
        )

    declared_big = FakeClient(
        entity=entity,
        messages=[make_message(1, photo=object(), file=SimpleNamespace(size=1000))],
    )
    with pytest.raises(TelegramError) as exc:
        await make_service(declared_big, max_file_bytes=100).fetch_channel("https://t.me/daya_finance", 1, tmp_path / "a")
    assert "هر فایل" in exc.value.message
    assert declared_big.download_calls == []

    batch_big = FakeClient(
        entity=entity,
        messages=[
            make_message(2, photo=object(), file=SimpleNamespace(size=50)),
            make_message(1, photo=object(), payload=b"x" * 60),
        ],
    )
    with pytest.raises(TelegramError) as exc2:
        await make_service(batch_big, max_file_bytes=100, max_batch_bytes=100).fetch_channel(
            "https://t.me/daya_finance", 2, tmp_path / "b"
        )
    assert "حجم کل" in exc2.value.message

    guard_fail = FakeClient(
        entity=entity, messages=[make_message(1, photo=object(), progress=(200, 200), payload=b"x" * 10)]
    )
    with pytest.raises(TelegramError) as exc3:
        await make_service(guard_fail, max_file_bytes=100).fetch_channel("https://t.me/daya_finance", 1, tmp_path / "c")
    assert "سقف مجاز" in exc3.value.message
    assert not list((tmp_path / "c").glob("tg-*"))

    empty_file = FakeClient(entity=entity, messages=[make_message(1, photo=object(), payload=b"")])
    with pytest.raises(TelegramError) as exc4:
        await make_service(empty_file).fetch_channel("https://t.me/daya_finance", 1, tmp_path / "d")
    assert "خالی" in exc4.value.message

    outside = tmp_path / "outside.mp4"
    outside_path_client = FakeClient(
        entity=entity,
        messages=[make_message(1, photo=object(), return_path=str(outside), payload=b"z")],
    )
    with pytest.raises(TelegramError) as exc5:
        await make_service(outside_path_client).fetch_channel("https://t.me/daya_finance", 1, tmp_path / "e")
    assert "معتبر نبود" in exc5.value.message
    assert not outside.exists()


async def test_download_media_error_mapping(tmp_path: Path) -> None:
    entity = SimpleNamespace(broadcast=True, username="daya_finance", title="x")
    cases: list[tuple[BaseException, bool, bool]] = [
        (TimeoutError(), False, True),
        (errors.FileReferenceExpiredError(request=None), False, False),
        (errors.MediaEmptyError(request=None), False, False),
        (errors.MessageIdInvalidError(request=None), False, False),
        (OSError("net"), False, True),
        (RuntimeError("odd"), False, True),
        (errors.AuthKeyUnregisteredError(request=None), True, False),
    ]
    for index, (error, auth, retryable) in enumerate(cases):
        client = FakeClient(entity=entity, messages=[make_message(1, photo=object(), error=error)])
        service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda c=client: c)
        expected = TelegramAuthError if auth else TelegramError
        directory = tmp_path / f"case-{index}"
        with pytest.raises(expected) as exc:
            await service.fetch_channel("https://t.me/daya_finance", 1, directory)
        assert exc.value.retryable is retryable
        assert not list(directory.glob("tg-*"))


async def test_fetch_channel_async_progress_is_awaited(tmp_path: Path) -> None:
    entity = SimpleNamespace(broadcast=True, username="daya_finance", title="x")
    client = FakeClient(entity=entity, messages=[make_message(1, photo=object(), payload=b"p")])
    service = TelegramService(api_id=1, api_hash="h", session="s", client_factory=lambda: client)
    seen: list[str] = []

    async def progress(text: str) -> None:
        seen.append(text)

    await service.fetch_channel("https://t.me/daya_finance", 1, tmp_path / "tg", progress=progress)
    assert len(seen) == 1
