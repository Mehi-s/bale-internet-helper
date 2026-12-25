from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from bale_bot.http import FetchError
from bale_bot.services.reader import ReaderError, ReaderService, decode_text, extract_article
from bale_bot.services.rss import RSSError, RSSService, _plain, _safe_link
from bale_bot.services.wiki import WIKI_API, WikiError, WikiService, _clean_extract


def test_decode_text_handles_boms_and_charsets() -> None:
    assert decode_text("سلام".encode(), "text/plain; charset=utf-8") == "سلام"
    assert decode_text("\ufeffhi".encode("utf-8"), "") == "hi"
    assert decode_text("hello".encode("utf-16"), "") == "hello"
    assert decode_text("<meta charset='windows-1256'><p>سلام</p>".encode("windows-1256"), "text/html") == (
        "<meta charset='windows-1256'><p>سلام</p>"
    )
    assert decode_text("caf\xe9".encode("latin-1"), "text/plain; charset=unknown-enc") in {"café", "caf\ufffd"}


def test_extract_article_drops_boilerplate_and_prefers_og_title() -> None:
    html = """
    <html><head>
      <title>Title Tag</title>
      <meta property="og:title" content="OG Title">
      <style>.x{color:red}</style><script>evil()</script>
    </head><body>
      <nav>menu menu</nav>
      <article>
        <h1>Heading</h1>
        <p>First   paragraph</p>
        <script>bad()</script>
        <p>Second paragraph</p>
        <aside>related</aside>
        <footer>foot</footer>
      </article>
      <div>outside</div>
    </body></html>
    """
    title, text, truncated = extract_article(html, max_chars=1000)
    assert title == "OG Title"
    assert truncated is False
    assert text == "Heading\nFirst paragraph\nSecond paragraph"
    assert "menu" not in text and "bad()" not in text and "outside" not in text

    title2, text2, trunc2 = extract_article(
        "<html><body><main><h1>Main Heading</h1><p>" + "a" * 50 + "</p></main></body></html>", max_chars=10
    )
    assert title2 == "Main Heading"
    assert text2 == "Main Headi"
    assert trunc2 is True

    title3, text3, _ = extract_article("<html><head><title>Only</title></head><body>  </body></html>", max_chars=100)
    assert title3 == "Only"
    assert text3 == ""
    title4, _, _ = extract_article("<html><body><p>x</p></body></html>", max_chars=100)
    assert title4 == "صفحه بدون عنوان"


def make_fetcher(data: bytes, content_type: str, final_url: str, error: Exception | None = None):
    calls: list[dict[str, Any]] = []

    async def fetcher(url: str, max_bytes: int, *, timeout: float = 0) -> tuple[bytes, str, str]:
        calls.append({"url": url, "max_bytes": max_bytes, "timeout": timeout})
        if error is not None:
            raise error
        return data, content_type, final_url

    return fetcher, calls


async def test_reader_html_text_and_errors() -> None:
    html = b"<html><body><article><h1>Hi</h1><p>Hello <b>world</b></p></article></body></html>"
    fetcher, calls = make_fetcher(html, "text/html; charset=utf-8", "https://example.com/final")
    reader = ReaderService(max_bytes=500, max_chars=100, timeout=7, fetcher=fetcher)
    result = await reader.read("https://example.com/")
    assert result.title == "Hi"
    assert result.text == "Hi\nHello world"
    assert result.final_url == "https://example.com/final"
    assert result.content_type == "text/html"
    assert result.truncated is False
    assert calls == [{"url": "https://example.com/", "max_bytes": 500, "timeout": 7}]

    sniff_fetcher, _ = make_fetcher(b"<!DOCTYPE html><html><body><p>sniffed</p></body></html>", "", "https://e.com/")
    sniffed = await ReaderService(fetcher=sniff_fetcher).read("https://e.com/")
    assert sniffed.title == "صفحه بدون عنوان"
    assert sniffed.text == "sniffed"
    assert sniffed.content_type == "text/html"

    text_fetcher, _ = make_fetcher(b" line1 \r\n\r\nline2\n" + b"x" * 20, "text/plain; charset=utf-8", "https://e.com/t")
    text_result = await ReaderService(max_chars=11, fetcher=text_fetcher).read("https://e.com/t")
    assert text_result.title == "متن صفحه"
    assert text_result.text == "line1\nline2"
    assert text_result.truncated is True

    for ctype, data in (
        ("application/pdf", b"%PDF"),
        ("text/csv", b"a,b"),
        ("text/css", b"body{}"),
        ("text/javascript", b"x"),
    ):
        bad_fetcher, _ = make_fetcher(data, ctype, "https://e.com/x")
        with pytest.raises(ReaderError):
            await ReaderService(fetcher=bad_fetcher).read("https://e.com/x")

    empty_fetcher, _ = make_fetcher(b"<html><body><script>x</script></body></html>", "text/html", "https://e.com/")
    with pytest.raises(ReaderError):
        await ReaderService(fetcher=empty_fetcher).read("https://e.com/")

    blank_fetcher, _ = make_fetcher(b"  \n \n", "text/plain", "https://e.com/")
    with pytest.raises(ReaderError):
        await ReaderService(fetcher=blank_fetcher).read("https://e.com/")

    err_fetcher, _ = make_fetcher(b"", "", "", error=FetchError("blocked", retryable=False))
    with pytest.raises(ReaderError) as exc:
        await ReaderService(fetcher=err_fetcher).read("https://e.com/")
    assert exc.value.retryable is False
    assert exc.value.message == "blocked"


def test_clean_extract_stops_at_references() -> None:
    raw = "مقدمه\n\n== بخش ==\nمتن بخش\n\n== جستارهای وابسته ==\nپیوند"
    cleaned = _clean_extract(raw)
    assert "مقدمه" in cleaned
    assert "بخش:" in cleaned and "متن بخش" in cleaned
    assert "جستارهای وابسته" not in cleaned and "پیوند" not in cleaned
    raw2 = "متن\n== پیوند به بیرون ==\nچیز"
    assert _clean_extract(raw2) == "متن"


async def wiki_fetcher(payload: Any, error: Exception | None = None):
    calls: list[dict[str, Any]] = []

    async def fetcher(url: str, max_bytes: int, *, timeout: float = 0) -> tuple[bytes, str, str]:
        calls.append({"url": url, "max_bytes": max_bytes, "timeout": timeout})
        if error is not None:
            raise error
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return data, "application/json", url

    return fetcher, calls


async def test_wiki_lookup_success_truncation_and_fallback_url() -> None:
    payload = {
        "query": {
            "pages": [
                {
                    "title": "سلام دنیا",
                    "extract": "خط اول\n\n== بخش ==\n" + "متن " * 20 + "\n== جستارهای وابسته ==\nپنهان",
                    "fullurl": "https://fa.wikipedia.org/wiki/%D8%B3%D9%84%D8%A7%D9%85",
                }
            ]
        }
    }
    fetcher, calls = await wiki_fetcher(payload)
    service = WikiService(max_chars=30, timeout=9, fetcher=fetcher)
    result = await service.lookup("  سلام   دنیا  ")
    assert result.title == "سلام دنیا"
    assert result.truncated is True
    assert len(result.extract) <= 30
    assert "پنهان" not in result.extract
    assert result.url == "https://fa.wikipedia.org/wiki/%D8%B3%D9%84%D8%A7%D9%85"
    url = calls[0]["url"]
    assert url.startswith(WIKI_API + "?")
    params = parse_qs(urlsplit(url).query)
    assert params["gsrsearch"] == ["سلام دنیا"]
    assert params["action"] == ["query"]
    assert params["generator"] == ["search"]
    assert params["explaintext"] == ["1"]
    assert params["formatversion"] == ["2"]
    assert calls[0]["timeout"] == 9
    assert calls[0]["max_bytes"] == 2_000_000

    payload2 = {"query": {"pages": [{"title": "A B", "extract": "متن", "fullurl": "https://evil.example/x"}]}}
    fetcher2, _ = await wiki_fetcher(payload2)
    result2 = await WikiService(fetcher=fetcher2).lookup("A")
    assert result2.url == "https://fa.wikipedia.org/wiki/A_B"
    assert result2.truncated is False


async def test_wiki_lookup_errors() -> None:
    with pytest.raises(WikiError):
        await WikiService().lookup("   ")

    fetcher, _ = await wiki_fetcher({}, error=FetchError("m", retryable=True))
    with pytest.raises(WikiError) as exc:
        await WikiService(fetcher=fetcher).lookup("x")
    assert exc.value.retryable is True and exc.value.message == "m"

    for bad_payload in (b"not json", {"query": {"pages": []}}, {"query": {"pages": [{"title": "A", "missing": True, "extract": "x"}]}}, {"query": {"pages": [{"title": "A", "extract": ""}]}}, {"query": {"pages": [{"title": "", "extract": "x"}]}}):
        f, _ = await wiki_fetcher(bad_payload)
        with pytest.raises(WikiError):
            await WikiService(fetcher=f).lookup("x")

    f, _ = await wiki_fetcher(b"not json")
    with pytest.raises(WikiError) as exc_json:
        await WikiService(fetcher=f).lookup("x")
    assert exc_json.value.retryable is True


def test_rss_helpers() -> None:
    assert _plain("<b>Hello</b>  <i>world</i>", 100) == "Hello world"
    assert _plain(None, 100) == ""
    assert _plain(123, 100) == ""
    assert _plain("abcdef", 3) == "abc"
    assert _safe_link("https://example.com/a") == "https://example.com/a"
    assert _safe_link("javascript:alert(1)") == ""
    assert _safe_link("https://user:pass@example.com/") == ""
    assert _safe_link(None) == ""
    assert _safe_link("https://example.com/" + "a" * 2040) == ""


RSS_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <title>News &amp; &lt;b&gt;Feed&lt;/b&gt;</title>
  <link>https://example.com/</link>
  <item>
    <title>Item &lt;b&gt;One&lt;/b&gt;</title>
    <link>https://example.com/1</link>
    <pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate>
    <description>&lt;p&gt;Summary one&lt;/p&gt;</description>
  </item>
  <item>
    <title>Item Two</title>
    <link>javascript:alert(1)</link>
    <description>Summary two</description>
  </item>
  <item>
    <title>Item Three</title>
    <link>https://example.com/3</link>
    <description>Summary three</description>
  </item>
</channel></rss>
"""


async def test_rss_fetch_parses_and_limits() -> None:
    fetcher, calls = make_fetcher(RSS_XML, "application/rss+xml", "https://example.com/feed")
    service = RSSService(max_entries=3, max_bytes=999, timeout=8, fetcher=fetcher)
    result = await service.fetch("https://example.com/feed", limit=2)
    assert result.title == "News & Feed"
    assert result.url == "https://example.com/feed"
    assert len(result.items) == 2
    first, second = result.items
    assert first.title == "Item One"
    assert first.url == "https://example.com/1"
    assert first.published.startswith("Mon, 01 Jan 2024")
    assert first.summary == "Summary one"
    assert second.title == "Item Two"
    assert second.url == ""
    assert second.summary == "Summary two"
    assert calls[0] == {"url": "https://example.com/feed", "max_bytes": 999, "timeout": 8}

    full = await service.fetch("https://example.com/feed")
    assert len(full.items) == 3
    clamped = await service.fetch("https://example.com/feed", limit=100)
    assert len(clamped.items) == 3
    low = await service.fetch("https://example.com/feed", limit=0)
    assert len(low.items) == 1


async def test_rss_fetch_errors_and_fallback_title() -> None:
    minimal = b"<rss version='2.0'><channel><item><title>T</title><link>https://e.com/1</link></item></channel></rss>"
    fetcher, _ = make_fetcher(minimal, "application/rss+xml", "https://feeds.example.org/rss")
    result = await RSSService(fetcher=fetcher).fetch("https://feeds.example.org/rss")
    assert result.title == "feeds.example.org"
    assert result.items[0].published == ""

    invalid, _ = make_fetcher(b"not xml", "text/plain", "https://e.com/feed")
    with pytest.raises(RSSError):
        await RSSService(fetcher=invalid).fetch("https://e.com/feed")

    empty, _ = make_fetcher(b"<rss version='2.0'><channel><title>Empty</title></channel></rss>", "text/xml", "https://e.com/feed")
    with pytest.raises(RSSError):
        await RSSService(fetcher=empty).fetch("https://e.com/feed")

    failing, _ = make_fetcher(b"", "", "", error=FetchError("nope", retryable=True))
    with pytest.raises(RSSError) as exc:
        await RSSService(fetcher=failing).fetch("https://e.com/feed")
    assert exc.value.retryable is True and exc.value.message == "nope"
