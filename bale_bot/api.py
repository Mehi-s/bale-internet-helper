from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger(__name__)


class BaleError(Exception):
    def __init__(
        self,
        description: str,
        *,
        code: int | None = None,
        retry_after: int | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(description)
        self.description = description
        self.code = code
        self.retry_after = retry_after
        self.retryable = retryable
        self.ambiguous = ambiguous


class BaleAPI:
    def __init__(self, token: str, *, base_url: str = "https://tapi.bale.ai", session: aiohttp.ClientSession | None = None) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._session = session
        self._owns_session = session is None

    def __repr__(self) -> str:
        return "BaleAPI(token=<redacted>)"

    async def __aenter__(self) -> BaleAPI:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session is None:
            # A redirect could leak the token-bearing URL. Proxies from the environment are intentionally ignored.
            self._session = aiohttp.ClientSession(
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=120),
                connector=aiohttp.TCPConnector(limit=20),
            )
            self._owns_session = True

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            await self._session.close()
        self._session = None

    async def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        files: Mapping[str, Path] | None = None,
        retry_safe: bool = False,
        retry_rate_limit: bool = False,
        timeout: float | None = None,
    ) -> Any:
        if self._session is None:
            await self.start()
        assert self._session is not None
        url = f"{self._base}/bot{self._token}/{method}"
        payload = dict(params or {})
        attempts = 5 if (retry_safe or retry_rate_limit) else 1
        for attempt in range(attempts):
            try:
                request_timeout = timeout or (180 if files else 70)
                async with asyncio.timeout(request_timeout):
                    if files:
                        form = aiohttp.FormData()
                        for key, value in payload.items():
                            if value is None:
                                continue
                            if isinstance(value, (dict, list)):
                                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                            elif isinstance(value, bool):
                                value = "true" if value else "false"
                            form.add_field(key, str(value))
                        handles = []
                        try:
                            for key, path in files.items():
                                handle = path.open("rb")
                                handles.append(handle)
                                form.add_field(key, handle, filename=path.name)
                            async with self._session.post(
                                url, data=form, allow_redirects=False
                            ) as response:
                                body = await response.json(content_type=None)
                        finally:
                            for handle in handles:
                                handle.close()
                    else:
                        json_payload = {key: value for key, value in payload.items() if value is not None}
                        async with self._session.post(
                            url,
                            json=json_payload,
                            allow_redirects=False,
                        ) as response:
                            body = await response.json(content_type=None)
                return self._parse(method, body)
            except BaleError as exc:
                retryable = (retry_safe and exc.retryable) or (retry_rate_limit and exc.code == 429)
                if attempt == attempts - 1 or not retryable:
                    raise
                delay = exc.retry_after if exc.retry_after is not None else min(2**attempt, 10)
                await asyncio.sleep(max(0, min(delay, 30)))
            except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                # A send may have reached Bale before the connection failed; repeating it could duplicate output.
                err = BaleError(
                    "ارتباط با سرور بله برقرار نشد",
                    retryable=retry_safe,
                    ambiguous=not retry_safe,
                )
                if not retry_safe or attempt == attempts - 1:
                    raise err from exc
                await asyncio.sleep(min(2**attempt, 10))
        raise AssertionError("unreachable")

    @staticmethod
    def _parse(method: str, body: Any) -> Any:
        if not isinstance(body, dict):
            raise BaleError("پاسخ نامعتبر از سرور بله", retryable=True)
        if body.get("ok") is True:
            return body.get("result")
        description = body.get("description")
        message = description if isinstance(description, str) else "خطای نامشخص سرویس بله"
        message = message[:300]
        code = body.get("error_code")
        code = code if isinstance(code, int) else None
        params = body.get("parameters")
        retry_after = params.get("retry_after") if isinstance(params, dict) else None
        retry_after = int(retry_after) if isinstance(retry_after, (int, float)) else None
        retryable = code == 429 or (code is not None and 500 <= code <= 599)
        log.warning("Bale API %s failed: code=%s", method, code)
        raise BaleError(message, code=code, retry_after=retry_after, retryable=retryable)

    async def get_me(self) -> dict[str, Any]:
        result = await self.call("getMe", retry_safe=True, timeout=45)
        if not isinstance(result, dict):
            raise BaleError("پاسخ نامعتبر به getMe")
        return result

    async def get_updates(self, offset: int | None, *, timeout: int = 25) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 100, "timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        result = await self.call("getUpdates", params, retry_safe=True, timeout=timeout + 20)
        if not isinstance(result, list):
            raise BaleError("پاسخ نامعتبر به getUpdates", retryable=True)
        return [item for item in result if isinstance(item, dict) and isinstance(item.get("update_id"), int)]

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = await self.call(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup},
            retry_rate_limit=True,
        )
        if not isinstance(result, dict):
            raise BaleError("پاسخ نامعتبر هنگام ارسال پیام", ambiguous=True)
        return result

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        return await self.call(
            "editMessageText",
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup},
            retry_rate_limit=True,
        )

    async def send_media(
        self,
        method: str,
        chat_id: int,
        field_name: str,
        path: Path,
        *,
        caption: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if method not in {"sendPhoto", "sendVideo", "sendAudio", "sendDocument"}:
            raise ValueError("unsupported media method")
        params: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption
        params.update(extra or {})
        result = await self.call(
            method, params, files={field_name: path}, timeout=240, retry_rate_limit=True
        )
        if not isinstance(result, dict):
            raise BaleError("پاسخ نامعتبر هنگام ارسال فایل", ambiguous=True)
        return result

    async def answer_callback(self, callback_id: str, text: str | None = None, *, alert: bool = False) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
            params["show_alert"] = alert
        await self.call("answerCallbackQuery", params, timeout=25)

    async def set_commands(self, commands: Sequence[tuple[str, str]]) -> None:
        payload = [{"command": command, "description": description} for command, description in commands]
        await self.call("setMyCommands", {"commands": payload}, retry_safe=True)
