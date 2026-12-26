from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from bale_bot.config import ConfigError, load_config, parse_user_ids, validate_fernet_key


def valid_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "BALE_BOT_TOKEN": "123456:ABCdef_token-123",
        "ALLOWED_USER_IDS": "1001, 2002;3003",
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
        "TELEGRAM_SESSION": "x" * 120,
        "STATE_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "STATE_DIR": str(tmp_path / "state"),
        "TEMP_ROOT": str(tmp_path / "temp"),
    }
    env.update(overrides)
    return env


def test_load_config_defaults(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    config = load_config(env)
    assert config.bot_token == env["BALE_BOT_TOKEN"]
    assert config.allowed_user_ids == frozenset({1001, 2002, 3003})
    assert config.telegram_api_id == 12345
    assert config.telegram_api_hash == env["TELEGRAM_API_HASH"]
    assert config.state_path == (tmp_path / "state" / "state.db").resolve()
    assert config.temp_root == (tmp_path / "temp").resolve()
    assert config.telegram_proxy is None
    assert config.youtube_proxy is None
    assert config.youtube_cookies is None
    assert config.google_api_key is None
    assert config.google_cse_id is None
    assert config.github_token is None
    assert config.search_region == "ir-fa"
    assert config.upload_limit == 19_000_000
    assert config.photo_upload_limit == 9_500_000
    assert config.max_file_bytes == 200_000_000
    assert config.max_media_batch_bytes == 300_000_000
    assert config.max_youtube_duration == 7200
    assert config.max_telegram_messages == 50
    assert config.max_telegram_media == 20
    assert config.queue_max == 25
    assert config.worker_count == 2
    assert config.hourly_job_limit == 20
    assert config.job_attempt_limit == 2


def test_load_config_without_telegram_credentials_uses_web_mode(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION"):
        env.pop(key)
    config = load_config(env)
    assert config.telegram_api_id is None
    assert config.telegram_api_hash is None
    assert config.telegram_session is None


@pytest.mark.parametrize(
    ("kept", "missing"),
    [
        ({"TELEGRAM_API_ID": "12345"}, "TELEGRAM_API_HASH"),
        ({"TELEGRAM_API_HASH": "a" * 32}, "TELEGRAM_API_ID"),
        ({"TELEGRAM_SESSION": "s" * 120}, "TELEGRAM_API_ID"),
        ({"TELEGRAM_API_ID": "12345", "TELEGRAM_SESSION": "s" * 120}, "TELEGRAM_API_HASH"),
        ({"TELEGRAM_API_HASH": "a" * 32, "TELEGRAM_SESSION": "s" * 120}, "TELEGRAM_API_ID"),
    ],
)
def test_load_config_rejects_partial_telegram_credentials(
    tmp_path: Path, kept: dict[str, str], missing: str
) -> None:
    env = valid_env(tmp_path)
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION"):
        env.pop(key)
    env.update(kept)
    with pytest.raises(ConfigError) as excinfo:
        load_config(env)
    assert missing in str(excinfo.value)


def test_load_config_optional_values(tmp_path: Path) -> None:
    env = valid_env(
        tmp_path,
        TELEGRAM_PROXY="socks5://proxy.local:1080",
        YOUTUBE_PROXY="http://proxy.local:8080",
        YOUTUBE_COOKIES="# Netscape HTTP Cookie File\n",
        GOOGLE_API_KEY="A" * 30,
        GOOGLE_CSE_ID="b" * 15,
        GITHUB_TOKEN="ghs_" + "c" * 24,
        SEARCH_REGION="us-en",
    )
    config = load_config(env)
    assert config.telegram_proxy == "socks5://proxy.local:1080"
    assert config.youtube_proxy == "http://proxy.local:8080"
    assert config.youtube_cookies is not None
    assert config.google_api_key == "A" * 30
    assert config.google_cse_id == "b" * 15
    assert config.github_token == "ghs_" + "c" * 24
    assert config.search_region == "us-en"


def test_load_config_accepts_actions_jwt_style_github_token(tmp_path: Path) -> None:
    token = "ghs_" + "a" * 40 + "." + "b" * 80 + "-c" + "." + "d" * 40
    config = load_config(valid_env(tmp_path, GITHUB_TOKEN=token))
    assert config.github_token == token


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("BALE_BOT_TOKEN", "", "BALE_BOT_TOKEN"),
        ("BALE_BOT_TOKEN", "abc:def", "BALE_BOT_TOKEN"),
        ("BALE_BOT_TOKEN", "123:bad token", "BALE_BOT_TOKEN"),
        ("ALLOWED_USER_IDS", "", "ALLOWED_USER_IDS"),
        ("ALLOWED_USER_IDS", "abc", "ALLOWED_USER_IDS"),
        ("ALLOWED_USER_IDS", "0", "ALLOWED_USER_IDS"),
        ("ALLOWED_USER_IDS", "-5", "ALLOWED_USER_IDS"),
        ("ALLOWED_USER_IDS", "۱۰۰۱", "ALLOWED_USER_IDS"),
        ("TELEGRAM_API_ID", "", "TELEGRAM_API_ID"),
        ("TELEGRAM_API_ID", "0", "TELEGRAM_API_ID"),
        ("TELEGRAM_API_ID", "abc", "TELEGRAM_API_ID"),
        ("TELEGRAM_API_HASH", "abc", "TELEGRAM_API_HASH"),
        ("TELEGRAM_API_HASH", "z" * 32, "TELEGRAM_API_HASH"),
        ("TELEGRAM_SESSION", "short", "TELEGRAM_SESSION"),
        ("STATE_ENCRYPTION_KEY", "", "STATE_ENCRYPTION_KEY"),
        ("STATE_ENCRYPTION_KEY", "not-a-key", "STATE_ENCRYPTION_KEY"),
        ("TELEGRAM_PROXY", "ftp://proxy.local:21", "TELEGRAM_PROXY"),
        ("TELEGRAM_PROXY", "http://proxy local", "TELEGRAM_PROXY"),
        ("YOUTUBE_PROXY", "socks4://proxy.local:1080", "YOUTUBE_PROXY"),
        ("GOOGLE_API_KEY", "A" * 30, "GOOGLE_API_KEY and GOOGLE_CSE_ID"),
        ("GOOGLE_CSE_ID", "b" * 15, "GOOGLE_API_KEY and GOOGLE_CSE_ID"),
        ("GOOGLE_API_KEY", "bad key!", "GOOGLE_API_KEY"),
        ("GOOGLE_CSE_ID", "short", "GOOGLE_CSE_ID"),
        ("GITHUB_TOKEN", "short", "GITHUB_TOKEN"),
        ("GITHUB_TOKEN", "bad token!", "GITHUB_TOKEN"),
        ("GITHUB_TOKEN", "ghp_" + "a" * 30 + "!", "GITHUB_TOKEN"),
    ],
)
def test_load_config_rejects_invalid(tmp_path: Path, name: str, value: str, message: str) -> None:
    env = valid_env(tmp_path)
    env[name] = value
    if name == "GOOGLE_API_KEY" and value == "bad key!":
        env["GOOGLE_CSE_ID"] = "b" * 15
    if name == "GOOGLE_CSE_ID" and value == "short":
        env["GOOGLE_API_KEY"] = "A" * 30
    with pytest.raises(ConfigError) as excinfo:
        load_config(env)
    assert message in str(excinfo.value)


def test_parse_user_ids_accepts_whitespace_separators() -> None:
    assert parse_user_ids(" 1\t2\n3 , 4;4 ") == frozenset({1, 2, 3, 4})
    assert parse_user_ids("") == frozenset()


def test_validate_fernet_key_roundtrip() -> None:
    key = Fernet.generate_key().decode("ascii")
    assert validate_fernet_key(key) == key
    with pytest.raises(ConfigError):
        validate_fernet_key("A" * 10)
    with pytest.raises(ConfigError):
        validate_fernet_key("م" * 44)
