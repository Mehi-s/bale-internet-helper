from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

from ..http import DownloadedFile, FetchError, download_public, fetch_bytes, safe_filename

API_ROOT = "https://api.github.com"
WEB_ROOT = "https://github.com"
MAX_API_BYTES = 4_000_000
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_GITHUB_HOSTS = {"github.com", "www.github.com", "m.github.com"}

_INVALID_REF_MESSAGE = "نشانی یا نام مخزن گیت‌هاب نامعتبر است."


class GitHubError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class RepoRef:
    full_name: str
    view: str = "repo"
    tag: str | None = None


@dataclass(frozen=True, slots=True)
class Repo:
    full_name: str
    description: str
    html_url: str
    default_branch: str
    stars: int
    forks: int
    language: str
    updated_at: str
    pushed_at: str = ""
    license_name: str = ""
    archived: bool = False
    fork: bool = False
    open_issues: int = 0
    size_kb: int = 0
    topics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    size: int
    download_url: str
    content_type: str = ""


@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    title: str
    html_url: str
    published_at: str
    prerelease: bool
    body: str
    assets: tuple[ReleaseAsset, ...]


@dataclass(frozen=True, slots=True)
class RepoSearchPage:
    query: str
    page: int
    total_count: int
    items: tuple[Repo, ...]
    has_next: bool


def split_full_name(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str) or value.count("/") != 1:
        return None
    owner, repo = value.split("/", 1)
    if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(repo) or repo in {".", ".."}:
        return None
    return owner, repo


def parse_repo_ref(raw: str) -> RepoRef:
    text = str(raw or "").strip().strip("<>").strip()
    if not text or len(text) > 500 or any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise GitHubError(_INVALID_REF_MESSAGE)
    lowered = text.lower()
    view = "repo"
    tag: str | None = None
    if "://" in text or lowered.startswith(tuple(f"{host}/" for host in _GITHUB_HOSTS)):
        candidate = text if "://" in text else f"https://{text}"
        try:
            parts = urlsplit(candidate)
        except ValueError as exc:
            raise GitHubError(_INVALID_REF_MESSAGE) from exc
        if parts.scheme.lower() not in {"http", "https"} or parts.username is not None or parts.password is not None:
            raise GitHubError(_INVALID_REF_MESSAGE)
        host = (parts.hostname or "").lower()
        if host not in _GITHUB_HOSTS:
            raise GitHubError("فقط نشانی‌های github.com پشتیبانی می‌شوند.")
        segments = [segment for segment in parts.path.split("/") if segment]
        if len(segments) < 2:
            raise GitHubError("نشانی مخزن گیت‌هاب باید به شکل https://github.com/owner/repo باشد.")
        owner, repo = unquote(segments[0]), unquote(segments[1])
        rest = [unquote(segment) for segment in segments[2:]]
        if rest and rest[0] == "releases":
            if len(rest) >= 3 and rest[1] == "tag":
                tag = "/".join(rest[2:])
                view = "tag"
            else:
                view = "releases"
    else:
        pieces = text.strip("/").split("/")
        if len(pieces) != 2:
            raise GitHubError("نام مخزن باید به شکل owner/repo باشد.")
        owner, repo = pieces
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if split_full_name(f"{owner}/{repo}") is None:
        raise GitHubError("نام owner یا repo در گیت‌هاب معتبر نیست.")
    if view == "tag":
        if not tag or len(tag) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
            raise GitHubError("نشانی نسخه (tag) در گیت‌هاب نامعتبر است.")
    return RepoRef(full_name=f"{owner}/{repo}", view=view, tag=tag)


def validate_asset_url(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or len(text) > 2048 or any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return ""
    host = (parts.hostname or "").lower()
    if host != "github.com" and not host.endswith(".githubusercontent.com"):
        return ""
    return text


def archive_zip_url(full_name: str, *, ref_type: str, ref: str) -> str:
    if split_full_name(full_name) is None:
        raise GitHubError("نام مخزن گیت‌هاب نامعتبر است.")
    if ref_type not in {"branch", "tag"}:
        raise GitHubError("نوع مرجع گیت‌هاب نامعتبر است.")
    if not isinstance(ref, str) or not ref or len(ref) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in ref):
        raise GitHubError("نام شاخه یا نسخه گیت‌هاب نامعتبر است.")
    kind = "heads" if ref_type == "branch" else "tags"
    return f"{WEB_ROOT}/{full_name}/archive/refs/{kind}/{quote(ref, safe='/')}.zip"


def _str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(0, value)


def _require_full_name(full_name: object) -> tuple[str, str]:
    parts = split_full_name(full_name)
    if parts is None:
        raise GitHubError("نام مخزن گیت‌هاب نامعتبر است.")
    return parts


def _parse_repo(payload: object) -> Repo:
    if not isinstance(payload, dict):
        raise GitHubError("پاسخ نامعتبر از گیت‌هاب دریافت شد.", retryable=True)
    full_name = payload.get("full_name")
    if split_full_name(full_name) is None:
        raise GitHubError("اطلاعات مخزن از گیت‌هاب قابل خواندن نبود.", retryable=True)
    assert isinstance(full_name, str)
    html_url = _str(payload.get("html_url")).strip()
    if not html_url.lower().startswith("https://github.com/"):
        html_url = f"{WEB_ROOT}/{full_name}"
    license_info = payload.get("license")
    license_name = ""
    if isinstance(license_info, dict):
        license_name = _str(license_info.get("spdx_id")).strip() or _str(license_info.get("name")).strip()
        if license_name.upper() == "NOASSERTION":
            license_name = ""
    raw_topics = payload.get("topics")
    topics = tuple(topic for topic in raw_topics if isinstance(topic, str) and topic.strip()) if isinstance(raw_topics, list) else ()
    default_branch = _str(payload.get("default_branch")).strip() or "main"
    return Repo(
        full_name=full_name,
        description=_str(payload.get("description")).strip(),
        html_url=html_url,
        default_branch=default_branch[:200],
        stars=_int(payload.get("stargazers_count")),
        forks=_int(payload.get("forks_count")),
        language=_str(payload.get("language")).strip(),
        updated_at=_str(payload.get("updated_at")).strip()[:30],
        pushed_at=_str(payload.get("pushed_at")).strip()[:30],
        license_name=license_name[:40],
        archived=payload.get("archived") is True,
        fork=payload.get("fork") is True,
        open_issues=_int(payload.get("open_issues_count")),
        size_kb=_int(payload.get("size")),
        topics=topics[:10],
    )


def _parse_release(payload: object, full_name: str) -> Release | None:
    if not isinstance(payload, dict) or payload.get("draft") is True:
        return None
    tag = _str(payload.get("tag_name")).strip()
    if not tag or len(tag) > 200:
        return None
    html_url = _str(payload.get("html_url")).strip()
    if not html_url.lower().startswith("https://github.com/"):
        html_url = f"{WEB_ROOT}/{full_name}/releases/tag/{quote(tag, safe='/')}"
    assets: list[ReleaseAsset] = []
    raw_assets = payload.get("assets")
    if isinstance(raw_assets, list):
        for item in raw_assets[:50]:
            if not isinstance(item, dict):
                continue
            name = safe_filename(_str(item.get("name")), "")
            url = validate_asset_url(item.get("browser_download_url"))
            if not name or not url:
                continue
            assets.append(
                ReleaseAsset(
                    name=name,
                    size=_int(item.get("size")),
                    download_url=url,
                    content_type=_str(item.get("content_type"))[:100],
                )
            )
    title = _str(payload.get("name")).strip()[:200] or tag
    return Release(
        tag=tag,
        title=title,
        html_url=html_url,
        published_at=_str(payload.get("published_at")).strip()[:30],
        prerelease=payload.get("prerelease") is True,
        body=_str(payload.get("body"))[:4000],
        assets=tuple(assets),
    )


class GitHubService:
    def __init__(self, *, token: str | None = None, proxy: str | None = None, timeout: float = 25.0) -> None:
        self.token = (token or "").strip() or None
        self.proxy = proxy or None
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _get_json(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        not_found: str = "مخزن پیدا نشد یا عمومی نیست.",
    ) -> Any:
        url = f"{API_ROOT}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        try:
            data, _, _ = await fetch_bytes(
                url, MAX_API_BYTES, timeout=self.timeout, proxy=self.proxy, headers=self._headers()
            )
        except FetchError as exc:
            raise self._map_error(exc, not_found=not_found) from exc
        try:
            return json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            raise GitHubError("پاسخ نامعتبر از سرور گیت‌هاب دریافت شد.", retryable=True) from exc

    @staticmethod
    def _map_error(exc: FetchError, *, not_found: str) -> GitHubError:
        if exc.code == 404:
            return GitHubError(not_found)
        if exc.code in {403, 429}:
            return GitHubError("محدودیت یا ممنوعیت درخواست از گیت‌هاب؛ کمی بعد دوباره تلاش کنید.")
        return GitHubError(f"ارتباط با گیت‌هاب ناموفق بود: {exc.message}", retryable=exc.retryable)

    async def search_repositories(self, query: str, *, page: int = 1, per_page: int = 8) -> RepoSearchPage:
        q = " ".join(str(query or "").split())
        if not q or len(q) > 300:
            raise GitHubError("عبارت جستجو نامعتبر است.")
        page = max(1, min(int(page), 10))
        per_page = max(1, min(int(per_page), 10))
        payload = await self._get_json(
            "/search/repositories",
            params={"q": q, "sort": "stars", "order": "desc", "per_page": per_page, "page": page},
            not_found="نتیجه‌ای برای این جستجو پیدا نشد.",
        )
        if not isinstance(payload, dict):
            raise GitHubError("پاسخ نامعتبر از سرور گیت‌هاب دریافت شد.", retryable=True)
        items: list[Repo] = []
        raw_items = payload.get("items")
        if isinstance(raw_items, list):
            for entry in raw_items[:per_page]:
                try:
                    items.append(_parse_repo(entry))
                except GitHubError:
                    continue
        total = _int(payload.get("total_count"))
        has_next = bool(items) and page < 10 and page * per_page < min(total, 1000)
        return RepoSearchPage(query=q, page=page, total_count=total, items=tuple(items), has_next=has_next)

    async def get_repo(self, full_name: str) -> Repo:
        owner, repo = _require_full_name(full_name)
        payload = await self._get_json(f"/repos/{owner}/{repo}", not_found="مخزن پیدا نشد یا عمومی نیست.")
        return _parse_repo(payload)

    async def list_releases(self, full_name: str, *, page: int = 1, per_page: int = 6) -> tuple[Release, ...]:
        owner, repo = _require_full_name(full_name)
        page = max(1, min(int(page), 50))
        per_page = max(1, min(int(per_page), 10))
        payload = await self._get_json(
            f"/repos/{owner}/{repo}/releases",
            params={"per_page": per_page, "page": page},
            not_found="مخزن پیدا نشد یا عمومی نیست.",
        )
        if not isinstance(payload, list):
            raise GitHubError("پاسخ نامعتبر از سرور گیت‌هاب دریافت شد.", retryable=True)
        releases: list[Release] = []
        for entry in payload:
            release = _parse_release(entry, full_name)
            if release is not None:
                releases.append(release)
        return tuple(releases)

    async def get_release_by_tag(self, full_name: str, tag: str) -> Release:
        owner, repo = _require_full_name(full_name)
        tag = str(tag or "").strip()
        if not tag or len(tag) > 200:
            raise GitHubError("نسخه انتخاب‌شده معتبر نیست.")
        payload = await self._get_json(
            f"/repos/{owner}/{repo}/releases/tags/{quote(tag, safe='')}",
            not_found="این نسخه در گیت‌هاب پیدا نشد.",
        )
        release = _parse_release(payload, full_name)
        if release is None:
            raise GitHubError("اطلاعات این نسخه قابل خواندن نبود.")
        return release

    async def download_archive(
        self,
        full_name: str,
        *,
        ref_type: str,
        ref: str,
        directory: Path,
        max_bytes: int,
        timeout: float = 900,
        progress: Callable[[int], None] | None = None,
    ) -> DownloadedFile:
        url = archive_zip_url(full_name, ref_type=ref_type, ref=ref)
        _, repo = _require_full_name(full_name)
        safe_ref = re.sub(r"[^0-9A-Za-z._-]+", "-", ref).strip("-")[:60] or "ref"
        fallback = safe_filename(f"{repo}-{safe_ref}.zip", "github-archive.zip")
        return await self._download(
            url, directory, fallback_name=fallback, max_bytes=max_bytes, timeout=timeout, progress=progress
        )

    async def download_asset(
        self,
        url: str,
        directory: Path,
        *,
        filename: str,
        max_bytes: int,
        timeout: float = 900,
        progress: Callable[[int], None] | None = None,
    ) -> DownloadedFile:
        safe_url_value = validate_asset_url(url)
        if not safe_url_value:
            raise GitHubError("نشانی دانلود فایل انتشار معتبر نیست.")
        fallback = safe_filename(str(filename or ""), "release-asset.bin")
        return await self._download(
            safe_url_value,
            directory,
            fallback_name=fallback,
            max_bytes=max_bytes,
            timeout=timeout,
            progress=progress,
        )

    async def _download(
        self,
        url: str,
        directory: Path,
        *,
        fallback_name: str,
        max_bytes: int,
        timeout: float,
        progress: Callable[[int], None] | None,
    ) -> DownloadedFile:
        try:
            return await download_public(
                url,
                directory,
                max_bytes=max_bytes,
                timeout=timeout,
                fallback_name=fallback_name,
                on_progress=progress,
            )
        except FetchError as exc:
            if exc.code == 404:
                raise GitHubError("فایل مورد نظر در گیت‌هاب پیدا نشد یا حذف شده است.") from exc
            raise GitHubError(exc.message, retryable=exc.retryable) from exc
