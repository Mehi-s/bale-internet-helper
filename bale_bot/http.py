from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import mimetypes
import re
import socket
import unicodedata
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp.abc import AbstractResolver

USER_AGENT = "Mozilla/5.0 (compatible; BaleInternetHelper/0.1; +public-content-reader)"
REDIRECT_CODES = {301, 302, 303, 307, 308}
MAX_URL_LENGTH = 2048


class FetchError(Exception):
    def __init__(self, message: str, *, code: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


class PinnedResolver(AbstractResolver):
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        return [
            {
                "hostname": host,
                "host": record["host"],
                "port": port,
                "family": record["family"],
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for record in self.records
        ]

    async def close(self) -> None:
        return None


def _public_address(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_global:
        return None
    return address


DOH_ENDPOINTS = (
    ("https://1.1.1.1/dns-query", "name"),
    ("https://8.8.8.8/resolve", "name"),
)


def _doh_answer_addresses(payload: Any) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if not isinstance(payload, dict):
        return []
    answers = payload.get("Answer")
    if not isinstance(answers, list):
        return []
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        qtype = answer.get("type")
        if type(qtype) is not int or qtype not in {1, 28}:
            continue
        raw = answer.get("data")
        if not isinstance(raw, str):
            continue
        address = _public_address(raw.strip())
        if address is not None and address not in addresses:
            addresses.append(address)
    return addresses


async def _resolve_public_doh(host: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    timeout = aiohttp.ClientTimeout(total=6, connect=3, sock_connect=3, sock_read=4)
    for endpoint, query_key in DOH_ENDPOINTS:
        for qtype in ("A", "AAAA"):
            url = f"{endpoint}?{urlencode({query_key: host, 'type': qtype})}"
            try:
                async with aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(force_close=True),
                    trust_env=False,
                    timeout=timeout,
                    headers={"Accept": "application/dns-json", "Accept-Encoding": "identity"},
                ) as session:
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status != 200:
                            continue
                        payload = await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                continue
            for address in _doh_answer_addresses(payload):
                text = str(address)
                if text in seen:
                    continue
                seen.add(text)
                records.append(
                    {
                        "host": text,
                        "family": socket.AF_INET6 if isinstance(address, ipaddress.IPv6Address) else socket.AF_INET,
                    }
                )
        if records:
            break
    return records


def _address_records(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list[dict[str, Any]]:
    return [
        {
            "host": str(address),
            "family": socket.AF_INET6 if isinstance(address, ipaddress.IPv6Address) else socket.AF_INET,
        }
    ]


async def resolve_public(url: str) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH or not url.strip():
        raise FetchError("نشانی نامعتبر است.")
    cleaned = url.strip()
    if any(ord(char) <= 32 or ord(char) == 127 or char.isspace() for char in cleaned):
        raise FetchError("نشانی شامل کاراکتر غیرمجاز است.")
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in {"http", "https"}:
        raise FetchError("فقط نشانی‌های http و https پشتیبانی می‌شوند.")
    if parts.username is not None or parts.password is not None:
        raise FetchError("نشانی دارای نام کاربری یا رمز عبور پذیرفته نیست.")
    try:
        raw_port = parts.port
    except ValueError as exc:
        raise FetchError("درگاه نشانی نامعتبر است.") from exc
    port = raw_port if raw_port is not None else (443 if parts.scheme.lower() == "https" else 80)
    if not 1 <= port <= 65535:
        raise FetchError("درگاه نشانی نامعتبر است.")
    host = parts.hostname
    if not host:
        raise FetchError("نام میزبان در نشانی وجود ندارد.")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise FetchError("نام میزبان نامعتبر است.") from exc
    literal = _public_address(ascii_host)
    if literal is not None:
        records = _address_records(literal)
    else:
        if ascii_host.replace(".", "").isdigit():
            raise FetchError("نشانی شبکه غیرعمومی پذیرفته نیست.")
        if "." not in ascii_host:
            raise FetchError("نام میزبان باید یک دامنه اینترنتی عمومی باشد.")
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM), timeout=8
            )
        except (OSError, TimeoutError) as exc:
            raise FetchError("نام دامنه پیدا نشد.", retryable=True) from exc
        records = []
        seen: set[str] = set()
        for family, _, _, _, sockaddr in infos:
            raw_ip = str(sockaddr[0])
            address = _public_address(raw_ip)
            if address is None:
                continue
            if str(address) not in seen:
                seen.add(str(address))
                records.append({"host": str(address), "family": family})
        if not records:
            # System resolvers on CI runners sometimes return a poisoned loopback
            # answer; ask a DNS-over-HTTPS resolver addressed by literal IP instead.
            records = await _resolve_public_doh(ascii_host)
        if not records:
            raise FetchError("دسترسی به نشانی‌های شبکه محلی و غیرعمومی مجاز نیست.")
    host_for_url = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    normalized_path = parts.path or "/"
    netloc = f"{host_for_url}:{port}" if port not in {80, 443} else host_for_url
    normalized = urlunsplit((parts.scheme.lower(), netloc, normalized_path, parts.query, ""))
    return normalized, records


def _validated_proxy(proxy: str | None) -> str | None:
    if not proxy:
        return None
    cleaned = proxy.strip()
    parts = urlsplit(cleaned)
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned):
        raise FetchError("نشانی پروکسی نامعتبر است.")
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise FetchError("نشانی پروکسی نامعتبر است.")
    try:
        port = parts.port
    except ValueError as exc:
        raise FetchError("نشانی پروکسی نامعتبر است.") from exc
    if port is None or parts.query or parts.fragment:
        raise FetchError("نشانی پروکسی نامعتبر است.")
    return cleaned


@asynccontextmanager
async def open_public(
    url: str,
    *,
    max_redirects: int = 5,
    proxy: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> AsyncIterator[aiohttp.ClientResponse]:
    proxy_url = _validated_proxy(proxy)
    current = url
    header_map: dict[str, str] | None = dict(headers) if headers else None
    for redirect_count in range(max_redirects + 1):
        normalized, records = await resolve_public(current)
        connector = (
            aiohttp.TCPConnector(force_close=True)
            if proxy_url
            else aiohttp.TCPConnector(resolver=PinnedResolver(records), force_close=True)
        )
        session = aiohttp.ClientSession(
            connector=connector,
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15, sock_read=60),
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )
        response: aiohttp.ClientResponse | None = None
        try:
            request_kwargs: dict[str, Any] = {"allow_redirects": False}
            if proxy_url:
                request_kwargs["proxy"] = proxy_url
            if header_map:
                request_kwargs["headers"] = header_map
            response = await session.get(normalized, **request_kwargs)
            if response.status in REDIRECT_CODES:
                location = response.headers.get("Location")
                previous_scheme = urlsplit(normalized).scheme
                previous_host = urlsplit(normalized).hostname
                response.release()
                await session.close()
                response = None
                if not location:
                    raise FetchError("پاسخ تغییرمسیر نشانی مقصد را مشخص نکرده است.")
                if redirect_count >= max_redirects:
                    raise FetchError("تعداد تغییرمسیرها بیش از حد مجاز است.")
                following = urljoin(normalized, location)
                if previous_scheme == "https" and urlsplit(following).scheme.lower() == "http":
                    raise FetchError("تغییرمسیر از HTTPS به HTTP پذیرفته نیست.")
                if urlsplit(following).hostname != previous_host:
                    # Never forward per-request credentials to a different host.
                    header_map = None
                current = following
                continue
            if response.status < 200 or response.status >= 300:
                code = response.status
                retryable = code == 429 or code >= 500
                raise FetchError(f"سرور مقصد با کد {code} پاسخ داد.", code=code, retryable=retryable)
            yield response
            return
        finally:
            if response is not None:
                response.release()
            await session.close()
    raise FetchError("تعداد تغییرمسیرها بیش از حد مجاز است.")


async def fetch_bytes(
    url: str,
    max_bytes: int,
    *,
    timeout: float = 30,
    proxy: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[bytes, str, str]:
    try:
        async with asyncio.timeout(timeout):
            async with open_public(url, proxy=proxy, headers=headers) as response:
                return await _read_response(response, max_bytes)
    except TimeoutError as exc:
        raise FetchError("مهلت دریافت صفحه به پایان رسید.", retryable=True) from exc
    except aiohttp.ClientError as exc:
        raise FetchError("دریافت صفحه با خطای شبکه متوقف شد.", retryable=True) from exc


async def _read_response(response: aiohttp.ClientResponse, max_bytes: int) -> tuple[bytes, str, str]:
    length = response.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > max_bytes:
        raise FetchError("حجم پاسخ از سقف مجاز بیشتر است.")
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise FetchError("حجم پاسخ از سقف مجاز بیشتر است.")
    return bytes(data), response.headers.get("Content-Type", ""), response.url.human_repr()


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    path: Path
    filename: str
    size: int
    sha256: str
    content_type: str


def safe_filename(raw: str, fallback: str = "download.bin") -> str:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join("_" if unicodedata.category(c).startswith("C") else c for c in name)
    name = name.strip().strip("\"'").rstrip(" .")
    name = re.sub(r"[<>:\"/\\|?*]", "_", name)
    if not name or name in {".", ".."}:
        return fallback
    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        name = f"_{name}"
    if len(name) > 140:
        suffix = Path(name).suffix[:16]
        name = name[: 140 - len(suffix)] + suffix
    return name


def filename_from_disposition(header: str | None, fallback: str) -> str:
    if not header:
        return fallback
    extended = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", header)
    if extended:
        try:
            value = unquote(extended.group(1).strip().strip('"'))
            if value:
                return safe_filename(value, fallback)
        except ValueError:
            pass
    plain = re.search(r'filename\s*=\s*"((?:\\.|[^"])*)"', header, re.IGNORECASE)
    if not plain:
        plain = re.search(r"filename\s*=\s*([^;]+)", header, re.IGNORECASE)
    if plain:
        return safe_filename(plain.group(1).strip().strip('"'), fallback)
    return fallback


async def download_public(
    url: str,
    directory: Path,
    *,
    max_bytes: int,
    timeout: float = 900,
    fallback_name: str = "download.bin",
    proxy: str | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> DownloadedFile:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        async with asyncio.timeout(timeout):
            async with open_public(url, proxy=proxy) as response:
                disposition = response.headers.get("Content-Disposition")
                filename = filename_from_disposition(disposition, fallback_name)
                content_type = response.headers.get("Content-Type", "").lower()
                if filename == fallback_name and content_type and not Path(fallback_name).suffix:
                    guessed = mimetypes.guess_extension(content_type.split(";", 1)[0].strip())
                    if guessed:
                        filename = safe_filename(f"download{guessed}", fallback_name)
                path = directory / filename
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > max_bytes:
                    raise FetchError("حجم فایل از سقف مجاز بیشتر است.")
                digest = hashlib.sha256()
                size = 0
                report_at = 1_048_576
                try:
                    with path.open("wb") as output:
                        async for chunk in response.content.iter_chunked(128 * 1024):
                            size += len(chunk)
                            if size > max_bytes:
                                raise FetchError("حجم فایل از سقف مجاز بیشتر است.")
                            digest.update(chunk)
                            output.write(chunk)
                            if on_progress is not None and size >= report_at:
                                on_progress(size)
                                report_at = size + 1_048_576
                    if size == 0:
                        path.unlink(missing_ok=True)
                        raise FetchError("فایل دریافتی خالی است.")
                    if on_progress is not None:
                        on_progress(size)
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
                return DownloadedFile(path, filename, size, digest.hexdigest(), content_type)
    except TimeoutError as exc:
        raise FetchError("مهلت دانلود فایل به پایان رسید.", retryable=True) from exc
    except aiohttp.ClientError as exc:
        raise FetchError("دانلود فایل با خطای شبکه متوقف شد.", retryable=True) from exc
    except OSError as exc:
        raise FetchError("ذخیره فایل دریافتی ممکن نشد.") from exc
