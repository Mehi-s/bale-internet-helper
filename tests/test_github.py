from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from bale_bot.http import DownloadedFile, FetchError
from bale_bot.services import github as github_module
from bale_bot.services.github import (
    GitHubError,
    GitHubService,
    RepoRef,
    archive_zip_url,
    parse_repo_ref,
    split_full_name,
    validate_asset_url,
)


def repo_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "full_name": "owner/repo",
        "description": "A useful tool",
        "html_url": "https://github.com/owner/repo",
        "default_branch": "main",
        "stargazers_count": 123,
        "forks_count": 4,
        "language": "Python",
        "updated_at": "2025-01-02T03:04:05Z",
        "pushed_at": "2025-01-01T00:00:00Z",
        "license": {"spdx_id": "MIT", "name": "MIT License"},
        "archived": False,
        "fork": False,
        "open_issues_count": 5,
        "size": 2048,
        "topics": ["cli", "tool", 7, ""],
    }
    payload.update(overrides)
    return payload


def release_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tag_name": "v1.0.0",
        "name": "Version 1.0",
        "html_url": "https://github.com/owner/repo/releases/tag/v1.0.0",
        "published_at": "2025-02-03T04:05:06Z",
        "prerelease": False,
        "draft": False,
        "body": "Notes",
        "assets": [
            {
                "name": "tool.tar.gz",
                "size": 1000,
                "browser_download_url": "https://github.com/owner/repo/releases/download/v1.0.0/tool.tar.gz",
                "content_type": "application/gzip",
            },
            {
                "name": "evil.exe",
                "size": 10,
                "browser_download_url": "http://evil.example/evil.exe",
            },
        ],
    }
    payload.update(overrides)
    return payload


def test_split_full_name() -> None:
    assert split_full_name("owner/repo") == ("owner", "repo")
    assert split_full_name("a/b.c-d_e") == ("a", "b.c-d_e")
    for bad in ("", "owner", "owner/", "/repo", "a/b/c", "owner/..", "owner/.", "-bad/repo", "owner/repo repo", None, 5):
        assert split_full_name(bad) is None, bad


def test_parse_repo_ref_accepts_names_and_urls() -> None:
    assert parse_repo_ref("owner/repo") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("  owner/repo.git  ") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("https://github.com/owner/repo") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("http://www.github.com/owner/repo/") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("github.com/owner/repo") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("m.github.com/owner/repo?tab=readme") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("https://github.com/owner/repo/releases") == RepoRef("owner/repo", "releases", None)
    assert parse_repo_ref("https://github.com/owner/repo/releases/") == RepoRef("owner/repo", "releases", None)
    assert parse_repo_ref("https://github.com/owner/repo/releases/tag/") == RepoRef("owner/repo", "releases", None)
    assert parse_repo_ref("https://github.com/owner/repo/releases/tag/v1.2.3") == RepoRef(
        "owner/repo", "tag", "v1.2.3"
    )
    assert parse_repo_ref("github.com/owner/repo/releases/tag/release%2F1.0") == RepoRef(
        "owner/repo", "tag", "release/1.0"
    )
    assert parse_repo_ref("https://github.com/owner/repo/releases/tag/v1/extra") == RepoRef(
        "owner/repo", "tag", "v1/extra"
    )
    assert parse_repo_ref("<https://github.com/owner/repo>") == RepoRef("owner/repo", "repo", None)
    assert parse_repo_ref("https://github.com/owner/repo/tree/main") == RepoRef("owner/repo", "repo", None)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "نامعتبر"),
        ("   ", "نامعتبر"),
        ("owner", "owner/repo"),
        ("a/b/c", "owner/repo"),
        ("https://gitlab.com/owner/repo", "فقط نشانی‌های github.com"),
        ("https://github.com/owner", "https://github.com/owner/repo"),
        ("https://github.com/", "https://github.com/owner/repo"),
        ("https://user@github.com/owner/repo", "نامعتبر"),
        ("ftp://github.com/owner/repo", "نامعتبر"),
        ("https://github.com/owner/bad repo", "نامعتبر"),
        ("-owner/repo", "معتبر نیست"),
        ("owner/..", "معتبر نیست"),
        ("https://github.com/owner/repo/releases/tag/%00", "نامعتبر"),
        ("a" * 501, "نامعتبر"),
    ],
)
def test_parse_repo_ref_rejects_invalid(raw: str, message: str) -> None:
    with pytest.raises(GitHubError) as exc:
        parse_repo_ref(raw)
    assert message in exc.value.message
    assert exc.value.retryable is False


def test_parse_repo_ref_rejects_too_long_tag() -> None:
    with pytest.raises(GitHubError):
        parse_repo_ref("https://github.com/owner/repo/releases/tag/" + "t" * 201)


def test_validate_asset_url() -> None:
    good = "https://github.com/owner/repo/releases/download/v1/tool.tar.gz"
    assert validate_asset_url(f"  {good}  ") == good
    assert validate_asset_url("https://objects.githubusercontent.com/github-production-release-asset/1") == (
        "https://objects.githubusercontent.com/github-production-release-asset/1"
    )
    for bad in (
        None,
        5,
        "",
        "http://github.com/owner/repo/releases/download/v1/tool.tar.gz",
        "https://user:pass@github.com/owner/repo/releases/download/v1/tool.tar.gz",
        "https://evil.example/tool.tar.gz",
        "https://githubusercontent.com.evil.example/tool.tar.gz",
        "https://notgithubusercontent.com/tool.tar.gz",
        "https://github.com/" + "a" * 2040,
        "https://github.com/tool with space",
    ):
        assert validate_asset_url(bad) == "", bad


def test_archive_zip_url() -> None:
    assert archive_zip_url("owner/repo", ref_type="branch", ref="main") == (
        "https://github.com/owner/repo/archive/refs/heads/main.zip"
    )
    assert archive_zip_url("owner/repo", ref_type="tag", ref="v1.0") == (
        "https://github.com/owner/repo/archive/refs/tags/v1.0.zip"
    )
    assert archive_zip_url("owner/repo", ref_type="tag", ref="release/1.0") == (
        "https://github.com/owner/repo/archive/refs/tags/release/1.0.zip"
    )
    assert archive_zip_url("owner/repo", ref_type="branch", ref="feature x") == (
        "https://github.com/owner/repo/archive/refs/heads/feature%20x.zip"
    )
    with pytest.raises(GitHubError):
        archive_zip_url("bad name/repo", ref_type="branch", ref="main")
    with pytest.raises(GitHubError):
        archive_zip_url("owner/repo", ref_type="commit", ref="abc")
    for bad_ref in ("", "a" * 201, "bad\nref", "\x00"):
        with pytest.raises(GitHubError):
            archive_zip_url("owner/repo", ref_type="branch", ref=bad_ref)


class FakeFetch:
    def __init__(self) -> None:
        self.responses: list[Any] = []
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        url: str,
        max_bytes: int,
        *,
        timeout: float = 30,
        proxy: str | None = None,
        headers: Any = None,
    ) -> tuple[bytes, str, str]:
        self.calls.append(
            {"url": url, "max_bytes": max_bytes, "timeout": timeout, "proxy": proxy, "headers": headers}
        )
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, bytes):
            return item, "application/json", url
        return json.dumps(item).encode("utf-8"), "application/json", url


@pytest.fixture
def fake_fetch(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
    fetch = FakeFetch()
    monkeypatch.setattr(github_module, "fetch_bytes", fetch)
    return fetch


def test_service_headers_include_token_only_when_set() -> None:
    assert GitHubService()._headers() == {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    headers = GitHubService(token="  ghp_secret  ", proxy="http://proxy.local:8080")._headers()
    assert headers["Authorization"] == "Bearer ghp_secret"
    service = GitHubService(token="tok", proxy="http://proxy.local:8080", timeout=7.0)
    assert service.token == "tok"
    assert service.proxy == "http://proxy.local:8080"
    assert service.timeout == 7.0


async def test_search_repositories_parses_and_sends_params(fake_fetch: FakeFetch) -> None:
    fake_fetch.responses.append(
        {
            "total_count": 250,
            "items": [
                repo_payload(),
                repo_payload(full_name="bad name/repo"),
                "junk",
                repo_payload(full_name="other/project", description=None, language=None, stargazers_count="9"),
            ],
        }
    )
    service = GitHubService(token="tok", proxy="http://proxy.local:8080", timeout=7.0)
    page = await service.search_repositories("  yt   dlp  ", page=2, per_page=50)
    call = fake_fetch.calls[0]
    parts = urlsplit(call["url"])
    assert parts.scheme == "https" and parts.netloc == "api.github.com"
    assert parts.path == "/search/repositories"
    assert parse_qs(parts.query) == {
        "q": ["yt dlp"],
        "sort": ["stars"],
        "order": ["desc"],
        "per_page": ["10"],
        "page": ["2"],
    }
    assert call["max_bytes"] == 4_000_000
    assert call["timeout"] == 7.0
    assert call["proxy"] == "http://proxy.local:8080"
    assert call["headers"]["Authorization"] == "Bearer tok"
    assert page.query == "yt dlp"
    assert page.page == 2
    assert page.total_count == 250
    assert page.has_next is True
    assert [repo.full_name for repo in page.items] == ["owner/repo", "other/project"]
    first = page.items[0]
    assert first.description == "A useful tool"
    assert first.stars == 123
    assert first.forks == 4
    assert first.language == "Python"
    assert first.license_name == "MIT"
    assert first.size_kb == 2048
    assert first.topics == ("cli", "tool")
    second = page.items[1]
    assert second.description == ""
    assert second.language == ""
    assert second.stars == 0
    assert second.default_branch == "main"


async def test_search_repositories_clamps_page_and_has_next(fake_fetch: FakeFetch) -> None:
    fake_fetch.responses.append({"total_count": 5, "items": [repo_payload()]})
    service = GitHubService()
    page = await service.search_repositories("q", page=99, per_page=1)
    query = parse_qs(urlsplit(fake_fetch.calls[0]["url"]).query)
    assert query["page"] == ["10"]
    assert query["per_page"] == ["1"]
    assert page.page == 10
    assert page.has_next is False

    fake_fetch.responses.append({"total_count": 5000, "items": [repo_payload()]})
    page = await service.search_repositories("q", page=10, per_page=10)
    assert page.has_next is False
    fake_fetch.responses.append({"total_count": 5000, "items": [repo_payload()]})
    page = await service.search_repositories("q", page=9, per_page=10)
    assert page.has_next is True

    fake_fetch.responses.append({"total_count": 10, "items": []})
    page = await service.search_repositories("q")
    assert page.items == ()
    assert page.has_next is False


async def test_search_repositories_validation_and_errors(fake_fetch: FakeFetch) -> None:
    service = GitHubService()
    for bad in ("", "   ", "q" * 301):
        with pytest.raises(GitHubError) as exc:
            await service.search_repositories(bad)
        assert "عبارت جستجو نامعتبر است" in exc.value.message
    assert fake_fetch.calls == []

    fake_fetch.responses.extend(
        [
            FetchError("not found", code=404),
            FetchError("limited", code=403),
            FetchError("slow down", code=429),
            FetchError("network", retryable=True),
            FetchError("bad", code=400),
            b"not json",
            [],
        ]
    )
    with pytest.raises(GitHubError) as exc:
        await service.search_repositories("q")
    assert "نتیجه‌ای برای این جستجو پیدا نشد" in exc.value.message
    assert exc.value.retryable is False
    for _ in (403, 429):
        with pytest.raises(GitHubError) as exc:
            await service.search_repositories("q")
        assert "محدودیت یا ممنوعیت" in exc.value.message
        assert exc.value.retryable is False
    with pytest.raises(GitHubError) as exc:
        await service.search_repositories("q")
    assert "ارتباط با گیت‌هاب ناموفق بود: network" in exc.value.message
    assert exc.value.retryable is True
    with pytest.raises(GitHubError) as exc:
        await service.search_repositories("q")
    assert exc.value.retryable is False
    with pytest.raises(GitHubError) as exc:
        await service.search_repositories("q")
    assert "پاسخ نامعتبر" in exc.value.message
    assert exc.value.retryable is True
    with pytest.raises(GitHubError) as exc:
        await service.search_repositories("q")
    assert exc.value.retryable is True
    assert "Authorization" not in fake_fetch.calls[0]["headers"]


async def test_get_repo_parses_fields_and_defaults(fake_fetch: FakeFetch) -> None:
    fake_fetch.responses.append(
        repo_payload(
            html_url="https://evil.example/owner/repo",
            license={"spdx_id": "NOASSERTION", "name": "Other"},
            topics="not-a-list",
            archived=True,
            fork=True,
            default_branch="",
            updated_at="2025-01-02T03:04:05Z-extra-long-suffix-here",
            description=123,
            size=-5,
            open_issues_count=True,
        )
    )
    service = GitHubService()
    repo = await service.get_repo("owner/repo")
    assert fake_fetch.calls[0]["url"] == "https://api.github.com/repos/owner/repo"
    assert repo.html_url == "https://github.com/owner/repo"
    assert repo.license_name == ""
    assert repo.topics == ()
    assert repo.archived is True
    assert repo.fork is True
    assert repo.default_branch == "main"
    assert len(repo.updated_at) <= 30
    assert repo.description == ""
    assert repo.size_kb == 0
    assert repo.open_issues == 0

    fake_fetch.responses.append(repo_payload(license={"spdx_id": "NOASSERTION"}, fork=False))
    repo = await service.get_repo("owner/repo")
    assert repo.license_name == ""

    fake_fetch.responses.append(repo_payload(license="MIT"))
    assert (await service.get_repo("owner/repo")).license_name == ""

    with pytest.raises(GitHubError) as exc:
        await service.get_repo("bad name/repo")
    assert "نامعتبر" in exc.value.message

    fake_fetch.responses.append({"message": "Not Found"})
    with pytest.raises(GitHubError) as exc:
        await service.get_repo("owner/repo")
    assert "قابل خواندن نبود" in exc.value.message
    assert exc.value.retryable is True


async def test_list_releases_filters_and_parses(fake_fetch: FakeFetch) -> None:
    many_assets = [
        {"name": f"file-{i}.bin", "size": i, "browser_download_url": f"https://github.com/o/r/releases/download/v1/file-{i}.bin"}
        for i in range(60)
    ]
    fake_fetch.responses.append(
        [
            release_payload(assets=many_assets),
            release_payload(tag_name="", name="No tag"),
            release_payload(tag_name="v2", draft=True),
            release_payload(
                tag_name="v3",
                name="",
                html_url="https://evil.example/x",
                prerelease=True,
                body="b" * 5000,
                published_at="2025-02-03T04:05:06Z-long",
                assets="junk",
            ),
            "junk",
        ]
    )
    release = await (GitHubService().list_releases("owner/repo", page=2, per_page=20))
    parts = urlsplit(fake_fetch.calls[0]["url"])
    assert parts.path == "/repos/owner/repo/releases"
    assert parse_qs(parts.query) == {"per_page": ["10"], "page": ["2"]}
    assert len(release) == 2
    first, second = release
    assert first.tag == "v1.0.0"
    assert first.title == "Version 1.0"
    assert first.published_at == "2025-02-03T04:05:06Z"
    assert first.prerelease is False
    assert first.body == "Notes"
    assert len(first.assets) == 50
    assert first.assets[0].name == "file-0.bin"
    assert first.assets[0].size == 0
    assert first.assets[0].download_url.startswith("https://github.com/")
    assert second.tag == "v3"
    assert second.title == "v3"
    assert second.html_url == "https://github.com/owner/repo/releases/tag/v3"
    assert second.prerelease is True
    assert len(second.body) == 4000
    assert second.assets == ()

    fake_fetch.responses.append({"message": "bad"})
    with pytest.raises(GitHubError) as exc:
        await GitHubService().list_releases("owner/repo")
    assert exc.value.retryable is True


async def test_list_releases_asset_validation(fake_fetch: FakeFetch) -> None:
    fake_fetch.responses.append(
        [
            release_payload(
                assets=[
                    {"name": "../../evil name.bin", "size": 5, "browser_download_url": "https://github.com/o/r/releases/download/v1/a.bin"},
                    {"name": "", "size": 5, "browser_download_url": "https://github.com/o/r/releases/download/v1/b.bin"},
                    {"name": "x.bin", "size": True, "browser_download_url": "https://objects.githubusercontent.com/x"},
                    {"name": "y.bin", "size": 10, "browser_download_url": "javascript:alert(1)"},
                    "junk",
                ]
            )
        ]
    )
    release = (await GitHubService().list_releases("owner/repo"))[0]
    assert [asset.name for asset in release.assets] == ["evil name.bin", "x.bin"]
    assert release.assets[0].size == 5
    assert release.assets[1].size == 0


async def test_get_release_by_tag_encodes_tag_and_errors(fake_fetch: FakeFetch) -> None:
    fake_fetch.responses.append(release_payload(tag_name="release/1.0"))
    release = await GitHubService().get_release_by_tag("owner/repo", " release/1.0 ")
    assert fake_fetch.calls[0]["url"] == "https://api.github.com/repos/owner/repo/releases/tags/release%2F1.0"
    assert release.tag == "release/1.0"

    for bad in ("", "   ", "t" * 201):
        with pytest.raises(GitHubError) as exc:
            await GitHubService().get_release_by_tag("owner/repo", bad)
        assert "معتبر نیست" in exc.value.message
    with pytest.raises(GitHubError) as exc:
        await GitHubService().get_release_by_tag("bad name/repo", "v1")
    assert "نامعتبر" in exc.value.message

    fake_fetch.responses.append({"tag_name": "v1", "draft": True})
    with pytest.raises(GitHubError) as exc:
        await GitHubService().get_release_by_tag("owner/repo", "v1")
    assert "قابل خواندن نبود" in exc.value.message

    fake_fetch.responses.append(FetchError("missing", code=404))
    with pytest.raises(GitHubError) as exc:
        await GitHubService().get_release_by_tag("owner/repo", "v1")
    assert "این نسخه در گیت‌هاب پیدا نشد" in exc.value.message


class FakeDownloader:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None

    async def __call__(
        self,
        url: str,
        directory: Path,
        *,
        max_bytes: int,
        timeout: float = 900,
        fallback_name: str = "download.bin",
        proxy: str | None = None,
        on_progress: Any = None,
    ) -> DownloadedFile:
        self.calls.append(
            {
                "url": url,
                "directory": directory,
                "max_bytes": max_bytes,
                "timeout": timeout,
                "fallback_name": fallback_name,
                "progress": on_progress,
            }
        )
        if self.error is not None:
            raise self.error
        if on_progress is not None:
            on_progress(42)
        path = directory / fallback_name
        directory.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        return DownloadedFile(path=path, filename=fallback_name, size=4, sha256="a" * 64, content_type="application/zip")


@pytest.fixture
def fake_download(monkeypatch: pytest.MonkeyPatch) -> FakeDownloader:
    downloader = FakeDownloader()
    monkeypatch.setattr(github_module, "download_public", downloader)
    return downloader


async def test_download_archive_and_asset_wrappers(fake_download: FakeDownloader, tmp_path: Path) -> None:
    seen: list[int] = []
    service = GitHubService()
    directory = tmp_path / "github"
    result = await service.download_archive(
        "owner/repo",
        ref_type="branch",
        ref="feature/one two",
        directory=directory,
        max_bytes=1234,
        timeout=50,
        progress=seen.append,
    )
    call = fake_download.calls[0]
    assert call["url"] == "https://github.com/owner/repo/archive/refs/heads/feature/one%20two.zip"
    assert call["fallback_name"] == "repo-feature-one-two.zip"
    assert call["directory"] == directory
    assert call["max_bytes"] == 1234
    assert call["timeout"] == 50
    assert call["progress"] is not None
    assert seen == [42]
    assert result.filename == "repo-feature-one-two.zip"

    tag_result = await service.download_archive(
        "owner/repo", ref_type="tag", ref="v1.0", directory=directory, max_bytes=10
    )
    assert fake_download.calls[-1]["url"] == "https://github.com/owner/repo/archive/refs/tags/v1.0.zip"
    assert fake_download.calls[-1]["fallback_name"] == "repo-v1.0.zip"
    assert tag_result.filename == "repo-v1.0.zip"

    with pytest.raises(GitHubError):
        await service.download_archive("owner/repo", ref_type="wat", ref="x", directory=directory, max_bytes=10)
    with pytest.raises(GitHubError):
        await service.download_asset("http://evil.example/x.zip", directory, filename="x.zip", max_bytes=10)
    assert len(fake_download.calls) == 2

    asset_url = "https://github.com/owner/repo/releases/download/v1/tool.tar.gz"
    await service.download_asset(asset_url, directory, filename="../../tool.tar.gz", max_bytes=99)
    call = fake_download.calls[-1]
    assert call["url"] == asset_url
    assert call["fallback_name"] == "tool.tar.gz"
    assert call["max_bytes"] == 99
    assert call["progress"] is None

    await service.download_asset(asset_url, directory, filename="..", max_bytes=99)
    assert fake_download.calls[-1]["fallback_name"] == "release-asset.bin"


async def test_download_wrappers_map_errors(fake_download: FakeDownloader, tmp_path: Path) -> None:
    service = GitHubService()
    fake_download.error = FetchError("gone", code=404)
    with pytest.raises(GitHubError) as exc:
        await service.download_asset(
            "https://github.com/owner/repo/releases/download/v1/a.bin", tmp_path, filename="a.bin", max_bytes=10
        )
    assert "پیدا نشد یا حذف شده" in exc.value.message
    assert exc.value.retryable is False

    fake_download.error = FetchError("timeout", retryable=True)
    with pytest.raises(GitHubError) as exc:
        await service.download_archive("owner/repo", ref_type="branch", ref="main", directory=tmp_path, max_bytes=10)
    assert exc.value.message == "timeout"
    assert exc.value.retryable is True

    fake_download.error = FetchError("too big")
    with pytest.raises(GitHubError) as exc:
        await service.download_archive("owner/repo", ref_type="branch", ref="main", directory=tmp_path, max_bytes=10)
    assert exc.value.retryable is False
