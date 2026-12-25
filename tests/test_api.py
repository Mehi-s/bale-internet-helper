from __future__ import annotations

from pathlib import Path
from typing import Any

import aiohttp
import pytest

from bale_bot.api import BaleAPI, BaleError


class JSONResponse:
    def __init__(self, body: Any, *, error: Exception | None = None) -> None:
        self.body = body
        self.error = error

    async def __aenter__(self) -> JSONResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        if self.error is not None:
            raise self.error
        return self.body


class FakeSession:
    def __init__(self, results: list[Any]) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> JSONResponse:
        self.calls.append({"url": url, **kwargs})
        result = self.results.pop(0) if self.results else {"ok": True, "result": {"message_id": 1}}
        if isinstance(result, Exception):
            raise result
        return JSONResponse(result)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("bale_bot.api.asyncio.sleep", fake_sleep)
    return slept


def test_parse_success_and_errors() -> None:
    assert BaleAPI._parse("sendMessage", {"ok": True, "result": {"message_id": 5}}) == {"message_id": 5}
    with pytest.raises(BaleError) as exc:
        BaleAPI._parse("sendMessage", {"ok": False, "error_code": 429, "description": "slow down", "parameters": {"retry_after": 7}})
    err = exc.value
    assert err.code == 429 and err.retry_after == 7 and err.retryable is True
    assert err.description == "slow down"
    with pytest.raises(BaleError) as exc2:
        BaleAPI._parse("sendMessage", {"ok": False, "error_code": 500, "description": "x" * 500})
    assert exc2.value.retryable is True and len(exc2.value.description) == 300
    with pytest.raises(BaleError) as exc3:
        BaleAPI._parse("sendMessage", {"ok": False, "error_code": 400})
    assert exc3.value.retryable is False and exc3.value.code == 400
    with pytest.raises(BaleError) as exc4:
        BaleAPI._parse("sendMessage", {"ok": False, "error_code": "bad", "parameters": "bad"})
    assert exc4.value.code is None and exc4.value.retry_after is None and exc4.value.retryable is False
    with pytest.raises(BaleError) as exc5:
        BaleAPI._parse("sendMessage", ["not", "a", "dict"])
    assert exc5.value.retryable is True


async def test_get_me_retries_safe_errors(no_sleep: list[float]) -> None:
    session = FakeSession(
        [
            {"ok": False, "error_code": 502, "description": "bad gateway"},
            aiohttp.ClientError("connection reset"),
            {"ok": True, "result": {"id": 1}},
        ]
    )
    api = BaleAPI("123:secret-token", session=session)  # type: ignore[arg-type]
    assert await api.get_me() == {"id": 1}
    assert len(session.calls) == 3
    assert session.calls[0]["url"] == "https://tapi.bale.ai/bot123:secret-token/getMe"
    assert "secret-token" not in repr(api)


async def test_get_me_retry_exhausted_and_invalid_result(no_sleep: list[float]) -> None:
    session = FakeSession([aiohttp.ClientError("x")] * 5)
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    with pytest.raises(BaleError) as exc:
        await api.get_me()
    assert exc.value.retryable is True
    assert len(session.calls) == 5
    session2 = FakeSession([{"ok": True, "result": "not-a-dict"}])
    api2 = BaleAPI("123:t", session=session2)  # type: ignore[arg-type]
    with pytest.raises(BaleError):
        await api2.get_me()


async def test_send_message_payload_and_rate_limit_retry(no_sleep: list[float]) -> None:
    session = FakeSession(
        [
            {"ok": False, "error_code": 429, "description": "flood", "parameters": {"retry_after": 0}},
            {"ok": True, "result": {"message_id": 9}},
        ]
    )
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    result = await api.send_message(55, "hello", reply_markup={"inline_keyboard": []})
    assert result == {"message_id": 9}
    assert len(session.calls) == 2
    assert session.calls[0]["json"] == {
        "chat_id": 55,
        "text": "hello",
        "reply_markup": {"inline_keyboard": []},
    }
    assert session.calls[0]["allow_redirects"] is False
    no_markup = FakeSession([{"ok": True, "result": {"message_id": 1}}])
    api2 = BaleAPI("123:t", session=no_markup)  # type: ignore[arg-type]
    await api2.send_message(55, "hi")
    assert no_markup.calls[0]["json"] == {"chat_id": 55, "text": "hi"}


async def test_send_message_does_not_retry_ambiguous_transport_or_500(no_sleep: list[float]) -> None:
    session = FakeSession([aiohttp.ClientError("reset")])
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    with pytest.raises(BaleError) as exc:
        await api.send_message(1, "hello")
    assert exc.value.ambiguous is True and exc.value.retryable is False
    assert len(session.calls) == 1

    session500 = FakeSession([{"ok": False, "error_code": 500, "description": "server error"}])
    api500 = BaleAPI("123:t", session=session500)  # type: ignore[arg-type]
    with pytest.raises(BaleError) as exc500:
        await api500.send_message(1, "hello")
    assert len(session500.calls) == 1
    assert exc500.value.code == 500

    session_invalid = FakeSession([{"ok": True, "result": None}])
    api_invalid = BaleAPI("123:t", session=session_invalid)  # type: ignore[arg-type]
    with pytest.raises(BaleError) as exc_invalid:
        await api_invalid.send_message(1, "hello")
    assert exc_invalid.value.ambiguous is True

    bad_json = FakeSession([ValueError("bad json")])
    api_bad = BaleAPI("123:t", session=bad_json)  # type: ignore[arg-type]
    with pytest.raises(BaleError) as exc_bad:
        await api_bad.send_message(1, "hello")
    assert exc_bad.value.ambiguous is True
    assert len(bad_json.calls) == 1


async def test_get_updates_payload_and_filtering(no_sleep: list[float]) -> None:
    session = FakeSession(
        [
            {
                "ok": True,
                "result": [
                    {"update_id": 5, "message": {}},
                    {"update_id": "bad"},
                    "junk",
                    {"message": {}},
                ],
            }
        ]
    )
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    updates = await api.get_updates(5, timeout=12)
    assert updates == [{"update_id": 5, "message": {}}]
    assert session.calls[0]["json"] == {"limit": 100, "timeout": 12, "offset": 5}
    session2 = FakeSession([{"ok": True, "result": "bad"}])
    api2 = BaleAPI("123:t", session=session2)  # type: ignore[arg-type]
    with pytest.raises(BaleError):
        await api2.get_updates(None, timeout=1)


async def test_send_media_and_answer_callback_and_commands(tmp_path: Path, no_sleep: list[float]) -> None:
    media = tmp_path / "photo.jpg"
    media.write_bytes(b"jpegdata")
    session = FakeSession(
        [
            {"ok": True, "result": {"message_id": 1}},
            {"ok": True, "result": True},
            {"ok": True, "result": True},
        ]
    )
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    assert await api.send_media("sendPhoto", 9, "photo", media, caption="cap") == {"message_id": 1}
    first = session.calls[0]
    assert first["url"].endswith("/sendPhoto")
    assert first["data"] is not None
    assert first["allow_redirects"] is False

    await api.answer_callback("cb1", "done", alert=True)
    assert session.calls[1]["json"] == {"callback_query_id": "cb1", "text": "done", "show_alert": True}
    await api.answer_callback("cb2")
    assert session.calls[2]["json"] == {"callback_query_id": "cb2"}

    await api.set_commands([("start", "راهنما")])
    assert session.calls[3]["json"] == {"commands": [{"command": "start", "description": "راهنما"}]}
    with pytest.raises(ValueError):
        await api.send_media("sendSticker", 9, "sticker", media)


async def test_answer_callback_is_not_retried(no_sleep: list[float]) -> None:
    session = FakeSession([{"ok": False, "error_code": 429, "description": "flood", "parameters": {"retry_after": 1}}])
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    with pytest.raises(BaleError):
        await api.answer_callback("cb1")
    assert len(session.calls) == 1
    assert no_sleep == []


async def test_set_commands_sends_commands_list() -> None:
    session = FakeSession([{"ok": True, "result": True}])
    api = BaleAPI("123:t", session=session)  # type: ignore[arg-type]
    await api.set_commands([("start", "راهنما"), ("help", "کمک")])
    assert session.calls[0]["json"] == {
        "commands": [
            {"command": "start", "description": "راهنما"},
            {"command": "help", "description": "کمک"},
        ]
    }
