from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from bale_bot.services import invidious
from bale_bot.services.invidious import (
    NO_FORMAT_MESSAGE,
    InvidiousClient,
    InvidiousRejected,
    InvidiousStream,
    InvidiousTooLarge,
    InvidiousUnavailable,
    InvidiousVideo,
    _api_instances,
    _validate_base,
    _validate_stream_url,
    parse_video_payload,
    select_download_plan,
)

VIDEO_ID = "dQw4w9WgXcQ"
INSTANCE = "https://inv.example"


def media_url(instance: str, itag: int) -> str:
    return f"{instance}/videoplayback?itag={itag}&id={VIDEO_ID}"


def adaptive_item(
    instance: str,
    itag: int,
    mime: str,
    *,
    height: int | None = None,
    bitrate: int = 1000,
    content_length: int | None = None,
    quality_label: str | None = None,
    resolution: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "url": media_url(instance, itag),
        "itag": itag,
        "type": mime,
        "bitrate": bitrate,
    }
    if height is not None:
        item["height"] = height
    if content_length is not None:
        item["contentLength"] = content_length
    if quality_label is not None:
        item["qualityLabel"] = quality_label
    if resolution is not None:
        item["resolution"] = resolution
    return item


def muxed_item(
    instance: str, itag: int, quality_label: str, *, resolution: str | None = None, content_length: int | None = 5000
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "url": media_url(instance, itag),
        "itag": itag,
        "type": 'video/mp4; codecs="avc1.42001E, mp4a.40.2"',
        "container": "mp4",
        "qualityLabel": quality_label,
        "bitrate": 700,
    }
    if resolution is not None:
        item["resolution"] = resolution
    if content_length is not None:
        item["contentLength"] = content_length
    return item


def payload_for(instance: str = INSTANCE, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "videoId": VIDEO_ID,
        "title": "A Video",
        "author": "An Author",
        "lengthSeconds": 180,
        "liveNow": False,
        "isUpcoming": False,
        "isPostLiveDvr": False,
        "formatStreams": [
            muxed_item(instance, 18, "360p"),
            muxed_item(instance, 22, "720p"),
        ],
        "adaptiveFormats": [
            adaptive_item(instance, 139, 'audio/mp4; codecs="mp4a.40.5"', bitrate=48000, content_length=1200),
            adaptive_item(instance, 140, 'audio/mp4; codecs="mp4a.40.2"', bitrate=128000, content_length=3200),
            adaptive_item(instance, 160, 'video/mp4; codecs="avc1.4d400c"', height=144, bitrate=100000),
            adaptive_item(instance, 135, 'video/mp4; codecs="avc1.4d401f"', height=480, bitrate=500000),
            adaptive_item(instance, 395, 'video/mp4; codecs="av01.0.00M.08"', height=480, bitrate=900000),
            adaptive_item(instance, 136, 'video/mp4; codecs="avc1.4d401f"', height=720, bitrate=1200000),
        ],
    }
    payload.update(overrides)
    return payload


def parse(payload: dict[str, Any], instance: str = INSTANCE) -> InvidiousVideo:
    return parse_video_payload(payload, video_id=VIDEO_ID, instance=instance)


def test_validate_base_and_stream_url() -> None:
    assert _validate_base("https://inv.example/") == "https://inv.example"
    assert _validate_base("https://inv.example:443") == "https://inv.example"
    for bad in (
        "http://inv.example",
        "https://user:pw@inv.example",
        "https://inv.example:8443",
        "https://inv.example/api",
        "https://inv.example?x=1",
        "https://127.0.0.1",
        "https://[::1]",
        "https://localhost",
        "https://host",
        "",
        None,
        5,
    ):
        assert _validate_base(bad) is None, bad

    base = "https://inv.example"
    good = f"{base}/videoplayback?itag=140&host=evil"
    assert _validate_stream_url(good, base) == good
    for bad_url in (
        "https://rr1---sn.googlevideo.com/videoplayback?itag=140",
        "http://inv.example/videoplayback",
        f"{base}/videoplayback#frag",
        "https://inv.example:8443/videoplayback",
        "https://user@inv.example/videoplayback",
        "https://inv.example/\x00",
        "",
        None,
    ):
        assert _validate_stream_url(bad_url, base) is None, bad_url


def test_parse_video_payload_collects_safe_streams() -> None:
    payload = payload_for()
    payload["adaptiveFormats"].append(
        {"url": "https://rr1---sn.googlevideo.com/videoplayback?itag=999", "type": "video/mp4", "height": 1080}
    )
    payload["adaptiveFormats"].append("junk")
    video = parse(payload)
    assert video.instance == INSTANCE
    assert video.title == "A Video"
    assert video.duration == 180
    assert video.uploader == "An Author"
    assert [stream.itag for stream in video.muxed] == [18, 22]
    assert [(stream.height, stream.container) for stream in video.muxed] == [(360, "mp4"), (720, "mp4")]
    assert [stream.itag for stream in video.video] == [160, 135, 395, 136]
    assert [stream.itag for stream in video.audio] == [139, 140]
    assert video.audio[1].content_length == 3200
    assert all(stream.url.startswith(INSTANCE) for stream in (*video.muxed, *video.video, *video.audio))
    assert video.has_streams is True


def test_parse_video_payload_uses_resolution_and_quality_label() -> None:
    payload = payload_for()
    payload["formatStreams"] = [
        {"url": media_url(INSTANCE, 1), "type": "video/mp4", "resolution": "640x360"},
        {"url": media_url(INSTANCE, 2), "type": "video/mp4", "qualityLabel": "1080p60"},
    ]
    payload["adaptiveFormats"] = [
        {"url": media_url(INSTANCE, 3), "container": "webm", "encoding": "opus", "bitrate": 64000},
        {"url": media_url(INSTANCE, 4), "container": "webm", "encoding": "vp9", "resolution": "1280x720"},
    ]
    video = parse(payload)
    assert [stream.height for stream in video.muxed] == [360, 1080]
    assert video.audio[0].mime == "audio/webm"
    assert video.video[0].mime == "video/webm"
    assert video.video[0].height == 720


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"error": "This video is unavailable"}, "در دسترس نیست"),
        ({"error": "Private video"}, "خصوصی"),
        ({"error": "Sign in to confirm your age"}, "سنی"),
        ({"error": "Join this channel to watch"}, "اعضای"),
        ({"error": "This video is not available in your country"}, "منطقه"),
        ({"liveNow": True}, "پخش زنده"),
        ({"isUpcoming": True}, "پخش زنده"),
        ({"isPostLiveDvr": True}, "پخش زنده"),
        ({"lengthSeconds": None}, "مدت"),
        ({"lengthSeconds": -5}, "مدت"),
        ({"lengthSeconds": "abc"}, "مدت"),
    ],
)
def test_parse_video_payload_rejections(overrides: dict[str, Any], fragment: str) -> None:
    payload = payload_for()
    payload.update(overrides)
    with pytest.raises(InvidiousRejected) as exc:
        parse(payload)
    assert fragment in exc.value.message


@pytest.mark.parametrize(
    "overrides",
    [
        {"error": "temporary upstream failure"},
        {"error": 500},
        {"videoId": "abcdefghijk"},
    ],
)
def test_parse_video_payload_instance_failures(overrides: dict[str, Any]) -> None:
    payload = payload_for()
    payload.update(overrides)
    with pytest.raises(InvidiousUnavailable):
        parse(payload)


def test_parse_video_payload_defaults_and_string_duration() -> None:
    payload = {
        "videoId": VIDEO_ID,
        "title": "",
        "lengthSeconds": "61.4",
        "adaptiveFormats": [adaptive_item(INSTANCE, 140, 'audio/mp4; codecs="mp4a.40.2"')],
    }
    video = parse(payload)
    assert video.title == "ویدیوی یوتیوب"
    assert video.duration == 61
    assert video.uploader == ""
    assert video.has_streams is True


def test_select_download_plan_video_quality_and_codec_preference() -> None:
    payload = payload_for(formatStreams=[])
    video = parse(payload)
    plan = select_download_plan(video, kind="video", quality="480")
    assert plan.mode == "merge" and plan.output_ext == ".mp4"
    assert [stream.itag for stream in plan.streams] == [135, 140]
    assert plan.streams[0].container == "mp4" and plan.streams[1].container == "mp4"

    best = select_download_plan(video, kind="video", quality="best")
    assert [stream.itag for stream in best.streams] == [136, 140]

    low = select_download_plan(video, kind="video", quality="144")
    assert low.streams[0].itag == 160


def test_select_download_plan_smallest_above_target_and_webm_merge() -> None:
    payload = payload_for(
        formatStreams=[],
        adaptiveFormats=[
            adaptive_item(INSTANCE, 248, 'video/webm; codecs="vp9"', height=720, bitrate=800000),
            adaptive_item(INSTANCE, 251, 'audio/webm; codecs="opus"', bitrate=64000),
        ],
    )
    video = parse(payload)
    plan = select_download_plan(video, kind="video", quality="144")
    assert plan.mode == "merge" and plan.output_ext == ".mkv"
    assert [stream.itag for stream in plan.streams] == [248, 251]

    payload = payload_for(
        formatStreams=[],
        adaptiveFormats=[
            adaptive_item(INSTANCE, 134, 'video/mp4; codecs="avc1"', height=360, bitrate=300000),
            adaptive_item(INSTANCE, 136, 'video/mp4; codecs="avc1"', height=720, bitrate=1200000),
            adaptive_item(INSTANCE, 140, 'audio/mp4; codecs="mp4a.40.2"', bitrate=128000),
        ],
    )
    plan = select_download_plan(parse(payload), kind="video", quality="480")
    assert plan.streams[0].itag == 134


def test_select_download_plan_muxed_and_audio() -> None:
    payload = payload_for(adaptiveFormats=[])
    video = parse(payload)
    video_plan = select_download_plan(video, kind="video", quality="720")
    assert video_plan.mode == "muxed" and video_plan.output_ext == ".mp4"
    assert [stream.itag for stream in video_plan.streams] == [22]

    low = select_download_plan(video, kind="video", quality="144")
    assert low.streams[0].itag == 18

    audio_plan = select_download_plan(video, kind="audio", quality="best")
    assert audio_plan.mode == "extract_audio" and audio_plan.output_ext == ".mp3"
    assert [stream.itag for stream in audio_plan.streams] == [18]

    adaptive_only = parse(payload_for(formatStreams=[]))
    adaptive_audio = select_download_plan(adaptive_only, kind="audio", quality="best")
    assert [stream.itag for stream in adaptive_audio.streams] == [140]
    assert adaptive_audio.mode == "extract_audio"

    empty = parse({"videoId": VIDEO_ID, "title": "x", "lengthSeconds": 10, "formatStreams": [], "adaptiveFormats": []})
    with pytest.raises(InvidiousRejected) as exc:
        select_download_plan(empty, kind="video", quality="best")
    assert exc.value.message == NO_FORMAT_MESSAGE
    with pytest.raises(ValueError):
        select_download_plan(empty, kind="gif", quality="best")


def test_api_instances_filters_flags_and_https() -> None:
    payload = [
        ["https://api-ok.example", {"type": "https", "api": True}],
        ["https://api-string.example/", {"type": "https", "api": "true"}],
        ["https://no-api.example", {"type": "https", "api": False}],
        ["http://insecure.example", {"type": "http", "api": True}],
        ["https://127.0.0.1", {"type": "https", "api": True}],
        "junk",
        ["https://api-ok.example", {"type": "https", "api": True}],
    ]
    assert _api_instances(payload) == ["https://api-ok.example", "https://api-string.example"]
    assert _api_instances({"instances": [{"uri": "https://one.example", "api": True, "type": "https"}]}) == [
        "https://one.example"
    ]
    assert _api_instances("nope") == []


class FakeContent:
    def __init__(self, body: bytes = b"", chunks: list[bytes] | None = None) -> None:
        self.body = body
        self.chunks = list(chunks) if chunks is not None else [body]

    async def read(self, limit: int = -1) -> bytes:
        data = self.body if self.body else b"".join(self.chunks)
        return data if limit < 0 else data[:limit]

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            if chunk:
                yield chunk


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
        content_length: int | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.content = FakeContent(body=body, chunks=chunks)
        self.headers = headers or {}
        self.content_length = content_length

    async def read(self) -> bytes:
        return self.body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    def __init__(self, handler: Callable[[str, dict[str, Any]], Any], kwargs: dict[str, Any]) -> None:
        self.handler = handler
        self.kwargs = kwargs
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        return self.handler(url, kwargs)

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def close(self) -> None:
        return None


def install_session(monkeypatch: pytest.MonkeyPatch, handler: Callable[[str, dict[str, Any]], Any]) -> list[FakeSession]:
    sessions: list[FakeSession] = []

    def factory(**kwargs: Any) -> FakeSession:
        session = FakeSession(handler, kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(invidious.aiohttp, "ClientSession", factory)
    return sessions


async def test_client_fetches_instance_list_caches_and_prefers_working_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_url = "https://list.example/instances.json"
    instance_list = [
        ["https://dead.example", {"type": "https", "api": True}],
        ["https://good.example", {"type": "https", "api": True}],
        ["https://no-api.example", {"type": "https", "api": False}],
    ]
    payload = payload_for("https://good.example")

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url == list_url:
            return FakeResponse(body=json.dumps(instance_list).encode())
        if url.startswith("https://dead.example/"):
            return FakeResponse(status=502, body=b"bad gateway")
        if url.startswith("https://good.example/api/v1/videos/"):
            assert url.endswith(f"/api/v1/videos/{VIDEO_ID}?local=true")
            return FakeResponse(body=json.dumps(payload).encode())
        raise AssertionError(f"unexpected url {url}")

    sessions = install_session(monkeypatch, handler)
    client = InvidiousClient(list_url=list_url, seed_instances=("https://seed.example",))
    video = await client.fetch_video(VIDEO_ID)
    assert video.instance == "https://good.example"
    assert client._preferred == "https://good.example"
    assert client._list_cache == ["https://dead.example", "https://good.example", "https://seed.example"]
    first = sessions[0]
    assert first.kwargs["trust_env"] is False
    assert first.kwargs["timeout"] is not None
    assert [call["url"] for call in first.calls] == [
        list_url,
        f"https://dead.example/api/v1/videos/{VIDEO_ID}?local=true",
        f"https://good.example/api/v1/videos/{VIDEO_ID}?local=true",
    ]
    assert all(call["allow_redirects"] is False for call in first.calls)

    again = await client.fetch_video(VIDEO_ID)
    assert again.instance == "https://good.example"
    second = sessions[1]
    assert [call["url"] for call in second.calls] == [f"https://good.example/api/v1/videos/{VIDEO_ID}?local=true"]


async def test_client_uses_seed_when_list_unavailable_and_survives_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_url = "https://list.example/instances.json"
    payload = payload_for("https://seed.example")

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url == list_url:
            return FakeResponse(status=500, body=b"down")
        if url.startswith("https://seed.example/api/v1/videos/"):
            return FakeResponse(body=json.dumps(payload).encode())
        raise AssertionError(f"unexpected url {url}")

    sessions = install_session(monkeypatch, handler)
    client = InvidiousClient(list_url=list_url, seed_instances=("https://seed.example",))
    video = await client.fetch_video(VIDEO_ID)
    assert video.instance == "https://seed.example"
    assert [call["url"] for call in sessions[0].calls] == [
        list_url,
        f"https://seed.example/api/v1/videos/{VIDEO_ID}?local=true",
    ]
    await client.fetch_video(VIDEO_ID)
    assert len(sessions[1].calls) == 1


async def test_client_rejections_and_all_instances_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def private_handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return FakeResponse(body=json.dumps({"error": "This video is private"}).encode())

    install_session(monkeypatch, private_handler)
    client = InvidiousClient(
        instances=("https://a.example", "https://b.example"),
        list_url=None,
        seed_instances=(),
        total_timeout=5,
    )
    with pytest.raises(InvidiousRejected) as exc:
        await client.fetch_video(VIDEO_ID)
    assert "خصوصی" in exc.value.message
    # The rejection is authoritative; no other instance is contacted.
    assert client._preferred is None

    def broken_handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if "a.example" in url:
            return FakeResponse(status=500, body=b"err")
        return FakeResponse(body=b"not json")

    install_session(monkeypatch, broken_handler)
    with pytest.raises(InvidiousUnavailable):
        await client.fetch_video(VIDEO_ID)

    def empty_streams_handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        payload = payload_for("https://a.example", formatStreams=[], adaptiveFormats=[])
        return FakeResponse(body=json.dumps(payload).encode())

    install_session(monkeypatch, empty_streams_handler)
    with pytest.raises(InvidiousRejected) as exc2:
        await client.fetch_video(VIDEO_ID)
    assert exc2.value.message == NO_FORMAT_MESSAGE


async def test_client_rejects_invalid_video_id_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = install_session(monkeypatch, lambda url, kwargs: FakeResponse(status=500))
    client = InvidiousClient(instances=("https://a.example",), list_url=None)
    with pytest.raises(InvidiousUnavailable):
        await client.fetch_video("short")
    assert sessions == []


async def test_client_download_stream_writes_chunks_and_reports_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    response = FakeResponse(chunks=[b"abc", b"def"], headers={"Content-Type": "video/mp4"}, content_length=6)

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return response

    sessions = install_session(monkeypatch, handler)
    client = InvidiousClient(proxy="socks5://proxy.example:1080")
    assert client.proxy is None
    stream = InvidiousStream(url=media_url(INSTANCE, 18), mime="video/mp4", kind="muxed", content_length=6)
    target = tmp_path / "stream.part"
    seen: list[tuple[int, int | None]] = []

    async def on_chunk(written: int, total: int | None) -> None:
        seen.append((written, total))

    size = await client.download_stream(stream, target, max_bytes=100, on_chunk=on_chunk)
    assert size == 6
    assert target.read_bytes() == b"abcdef"
    assert seen == [(3, 6), (6, 6)]
    call = sessions[0].calls[0]
    assert call["url"] == stream.url
    assert call["allow_redirects"] is False
    assert call["headers"]["User-Agent"].startswith("Mozilla/5.0")
    assert call["proxy"] is None


async def test_client_download_stream_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = InvidiousClient(instances=("https://a.example",), list_url=None)
    stream = InvidiousStream(url=media_url(INSTANCE, 18), mime="video/mp4", kind="muxed", content_length=10)

    install_session(monkeypatch, lambda url, kwargs: FakeResponse(chunks=[b"12345", b"67890"]))
    target = tmp_path / "too-big.part"
    with pytest.raises(InvidiousTooLarge):
        await client.download_stream(stream, target, max_bytes=8)
    assert len(target.read_bytes()) <= 8

    install_session(monkeypatch, lambda url, kwargs: FakeResponse(status=403, body=b"no"))
    with pytest.raises(InvidiousUnavailable):
        await client.download_stream(stream, tmp_path / "forbidden.part", max_bytes=100)

    install_session(
        monkeypatch,
        lambda url, kwargs: FakeResponse(chunks=[b"<html>no</html>"], headers={"Content-Type": "text/html"}),
    )
    with pytest.raises(InvidiousUnavailable):
        await client.download_stream(stream, tmp_path / "html.part", max_bytes=100)

    install_session(monkeypatch, lambda url, kwargs: FakeResponse(chunks=[b""]))
    with pytest.raises(InvidiousUnavailable):
        await client.download_stream(stream, tmp_path / "empty.part", max_bytes=100)


async def test_client_download_stream_follows_same_site_redirects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stream = InvidiousStream(url=media_url(INSTANCE, 18), mime="video/mp4", kind="muxed", content_length=6)
    companion = f"{INSTANCE}/companion/videoplayback?itag=18&id={VIDEO_ID}"
    shard = f"https://shard.inv.example/videoplayback?itag=18&id={VIDEO_ID}"

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url == stream.url:
            return FakeResponse(status=307, headers={"Location": f"/companion/videoplayback?itag=18&id={VIDEO_ID}"}, body=b"<html>moved</html>")
        if url == companion:
            return FakeResponse(status=302, headers={"Location": shard}, body=b"")
        if url == shard:
            return FakeResponse(chunks=[b"abc", b"def"], headers={"Content-Type": "video/mp4"}, content_length=6)
        raise AssertionError(f"unexpected url {url}")

    sessions = install_session(monkeypatch, handler)
    client = InvidiousClient(instances=(INSTANCE,), list_url=None, seed_instances=())
    target = tmp_path / "stream.part"
    size = await client.download_stream(stream, target, max_bytes=100)
    assert size == 6
    assert target.read_bytes() == b"abcdef"
    assert [call["url"] for call in sessions[0].calls] == [stream.url, companion, shard]
    assert all(call["allow_redirects"] is False for call in sessions[0].calls)


async def test_client_download_stream_rejects_unsafe_redirects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stream = InvidiousStream(url=media_url(INSTANCE, 18), mime="video/mp4", kind="muxed", content_length=6)
    client = InvidiousClient(instances=(INSTANCE,), list_url=None, seed_instances=())

    offsite = [
        "https://evil.example/video",
        "https://inv.example.evil.com/video",
        "http://shard.inv.example/video",
        "https://user@shard.inv.example/video",
        "https://shard.inv.example:8443/video",
        "",
    ]
    for index, location in enumerate(offsite):
        headers = {"Location": location} if location else {}
        install_session(monkeypatch, lambda url, kwargs, h=headers: FakeResponse(status=302, headers=h, body=b""))
        with pytest.raises(InvidiousUnavailable):
            await client.download_stream(stream, tmp_path / f"bad-{index}.part", max_bytes=100)

    install_session(
        monkeypatch,
        lambda url, kwargs: FakeResponse(status=307, headers={"Location": stream.url}, body=b""),
    )
    with pytest.raises(InvidiousUnavailable):
        await client.download_stream(stream, tmp_path / "loop.part", max_bytes=100)

    hops: list[str] = []

    def chain(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        hops.append(url)
        return FakeResponse(status=302, headers={"Location": f"https://shard.inv.example/hop{len(hops)}"}, body=b"")

    install_session(monkeypatch, chain)
    with pytest.raises(InvidiousUnavailable):
        await client.download_stream(stream, tmp_path / "chain.part", max_bytes=100)
    assert len(hops) == invidious.MAX_STREAM_REDIRECTS + 1
