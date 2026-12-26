from __future__ import annotations

import asyncio
import hashlib
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bale_bot import http
from bale_bot.http import (
    FetchError,
    PinnedResolver,
    _public_address,
    download_public,
    fetch_bytes,
    filename_from_disposition,
    resolve_public,
    safe_filename,
)


class FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def iter_chunked(self, size: int):
        for chunk in self.chunks:
            step = max(1, size)
            for index in range(0, len(chunk), step):
                yield chunk[index : index + step]


class FakeURL:
    def __init__(self, value: str) -> None:
        self.value = value

    def human_repr(self) -> str:
        return self.value


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        url: str = "https://example.com/final",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = FakeContent(chunks or [])
        self.url = FakeURL(url)
        self.released = False

    def release(self) -> None:
        self.released = True


def patch_open_public(monkeypatch: pytest.MonkeyPatch, response: FakeResponse) -> None:
    @asynccontextmanager
    async def fake_open_public(
        url: str,
        *,
        max_redirects: int = 5,
        proxy: str | None = None,
        headers: Any = None,
    ):
        try:
            yield response
        finally:
            response.release()

    monkeypatch.setattr(http, "open_public", fake_open_public)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/file",
        "file:///etc/passwd",
        "gopher://example.com/",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
        "http://user@example.com/",
        "http:///nohost",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://2130706433/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fc00::1]/",
        "http://example.com:99999/",
        "http://example.com:0/",
        "http://example.com/bad\x00path",
        "http://example.com/with space",
        "",
        "https://" + "a" * 2050,
    ],
)
async def test_resolve_public_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(FetchError):
        await resolve_public(url)


async def test_resolve_public_accepts_public_literal_and_normalizes() -> None:
    normalized, records = await resolve_public("HTTPS://8.8.8.8:443/path?q=1#frag")
    assert normalized == "https://8.8.8.8/path?q=1"
    assert records == [{"host": "8.8.8.8", "family": socket.AF_INET}]
    normalized6, records6 = await resolve_public("http://[2606:4700:4700::1111]:8080/x")
    assert normalized6 == "http://[2606:4700:4700::1111]:8080/x"
    assert records6[0]["host"] == "2606:4700:4700::1111"
    normalized_idna, _ = await resolve_public("https://1.1.1.1/")
    assert normalized_idna == "https://1.1.1.1/"


def test_public_address_rules() -> None:
    assert _public_address("93.184.216.34") is not None
    assert _public_address("127.0.0.1") is None
    assert _public_address("::1") is None
    assert _public_address("::ffff:93.184.216.34") is not None
    assert _public_address("::ffff:10.0.0.1") is None
    assert _public_address("not-an-ip") is None
    assert _public_address("fe80::1%eth0") is None


async def test_resolve_public_domain_with_public_records(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host: str, port: int, *, type: int = 0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    normalized, records = await resolve_public("https://Example.COM:8443/a#b")
    assert normalized == "https://example.com:8443/a"
    assert records == [
        {"host": "93.184.216.34", "family": socket.AF_INET},
        {"host": "2606:2800:220:1:248:1893:25c8:1946", "family": socket.AF_INET6},
    ]


async def test_resolve_public_blocks_domain_resolving_to_private(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def mixed(host: str, port: int, *, type: int = 0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", mixed)
    with pytest.raises(FetchError) as exc:
        await resolve_public("https://rebind.example/")
    assert exc.value.retryable is False

    async def private(host: str, port: int, *, type: int = 0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.5", port))]

    monkeypatch.setattr(loop, "getaddrinfo", private)
    with pytest.raises(FetchError):
        await resolve_public("https://internal.example/")

    async def none(host: str, port: int, *, type: int = 0):
        return []

    monkeypatch.setattr(loop, "getaddrinfo", none)
    with pytest.raises(FetchError):
        await resolve_public("https://empty.example/")


async def test_resolve_public_dns_failure_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def failing(host: str, port: int, *, type: int = 0):
        raise OSError("dns failure")

    monkeypatch.setattr(loop, "getaddrinfo", failing)
    with pytest.raises(FetchError) as exc:
        await resolve_public("https://nxdomain.example/")
    assert exc.value.retryable is True


async def test_pinned_resolver_returns_records() -> None:
    resolver = PinnedResolver([{"host": "93.184.216.34", "family": socket.AF_INET}])
    result = await resolver.resolve("example.com", 443)
    assert result[0]["host"] == "93.184.216.34"
    assert result[0]["hostname"] == "example.com"
    assert result[0]["port"] == 443
    await resolver.close()


async def test_fetch_bytes_limits_and_content(monkeypatch: pytest.MonkeyPatch) -> None:
    response = FakeResponse(headers={"Content-Type": "text/plain"}, chunks=[b"abc", b"def"])
    patch_open_public(monkeypatch, response)
    data, content_type, url = await fetch_bytes("https://example.com/", 10)
    assert data == b"abcdef"
    assert content_type == "text/plain"
    assert url == "https://example.com/final"
    assert response.released is True

    too_big = FakeResponse(headers={"Content-Length": "100"}, chunks=[b"x"])
    patch_open_public(monkeypatch, too_big)
    with pytest.raises(FetchError):
        await fetch_bytes("https://example.com/", 10)

    chunked_big = FakeResponse(chunks=[b"123456", b"789012"])
    patch_open_public(monkeypatch, chunked_big)
    with pytest.raises(FetchError):
        await fetch_bytes("https://example.com/", 10)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\file.txt", "file.txt"),
        ("bad<name>:?.txt", "bad_name___.txt"),
        ("name\x00with\x1fcontrol.txt", "name_with_control.txt"),
        ('  "quoted"  ', "quoted"),
        ("CON", "_CON"),
        ("con.txt", "_con.txt"),
        ("LPT1.log", "_LPT1.log"),
        ("..", "download.bin"),
        ("", "download.bin"),
        ("a" * 300 + ".txt", None),
    ],
)
def test_safe_filename(raw: str, expected: str | None) -> None:
    result = safe_filename(raw)
    if expected is None:
        assert len(result) == 140 and result.endswith(".txt")
    else:
        assert result == expected


def test_filename_from_disposition() -> None:
    assert filename_from_disposition(None, "f.bin") == "f.bin"
    assert filename_from_disposition('attachment; filename="report.pdf"', "f.bin") == "report.pdf"
    assert filename_from_disposition("attachment; filename=../../evil.txt", "f.bin") == "evil.txt"
    assert (
        filename_from_disposition("attachment; filename*=UTF-8''%D9%81%D8%A7%DB%8C%D9%84.txt", "f.bin")
        == "فایل.txt"
    )
    assert filename_from_disposition('attachment; filename="a\\"b.txt"', "f.bin") == "b.txt"
    assert filename_from_disposition("inline", "f.bin") == "f.bin"


async def test_download_public_success_with_disposition_and_hash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = b"hello world" * 100
    response = FakeResponse(
        headers={
            "Content-Disposition": 'attachment; filename="../../report.txt"',
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Length": str(len(payload)),
        },
        chunks=[payload[:300], payload[300:]],
    )
    patch_open_public(monkeypatch, response)
    result = await download_public("https://example.com/file", tmp_path / "dl", max_bytes=10_000)
    assert result.filename == "report.txt"
    assert result.path == tmp_path / "dl" / "report.txt"
    assert result.path.read_bytes() == payload
    assert result.size == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.content_type == "text/plain; charset=utf-8"


async def test_download_public_guesses_extension_from_content_type(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    response = FakeResponse(headers={"Content-Type": "application/pdf"}, chunks=[b"%PDF-1.4"])
    patch_open_public(monkeypatch, response)
    result = await download_public("https://example.com/file", tmp_path / "dl", max_bytes=100, fallback_name="download")
    assert result.filename.startswith("download.")
    assert result.filename != "download"


async def test_download_public_rejects_large_empty_and_cleans_partial(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    response = FakeResponse(headers={"Content-Length": "1000"}, chunks=[b"x"])
    patch_open_public(monkeypatch, response)
    directory = tmp_path / "dl"
    with pytest.raises(FetchError):
        await download_public("https://example.com/big", directory, max_bytes=10, fallback_name="big.bin")
    assert not (directory / "big.bin").exists()

    chunked = FakeResponse(chunks=[b"123456", b"789012"])
    patch_open_public(monkeypatch, chunked)
    with pytest.raises(FetchError):
        await download_public("https://example.com/chunked", directory, max_bytes=10, fallback_name="chunked.bin")
    assert not (directory / "chunked.bin").exists()

    empty = FakeResponse(chunks=[])
    patch_open_public(monkeypatch, empty)
    with pytest.raises(FetchError):
        await download_public("https://example.com/empty", directory, max_bytes=10, fallback_name="empty.bin")
    assert not (directory / "empty.bin").exists()


async def test_fetch_bytes_forwards_proxy_to_open_public(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    @asynccontextmanager
    async def fake_open_public(
        url: str,
        *,
        max_redirects: int = 5,
        proxy: str | None = None,
        headers: Any = None,
    ):
        seen.update({"url": url, "proxy": proxy, "headers": headers})
        response = FakeResponse(chunks=[b"ok"])
        try:
            yield response
        finally:
            response.release()

    monkeypatch.setattr(http, "open_public", fake_open_public)
    data, _, _ = await fetch_bytes(
        "https://example.com/", 10, proxy="http://127.0.0.1:8080", headers={"Authorization": "Bearer x"}
    )
    assert data == b"ok"
    assert seen == {
        "url": "https://example.com/",
        "proxy": "http://127.0.0.1:8080",
        "headers": {"Authorization": "Bearer x"},
    }


async def test_open_public_sends_headers_and_drops_them_on_cross_host_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    responses = [
        FakeResponse(status=302, headers={"Location": "https://other.example/file"}, url="https://api.example.com/x"),
        FakeResponse(status=200, chunks=[b"ok"], url="https://other.example/file"),
    ]

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def get(self, url: str, **kwargs: Any) -> FakeResponse:
            calls.append({"url": url, "headers": kwargs.get("headers")})
            return responses.pop(0)

        async def close(self) -> None:
            return None

    async def fake_resolve(url: str) -> tuple[str, list[dict[str, Any]]]:
        return url, [{"host": "93.184.216.34", "family": socket.AF_INET}]

    monkeypatch.setattr(http, "resolve_public", fake_resolve)
    monkeypatch.setattr(http.aiohttp, "ClientSession", FakeSession)
    async with http.open_public("https://api.example.com/x", headers={"Authorization": "Bearer s"}) as response:
        assert response.url.human_repr() == "https://other.example/file"
    assert calls == [
        {"url": "https://api.example.com/x", "headers": {"Authorization": "Bearer s"}},
        {"url": "https://other.example/file", "headers": None},
    ]


async def test_open_public_keeps_headers_on_same_host_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    responses = [
        FakeResponse(status=301, headers={"Location": "/final"}, url="https://api.example.com/x"),
        FakeResponse(status=200, chunks=[b"ok"], url="https://api.example.com/final"),
    ]

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def get(self, url: str, **kwargs: Any) -> FakeResponse:
            calls.append({"url": url, "headers": kwargs.get("headers")})
            return responses.pop(0)

        async def close(self) -> None:
            return None

    async def fake_resolve(url: str) -> tuple[str, list[dict[str, Any]]]:
        return url, [{"host": "93.184.216.34", "family": socket.AF_INET}]

    monkeypatch.setattr(http, "resolve_public", fake_resolve)
    monkeypatch.setattr(http.aiohttp, "ClientSession", FakeSession)
    async with http.open_public("https://api.example.com/x", headers={"Authorization": "Bearer s"}):
        pass
    assert calls == [
        {"url": "https://api.example.com/x", "headers": {"Authorization": "Bearer s"}},
        {"url": "https://api.example.com/final", "headers": {"Authorization": "Bearer s"}},
    ]


@pytest.mark.parametrize(
    "proxy",
    [
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
        "http://proxy.local",
        "http://proxy.local:8080?x=1",
        "http://proxy local:8080",
        "not a url",
    ],
)
async def test_open_public_rejects_invalid_proxy(proxy: str) -> None:
    with pytest.raises(FetchError):
        async with http.open_public("https://example.com/", proxy=proxy):
            pass
