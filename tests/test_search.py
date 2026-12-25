from __future__ import annotations

from typing import Any

import pytest
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from bale_bot.services.search import (
    GOOGLE_API_URL,
    SearchError,
    SearchResponse,
    SearchResult,
    SearchService,
    _clean_query,
    _normalize_rows,
    _unwrap_url,
)


class FakeDDGS:
    instances: list[FakeDDGS] = []
    rows: Any = []
    error: Exception | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        type(self).instances.append(self)

    def text(self, query: str, **kwargs: Any) -> Any:
        self.calls.append({"query": query, **kwargs})
        if self.error is not None:
            raise self.error
        return self.rows

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_ddgs(monkeypatch: pytest.MonkeyPatch):
    FakeDDGS.instances = []
    FakeDDGS.rows = []
    FakeDDGS.error = None

    def factory(**kwargs: Any) -> FakeDDGS:
        return FakeDDGS(**kwargs)

    return factory


def test_clean_query_and_unwrap_url() -> None:
    assert _clean_query("  hello   world  ") == "hello world"
    assert len(_clean_query("x" * 500)) == 300
    with pytest.raises(SearchError):
        _clean_query(" \t ")

    assert _unwrap_url("https://example.com/a?b=1") == "https://example.com/a?b=1"
    assert _unwrap_url("https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1") == (
        "https://example.com/a?b=1"
    )
    assert _unwrap_url("https://www.google.com/url?q=https://example.com/x&sa=U") == "https://example.com/x"
    assert _unwrap_url("https://duckduckgo.com/l/?uddg=javascript%3Aalert(1)") is None
    assert _unwrap_url("https://example.com/url?q=not-a-url") is None
    assert _unwrap_url("javascript:alert(1)") is None
    assert _unwrap_url("https://user:pass@example.com/") is None
    assert _unwrap_url("https://example.com/a\x01b") is None
    assert _unwrap_url(None) is None
    assert _unwrap_url(123) is None
    assert _unwrap_url("https://example.com/" + "a" * 2040) is None


def test_normalize_rows_filters_and_dedupes() -> None:
    rows = [
        "junk",
        {"title": "", "href": "https://example.com/empty"},
        {"title": "First", "href": "https://example.com/1", "body": "  snippet  ", "source": "src"},
        {"title": "Duplicate", "href": "https://example.com/1", "body": "dup"},
        {"href": "https://example.com/2", "snippet": "only snippet"},
        {"title": "Bad", "href": "ftp://example.com/3"},
        {"title": "Third", "url": "https://example.com/3", "description": "desc"},
    ]
    results = _normalize_rows(rows, limit=2)
    assert results == [
        SearchResult(title="First", url="https://example.com/1", snippet="snippet", source="src"),
        SearchResult(title="https://example.com/2", url="https://example.com/2", snippet="only snippet"),
    ]
    assert _normalize_rows("not-a-list", limit=5) == []
    assert _normalize_rows(rows, limit=4)[2] == SearchResult(
        title="Third", url="https://example.com/3", snippet="desc"
    )


async def test_duckduckgo_search_uses_ddgs(fake_ddgs: Any) -> None:
    FakeDDGS.rows = [
        {"title": "Result", "href": "https://example.com/r", "body": "Body"},
        {"title": "Again", "href": "https://example.com/r", "body": "dup"},
    ]
    service = SearchService(
        proxy="http://proxy:8080", region="us-en", max_results=5, timeout=9, ddgs_factory=fake_ddgs
    )
    response = await service.duckduckgo("  best   tea  ")
    assert isinstance(response, SearchResponse)
    assert response.engine == "duckduckgo"
    assert response.label == "DuckDuckGo"
    assert response.results == (
        SearchResult(title="Result", url="https://example.com/r", snippet="Body"),
    )
    client = FakeDDGS.instances[0]
    assert client.kwargs == {"proxy": "http://proxy:8080", "timeout": 9}
    assert client.calls == [
        {
            "query": "best tea",
            "region": "us-en",
            "safesearch": "moderate",
            "max_results": 5,
            "backend": "duckduckgo",
        }
    ]
    assert client.closed is True


async def test_google_without_keys_uses_startpage(fake_ddgs: Any) -> None:
    FakeDDGS.rows = [{"title": "G", "href": "https://example.com/g", "body": "b"}]
    service = SearchService(ddgs_factory=fake_ddgs)
    response = await service.google("query")
    assert response.engine == "google-startpage"
    assert response.label == "Google (از طریق Startpage)"
    assert [r.title for r in response.results] == ["G"]
    client = FakeDDGS.instances[0]
    assert client.calls[0]["backend"] == "startpage"
    assert client.kwargs == {"proxy": None, "timeout": 12}


@pytest.mark.parametrize(
    ("error", "retryable", "fragment"),
    [
        (RatelimitException("slow"), True, "محدود"),
        (TimeoutException("timeout"), True, "مهلت"),
        (DDGSException("down"), True, "در دسترس نیست"),
        (RuntimeError("boom"), True, "ناموفق"),
    ],
)
async def test_ddgs_error_mapping(fake_ddgs: Any, error: Exception, retryable: bool, fragment: str) -> None:
    FakeDDGS.error = error
    service = SearchService(ddgs_factory=fake_ddgs)
    with pytest.raises(SearchError) as exc:
        await service.duckduckgo("query")
    assert exc.value.retryable is retryable
    assert fragment in exc.value.message
    assert FakeDDGS.instances[0].closed is True


async def test_ddgs_empty_results_is_not_retryable(fake_ddgs: Any) -> None:
    FakeDDGS.rows = [{"title": "", "href": "https://example.com/x"}]
    service = SearchService(ddgs_factory=fake_ddgs)
    with pytest.raises(SearchError) as exc:
        await service.duckduckgo("query")
    assert exc.value.retryable is False


class FakeGoogleResponse:
    def __init__(self, *, status: int = 200, payload: Any = None, error: Exception | None = None) -> None:
        self.status = status
        self.payload = payload
        self.error = error
        self.read_called = False

    async def __aenter__(self) -> FakeGoogleResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def read(self) -> bytes:
        self.read_called = True
        return b""

    async def json(self, content_type: Any = None) -> Any:
        if self.error is not None:
            raise self.error
        return self.payload


class FakeGoogleSession:
    def __init__(self, response: FakeGoogleResponse) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> FakeGoogleResponse:
        self.calls.append({"url": url, **kwargs})
        return self.response

    async def close(self) -> None:
        self.closed = True


async def test_google_api_success_and_params() -> None:
    payload = {
        "items": [
            {"title": "One", "link": "https://example.com/1", "snippet": "snip", "displayLink": "example.com"},
            {"title": "Dup", "link": "https://example.com/1", "snippet": "dup"},
            {"title": "", "link": "https://example.com/2", "snippet": ""},
            "junk",
        ]
    }
    response = FakeGoogleResponse(payload=payload)
    session = FakeGoogleSession(response)
    service = SearchService(
        max_results=20,
        google_api_key="API-KEY",
        google_cse_id="CSE-ID",
        session_factory=lambda: session,  # type: ignore[arg-type,return-value]
    )
    result = await service.google("  hello   world ")
    assert result.engine == "google"
    assert result.label == "Google"
    assert result.results == (
        SearchResult(title="One", url="https://example.com/1", snippet="snip", source="example.com"),
    )
    call = session.calls[0]
    assert call["url"] == GOOGLE_API_URL
    assert call["allow_redirects"] is False
    assert call["params"] == {
        "key": "API-KEY",
        "cx": "CSE-ID",
        "q": "hello world",
        "num": 10,
        "hl": "fa",
        "gl": "ir",
        "safe": "active",
        "fields": "items(title,link,snippet,displayLink)",
    }
    assert session.closed is False


@pytest.mark.parametrize(
    ("response", "retryable", "fragment"),
    [
        (FakeGoogleResponse(status=429), True, "سهمیه"),
        (FakeGoogleResponse(status=503), True, "در دسترس نیست"),
        (FakeGoogleResponse(status=403), False, "نامعتبر"),
        (FakeGoogleResponse(payload=["bad"]), True, "نامعتبر"),
        (FakeGoogleResponse(payload={"items": []}), False, "پیدا نشد"),
        (FakeGoogleResponse(error=ValueError("bad json")), True, "برقرار نشد"),
    ],
)
async def test_google_api_errors(response: FakeGoogleResponse, retryable: bool, fragment: str) -> None:
    session = FakeGoogleSession(response)
    service = SearchService(
        google_api_key="k",
        google_cse_id="c",
        session_factory=lambda: session,  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(SearchError) as exc:
        await service.google("query")
    assert exc.value.retryable is retryable
    assert fragment in exc.value.message
    if response.status != 200:
        assert response.read_called is True
