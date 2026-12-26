from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeAPI
from cryptography.fernet import Fernet
from test_jobs import FakeGitHub, FakeReader, FakeRSS, FakeSearch, FakeTelegram, FakeWiki, FakeYouTube

from bale_bot import __main__ as main_module
from bale_bot import bot as bot_module
from bale_bot.api import BaleError
from bale_bot.bot import (
    EXIT_CONFIG,
    EXIT_FATAL,
    EXIT_OK,
    EXIT_TRANSIENT,
    HELP_TEXT,
    HOME_TEXT,
    Bot,
    BotFatalError,
    _basic_http_url,
    _clean_back,
    _clean_ref_name,
    _is_private_chat,
    _looks_like_github_ref,
    _parse_command,
    build_services,
    run_bot,
)
from bale_bot.delivery import Delivery
from bale_bot.jobs import JobManager, Services
from bale_bot.menu import (
    BTN_CANCEL_JOB,
    BTN_DOWNLOAD,
    BTN_GITHUB,
    BTN_QUEUE,
    BTN_READ,
    BTN_RSS,
    BTN_SETTINGS,
    BTN_STATUS,
    BTN_TG,
    BTN_WEB_DDG,
    BTN_WEB_GOOGLE,
    BTN_WIKI,
    BTN_YT_AUDIO,
    BTN_YT_SEARCH,
    BTN_YT_VIDEO,
    MAIN_MENU_ROWS,
    MENU_HELP,
    MENU_HOME,
    menu_keyboard,
    reply_keyboard,
    session_keyboard,
    session_rows,
)
from bale_bot.services.github import (
    GitHubError,
    GitHubService,
    Release,
    ReleaseAsset,
    Repo,
    RepoSearchPage,
)
from bale_bot.services.reader import ReaderService
from bale_bot.services.rss import RSSService
from bale_bot.services.search import SearchService
from bale_bot.services.telegram import TelegramAuthError, TelegramError, TelegramService
from bale_bot.services.telegram_web import TelegramWebService
from bale_bot.services.wiki import WikiService
from bale_bot.services.youtube import YouTubeService
from bale_bot.state import State


class BotEnv:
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
        self.bot = Bot(self.config, self.state, self.api, self.delivery, self.manager, self.services)
        self.counter = 0

    def next_id(self) -> int:
        self.counter += 1
        return self.counter

    async def send(
        self,
        text: str,
        *,
        user: int = 1001,
        chat: int | None = None,
        chat_type: str = "private",
        update_id: int | None = None,
    ) -> int:
        uid = update_id if update_id is not None else self.next_id()
        message = {
            "message_id": uid,
            "from": {"id": user},
            "chat": {"id": chat if chat is not None else user, "type": chat_type},
            "text": text,
        }
        await self.bot.handle_message(uid, message)
        return uid

    async def press(self, label: str, **kwargs: Any) -> int:
        return await self.send(label, **kwargs)

    def last_message(self):
        return self.api.messages[-1]

    def last(self) -> str:
        return self.api.texts[-1]

    def last_rows(self) -> list[list[str]]:
        return markup_rows(self.last_message())

    def last_job(self, user: int = 1001) -> dict[str, Any]:
        return self.state.recent_jobs(user, limit=1)[0]

    def finish_job(self, job_id: str, *, status: str = "done", error: str = "خطا") -> None:
        assert self.state.claim_job(job_id) is True
        if status == "done":
            self.state.complete_job(job_id)
        else:
            self.state.fail_job(job_id, error)

    def set_actions(self, action: str, actions: dict[str, dict[str, Any]]) -> None:
        rows = [[label] for label in actions]
        self.state.set_session(
            user_id=1001,
            chat_id=1001,
            action=action,
            payload={"actions": actions, "keyboard": rows},
        )


@pytest.fixture
def env(make_config: Any):
    environment = BotEnv(make_config)
    yield environment
    environment.state.close()


def markup_rows(message_call: Any) -> list[list[str]]:
    assert message_call.reply_markup is not None
    keyboard = message_call.reply_markup.get("keyboard")
    assert isinstance(keyboard, list)
    return [[button["text"] for button in row] for row in keyboard]


def assert_main_menu(message_call: Any) -> None:
    assert message_call.reply_markup == menu_keyboard()


def test_parse_command() -> None:
    assert _parse_command("/start") == ("start", "")
    assert _parse_command("  /Start@MyBot   hello   world  ") == ("start", "hello   world")
    assert _parse_command("/yt https://youtu.be/x 720") == ("yt", "https://youtu.be/x 720")
    assert _parse_command("/help@bot") == ("help", "")
    assert _parse_command("/cmd\nline2") == ("cmd", "line2")
    for text in ("hello", "", "/", "/ spaced", "@start", "start", "/start extra@bot"):
        if text == "/start extra@bot":
            assert _parse_command(text) == ("start", "extra@bot")
        else:
            assert _parse_command(text) == (None, ""), text


def test_basic_http_url() -> None:
    assert _basic_http_url(" https://example.com/a?b=1 ") == "https://example.com/a?b=1"
    assert _basic_http_url("HTTP://example.com") == "HTTP://example.com"
    assert _basic_http_url("http://localhost:8080/x") == "http://localhost:8080/x"
    for bad in (
        "",
        "   ",
        "ftp://example.com",
        "javascript:alert(1)",
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/\x00",
        "http://",
        "//example.com",
        "https://example.com/" + "a" * 2100,
        "http://[::1",
    ):
        assert _basic_http_url(bad) is None, bad


def test_is_private_chat() -> None:
    assert _is_private_chat({"type": "private"}, 1, 1) is True
    assert _is_private_chat({"type": "USER"}, 1, 1) is True
    assert _is_private_chat({"type": "private"}, 1, 2) is False
    assert _is_private_chat({"type": "group"}, 1, 1) is False
    assert _is_private_chat({}, 1, 1) is True
    assert _is_private_chat({"type": ""}, 1, 1) is True
    assert _is_private_chat({"type": ""}, 1, 2) is False


def test_help_text_is_markdown_safe_and_lists_menu_buttons() -> None:
    for char in "*_`[]":
        assert char not in HELP_TEXT
    for label in MAIN_MENU_ROWS[0] + MAIN_MENU_ROWS[1] + MAIN_MENU_ROWS[2]:
        assert label in HELP_TEXT or label == MENU_HOME
    assert "Owner" not in HELP_TEXT and "owner/repo" in HELP_TEXT
    assert "/id" in HELP_TEXT


def test_menu_keyboard_helpers() -> None:
    menu = menu_keyboard()
    assert menu["keyboard"][0] == [{"text": BTN_YT_SEARCH}, {"text": BTN_YT_VIDEO}]
    assert set(menu["keyboard"][-1][0]) == {"text"}
    assert menu["keyboard"][-1] == [{"text": MENU_HOME}]
    assert reply_keyboard([["a", "", "  ", 5], ["b"]]) == {"keyboard": [[{"text": "a"}], [{"text": "b"}]]}
    assert session_rows(None) == []
    assert session_rows({"keyboard": "junk"}) == []
    assert session_rows({"keyboard": [["x", 1], "junk", [], ["y"]]}) == [["x"], ["y"]]
    assert session_rows({"keyboard": [["x"]]}) == [["x"]]
    assert session_keyboard({"keyboard": [["x"]]}) == {
        "keyboard": [[{"text": "x"}], [{"text": MENU_HOME}]]
    }
    assert session_keyboard({"keyboard": [[MENU_HOME], ["x"]]}) == {
        "keyboard": [[{"text": MENU_HOME}], [{"text": "x"}]]
    }


def test_build_services_wires_config(make_config: Any) -> None:
    config = make_config(
        youtube_proxy="http://proxy.local:8080",
        telegram_proxy="socks5://user:pass@proxy.local:1080",
        youtube_cookies="# cookies",
        google_api_key="A" * 30,
        google_cse_id="B" * 12,
        search_region="us-en",
        max_file_bytes=123456,
        max_youtube_duration=999,
        max_telegram_messages=7,
        max_telegram_media=3,
        max_media_batch_bytes=5000,
        max_text_page_bytes=111,
        max_article_chars=222,
        max_rss_entries=4,
        github_token="ghp_" + "A" * 24,
    )
    services = build_services(config)
    assert isinstance(services.youtube, YouTubeService)
    assert services.youtube.proxy == "http://proxy.local:8080"
    assert services.youtube.cookies == "# cookies"
    assert services.youtube.max_duration == 999
    assert services.youtube.max_bytes == 123456
    assert isinstance(services.search, SearchService)
    assert services.search.proxy == "http://proxy.local:8080"
    assert services.search.region == "us-en"
    assert services.search.google_api_key == "A" * 30
    assert services.search.google_cse_id == "B" * 12
    assert isinstance(services.telegram, TelegramService)
    assert services.telegram.api_id == config.telegram_api_id
    assert services.telegram.api_hash == config.telegram_api_hash
    assert services.telegram.session == config.telegram_session
    assert services.telegram.proxy == {
        "proxy_type": "socks5",
        "addr": "proxy.local",
        "port": 1080,
        "rdns": True,
        "username": "user",
        "password": "pass",
    }
    assert services.telegram.max_messages == 7
    assert services.telegram.max_media == 3
    assert services.telegram.max_file_bytes == 123456
    assert services.telegram.max_batch_bytes == 5000
    assert isinstance(services.reader, ReaderService)
    assert services.reader.max_bytes == 111
    assert services.reader.max_chars == 222
    assert isinstance(services.wiki, WikiService)
    assert isinstance(services.rss, RSSService)
    assert services.rss.max_entries == 4
    assert isinstance(services.github, GitHubService)
    assert services.github.token == "ghp_" + "A" * 24


def test_build_services_uses_web_preview_without_telegram_credentials(make_config: Any) -> None:
    config = make_config(
        telegram_api_id=None,
        telegram_api_hash=None,
        telegram_session=None,
        telegram_proxy="http://proxy.local:8080",
        max_file_bytes=123456,
        max_telegram_messages=7,
        max_telegram_media=3,
        max_media_batch_bytes=5000,
    )
    services = build_services(config)
    assert isinstance(services.telegram, TelegramWebService)
    assert services.telegram.proxy == "http://proxy.local:8080"
    assert services.telegram.max_messages == 7
    assert services.telegram.max_media == 3
    assert services.telegram.max_file_bytes == 123456
    assert services.telegram.max_batch_bytes == 5000
    assert not isinstance(services.telegram, TelegramService)


async def test_id_works_before_auth_and_in_any_chat(env: BotEnv) -> None:
    await env.send("/id", user=555, chat=-100, chat_type="group")
    assert env.last() == "شناسه کاربری شما: 555\nشناسه گفتگو: -100"
    assert env.last_message().reply_markup is None
    await env.send("/id@bot", user=1001)
    assert env.last() == "شناسه کاربری شما: 1001\nشناسه گفتگو: 1001"
    assert env.last_message().reply_markup is None


async def test_invalid_sender_or_chat_is_ignored(env: BotEnv) -> None:
    await env.bot.handle_message(1, {"from": {"id": "x"}, "chat": {"id": 1001}, "text": "/start"})
    await env.bot.handle_message(2, {"from": {"id": True}, "chat": {"id": 1001}, "text": "/start"})
    await env.bot.handle_message(3, {"from": {"id": 1001}, "chat": {"id": None}, "text": "/start"})
    await env.bot.handle_message(4, {"from": {"id": 1001}, "chat": {}, "text": "/start"})
    assert env.api.messages == []


async def test_non_private_chat_only_answers_start_help(env: BotEnv) -> None:
    await env.send("/start", user=1001, chat=-100, chat_type="group")
    assert env.last() == "لطفاً ربات را در گفتگوی خصوصی با خودتان استفاده کنید."
    assert env.last_message().reply_markup is None
    await env.send("/help@bot", user=1001, chat=-100, chat_type="group")
    assert env.last() == "لطفاً ربات را در گفتگوی خصوصی با خودتان استفاده کنید."
    await env.send("/status", user=1001, chat=-100, chat_type="group")
    await env.send(BTN_YT_SEARCH, user=555, chat=-100, chat_type="supergroup")
    await env.send("hello", user=1001, chat=-100, chat_type="group")
    assert len(env.api.messages) == 2


async def test_unauthorized_private_user_gets_id_message(env: BotEnv) -> None:
    await env.send("/start", user=555)
    text = env.last()
    assert "دسترسی شما به این ربات مجاز نیست." in text
    assert "شناسه کاربری شما: 555" in text
    assert "به مدیر ربات بدهید" in text
    assert env.last_message().reply_markup is None
    await env.send(BTN_YT_SEARCH, user=555)
    assert len(env.api.messages) == 2
    assert env.state.recent_jobs(555, limit=1) == []


async def test_authorized_private_non_text_and_unknown_text(env: BotEnv) -> None:
    await env.bot.handle_message(1, {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}})
    assert env.last() == "فقط پیام متنی پشتیبانی می‌شود. از دکمه‌های منوی پایین استفاده کنید."
    assert_main_menu(env.last_message())
    await env.send("   ")
    assert env.last() == "فقط پیام متنی پشتیبانی می‌شود. از دکمه‌های منوی پایین استفاده کنید."
    await env.send("سلام")
    assert env.last() == "گزینه‌ای شناسایی نشد. از دکمه‌های منوی پایین استفاده کنید."
    assert_main_menu(env.last_message())
    await env.send("/unknown")
    assert env.last() == "دستورهای متنی غیرفعال شده‌اند؛ از دکمه‌های منوی پایین استفاده کنید."
    assert_main_menu(env.last_message())


async def test_start_help_and_home_menu_buttons(env: BotEnv) -> None:
    await env.send("/start")
    assert env.last() == HELP_TEXT
    assert_main_menu(env.last_message())
    await env.send("/help@test_bot")
    assert env.last() == HELP_TEXT
    await env.press(MENU_HELP)
    assert env.last() == HELP_TEXT
    await env.press(BTN_YT_SEARCH)
    assert env.state.get_session(1001, 1001)["action"] == "input"
    await env.press(MENU_HOME)
    assert env.last() == HOME_TEXT
    assert env.state.get_session(1001, 1001) is None
    assert_main_menu(env.last_message())


async def test_status_queue_cancel_and_settings_via_menu(env: BotEnv) -> None:
    await env.press(BTN_STATUS)
    assert "درخواست فعالی ندارید." in env.last()
    assert "وضعیت کلی صف: در انتظار 0 | در حال اجرا 0" in env.last()
    assert_main_menu(env.last_message())
    await env.press(BTN_QUEUE)
    assert env.last() == "صف درخواست‌ها خالی است."
    assert_main_menu(env.last_message())
    await env.press(BTN_CANCEL_JOB)
    assert env.last() == "درخواست فعالی برای لغو ندارید."

    await env.press(BTN_SETTINGS)
    assert "480" in env.last()
    assert "برای تغییر" not in env.last()
    assert env.last_rows() == [["144", "240", "360"], ["480", "720", "1080"], ["best"], [MENU_HOME]]
    session = env.state.get_session(1001, 1001)
    assert session is not None
    assert session["action"] == "input"
    assert session["payload"] == {
        "kind": "settings",
        "keyboard": [["144", "240", "360"], ["480", "720", "1080"], ["best"]],
    }
    await env.send("720p")
    assert env.last() == "کیفیت پیش‌فرض ویدیوی یوتیوب به 720 تغییر کرد."
    assert env.state.get_quality(1001) == "720"
    assert env.state.get_session(1001, 1001) is None
    assert_main_menu(env.last_message())

    await env.press(BTN_SETTINGS)
    await env.send("4k")
    assert "کیفیت" in env.last()
    assert env.state.get_quality(1001) == "720"
    assert env.last_rows()[-1] == [MENU_HOME]
    assert env.state.get_session(1001, 1001)["payload"]["kind"] == "settings"

    await env.send("480")
    assert env.last() == "کیفیت پیش‌فرض ویدیوی یوتیوب به 480 تغییر کرد."
    await env.press(BTN_YT_VIDEO)
    assert "لینک ویدیوی یوتیوب" in env.last()
    await env.send("https://youtu.be/dQw4w9WgXcQ")
    job = env.last_job()
    assert job["args"] == {
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "kind": "video",
        "quality": "480",
    }


@pytest.mark.parametrize(
    ("button", "payload", "kind", "expected"),
    [
        (BTN_YT_SEARCH, "  python   tutorial ", "yt_search", {"query": "python tutorial"}),
        (
            BTN_YT_VIDEO,
            "https://youtu.be/dQw4w9WgXcQ",
            "youtube",
            {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "kind": "video", "quality": "480"},
        ),
        (
            BTN_YT_VIDEO,
            "https://youtu.be/dQw4w9WgXcQ 720",
            "youtube",
            {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "kind": "video", "quality": "720"},
        ),
        (
            BTN_YT_AUDIO,
            "https://youtu.be/dQw4w9WgXcQ",
            "youtube",
            {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "kind": "audio", "quality": "best"},
        ),
        (BTN_WEB_GOOGLE, "قیمت   دلار", "search", {"engine": "google", "query": "قیمت دلار"}),
        (BTN_WEB_DDG, "python", "search", {"engine": "duckduckgo", "query": "python"}),
        (BTN_TG, "http://t.me/daya_finance", "tg", {"url": "https://t.me/daya_finance", "count": 10}),
        (BTN_TG, "https://t.me/daya_finance ۵", "tg", {"url": "https://t.me/daya_finance", "count": 5}),
        (BTN_DOWNLOAD, "https://example.com/a.bin", "download", {"url": "https://example.com/a.bin"}),
        (BTN_READ, "https://example.com/page", "read", {"url": "https://example.com/page"}),
        (BTN_WIKI, "سلام  دنیا", "wiki", {"query": "سلام دنیا"}),
        (BTN_WIKI, "a" * 250, "wiki", {"query": "a" * 200}),
        (BTN_RSS, "https://example.com/feed", "rss", {"url": "https://example.com/feed", "count": 10}),
        (BTN_RSS, "https://example.com/feed 3", "rss", {"url": "https://example.com/feed", "count": 3}),
        (BTN_RSS, "https://example.com/feed ۷", "rss", {"url": "https://example.com/feed", "count": 7}),
    ],
)
async def test_menu_inputs_enqueue_expected_jobs(
    env: BotEnv,
    button: str,
    payload: str,
    kind: str,
    expected: dict[str, Any],
) -> None:
    await env.press(button)
    assert env.state.get_session(1001, 1001)["action"] == "input"
    assert_main_menu(env.last_message())
    uid = await env.send(payload)
    reply = env.last()
    assert "درخواست ثبت شد." in reply
    assert f"دکمه «{BTN_STATUS}»" in reply
    assert_main_menu(env.last_message())
    job = env.last_job()
    assert job["kind"] == kind
    assert job["args"] == expected
    assert job["user_id"] == 1001 and job["chat_id"] == 1001
    assert job["source_update_id"] == uid
    assert job["status"] == "queued"
    assert f"شناسه: {job['id']}" in reply
    assert env.state.get_session(1001, 1001) is None


@pytest.mark.parametrize(
    ("button", "payload", "fragment"),
    [
        (BTN_YT_SEARCH, "a" * 301, "عبارت جستجو بیش از حد طولانی است."),
        (BTN_WEB_GOOGLE, "a" * 301, "عبارت جستجو بیش از حد طولانی است."),
        (BTN_WEB_DDG, "a" * 301, "عبارت جستجو بیش از حد طولانی است."),
        (BTN_YT_VIDEO, "https://youtu.be/dQw4w9WgXcQ 720 extra", "حداکثر یک کیفیت"),
        (BTN_YT_VIDEO, "https://example.com/watch?v=dQw4w9WgXcQ", "یوتیوب"),
        (BTN_YT_VIDEO, "https://youtu.be/dQw4w9WgXcQ 999", "کیفیت"),
        (BTN_YT_AUDIO, "https://youtu.be/dQw4w9WgXcQ extra", "فقط لینک ویدیوی یوتیوب"),
        (BTN_YT_AUDIO, "https://example.com/x", "یوتیوب"),
        (BTN_TG, "https://t.me/daya_finance 5 extra", "لینک کانال عمومی تلگرام"),
        (BTN_TG, "https://example.com/daya_finance", "کانال"),
        (BTN_TG, "https://t.me/daya_finance abc", "تعداد"),
        (BTN_TG, "https://t.me/daya_finance 0", "تعداد"),
        (BTN_TG, "https://t.me/daya_finance 51", "تعداد"),
        (BTN_DOWNLOAD, "ftp://example.com/file", "لطفاً یک لینک معتبر http یا https بفرستید."),
        (BTN_DOWNLOAD, "https://user:pass@example.com/file", "لطفاً یک لینک معتبر http یا https بفرستید."),
        (BTN_READ, "javascript:alert(1)", "لطفاً یک لینک معتبر http یا https بفرستید."),
        (BTN_RSS, "https://example.com/feed 1 extra", "لینک خوراک RSS"),
        (BTN_RSS, "ftp://example.com/feed", "نشانی خوراک باید یک لینک معتبر http یا https باشد."),
        (BTN_RSS, "https://example.com/feed abc", "تعداد آیتم‌ها باید بین ۱ تا 20 باشد."),
        (BTN_RSS, "https://example.com/feed 0", "تعداد آیتم‌ها باید بین ۱ تا 20 باشد."),
        (BTN_RSS, "https://example.com/feed 21", "تعداد آیتم‌ها باید بین ۱ تا 20 باشد."),
    ],
)
async def test_menu_input_validation_errors_keep_prompt(
    env: BotEnv, button: str, payload: str, fragment: str
) -> None:
    await env.press(button)
    await env.send(payload)
    assert fragment in env.last(), (payload, env.last())
    assert_main_menu(env.last_message())
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "input"
    assert env.state.recent_jobs(1001, limit=5) == []


async def test_duplicate_update_in_input_is_not_enqueued_twice(env: BotEnv) -> None:
    existing_id, _ = env.state.enqueue(
        user_id=9999,
        chat_id=9999,
        kind="wiki",
        args={"query": "x"},
        queue_max=env.config.queue_max,
        hourly_limit=env.config.hourly_job_limit,
        source_update_id=77,
    )
    env.finish_job(existing_id)
    await env.press(BTN_YT_SEARCH)
    await env.send("python", update_id=77)
    assert env.last() == "این درخواست قبلاً ثبت شده است."
    assert_main_menu(env.last_message())
    assert env.state.get_session(1001, 1001) is None
    assert env.state.recent_jobs(1001, limit=5) == []


async def test_user_busy_queue_error_is_reported(env: BotEnv) -> None:
    await env.press(BTN_YT_SEARCH)
    await env.send("python")
    first = env.last_job()
    await env.press(BTN_WIKI)
    await env.send("موضوع")
    assert "یک درخواست شما در حال انجام است" in env.last()
    assert_main_menu(env.last_message())
    assert len(env.state.recent_jobs(1001, limit=5)) == 1
    assert env.state.get_job(first["id"]) is not None


async def test_status_and_queue_show_jobs_without_args(make_config: Any) -> None:
    env = BotEnv(make_config, allowed_user_ids=frozenset({1001, 2002}))
    try:
        await _check_status_and_queue(env)
    finally:
        env.state.close()


async def _check_status_and_queue(env: BotEnv) -> None:
    job_id, _ = env.state.enqueue(
        user_id=2002,
        chat_id=2002,
        kind="yt_search",
        args={"query": "SECRET QUERY"},
        queue_max=env.config.queue_max,
        hourly_limit=env.config.hourly_job_limit,
    )
    assert env.state.claim_job(job_id) is True
    env.state.set_progress(job_id, "در حال *دانلود*")
    queued_id, _ = env.state.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="wiki",
        args={"query": "موضوع"},
        queue_max=env.config.queue_max,
        hourly_limit=env.config.hourly_job_limit,
    )
    await env.press(BTN_STATUS)
    text = env.last()
    assert "شناسه: " + queued_id in text
    assert "نوع: ویکی‌پدیا | وضعیت: در انتظار" in text
    assert "جایگاه در صف: 1" in text
    assert "وضعیت کلی صف: در انتظار 1 | در حال اجرا 1" in text
    assert_main_menu(env.last_message())
    await env.press(BTN_QUEUE)
    queue_text = env.last()
    assert "در حال اجرا: 1 | در انتظار: 1" in queue_text
    assert f"در حال اجرا: جستجوی یوتیوب — شناسه {job_id} — در حال ∗دانلود∗" in queue_text
    assert f"1. در انتظار: ویکی‌پدیا — شناسه {queued_id}" in queue_text
    assert f"دکمه «{BTN_CANCEL_JOB}»" in queue_text
    assert "/cancel" not in queue_text
    assert "SECRET QUERY" not in text and "SECRET QUERY" not in queue_text

    await env.press(BTN_STATUS, user=2002)
    runner_text = env.last()
    assert f"شناسه: {job_id} | نوع: جستجوی یوتیوب | وضعیت: در حال اجرا" in runner_text
    assert "پیشرفت: در حال ∗دانلود∗" in runner_text
    assert "آخرین درخواست" not in runner_text

    env.state.complete_job(job_id)
    await env.press(BTN_STATUS, user=2002)
    done_text = env.last()
    assert "درخواست فعالی ندارید." in done_text
    assert "آخرین درخواست: جستجوی یوتیوب — انجام شد (شناسه " + job_id + ")" in done_text


async def test_status_shows_failed_reason_with_safe_text(env: BotEnv) -> None:
    await env.press(BTN_WIKI)
    await env.send("موضوع")
    job = env.last_job()
    env.finish_job(job["id"], status="failed", error="خطای *عجیب* [x]")
    await env.press(BTN_STATUS)
    text = env.last()
    assert "آخرین درخواست: ویکی‌پدیا — ناموفق (شناسه " + job["id"] + ")" in text
    assert "علت: خطای ∗عجیب∗ ［x］" in text


async def test_cancel_button_variants(env: BotEnv) -> None:
    await env.press(BTN_WIKI)
    await env.send("موضوع")
    queued = env.last_job()
    await env.press(BTN_CANCEL_JOB)
    assert env.last() == f"درخواست {queued['id']} لغو شد."
    assert_main_menu(env.last_message())
    await env.press(BTN_CANCEL_JOB)
    assert env.last() == "درخواست فعالی برای لغو ندارید."


def make_callback(
    *,
    user: Any = 1001,
    chat: Any = 1001,
    chat_type: str = "private",
    data: Any = None,
    callback_id: Any = "cb1",
    message_id: Any = 50,
) -> dict[str, Any]:
    return {
        "id": callback_id,
        "from": {"id": user},
        "message": {"chat": {"id": chat, "type": chat_type}, "message_id": message_id},
        "data": data,
    }


async def test_callbacks_are_stale_and_never_enqueue(env: BotEnv) -> None:
    await env.bot.handle_callback(1, make_callback(user="x"))
    assert env.api.callbacks == []
    await env.bot.handle_callback(2, make_callback(chat=None))
    assert env.api.callbacks[-1] == ("cb1", "این دکمه در دسترس نیست.", True)
    await env.bot.handle_callback(3, make_callback(chat=-100, chat_type="group"))
    assert env.api.callbacks[-1] == ("cb1", "فقط در گفتگوی خصوصی قابل استفاده است.", True)
    await env.bot.handle_callback(4, make_callback(user=555, chat=555))
    assert env.api.callbacks[-1] == ("cb1", "دسترسی شما مجاز نیست.", True)
    count = len(env.api.callbacks)
    await env.bot.handle_callback(5, make_callback(data="yt:abc:v", callback_id=""))
    assert len(env.api.callbacks) == count
    await env.bot.handle_callback(6, make_callback(data="gh:q:abcd:1"))
    assert env.api.callbacks[-1] == (
        "cb1",
        "این دکمه دیگر فعال نیست؛ از دکمه‌های منوی پایین استفاده کنید.",
        True,
    )
    assert env.api.messages == []
    assert env.state.recent_jobs(1001, limit=5) == []


async def test_callback_answer_errors_are_suppressed(env: BotEnv) -> None:
    env.api.answer_error = BaleError("boom", code=500)
    await env.bot.handle_callback(1, make_callback(data="yt:abc:v"))
    assert env.api.messages == []
    assert env.state.recent_jobs(1001, limit=5) == []


def github_repo(**overrides: Any) -> Repo:
    base: dict[str, Any] = {
        "full_name": "owner/repo",
        "description": "Useful *tool*",
        "html_url": "https://github.com/owner/repo",
        "default_branch": "main",
        "stars": 10,
        "forks": 2,
        "language": "Python",
        "updated_at": "2025-01-02T03:04:05Z",
        "pushed_at": "2025-01-01T00:00:00Z",
        "license_name": "MIT",
        "archived": False,
        "fork": False,
        "open_issues": 1,
        "size_kb": 2048,
        "topics": ("cli", "tool"),
    }
    base.update(overrides)
    return Repo(**base)


def github_release(**overrides: Any) -> Release:
    base: dict[str, Any] = {
        "tag": "v1.0.0",
        "title": "Version 1.0",
        "html_url": "https://github.com/owner/repo/releases/tag/v1.0.0",
        "published_at": "2025-02-03T04:05:06Z",
        "prerelease": False,
        "body": "Notes for *v1*",
        "assets": (
            ReleaseAsset(
                name="tool.tar.gz",
                size=1000,
                download_url="https://github.com/owner/repo/releases/download/v1.0.0/tool.tar.gz",
            ),
            ReleaseAsset(
                name="huge.iso",
                size=999_999_999,
                download_url="https://github.com/owner/repo/releases/download/v1.0.0/huge.iso",
            ),
        ),
    }
    base.update(overrides)
    return Release(**base)


def test_github_ref_helpers() -> None:
    for text in (
        "https://github.com/owner/repo",
        "http://github.com/owner/repo/releases",
        "github.com/owner/repo",
        "www.github.com/owner/repo",
        "m.github.com/owner/repo",
        "owner/repo",
    ):
        assert _looks_like_github_ref(text) is True, text
    for text in ("yt-dlp", "machine learning", "owner / repo", "githublike"):
        assert _looks_like_github_ref(text) is False, text
    assert _clean_back({"query": "yt dlp", "page": 3}) == {"query": "yt dlp", "page": 3}
    assert _clean_back({"query": "  yt   dlp "}) == {"query": "yt dlp", "page": 1}
    assert _clean_back({"query": "", "page": 1}) is None
    assert _clean_back({"query": "a" * 301, "page": 1}) is None
    assert _clean_back({"query": "q", "page": 0}) is None
    assert _clean_back({"query": "q", "page": 11}) is None
    assert _clean_back({"query": "q", "page": True}) is None
    assert _clean_back({"query": "q", "page": "1"}) is None
    assert _clean_back({"cid": "abcd", "page": 1}) is None
    assert _clean_back("junk") is None
    assert _clean_back(None) is None
    assert _clean_ref_name(" main ") == "main"
    assert _clean_ref_name("v1.0") == "v1.0"
    for bad in (None, 5, "", "   ", "a" * 201, "a b", "a\nb", "a\x7fb"):
        assert _clean_ref_name(bad) is None, bad


async def test_github_input_validation(env: BotEnv) -> None:
    await env.press(BTN_GITHUB)
    assert "owner/repo" in env.last()
    await env.send("x" * 501)
    assert env.last() == "ورودی بیش از حد طولانی است."
    await env.send("https://gitlab.com/owner/repo")
    assert env.last() == "فقط نشانی‌های github.com پشتیبانی می‌شوند."
    await env.send("owner/repo/extra")
    assert env.last() == "نام مخزن باید به شکل owner/repo باشد."
    await env.send("a" * 301)
    assert env.last() == "عبارت جستجو بیش از حد طولانی است."
    assert env.github.search_calls == [] and env.github.repo_calls == []
    assert env.state.get_session(1001, 1001)["action"] == "input"

    env.github.search_result = RepoSearchPage(
        query="machine learning", page=1, total_count=1, items=(github_repo(),), has_next=False
    )
    await env.send("   machine    learning  ")
    assert env.github.search_calls[-1] == {"query": "machine learning", "page": 1, "per_page": 8}
    assert "جستجوی گیت‌هاب برای: machine learning" in env.last()


async def test_github_search_menu_and_pagination(env: BotEnv) -> None:
    env.github.search_result = RepoSearchPage(
        query="yt dlp",
        page=1,
        total_count=250,
        items=(github_repo(), github_repo(full_name="other/tool", description="", language="", archived=True)),
        has_next=True,
    )
    env.github.search_pages[("yt dlp", 2)] = RepoSearchPage(
        query="yt dlp", page=2, total_count=250, items=(github_repo(full_name="third/one"),), has_next=False
    )
    await env.press(BTN_GITHUB)
    await env.send("yt dlp")
    message = env.last_message()
    text = message.text
    assert "جستجوی گیت‌هاب برای: yt dlp" in text
    assert "صفحه 1 — حدود 250 مخزن پیدا شد" in text
    assert "1. `owner/repo`" in text
    assert "توضیحات: Useful ∗tool∗" in text
    assert "زبان: Python | ستاره: 10 | به‌روزرسانی: 2025-01-02" in text
    assert "2. `other/tool`" in text
    assert "توضیحات: بدون توضیحات" in text
    assert "ستاره: 10 | به‌روزرسانی: 2025-01-02 | آرشیو شده" in text
    assert "برای دیدن منوی دانلود هر مخزن، دکمه آن را از منوی پایین انتخاب کنید." in text
    assert markup_rows(message) == [["1. owner/repo"], ["2. other/tool"], ["صفحه بعد"], [MENU_HOME]]
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "gh_search"
    actions = session["payload"]["actions"]
    assert actions["1. owner/repo"] == {
        "op": "repo",
        "repo": "owner/repo",
        "back": {"query": "yt dlp", "page": 1},
    }
    assert actions["صفحه بعد"] == {"op": "search_page", "query": "yt dlp", "page": 2}

    before = len(env.api.messages)
    await env.press("صفحه بعد")
    assert len(env.api.messages) == before + 1
    edit_message = env.last_message()
    assert "صفحه 2 — حدود 250 مخزن پیدا شد" in edit_message.text
    assert "1. `third/one`" in edit_message.text
    assert env.github.search_calls[-1] == {"query": "yt dlp", "page": 2, "per_page": 8}
    assert markup_rows(edit_message) == [["1. third/one"], ["صفحه قبل"], [MENU_HOME]]
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "gh_search"
    assert session["payload"]["actions"]["صفحه قبل"] == {"op": "search_page", "query": "yt dlp", "page": 1}
    assert session["payload"]["actions"]["1. third/one"]["back"] == {"query": "yt dlp", "page": 2}

    await env.press("صفحه قبل")
    assert "صفحه 1 — حدود 250 مخزن پیدا شد" in env.last()
    assert markup_rows(env.last_message()) == [
        ["1. owner/repo"],
        ["2. other/tool"],
        ["صفحه بعد"],
        [MENU_HOME],
    ]

    env.github.search_pages[("nothing", 1)] = RepoSearchPage(
        query="nothing", page=1, total_count=0, items=(), has_next=False
    )
    await env.press(BTN_GITHUB)
    await env.send("nothing")
    empty = env.last_message()
    assert "صفحه 1" in empty.text and "حدود" not in empty.text
    assert "مخزنی برای این جستجو پیدا نشد. عبارت دیگری را امتحان کنید." in empty.text
    assert markup_rows(empty) == [[MENU_HOME]]


async def test_github_repo_menu_back_and_zip_enqueue(env: BotEnv) -> None:
    env.github.search_result = RepoSearchPage(
        query="yt dlp", page=2, total_count=250, items=(github_repo(),), has_next=False
    )
    env.set_actions(
        "gh_search",
        {
            "1. owner/repo": {"op": "repo", "repo": "owner/repo", "back": {"query": "yt dlp", "page": 2}},
        },
    )
    env.github.repo_result = github_repo()
    await env.press("1. owner/repo")
    assert env.github.repo_calls == ["owner/repo"]
    message = env.last_message()
    text = message.text
    assert "مخزن `owner/repo`" in text
    assert "توضیحات: Useful ∗tool∗" in text
    assert "زبان: Python | ستاره: 10 | فورک: 2" in text
    assert "موضوع‌ها: cli، tool" in text
    assert "شاخه پیش‌فرض: main | حجم تقریبی: 2.0 MB" in text
    assert "آخرین به‌روزرسانی: 2025-01-02 | آخرین ارسال: 2025-01-01" in text
    assert "مجوز: MIT | مسئله‌های باز: 1" in text
    assert "لینک: [مشاهده](https://github.com/owner/repo)" in text
    assert "یکی از گزینه‌های منوی پایین را انتخاب کنید:" in text
    assert markup_rows(message) == [
        ["دانلود کد ZIP (شاخه main)"],
        ["نسخه‌ها و فایل‌ها"],
        ["بازگشت به نتایج"],
        [MENU_HOME],
    ]
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "gh_repo"
    actions = session["payload"]["actions"]
    assert actions["دانلود کد ZIP (شاخه main)"] == {
        "op": "zip_branch",
        "repo": "owner/repo",
        "branch": "main",
    }
    assert actions["نسخه‌ها و فایل‌ها"] == {
        "op": "releases",
        "repo": "owner/repo",
        "page": 1,
        "repo_back": {"query": "yt dlp", "page": 2},
    }

    uid = await env.press("دانلود کد ZIP (شاخه main)")
    assert "دانلود کد ZIP ثبت شد: owner/repo (main)" in env.last()
    job = env.last_job()
    assert job["kind"] == "gh_zip"
    assert job["args"] == {"repo": "owner/repo", "ref_type": "branch", "ref": "main"}
    assert job["source_update_id"] == uid
    assert f"شناسه: {job['id']}" in env.last()
    assert f"دکمه «{BTN_STATUS}»" in env.last()
    assert markup_rows(env.last_message()) == [
        ["دانلود کد ZIP (شاخه main)"],
        ["نسخه‌ها و فایل‌ها"],
        ["بازگشت به نتایج"],
        [MENU_HOME],
    ]
    env.finish_job(job["id"])
    await env.press("دانلود کد ZIP (شاخه main)")
    assert env.last_job()["id"] != job["id"]
    env.finish_job(env.last_job()["id"])

    await env.press("بازگشت به نتایج")
    assert env.github.search_calls[-1] == {"query": "yt dlp", "page": 2, "per_page": 8}
    assert "صفحه 2 — حدود 250 مخزن پیدا شد" in env.last()
    assert env.state.get_session(1001, 1001)["action"] == "gh_search"


async def test_github_repo_menu_direct_link_has_no_back(env: BotEnv) -> None:
    env.github.repo_result = github_repo()
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo")
    assert markup_rows(env.last_message()) == [
        ["دانلود کد ZIP (شاخه main)"],
        ["نسخه‌ها و فایل‌ها"],
        [MENU_HOME],
    ]
    session = env.state.get_session(1001, 1001)
    assert session["payload"]["actions"]["نسخه‌ها و فایل‌ها"]["repo_back"] is None


async def test_github_releases_menu_detail_and_enqueue(env: BotEnv) -> None:
    env.github.repo_result = github_repo()
    release_one = github_release()
    release_two = github_release(
        tag="v0.9.0",
        title="Beta",
        html_url="https://github.com/owner/repo/releases/tag/v0.9.0",
        prerelease=True,
        assets=(),
    )
    env.github.releases = (release_one, release_two)
    env.github.tag_result = release_one
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases")
    assert env.github.release_calls[0] == {"repo": "owner/repo", "page": 1, "per_page": 6}
    message = env.last_message()
    text = message.text
    assert "نسخه‌های انتشار `owner/repo`" in text
    assert "صفحه 1" in text
    assert "1. Version 1.0" in text
    assert "تگ: v1.0.0 | تاریخ: 2025-02-03 | فایل‌ها: 2" in text
    assert "2. Beta" in text
    assert "تگ: v0.9.0 | تاریخ: 2025-02-03 | فایل‌ها: 0 | پیش‌انتشار" in text
    assert "برای دیدن فایل‌ها و دانلود، نسخه مورد نظر را از منوی پایین انتخاب کنید." in text
    assert markup_rows(message) == [
        ["1. Version 1.0"],
        ["2. Beta"],
        ["بازگشت به مخزن"],
        [MENU_HOME],
    ]
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "gh_releases"
    actions = session["payload"]["actions"]
    assert actions["1. Version 1.0"] == {
        "op": "release",
        "repo": "owner/repo",
        "tag": "v1.0.0",
        "page": 1,
        "repo_back": None,
    }
    assert actions["بازگشت به مخزن"] == {"op": "repo", "repo": "owner/repo", "back": None}

    await env.press("1. Version 1.0")
    assert env.github.tag_calls == [("owner/repo", "v1.0.0")]
    detail = env.last_message()
    assert "نسخه «Version 1.0» از `owner/repo`" in detail.text
    assert "تگ: v1.0.0 | تاریخ انتشار: 2025-02-03" in detail.text
    assert "لینک: [مشاهده](https://github.com/owner/repo/releases/tag/v1.0.0)" in detail.text
    assert "توضیحات:" in detail.text and "Notes for ∗v1∗" in detail.text
    assert "فایل‌های پیوست (2):" in detail.text
    assert "1. tool.tar.gz — 1000 بایت" in detail.text
    assert "1 فایل بزرگ‌تر از سقف مجاز دانلود (190.7 MB) است." in detail.text
    assert "huge.iso" not in detail.text.split("فایل بزرگ‌تر")[0].split("فایل‌های پیوست")[1]
    assert markup_rows(detail) == [
        ["دانلود tool.tar.gz (1000 بایت)"],
        ["دانلود کد منبع این نسخه (ZIP)"],
        ["بازگشت به نسخه‌ها"],
        [MENU_HOME],
    ]
    session = env.state.get_session(1001, 1001)
    assert session is not None and session["action"] == "gh_release"
    actions = session["payload"]["actions"]
    assert actions["دانلود tool.tar.gz (1000 بایت)"] == {
        "op": "asset",
        "repo": "owner/repo",
        "tag": "v1.0.0",
        "name": "tool.tar.gz",
        "url": "https://github.com/owner/repo/releases/download/v1.0.0/tool.tar.gz",
        "size": 1000,
    }
    assert actions["دانلود کد منبع این نسخه (ZIP)"] == {
        "op": "zip_tag",
        "repo": "owner/repo",
        "tag": "v1.0.0",
    }
    assert actions["بازگشت به نسخه‌ها"] == {
        "op": "releases",
        "repo": "owner/repo",
        "page": 1,
        "repo_back": None,
    }

    uid = await env.press("دانلود tool.tar.gz (1000 بایت)")
    assert "دانلود فایل انتشار ثبت شد: tool.tar.gz (owner/repo @\u200b v1.0.0)" in env.last()
    asset_job = env.last_job()
    assert asset_job["kind"] == "gh_asset"
    assert asset_job["args"] == {
        "repo": "owner/repo",
        "tag": "v1.0.0",
        "name": "tool.tar.gz",
        "url": "https://github.com/owner/repo/releases/download/v1.0.0/tool.tar.gz",
        "size": 1000,
    }
    assert asset_job["source_update_id"] == uid
    assert env.state.get_session(1001, 1001)["action"] == "gh_release"
    env.finish_job(asset_job["id"])

    await env.press("دانلود کد منبع این نسخه (ZIP)")
    assert "دانلود کد ZIP نسخه ثبت شد: owner/repo @\u200b v1.0.0" in env.last()
    zip_job = env.last_job()
    assert zip_job["kind"] == "gh_zip"
    assert zip_job["args"] == {"repo": "owner/repo", "ref_type": "tag", "ref": "v1.0.0"}
    env.finish_job(zip_job["id"])

    await env.press("بازگشت به نسخه‌ها")
    assert "نسخه‌های انتشار `owner/repo`" in env.last()
    assert env.state.get_session(1001, 1001)["action"] == "gh_releases"

    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases/tag/v1.0.0")
    assert env.github.tag_calls[-1] == ("owner/repo", "v1.0.0")
    assert "نسخه «Version 1.0» از `owner/repo`" in env.last()
    assert markup_rows(env.last_message())[1] == ["دانلود کد منبع این نسخه (ZIP)"]


async def test_github_releases_pagination_and_empty_pages(env: BotEnv) -> None:
    releases = tuple(github_release(tag=f"v{i}.0", title=f"Release {i}", assets=()) for i in range(1, 7))
    env.github.releases_pages[1] = releases
    env.github.releases_pages[2] = (github_release(tag="v0.1", title="Old", assets=()),)
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases")
    assert markup_rows(env.last_message())[-3:] == [
        ["صفحه بعد"],
        ["بازگشت به مخزن"],
        [MENU_HOME],
    ]
    await env.press("صفحه بعد")
    assert "صفحه 2" in env.last() and "1. Old" in env.last()
    assert markup_rows(env.last_message())[-4:] == [
        ["1. Old"],
        ["صفحه قبل"],
        ["بازگشت به مخزن"],
        [MENU_HOME],
    ]
    assert env.github.release_calls[-1] == {"repo": "owner/repo", "page": 2, "per_page": 6}
    await env.press("صفحه قبل")
    assert "صفحه 1" in env.last()

    env.set_actions(
        "gh_releases",
        {"x": {"op": "releases", "repo": "owner/repo", "page": 3, "repo_back": None}},
    )
    before = len(env.api.messages)
    await env.press("x")
    assert len(env.api.messages) == before + 1
    assert env.last() == "نسخه بیشتری وجود ندارد."
    assert markup_rows(env.last_message()) == [["x"], [MENU_HOME]]

    env.github.releases_pages[1] = ()
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases")
    edit_text = env.last()
    assert "این مخزن هنوز نسخه انتشار (Release) ندارد." in edit_text
    assert "از دکمه «بازگشت به مخزن» می‌توانید کد ZIP شاخه پیش‌فرض را دانلود کنید." in edit_text
    assert markup_rows(env.last_message()) == [["بازگشت به مخزن"], [MENU_HOME]]


async def test_github_release_without_assets_and_action_validation(env: BotEnv) -> None:
    env.github.releases = (github_release(assets=()),)
    env.github.tag_result = github_release(assets=())
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases")
    assert "فایل‌ها: 0" in env.last()
    await env.press("1. Version 1.0")
    detail = env.last()
    assert "این نسخه فایل پیوست ندارد؛ می‌توانید کد منبع همین نسخه را به صورت ZIP دانلود کنید." in detail
    assert markup_rows(env.last_message()) == [
        ["دانلود کد منبع این نسخه (ZIP)"],
        ["بازگشت به نسخه‌ها"],
        [MENU_HOME],
    ]

    env.set_actions(
        "gh_release",
        {
            "bad url": {
                "op": "asset",
                "repo": "owner/repo",
                "tag": "v2",
                "name": "badurl.bin",
                "url": "http://evil.example/badurl.bin",
                "size": 12,
            },
            "no name": {"op": "asset", "repo": "owner/repo", "tag": "v2", "name": "", "url": "https://github.com/o/r/a", "size": 1},
            "huge": {
                "op": "asset",
                "repo": "owner/repo",
                "tag": "v2",
                "name": "huge.bin",
                "url": "https://github.com/o/r/releases/download/v2/huge.bin",
                "size": 999_999_999,
            },
            "traversal": {
                "op": "asset",
                "repo": "owner/repo",
                "tag": "v2",
                "name": "../../dir/tool.bin",
                "url": "https://github.com/o/r/releases/download/v2/tool.bin",
                "size": 12,
            },
            "empty tag": {"op": "zip_tag", "repo": "owner/repo", "tag": ""},
            "bad page": {"op": "releases", "repo": "owner/repo", "page": 0},
            "bad release tag": {"op": "release", "repo": "owner/repo", "tag": "v 2", "page": 1},
            "bad repo": {"op": "repo", "repo": "bad name/repo"},
            "unknown": {"op": "nope"},
        },
    )
    for label in ("bad url", "no name", "empty tag", "bad repo"):
        await env.press(label)
        assert "این انتخاب دیگر معتبر نیست؛ دوباره" in env.last(), label
        assert env.last_rows()[-1] == [MENU_HOME]
    await env.press("huge")
    assert env.last() == "حجم این فایل از سقف مجاز دانلود بیشتر است."
    await env.press("bad page")
    assert "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید." in env.last()
    await env.press("bad release tag")
    assert "این انتخاب دیگر معتبر نیست؛ دوباره «گیت‌هاب» را از منوی پایین بزنید." in env.last()
    await env.press("unknown")
    assert env.last() == "این گزینه دیگر فعال نیست؛ از منوی پایین استفاده کنید."
    assert env.state.recent_jobs(1001, limit=5) == []

    env.set_actions("gh_release", {"traversal": {"op": "asset", "repo": "owner/repo", "tag": "v2", "name": "../../dir/tool.bin", "url": "https://github.com/o/r/releases/download/v2/tool.bin", "size": 12}})
    await env.press("traversal")
    job = env.last_job()
    assert job["kind"] == "gh_asset"
    assert job["args"]["name"] == "tool.bin"


async def test_github_screen_failures_keep_or_reset_keyboard(env: BotEnv) -> None:
    env.github.search_result = RepoSearchPage(
        query="q", page=1, total_count=1, items=(github_repo(),), has_next=False
    )
    env.github.repo_result = github_repo()
    env.github.releases = (github_release(),)
    await env.press(BTN_GITHUB)
    await env.send("q")
    assert markup_rows(env.last_message()) == [["1. owner/repo"], [MENU_HOME]]

    env.github.repo_error = GitHubError("مخزن پیدا نشد یا عمومی نیست.")
    await env.press("1. owner/repo")
    assert env.last() == "مخزن پیدا نشد یا عمومی نیست."
    assert markup_rows(env.last_message()) == [["1. owner/repo"], [MENU_HOME]]
    assert env.state.get_session(1001, 1001)["action"] == "gh_search"
    env.github.repo_error = None

    await env.press("1. owner/repo")
    assert env.state.get_session(1001, 1001)["action"] == "gh_repo"
    env.github.release_error = GitHubError("مخزن پیدا نشد یا عمومی نیست.")
    await env.press("نسخه‌ها و فایل‌ها")
    assert env.last() == "مخزن پیدا نشد یا عمومی نیست."
    assert env.last_rows() == [
        ["دانلود کد ZIP (شاخه main)"],
        ["نسخه‌ها و فایل‌ها"],
        ["بازگشت به نتایج"],
        [MENU_HOME],
    ]
    env.github.release_error = None

    await env.press("نسخه‌ها و فایل‌ها")
    assert env.state.get_session(1001, 1001)["action"] == "gh_releases"
    env.github.tag_error = GitHubError("این نسخه در گیت‌هاب پیدا نشد.")
    await env.press("1. Version 1.0")
    assert env.last() == "این نسخه در گیت‌هاب پیدا نشد."
    assert env.last_rows()[0] == ["1. Version 1.0"]
    env.github.tag_error = None

    env.github.search_error = GitHubError("محدودیت یا ممنوعیت درخواست از گیت‌هاب؛ کمی بعد دوباره تلاش کنید.")
    await env.press(BTN_GITHUB)
    await env.send("q")
    assert env.last() == "محدودیت یا ممنوعیت درخواست از گیت‌هاب؛ کمی بعد دوباره تلاش کنید."
    assert_main_menu(env.last_message())
    env.github.search_error = None

    env.github.repo_error = GitHubError("مخزن پیدا نشد یا عمومی نیست.")
    await env.press(BTN_GITHUB)
    await env.send("owner/missing")
    assert env.last() == "مخزن پیدا نشد یا عمومی نیست."
    assert_main_menu(env.last_message())
    env.github.repo_error = None

    env.github.release_error = GitHubError("مخزن پیدا نشد یا عمومی نیست.")
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/missing/releases")
    assert env.last() == "مخزن پیدا نشد یا عمومی نیست."
    assert_main_menu(env.last_message())
    env.github.release_error = None

    env.github.tag_error = GitHubError("این نسخه در گیت‌هاب پیدا نشد.")
    await env.press(BTN_GITHUB)
    await env.send("https://github.com/owner/repo/releases/tag/v9")
    assert env.last() == "این نسخه در گیت‌هاب پیدا نشد."
    assert_main_menu(env.last_message())


async def test_github_queue_error_and_duplicate_inside_repo_screen(env: BotEnv) -> None:
    env.github.repo_result = github_repo()
    await env.press(BTN_GITHUB)
    await env.send("owner/repo")
    assert env.state.get_session(1001, 1001)["action"] == "gh_repo"
    repo_session_rows = env.last_rows()

    await env.press(BTN_WIKI)
    await env.send("existing")
    existing = env.last_job()
    await env.press(BTN_GITHUB)
    await env.send("owner/repo")
    await env.press("دانلود کد ZIP (شاخه main)")
    assert "یک درخواست شما در حال انجام است" in env.last()
    assert env.last_rows() == repo_session_rows
    assert env.state.get_session(1001, 1001)["action"] == "gh_repo"
    assert len(env.state.recent_jobs(1001, limit=10)) == 1
    env.finish_job(existing["id"])

    await env.press("دانلود کد ZIP (شاخه main)", update_id=42)
    job = env.last_job()
    assert f"شناسه: {job['id']}" in env.last()
    env.finish_job(job["id"])
    await env.press("دانلود کد ZIP (شاخه main)", update_id=42)
    assert env.last() == "این درخواست قبلاً ثبت شده است."
    assert env.last_rows() == repo_session_rows
    assert len(env.state.recent_jobs(1001, limit=10)) == 2


async def test_yt_result_actions_validation_and_enqueue(env: BotEnv) -> None:
    missing = env.state.add_choice(
        user_id=1001, chat_id=1001, kind="other", value={"url": "https://youtu.be/dQw4w9WgXcQ", "title": "T"}
    )
    env.set_actions(
        "yt_results",
        {
            "missing": {"op": "yt", "cid": "nope", "mode": "v"},
            "wrong kind": {"op": "yt", "cid": missing, "mode": "v"},
            "bad mode": {"op": "yt", "cid": missing, "mode": "x"},
        },
    )
    yt_rows = [["missing"], ["wrong kind"], ["bad mode"], [MENU_HOME]]
    await env.press("missing")
    assert "این انتخاب منقضی شده است؛ دوباره «جستجوی یوتیوب» را از منوی پایین بزنید." in env.last()
    assert env.last_rows() == yt_rows
    await env.press("wrong kind")
    assert "این انتخاب منقضی شده است؛ دوباره «جستجوی یوتیوب» را از منوی پایین بزنید." in env.last()
    await env.press("bad mode")
    assert env.last() == "این گزینه دیگر فعال نیست؛ از منوی پایین استفاده کنید."
    assert env.last_rows() == yt_rows

    for value in ({"url": "https://evil.example/watch?v=dQw4w9WgXcQ"}, {"url": 123}, {}):
        bad = env.state.add_choice(user_id=1001, chat_id=1001, kind="yt", value=value)
        env.set_actions("yt_results", {"tap": {"op": "yt", "cid": bad, "mode": "v"}})
        await env.press("tap")
        assert "این انتخاب دیگر معتبر نیست؛ دوباره «جستجوی یوتیوب» را از منوی پایین بزنید." in env.last()
        assert env.state.get_choice(bad, user_id=1001, chat_id=1001) is None
    assert env.state.recent_jobs(1001, limit=5) == []

    env.state.set_quality(1001, "720")
    video_choice = env.state.add_choice(
        user_id=1001,
        chat_id=1001,
        kind="yt",
        value={"url": "https://youtu.be/dQw4w9WgXcQ", "title": "My *Video*"},
    )
    env.set_actions("yt_results", {"ویدیو 1": {"op": "yt", "cid": video_choice, "mode": "v"}})
    uid = await env.press("ویدیو 1")
    reply = env.last()
    assert "دانلود ویدیو ثبت شد: My ∗Video∗" in reply
    assert f"دکمه «{BTN_STATUS}»" in reply
    job = env.last_job()
    assert job["kind"] == "youtube"
    assert job["args"] == {
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "kind": "video",
        "quality": "720",
    }
    assert job["source_update_id"] == uid
    assert env.state.get_choice(video_choice, user_id=1001, chat_id=1001) is None
    assert env.last_rows() == [["ویدیو 1"], [MENU_HOME]]
    env.finish_job(job["id"])

    audio_choice = env.state.add_choice(
        user_id=1001,
        chat_id=1001,
        kind="yt",
        value={"url": "https://www.youtube.com/watch?v=abcdefghijk", "title": ""},
    )
    env.set_actions("yt_results", {"صدا 1": {"op": "yt", "cid": audio_choice, "mode": "a"}})
    await env.press("صدا 1")
    audio_job = env.last_job()
    assert audio_job["args"]["kind"] == "audio"
    assert audio_job["args"]["quality"] == "best"
    assert "دانلود صدا ثبت شد: ویدیوی یوتیوب" in env.last()
    assert env.state.get_choice(audio_choice, user_id=1001, chat_id=1001) is None


async def test_yt_result_choice_scoped_and_queue_error_keeps_choice(env: BotEnv) -> None:
    foreign = env.state.add_choice(
        user_id=2002, chat_id=2002, kind="yt", value={"url": "https://youtu.be/dQw4w9WgXcQ", "title": "T"}
    )
    env.set_actions("yt_results", {"tap": {"op": "yt", "cid": foreign, "mode": "v"}})
    await env.press("tap")
    assert "این انتخاب منقضی شده است" in env.last()
    assert env.state.get_choice(foreign, user_id=2002, chat_id=2002) is not None

    await env.press(BTN_WIKI)
    await env.send("existing")
    existing = env.last_job()
    choice_id = env.state.add_choice(
        user_id=1001, chat_id=1001, kind="yt", value={"url": "https://youtu.be/dQw4w9WgXcQ", "title": "T"}
    )
    env.set_actions("yt_results", {"tap": {"op": "yt", "cid": choice_id, "mode": "v"}})
    await env.press("tap")
    assert "یک درخواست شما در حال انجام است" in env.last()
    assert env.last_rows() == [["tap"], [MENU_HOME]]
    assert env.state.get_choice(choice_id, user_id=1001, chat_id=1001) is not None
    env.finish_job(existing["id"])
    await env.press("tap")
    assert "دانلود ویدیو ثبت شد" in env.last()
    assert env.state.get_choice(choice_id, user_id=1001, chat_id=1001) is None


async def test_screen_session_unknown_label_and_menu_override(env: BotEnv) -> None:
    env.set_actions("gh_repo", {"x": {"op": "repo", "repo": "owner/repo", "back": None}})
    await env.send("not a button")
    assert env.last() == "گزینه نامعتبر است؛ از دکمه‌های منوی پایین استفاده کنید."
    assert env.last_rows() == [["x"], [MENU_HOME]]
    await env.press(BTN_YT_SEARCH)
    assert env.state.get_session(1001, 1001)["action"] == "input"
    await env.send("x")
    assert "درخواست ثبت شد." in env.last()
    assert env.state.recent_jobs(1001, limit=1)[0]["kind"] == "yt_search"
    assert_main_menu(env.last_message())


async def test_handle_update_dispatches_message_and_callback(env: BotEnv) -> None:
    await env.bot.handle_update(
        1,
        {"update_id": 1, "message": {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}, "text": "/id"}},
    )
    assert env.last() == "شناسه کاربری شما: 1001\nشناسه گفتگو: 1001"
    await env.bot.handle_update(2, {"update_id": 2, "callback_query": make_callback(data="yt:abc:v")})
    assert env.api.callbacks[-1] == (
        "cb1",
        "این دکمه دیگر فعال نیست؛ از دکمه‌های منوی پایین استفاده کنید.",
        True,
    )
    await env.bot.handle_update(3, {"update_id": 3, "edited_message": {}})
    await env.bot.handle_update(4, {"update_id": 4})
    await env.bot.handle_update(5, {"update_id": 5, "message": "junk", "callback_query": 5})


async def test_handle_update_error_mapping(env: BotEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unauthorized(chat_id: int, text: str, **kwargs: Any) -> None:
        raise BaleError("expired", code=401)

    monkeypatch.setattr(env.bot, "_reply", unauthorized)
    with pytest.raises(BotFatalError):
        await env.bot.handle_update(1, {"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "text": "/start"}})

    async def server_error(chat_id: int, text: str, **kwargs: Any) -> None:
        raise BaleError("server", code=500)

    monkeypatch.setattr(env.bot, "_reply", server_error)
    await env.bot.handle_update(2, {"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "text": "/start"}})

    async def crash(update_id: int, message: dict[str, Any]) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(env.bot, "handle_message", crash)
    await env.bot.handle_update(3, {"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "text": "/start"}})


async def test_drain_pending_processes_and_marks(env: BotEnv) -> None:
    updates = [
        {"update_id": 10, "message": {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}, "text": "/id"}},
        {"update_id": 11, "message": {"from": {"id": 2002}, "chat": {"id": 2002, "type": "private"}, "text": "/id"}},
    ]
    env.state.store_updates(updates)
    assert env.state.offset == 12
    await env.bot.drain_pending(time.monotonic() + 100)
    assert env.state.pending_updates() == []
    assert env.state.offset == 12
    assert env.api.texts == [
        "شناسه کاربری شما: 1001\nشناسه گفتگو: 1001",
        "شناسه کاربری شما: 2002\nشناسه گفتگو: 2002",
    ]


async def test_drain_pending_stops_near_deadline_and_on_fatal(
    env: BotEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.state.store_updates(
        [
            {"update_id": 10, "message": {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}, "text": "/id"}},
            {"update_id": 11, "message": {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"}, "text": "/id"}},
        ]
    )
    await env.bot.drain_pending(time.monotonic() + 0.5)
    assert len(env.state.pending_updates()) == 2
    assert env.api.messages == []

    env.manager.fatal_error = "bale_auth"
    await env.bot.drain_pending(time.monotonic() + 100)
    assert len(env.state.pending_updates()) == 2

    env.manager.fatal_error = None

    async def fatal_reply(chat_id: int, text: str, **kwargs: Any) -> None:
        raise BotFatalError("bale_auth")

    monkeypatch.setattr(env.bot, "_reply", fatal_reply)
    with pytest.raises(BotFatalError):
        await env.bot.drain_pending(time.monotonic() + 100)
    assert len(env.state.pending_updates()) == 2


def make_run_env(
    make_config: Any,
    *,
    telegram: FakeTelegram | None = None,
    youtube: FakeYouTube | None = None,
    **config_overrides: Any,
) -> dict[str, Any]:
    config = make_config(**config_overrides)
    state = State(config.state_path)
    api = FakeAPI()
    delivery = Delivery(api, upload_limit=config.upload_limit, photo_upload_limit=config.photo_upload_limit)
    telegram = telegram or FakeTelegram()
    youtube = youtube or FakeYouTube()
    services = Services(
        youtube=youtube,
        search=FakeSearch(),
        telegram=telegram,
        reader=FakeReader(),
        wiki=FakeWiki(),
        rss=FakeRSS(),
        github=FakeGitHub(),
    )
    return {
        "config": config,
        "state": state,
        "api": api,
        "delivery": delivery,
        "telegram": telegram,
        "youtube": youtube,
        "services": services,
    }


async def idle_provider(api: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
    await asyncio.sleep(0.05)
    return []


@pytest.mark.parametrize(
    ("segment_seconds", "deadline_offset"),
    [(0.5, None), (60.0, -5.0), (60.0, 4.0)],
)
async def test_run_bot_skips_or_clips_session(
    make_config: Any, segment_seconds: float, deadline_offset: float | None
) -> None:
    run_env = make_run_env(make_config)
    try:
        deadline = time.time() + deadline_offset if deadline_offset is not None else None
        rc = await run_bot(
            run_env["config"],
            segment_seconds=segment_seconds,
            deadline_epoch=deadline,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
        )
        assert rc == EXIT_OK
        if segment_seconds <= 1.0 or (deadline_offset is not None and deadline_offset < 0):
            assert run_env["api"].started is False
            assert run_env["api"].get_updates_calls == []
        else:
            assert run_env["api"].started is True
            assert run_env["api"].get_updates_calls == []
            assert run_env["telegram"].started is True
            assert run_env["telegram"].closed is True
        assert run_env["api"].closed is False
    finally:
        run_env["state"].close()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (BaleError("x", code=401), EXIT_FATAL),
        (BaleError("x", code=403), EXIT_FATAL),
        (BaleError("x", code=500), EXIT_TRANSIENT),
        (BaleError("x", code=429), EXIT_TRANSIENT),
    ],
)
async def test_run_bot_get_me_errors(make_config: Any, error: Exception, expected: int) -> None:
    run_env = make_run_env(make_config)
    run_env["api"].get_me_error = error
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.1,
        )
        assert rc == expected
        assert run_env["telegram"].started is False
        assert run_env["api"].get_updates_calls == []
    finally:
        run_env["state"].close()


async def test_run_bot_get_me_non_dict_is_transient(make_config: Any) -> None:
    run_env = make_run_env(make_config)
    run_env["api"].get_me_result = ["bad"]
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
        )
        assert rc == EXIT_TRANSIENT
    finally:
        run_env["state"].close()


async def test_run_bot_delete_commands_error_is_suppressed(make_config: Any) -> None:
    run_env = make_run_env(make_config)
    run_env["api"].delete_commands_error = BaleError("no", code=500)
    run_env["api"].update_provider = idle_provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=6.3,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_OK
        assert run_env["api"].commands_deleted is False
        assert run_env["api"].get_updates_calls
        assert run_env["telegram"].started and run_env["telegram"].closed
    finally:
        run_env["state"].close()


async def test_run_bot_deletes_commands(make_config: Any) -> None:
    run_env = make_run_env(make_config)
    run_env["api"].update_provider = idle_provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=6.3,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_OK
        assert run_env["api"].commands_deleted is True
    finally:
        run_env["state"].close()


async def test_run_bot_telegram_start_auth_and_invalid_errors(make_config: Any) -> None:
    for error, expected, attempts in (
        (TelegramAuthError("نشست"), EXIT_FATAL, 1),
        (TelegramError("نامعتبر", retryable=False), EXIT_FATAL, 1),
        (ValueError("odd"), EXIT_FATAL, 1),
    ):
        telegram = FakeTelegram()
        telegram.start_error = error
        run_env = make_run_env(make_config, telegram=telegram)
        try:
            rc = await run_bot(
                run_env["config"],
                segment_seconds=30,
                state=run_env["state"],
                api=run_env["api"],
                delivery=run_env["delivery"],
                services=run_env["services"],
            )
            assert rc == expected
            assert telegram.start_attempts == attempts
            assert run_env["api"].get_updates_calls == []
            assert telegram.closed is False
        finally:
            run_env["state"].close()


async def test_run_bot_telegram_start_retryable_exhausted(
    make_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float, stop_at: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(bot_module, "_retry_sleep", fake_sleep)
    telegram = FakeTelegram()
    telegram.start_error = TelegramError("موقت", retryable=True)
    run_env = make_run_env(make_config, telegram=telegram)
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
        )
        assert rc == EXIT_TRANSIENT
        assert telegram.start_attempts == 2
        assert slept == [3.0]
        assert run_env["api"].get_updates_calls == []
    finally:
        run_env["state"].close()


async def test_run_bot_telegram_start_retryable_then_success(
    make_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FlakyTelegram(FakeTelegram):
        async def start(self) -> None:
            self.start_attempts += 1
            if self.start_attempts == 1:
                raise TelegramError("موقت", retryable=True)
            self.started = True

    async def fake_sleep(seconds: float, stop_at: float) -> None:
        return None

    monkeypatch.setattr(bot_module, "_retry_sleep", fake_sleep)
    telegram = FlakyTelegram()
    run_env = make_run_env(make_config, telegram=telegram)
    run_env["api"].update_provider = idle_provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=6.3,
            state=run_env["state"],
            api=run_env["api"],
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_OK
        assert telegram.start_attempts == 2
        assert telegram.started and telegram.closed
        assert run_env["api"].get_updates_calls
    finally:
        run_env["state"].close()


async def test_run_bot_polls_offsets_and_handles_pending_then_auth_fatal(make_config: Any) -> None:
    run_env = make_run_env(make_config)
    api = run_env["api"]
    state = run_env["state"]
    offsets: list[int | None] = []

    async def provider(api_: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        offsets.append(offset)
        if len(offsets) == 1:
            return [
                {
                    "update_id": 50,
                    "message": {
                        "from": {"id": 1001},
                        "chat": {"id": 1001, "type": "private"},
                        "text": "/id",
                    },
                }
            ]
        raise BaleError("revoked", code=401)

    api.update_provider = provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=state,
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_FATAL
        assert offsets == [None, 51]
        assert state.offset == 51
        assert state.pending_updates() == []
        assert api.texts == ["شناسه کاربری شما: 1001\nشناسه گفتگو: 1001"]
        assert run_env["telegram"].started and run_env["telegram"].closed
    finally:
        state.close()


async def test_run_bot_polling_error_retries_then_403_fatal(
    make_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float, stop_at: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(bot_module, "_retry_sleep", fake_sleep)
    run_env = make_run_env(make_config)
    api = run_env["api"]

    async def provider(api_: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        if len(api_.get_updates_calls) == 1:
            raise BaleError("busy", code=500)
        raise BaleError("forbidden", code=403)

    api.update_provider = provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=run_env["state"],
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_FATAL
        assert slept == [5.0]
        assert len(api.get_updates_calls) == 2
    finally:
        run_env["state"].close()


async def test_run_bot_polling_500_then_success_until_deadline(
    make_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_sleep(seconds: float, stop_at: float) -> None:
        return None

    monkeypatch.setattr(bot_module, "_retry_sleep", fake_sleep)
    run_env = make_run_env(make_config)
    api = run_env["api"]
    calls = 0

    async def provider(api_: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BaleError("temporary", code=502)
        await asyncio.sleep(0.02)
        return []

    api.update_provider = provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=6.2,
            state=run_env["state"],
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_OK
        assert len(api.get_updates_calls) >= 2
    finally:
        run_env["state"].close()


async def test_run_bot_bot_fatal_error_during_drain_keeps_update(
    make_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_env = make_run_env(make_config)
    api = run_env["api"]
    state = run_env["state"]
    state.store_updates(
        [
            {
                "update_id": 9,
                "message": {
                    "from": {"id": 1001},
                    "chat": {"id": 1001, "type": "private"},
                    "text": "/id",
                },
            }
        ]
    )

    async def deny(chat_id: int, text: str, *, reply_markup: Any = None) -> None:
        raise BaleError("expired", code=401)

    monkeypatch.setattr(api, "send_message", deny)
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=state,
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_FATAL
        assert api.get_updates_calls == []
        assert len(state.pending_updates()) == 1
        assert state.offset == 10
        assert run_env["telegram"].closed is True
    finally:
        state.close()


async def test_run_bot_worker_fatal_stops_session(make_config: Any) -> None:
    telegram = FakeTelegram()
    telegram.error = TelegramAuthError("نشست تلگرام منقضی شده")
    run_env = make_run_env(make_config, telegram=telegram)
    api = run_env["api"]
    state = run_env["state"]
    job_id, _ = state.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="tg",
        args={"url": "https://t.me/examplechannel", "count": 2},
        queue_max=run_env["config"].queue_max,
        hourly_limit=run_env["config"].hourly_job_limit,
    )

    async def provider(api_: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        await asyncio.sleep(0.01)
        return []

    api.update_provider = provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=30,
            state=state,
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
        assert rc == EXIT_FATAL
        job = state.get_job(job_id)
        assert job["status"] == "failed"
        assert "نشست تلگرام منقضی شده" in job["error"]
        assert any("انجام درخواست ناموفق بود" in text for text in api.texts)
        assert telegram.started and telegram.closed
    finally:
        state.close()


async def test_run_bot_recovers_interrupted_job(make_config: Any) -> None:
    from bale_bot.services.youtube import SearchItem

    youtube = FakeYouTube()
    youtube.search_items = [
        SearchItem(
            video_id="dQw4w9WgXcQ",
            title="Recovered",
            duration=61,
            uploader="Chan",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
    ]
    run_env = make_run_env(make_config, youtube=youtube)
    api = run_env["api"]
    state = run_env["state"]
    job_id, _ = state.enqueue(
        user_id=1001,
        chat_id=1001,
        kind="yt_search",
        args={"query": "revived"},
        queue_max=run_env["config"].queue_max,
        hourly_limit=run_env["config"].hourly_job_limit,
    )
    assert state.claim_job(job_id) is True
    api.update_provider = idle_provider
    try:
        rc = await run_bot(
            run_env["config"],
            segment_seconds=6.3,
            state=state,
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=2.0,
        )
        assert rc == EXIT_OK
        job = state.get_job(job_id)
        assert job["status"] == "done"
        assert job["attempts"] == 2
        assert youtube.search_calls == ["revived"]
        assert any("نتایج جستجوی یوتیوب" in text for text in api.texts)
    finally:
        state.close()


async def test_run_bot_cancellation_returns_ok_and_closes(make_config: Any) -> None:
    run_env = make_run_env(make_config)
    api = run_env["api"]
    started = asyncio.Event()

    async def forever(api_: FakeAPI, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        started.set()
        await asyncio.Event().wait()
        return []

    api.update_provider = forever
    task = asyncio.create_task(
        run_bot(
            run_env["config"],
            segment_seconds=60,
            state=run_env["state"],
            api=api,
            delivery=run_env["delivery"],
            services=run_env["services"],
            shutdown_grace=0.5,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        rc = await asyncio.wait_for(task, timeout=3)
        assert rc == EXIT_OK
        assert api.get_updates_calls
        assert run_env["telegram"].started and run_env["telegram"].closed
    finally:
        if not task.done():
            task.cancel()
        run_env["state"].close()


# ------------------------- __main__ tests -------------------------

ENV_KEYS = (
    "BALE_BOT_TOKEN",
    "ALLOWED_USER_IDS",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "TELEGRAM_SESSION",
    "STATE_ENCRYPTION_KEY",
    "STATE_DIR",
    "TEMP_ROOT",
    "BOT_ENABLED",
    "SEGMENT_SECONDS",
    "BOT_DEADLINE_EPOCH",
    "TELEGRAM_PROXY",
    "YOUTUBE_PROXY",
    "YOUTUBE_COOKIES",
    "GOOGLE_API_KEY",
    "GOOGLE_CSE_ID",
    "GITHUB_TOKEN",
)


def clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def set_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "BALE_BOT_TOKEN": "123456:ABCdef_token-123",
        "ALLOWED_USER_IDS": "1001, 2002",
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
        "TELEGRAM_SESSION": "x" * 120,
        "STATE_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "STATE_DIR": str(tmp_path / "state"),
        "TEMP_ROOT": str(tmp_path / "temp"),
    }
    env.update(overrides)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env


def test_main_generate_key(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main_module.main(["--generate-key"])
    assert rc == EXIT_OK
    raw = capsys.readouterr().out.strip()
    assert len(raw) == 44
    assert Fernet(raw.encode("ascii")).decrypt(Fernet(raw.encode("ascii")).encrypt(b"x")) == b"x"


def test_main_disabled_skips_config(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    clear_env(monkeypatch)
    monkeypatch.setenv("BOT_ENABLED", "false")
    assert main_module.main([]) == EXIT_OK
    assert "غیرفعال" in capsys.readouterr().err


def test_main_check_config_overrides_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_env(monkeypatch)
    monkeypatch.setenv("BOT_ENABLED", "false")
    assert main_module.main(["--check-config"]) == EXIT_CONFIG
    assert "خطای تنظیمات" in capsys.readouterr().err

    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path, BOT_ENABLED="0")
    assert main_module.main(["--check-config"]) == EXIT_OK
    assert "تنظیمات معتبر است." in capsys.readouterr().out


def test_main_invalid_config(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    clear_env(monkeypatch)
    assert main_module.main([]) == EXIT_CONFIG
    assert "خطای تنظیمات" in capsys.readouterr().err


def test_main_invalid_segment_and_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path)
    assert main_module.main(["--segment-seconds", "0"]) == EXIT_CONFIG
    assert "مدت بخش اجرا" in capsys.readouterr().err
    assert main_module.main(["--segment-seconds", "21601"]) == EXIT_CONFIG
    assert "مدت بخش اجرا" in capsys.readouterr().err
    assert main_module.main(["--segment-seconds", "-5"]) == EXIT_CONFIG
    assert "مدت بخش اجرا" in capsys.readouterr().err
    assert main_module.main(["--segment-seconds", "100", "--deadline-epoch", "-1"]) == EXIT_CONFIG
    assert "مهلت جلسه نامعتبر" in capsys.readouterr().err


def test_main_past_deadline_exits_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path)
    assert main_module.main(["--deadline-epoch", str(time.time() - 5)]) == EXIT_OK
    assert "به پایان رسیده" in capsys.readouterr().err


def test_main_invokes_run_bot_with_env_and_args(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path, SEGMENT_SECONDS="120", BOT_DEADLINE_EPOCH=str(time.time() + 5000))
    captured: list[dict[str, Any]] = []

    async def fake_run_bot(config: Any, *, segment_seconds: float, deadline_epoch: float | None) -> int:
        captured.append({"config": config, "segment": segment_seconds, "deadline": deadline_epoch})
        return 7

    monkeypatch.setattr(main_module, "run_bot", fake_run_bot)
    assert main_module.main([]) == 7
    assert captured[0]["segment"] == 120.0
    assert captured[0]["deadline"] == float(os.environ["BOT_DEADLINE_EPOCH"])
    assert captured[0]["config"].bot_token == "123456:ABCdef_token-123"

    captured.clear()
    assert main_module.main(["--segment-seconds", "90", "--deadline-epoch", str(time.time() + 1000)]) == 7
    assert captured[0]["segment"] == 90.0
    assert captured[0]["deadline"] is not None and captured[0]["deadline"] > time.time()


def test_main_default_segment_and_bad_env_numbers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path, SEGMENT_SECONDS="abc", BOT_DEADLINE_EPOCH="xyz")
    captured: list[dict[str, Any]] = []

    async def fake_run_bot(config: Any, *, segment_seconds: float, deadline_epoch: float | None) -> int:
        captured.append({"segment": segment_seconds, "deadline": deadline_epoch})
        return EXIT_OK

    monkeypatch.setattr(main_module, "run_bot", fake_run_bot)
    assert main_module.main([]) == EXIT_OK
    assert captured == [{"segment": 3300.0, "deadline": None}]

    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path, BOT_DEADLINE_EPOCH="-3")
    assert main_module.main([]) == EXIT_CONFIG


def test_main_keyboard_interrupt_returns_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path)

    async def interrupted(config: Any, *, segment_seconds: float, deadline_epoch: float | None) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "run_bot", interrupted)
    assert main_module.main(["--segment-seconds", "10"]) == EXIT_OK


def test_main_run_cancelled_returns_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clear_env(monkeypatch)
    set_env(monkeypatch, tmp_path)

    async def cancelled(config: Any, *, segment_seconds: float, deadline_epoch: float | None) -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "run_bot", cancelled)
    assert main_module.main(["--segment-seconds", "10"]) == EXIT_OK


def test_build_parser_defaults_and_env_float(monkeypatch: pytest.MonkeyPatch) -> None:
    args = main_module.build_parser().parse_args([])
    assert args.segment_seconds is None
    assert args.deadline_epoch is None
    assert args.log_level == "INFO"
    assert args.check_config is False
    assert args.generate_key is False
    monkeypatch.delenv("TEST_FLOAT", raising=False)
    assert main_module._env_float("TEST_FLOAT") is None
    monkeypatch.setenv("TEST_FLOAT", "  12.5 ")
    assert main_module._env_float("TEST_FLOAT") == 12.5
    monkeypatch.setenv("TEST_FLOAT", "nope")
    assert main_module._env_float("TEST_FLOAT") is None
