from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ALLOWED_QUALITIES = ("144", "240", "360", "480", "720", "1080", "best")


class ConfigError(ValueError):
    pass


def _text(env: Mapping[str, str], name: str, default: str = "") -> str:
    return env.get(name, default).strip()


def _bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    value = _text(env, name)
    if not value:
        return default
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false")


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = _text(env, name)
    try:
        value = int(raw) if raw else default
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def parse_user_ids(raw: str) -> frozenset[int]:
    parts = [part for part in re.split(r"[\s,;]+", raw.strip()) if part]
    ids: set[int] = set()
    for part in parts:
        if not part.isascii() or not part.isdigit() or int(part) <= 0:
            raise ConfigError("ALLOWED_USER_IDS must contain positive numeric user IDs")
        ids.add(int(part))
    return frozenset(ids)


def validate_fernet_key(value: str) -> str:
    try:
        decoded = base64.urlsafe_b64decode(value.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ConfigError("STATE_ENCRYPTION_KEY is not a valid Fernet key") from exc
    if len(decoded) != 32:
        raise ConfigError("STATE_ENCRYPTION_KEY is not a valid Fernet key")
    return value


@dataclass(frozen=True, slots=True)
class Config:
    bot_token: str
    allowed_user_ids: frozenset[int]
    telegram_api_id: int | None
    telegram_api_hash: str | None
    telegram_session: str | None
    state_key: str
    state_path: Path
    temp_root: Path
    telegram_proxy: str | None
    youtube_proxy: str | None
    youtube_cookies: str | None
    search_region: str
    google_api_key: str | None = None
    google_cse_id: str | None = None
    github_token: str | None = None
    upload_limit: int = 19_000_000
    photo_upload_limit: int = 9_500_000
    max_file_bytes: int = 200_000_000
    max_media_batch_bytes: int = 300_000_000
    max_youtube_duration: int = 7200
    max_telegram_messages: int = 50
    max_telegram_media: int = 20
    queue_max: int = 25
    worker_count: int = 2
    hourly_job_limit: int = 20
    job_attempt_limit: int = 2
    max_text_page_bytes: int = 3_000_000
    max_article_chars: int = 60_000
    max_rss_entries: int = 20


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    token = _text(env, "BALE_BOT_TOKEN")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ConfigError("BALE_BOT_TOKEN is missing or has an unexpected format")
    allowed = parse_user_ids(_text(env, "ALLOWED_USER_IDS"))
    if not allowed:
        raise ConfigError("ALLOWED_USER_IDS must contain at least one user ID")
    api_id_text = _text(env, "TELEGRAM_API_ID")
    api_hash = _text(env, "TELEGRAM_API_HASH")
    session = _text(env, "TELEGRAM_SESSION")
    api_id: int | None = None
    if api_id_text or api_hash or session:
        try:
            api_id = int(api_id_text)
        except ValueError as exc:
            raise ConfigError("TELEGRAM_API_ID must be a positive integer") from exc
        if api_id <= 0:
            raise ConfigError("TELEGRAM_API_ID must be a positive integer")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise ConfigError("TELEGRAM_API_HASH must be a 32-character hexadecimal secret")
        if len(session) < 100:
            raise ConfigError("TELEGRAM_SESSION is missing; create one locally with scripts/create_telegram_session.py")
    else:
        api_hash = ""
        session = ""
    key = validate_fernet_key(_text(env, "STATE_ENCRYPTION_KEY"))
    for name in ("TELEGRAM_PROXY", "YOUTUBE_PROXY"):
        value = _text(env, name)
        if value and not re.fullmatch(r"(socks5h?|https?)://[^\s/]+", value):
            raise ConfigError(f"{name} must be an http://, https:// or socks5:// URL")
    state_dir = Path(_text(env, "STATE_DIR", "data")).resolve()
    temp_root = Path(_text(env, "TEMP_ROOT", "tmp/bale-bot")).resolve()
    google_key = _text(env, "GOOGLE_API_KEY")
    google_cx = _text(env, "GOOGLE_CSE_ID")
    if bool(google_key) != bool(google_cx):
        raise ConfigError("GOOGLE_API_KEY and GOOGLE_CSE_ID must be set together")
    if google_key and not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", google_key):
        raise ConfigError("GOOGLE_API_KEY has an unexpected format")
    if google_cx and not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", google_cx):
        raise ConfigError("GOOGLE_CSE_ID has an unexpected format")
    github_token = _text(env, "GITHUB_TOKEN")
    if github_token and not re.fullmatch(r"[A-Za-z0-9_.-]{20,1024}", github_token):
        raise ConfigError("GITHUB_TOKEN has an unexpected format")
    return Config(
        bot_token=token,
        allowed_user_ids=allowed,
        telegram_api_id=api_id,
        telegram_api_hash=api_hash or None,
        telegram_session=session or None,
        state_key=key,
        state_path=state_dir / "state.db",
        temp_root=temp_root,
        telegram_proxy=_text(env, "TELEGRAM_PROXY") or None,
        youtube_proxy=_text(env, "YOUTUBE_PROXY") or None,
        youtube_cookies=_text(env, "YOUTUBE_COOKIES") or None,
        search_region=_text(env, "SEARCH_REGION", "ir-fa"),
        google_api_key=google_key or None,
        google_cse_id=google_cx or None,
        github_token=github_token or None,
    )
