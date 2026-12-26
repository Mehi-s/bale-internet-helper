from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bale_bot.config import Config  # noqa: E402


@dataclass
class MessageCall:
    chat_id: int
    text: str
    reply_markup: dict[str, Any] | None = None


@dataclass
class EditCall:
    chat_id: int
    message_id: int
    text: str
    reply_markup: dict[str, Any] | None = None


@dataclass
class MediaCall:
    method: str
    chat_id: int
    field_name: str
    filename: str
    data: bytes
    caption: str | None


class FakeAPI:
    def __init__(self) -> None:
        self.messages: list[MessageCall] = []
        self.media: list[MediaCall] = []
        self.callbacks: list[tuple[str, str | None, bool]] = []
        self.commands_deleted = False
        self.started = False
        self.closed = False
        self.get_updates_calls: list[tuple[int | None, int]] = []
        self.get_me_result: Any = {"id": 1, "is_bot": True, "username": "test_bot"}
        self.get_me_error: Exception | None = None
        self.get_updates_error: Exception | None = None
        self.update_provider: Any = None
        self.delete_commands_error: Exception | None = None
        self.answer_error: Exception | None = None
        self.edits: list[EditCall] = []
        self.edit_error: Exception | None = None

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True

    async def get_me(self) -> Any:
        if self.get_me_error is not None:
            raise self.get_me_error
        return self.get_me_result

    async def delete_commands(self) -> None:
        if self.delete_commands_error is not None:
            raise self.delete_commands_error
        self.commands_deleted = True

    async def get_updates(self, offset: int | None, *, timeout: int = 25) -> list[dict[str, Any]]:
        self.get_updates_calls.append((offset, timeout))
        if self.get_updates_error is not None:
            raise self.get_updates_error
        if self.update_provider is not None:
            return await self.update_provider(self, offset, timeout)
        return []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.messages.append(MessageCall(chat_id=chat_id, text=text, reply_markup=reply_markup))
        return {"message_id": len(self.messages)}

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(EditCall(chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup))
        return {"message_id": message_id}

    async def send_media(
        self,
        method: str,
        chat_id: int,
        field_name: str,
        path: Path,
        *,
        caption: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.media.append(
            MediaCall(
                method=method,
                chat_id=chat_id,
                field_name=field_name,
                filename=path.name,
                data=path.read_bytes(),
                caption=caption,
            )
        )
        return {"message_id": len(self.media)}

    async def answer_callback(self, callback_id: str, text: str | None = None, *, alert: bool = False) -> None:
        if self.answer_error is not None:
            raise self.answer_error
        self.callbacks.append((callback_id, text, alert))

    @property
    def texts(self) -> list[str]:
        return [item.text for item in self.messages]


@pytest.fixture
def make_config(tmp_path: Path):
    def _make(**overrides: Any) -> Config:
        key = overrides.pop("state_key", Fernet.generate_key().decode("ascii"))
        base: dict[str, Any] = {
            "bot_token": "123456:ABCdef_token-123",
            "allowed_user_ids": frozenset({1001}),
            "telegram_api_id": 12345,
            "telegram_api_hash": "a" * 32,
            "telegram_session": "s" * 120,
            "state_key": key,
            "state_path": tmp_path / "data" / "state.db",
            "temp_root": tmp_path / "tmp",
            "telegram_proxy": None,
            "youtube_proxy": None,
            "youtube_cookies": None,
            "search_region": "ir-fa",
        }
        base.update(overrides)
        return Config(**base)

    return _make


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode("ascii")
