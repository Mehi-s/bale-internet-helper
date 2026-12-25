from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sqlite3
import urllib.error
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from cryptography.fernet import Fernet

from bale_bot.config import ConfigError
from bale_bot.state import State
from scripts import (
    create_telegram_session,
    dispatch_next,
    prune_artifacts,
    reassemble,
    restore_state,
    state_snapshot,
    watchdog,
)

API = "https://api.github.com"
REPO_URL = f"{API}/repos/o/r"
WF_URL = f"{API}/repos/o/r/actions/workflows/run-bot.yml"
_RUNS_QUERY = "?branch=main&event=workflow_dispatch"
RESTORE_RUNS_URL = f"{API}/repos/o/r/actions/workflows/7/runs{_RUNS_QUERY}&status=completed&per_page=30"
DISPATCH_RUNS_URL = f"{API}/repos/o/r/actions/workflows/7/runs{_RUNS_QUERY}&per_page=50"
WATCHDOG_RUNS_URL = f"{API}/repos/o/r/actions/workflows/7/runs{_RUNS_QUERY}&per_page=30"
DISPATCH_URL = f"{API}/repos/o/r/actions/workflows/7/dispatches"

_MISSING = object()


def make_state_db(path: Path, quality: str = "720") -> Path:
    state = State(path)
    state.set_quality(10, quality)
    state.close()
    return path


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        json_data: Any = _MISSING,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._json = json_data
        self._body = body
        self.headers = headers or {}
        self.content = SimpleNamespace(read=self._read)

    async def _read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    async def json(self, content_type: Any = None) -> Any:
        if self._json is _MISSING:
            raise ValueError("response has no JSON body")
        return self._json

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FakeSession:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def _call(self, method: str, url: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append({"method": method, "url": url, **kwargs})
        result = self.handler(method, url, kwargs)
        if isinstance(result, BaseException):
            raise result
        return result

    def get(self, url: str, **kwargs: Any) -> Any:
        return self._call("GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self._call("POST", url, kwargs)

    def delete(self, url: str, **kwargs: Any) -> Any:
        return self._call("DELETE", url, kwargs)


def jr(data: Any, status: int = 200) -> FakeResponse:
    return FakeResponse(status, json_data=data)


class GithubOpener:
    def __init__(self, routes: dict[str, tuple[int, bytes]], post_result: Any = (204, b"")) -> None:
        self.routes = routes
        self.post_result = post_result
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float = 30) -> FakeUrlResponse:
        self.requests.append(request)
        if request.get_method() == "POST":
            result = self.post_result
        else:
            result = self.routes.get(request.full_url, (404, b"{}"))
        if isinstance(result, BaseException):
            raise result
        return FakeUrlResponse(*result)


class FakeUrlResponse:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self._body = body

    def __enter__(self) -> FakeUrlResponse:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def _json_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    return json.dumps(value).encode()


def make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in entries:
            bundle.writestr(name, data)
    return buffer.getvalue()


def make_symlink_zip(name: str = "state.db.enc") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        info = zipfile.ZipInfo(name)
        info.external_attr = 0o120777 << 16
        bundle.writestr(info, b"target")
    return buffer.getvalue()


def fernet_token(key: str, raw: bytes) -> bytes:
    return Fernet(key.encode("ascii")).encrypt(raw)


# ---------------------------------------------------------------------------
# state_snapshot
# ---------------------------------------------------------------------------


def test_snapshot_database_and_encrypt_roundtrip(tmp_path: Path, fernet_key: str) -> None:
    db_path = make_state_db(tmp_path / "state.db", "1080")
    data = state_snapshot.snapshot_database(db_path)
    assert data.startswith(b"SQLite format 3\x00")
    restored = restore_state.decrypt_checkpoint(state_snapshot.encrypt_state(data, fernet_key), fernet_key)
    assert restored == data

    with pytest.raises(state_snapshot.SnapshotError):
        state_snapshot.snapshot_database(tmp_path / "missing.db")
    with pytest.raises(state_snapshot.SnapshotError):
        state_snapshot.snapshot_database(tmp_path)
    with pytest.raises(ConfigError):
        state_snapshot.encrypt_state(data, "not-a-key")


def test_write_snapshot_is_atomic_and_decryptable(tmp_path: Path, fernet_key: str) -> None:
    db_path = make_state_db(tmp_path / "state.db")
    output = tmp_path / "nested" / "checkpoint" / "state.db.enc"
    size = state_snapshot.write_snapshot(db_path, output, fernet_key)
    assert size == output.stat().st_size
    assert restored_db_bytes(output.read_bytes(), fernet_key, tmp_path) == "720"
    leftovers = [p.name for p in output.parent.iterdir() if p.name != output.name]
    assert leftovers == []

    with pytest.raises(ConfigError):
        state_snapshot.write_snapshot(db_path, output, "bad-key")


def restored_db_bytes(encrypted: bytes, key: str, directory: Path) -> str:
    data = restore_state.decrypt_checkpoint(encrypted, key)
    db_path = directory / f"check-{hashlib.sha256(encrypted).hexdigest()[:12]}.db"
    db_path.write_bytes(data)
    connection = sqlite3.connect(db_path)
    try:
        return str(connection.execute("SELECT quality FROM settings WHERE user_id=10").fetchone()[0])
    finally:
        connection.close()


def test_state_snapshot_main(tmp_path: Path, fernet_key: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = make_state_db(tmp_path / "state.db")
    output = tmp_path / "out" / "state.db.enc"

    monkeypatch.delenv("STATE_ENCRYPTION_KEY", raising=False)
    assert state_snapshot.main(["--db", str(db_path), "--output", str(output)]) == 2
    assert "STATE_ENCRYPTION_KEY" in capsys.readouterr().err
    assert not output.exists()

    monkeypatch.setenv("STATE_ENCRYPTION_KEY", "invalid")
    assert state_snapshot.main(["--db", str(db_path), "--output", str(output)]) == 1
    assert "خطا در ساخت نسخه پشتیبان" in capsys.readouterr().err

    monkeypatch.setenv("STATE_ENCRYPTION_KEY", fernet_key)
    assert state_snapshot.main(["--db", str(tmp_path / "missing.db"), "--output", str(output)]) == 1
    assert not output.exists()
    capsys.readouterr()

    assert state_snapshot.main(["--db", str(db_path), "--output", str(output)]) == 0
    out = capsys.readouterr().out
    assert str(output) in out and "ساخته شد" in out
    assert restored_db_bytes(output.read_bytes(), fernet_key, tmp_path) == "720"


# ---------------------------------------------------------------------------
# restore_state
# ---------------------------------------------------------------------------


def test_trusted_run_rules() -> None:
    base = {
        "id": 5,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "path": ".github/workflows/run-bot.yml",
        "repository": {"full_name": "o/r"},
        "head_repository": {"full_name": "O/R"},
    }
    assert restore_state._trusted_run(base, "o/r", "main", "run-bot.yml") is True
    minimal = {"id": 5, "event": "workflow_dispatch", "head_branch": "main"}
    assert restore_state._trusted_run(minimal, "o/r", "main", "run-bot.yml") is True

    for mutation in (
        {"event": "push"},
        {"head_branch": "dev"},
        {"repository": {"full_name": "evil/fork"}},
        {"head_repository": {"full_name": "evil/r"}},
        {"path": ".github/workflows/other.yml"},
        {"id": "5"},
        {"id": None},
    ):
        run = {**base, **mutation}
        assert restore_state._trusted_run(run, "o/r", "main", "run-bot.yml") is False


def test_trusted_artifact_rules() -> None:
    base = {"id": 9, "name": "bale-state-1-1-1", "expired": False}
    assert restore_state._trusted_artifact(base, 10, "main", "o/r") is True
    nested = {
        **base,
        "workflow_run": {
            "id": 10,
            "head_branch": "main",
            "head_repository": {"full_name": "O/R"},
            "repository": {"full_name": "o/r"},
        },
    }
    assert restore_state._trusted_artifact(nested, 10, "main", "o/r") is True

    for mutation in (
        {"expired": True},
        {"name": "other-1"},
        {"name": None},
        {"id": "9"},
        {"id": None},
        {"workflow_run": {"id": 11}},
        {"workflow_run": {"id": 10, "head_branch": "dev"}},
        {"workflow_run": {"id": 10, "head_repository": {"full_name": "evil/fork"}}},
        {"workflow_run": {"id": 10, "repository": {"full_name": "evil/fork"}}},
    ):
        artifact = {**base, **mutation}
        assert restore_state._trusted_artifact(artifact, 10, "main", "o/r") is False


def test_extract_checkpoint_accepts_single_checkpoint_file() -> None:
    data = b"SQLite format 3\x00payload"
    assert restore_state.extract_checkpoint(make_zip([("state.db.enc", data)])) == data
    nested = make_zip([("checkpoint/", b""), ("checkpoint/state.db.enc", data)])
    assert restore_state.extract_checkpoint(nested) == data

    with pytest.raises(restore_state.RestoreError):
        restore_state.extract_checkpoint(b"not a zip")
    for bad_entries in (
        [],
        [("state.db.enc", data), ("extra.txt", b"x")],
        [("other.txt", data)],
        [("other/state.db.enc", data)],
        [("checkpoint/sub/state.db.enc", data)],
        [("state.db.enc", b"")],
        [("checkpoint/state.db.enc", data), ("other/", b"")],
        [("../state.db.enc", data)],
        [("checkpoint/../state.db.enc", data)],
        [("/state.db.enc", data)],
        [("C:/state.db.enc", data)],
    ):
        with pytest.raises(restore_state.RestoreError):
            restore_state.extract_checkpoint(make_zip(bad_entries))
    with pytest.raises(restore_state.RestoreError):
        restore_state.extract_checkpoint(make_symlink_zip())


def test_decrypt_checkpoint_rejects_tampering_and_bad_payloads(tmp_path: Path, fernet_key: str) -> None:
    db_bytes = state_snapshot.snapshot_database(make_state_db(tmp_path / "state.db"))
    encrypted = state_snapshot.encrypt_state(db_bytes, fernet_key)
    assert restore_state.decrypt_checkpoint(encrypted, fernet_key) == db_bytes

    with pytest.raises(restore_state.RestoreError):
        restore_state.decrypt_checkpoint(encrypted[:-4] + b"AAAA", fernet_key)
    other_key = Fernet.generate_key().decode()
    with pytest.raises(restore_state.RestoreError):
        restore_state.decrypt_checkpoint(encrypted, other_key)
    with pytest.raises(ConfigError):
        restore_state.decrypt_checkpoint(encrypted, "bad")

    cases = [
        zlib.compress(db_bytes),
        restore_state.FORMAT_MAGIC + b"not-zlib",
        restore_state.FORMAT_MAGIC + zlib.compress(b"hello world"),
        restore_state.FORMAT_MAGIC + zlib.compress(db_bytes)[:-6],
    ]
    for raw in cases:
        with pytest.raises(restore_state.RestoreError):
            restore_state.decrypt_checkpoint(fernet_token(fernet_key, raw), fernet_key)

    huge = restore_state.FORMAT_MAGIC + zlib.compress(b"SQLite format 3\x00" + b"\x00" * (restore_state.MAX_STATE_BYTES + 100))
    with pytest.raises(restore_state.RestoreError) as exc:
        restore_state.decrypt_checkpoint(fernet_token(fernet_key, huge), fernet_key)
    assert "بیش از حد مجاز" in str(exc.value)


def test_write_database_replaces_file_and_removes_sidecars(tmp_path: Path) -> None:
    dest = tmp_path / "nested" / "data" / "state.db"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old")
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(dest) + suffix).write_bytes(b"stale")
    restore_state.write_database(dest, b"new-bytes")
    assert dest.read_bytes() == b"new-bytes"
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(dest) + suffix).exists()
    names = sorted(p.name for p in dest.parent.iterdir())
    assert names == ["state.db"]


async def test_download_artifact_zip_follows_https_redirect_without_token() -> None:
    cdn = "https://pipelines.example/zip"
    session = FakeSession(
        lambda method, url, kwargs: FakeResponse(302, headers={"location": cdn})
        if url.endswith("/artifacts/9/zip")
        else FakeResponse(200, body=b"ZIPDATA")
    )
    data = await restore_state.download_artifact_zip(session, "o/r", "tok", 9)
    assert data == b"ZIPDATA"
    assert len(session.calls) == 2
    assert session.calls[0]["headers"]["Authorization"] == "Bearer tok"
    assert session.calls[0]["allow_redirects"] is False
    assert session.calls[1]["url"] == cdn
    assert session.calls[1]["headers"] == {"User-Agent": "bale-bot-state-restore"}


async def test_download_artifact_zip_rejects_unsafe_redirects_and_sizes() -> None:
    bad_location = FakeSession(lambda method, url, kwargs: FakeResponse(302, headers={"Location": "http://insecure.example/zip"}))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.download_artifact_zip(bad_location, "o/r", "tok", 9)

    missing_location = FakeSession(lambda method, url, kwargs: FakeResponse(302))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.download_artifact_zip(missing_location, "o/r", "tok", 9)

    loop = FakeSession(lambda method, url, kwargs: FakeResponse(302, headers={"Location": "https://cdn.example/again"}))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.download_artifact_zip(loop, "o/r", "tok", 9)
    assert len(loop.calls) == 4

    too_big_header = FakeSession(
        lambda method, url, kwargs: FakeResponse(
            200, body=b"x", headers={"Content-Length": str(restore_state.MAX_ARTIFACT_BYTES + 1)}
        )
    )
    with pytest.raises(restore_state.RestoreError):
        await restore_state.download_artifact_zip(too_big_header, "o/r", "tok", 9)

    forbidden = FakeSession(lambda method, url, kwargs: FakeResponse(403))
    with pytest.raises(restore_state.RestoreError) as exc:
        await restore_state.download_artifact_zip(forbidden, "o/r", "tok", 9)
    assert "403" in str(exc.value)

    network = FakeSession(lambda method, url, kwargs: aiohttp.ClientConnectionError("down"))
    with pytest.raises(aiohttp.ClientError):
        await restore_state.download_artifact_zip(network, "o/r", "tok", 9)


async def test_fetch_helpers_and_error_mapping() -> None:
    session = FakeSession(
        lambda method, url, kwargs: {
            REPO_URL: jr({"default_branch": "main"}),
            WF_URL: jr({"id": 7, "path": ".github/workflows/run-bot.yml"}),
        }[url]
    )
    assert await restore_state.fetch_default_branch(session, "o/r", "t") == "main"
    assert await restore_state.fetch_workflow_id(session, "o/r", "t", "run-bot.yml") == 7

    bad_path = FakeSession(lambda method, url, kwargs: jr({"id": 7, "path": ".github/workflows/other.yml"}))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.fetch_workflow_id(bad_path, "o/r", "t", "run-bot.yml")

    bad_id = FakeSession(lambda method, url, kwargs: jr({"id": "7"}))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.fetch_workflow_id(bad_id, "o/r", "t", "run-bot.yml")

    for payload in ({"default_branch": ""}, {}, []):
        empty = FakeSession(lambda method, url, kwargs, payload=payload: jr(payload))
        with pytest.raises(restore_state.RestoreError):
            await restore_state.fetch_default_branch(empty, "o/r", "t")

    for status, fragment in ((401, "401"), (403, "403"), (404, "404"), (429, "429"), (500, "500")):
        failing = FakeSession(lambda method, url, kwargs, status=status: FakeResponse(status))
        with pytest.raises(restore_state.RestoreError) as exc:
            await restore_state.fetch_default_branch(failing, "o/r", "t")
        assert fragment in str(exc.value)

    bad_json = FakeSession(lambda method, url, kwargs: FakeResponse(200, body=b"oops"))
    with pytest.raises(restore_state.RestoreError) as exc_json:
        await restore_state.fetch_default_branch(bad_json, "o/r", "t")
    assert "JSON" in str(exc_json.value)


async def test_find_latest_checkpoint_skips_untrusted_and_picks_newest() -> None:
    artifacts_url = f"{API}/repos/o/r/actions/runs/2/artifacts?per_page=100"
    artifacts = {
        "artifacts": [
            {"id": 21, "name": "bale-state-2-1-1", "created_at": "2026-01-05T00:00:00Z", "expired": True},
            {"id": 22, "name": "other-2", "created_at": "2026-01-05T00:00:00Z", "expired": False},
            {"id": "23", "name": "bale-state-2-x", "created_at": "2026-01-05T00:00:00Z", "expired": False},
            {"id": 24, "name": "bale-state-2-1-2", "created_at": "2026-01-01T00:00:00Z", "expired": False},
            {"id": 25, "name": "bale-state-2-1-3", "created_at": "2026-01-04T00:00:00Z", "expired": False, "workflow_run": {"id": 999}},
            {"id": 26, "name": "bale-state-2-1-4", "created_at": "2026-01-04T00:00:00Z", "expired": False, "workflow_run": {"id": 2, "head_branch": "dev"}},
            {
                "id": 27,
                "name": "bale-state-2-1-5",
                "created_at": "2026-01-04T00:00:00Z",
                "expired": False,
                "workflow_run": {"id": 2, "head_branch": "main", "head_repository": {"full_name": "evil/fork"}},
            },
            {"id": 29, "name": "bale-state-2-1-6", "created_at": "2026-01-03T00:00:00Z", "expired": False},
            "junk",
            {
                "id": 31,
                "name": "bale-state-2-1-7",
                "created_at": "2026-01-03T00:00:00Z",
                "expired": False,
                "workflow_run": {"id": 2, "head_branch": "main"},
            },
            {
                "id": 30,
                "name": "bale-state-2-1-8",
                "created_at": "2026-01-03T00:00:00Z",
                "expired": False,
                "workflow_run": {"id": 2, "head_branch": "main", "repository": {"full_name": "O/R"}},
            },
        ]
    }
    runs = {
        "workflow_runs": [
            {"id": 1, "event": "push", "head_branch": "main"},
            {
                "id": 2,
                "event": "workflow_dispatch",
                "head_branch": "main",
                "path": ".github/workflows/run-bot.yml",
                "repository": {"full_name": "o/r"},
            },
        ]
    }
    routes = {RESTORE_RUNS_URL: jr(runs), artifacts_url: jr(artifacts)}
    session = FakeSession(lambda method, url, kwargs: routes[url])
    result = await restore_state.find_latest_checkpoint(session, "o/r", "t", 7, "main", "run-bot.yml")
    assert result == restore_state.ArtifactInfo(31, "bale-state-2-1-7", "2026-01-03T00:00:00Z", 2)
    assert not any("/runs/1/artifacts" in call["url"] for call in session.calls)

    no_valid = FakeSession(
        lambda method, url, kwargs: {
            RESTORE_RUNS_URL: jr({"workflow_runs": runs["workflow_runs"]}),
            artifacts_url: jr({"artifacts": [artifacts["artifacts"][0]]}),
        }[url]
    )
    assert await restore_state.find_latest_checkpoint(no_valid, "o/r", "t", 7, "main", "run-bot.yml") is None

    empty_runs = FakeSession(lambda method, url, kwargs: jr({"workflow_runs": []}))
    assert await restore_state.find_latest_checkpoint(empty_runs, "o/r", "t", 7, "main", "run-bot.yml") is None

    invalid_runs = FakeSession(lambda method, url, kwargs: jr({"workflow_runs": "nope"}))
    with pytest.raises(restore_state.RestoreError):
        await restore_state.find_latest_checkpoint(invalid_runs, "o/r", "t", 7, "main", "run-bot.yml")


async def test_restore_roundtrip_and_guards(tmp_path: Path, fernet_key: str) -> None:
    db_path = make_state_db(tmp_path / "source.db", "1080")
    snapshot = tmp_path / "state.db.enc"
    state_snapshot.write_snapshot(db_path, snapshot, fernet_key)
    zip_bytes = make_zip([("checkpoint/", b""), ("checkpoint/state.db.enc", snapshot.read_bytes())])
    artifact = {
        "id": 99,
        "name": "bale-state-10-1-7",
        "created_at": "2026-01-02T00:00:00Z",
        "expired": False,
        "workflow_run": {"id": 10, "head_branch": "main", "head_repository": {"full_name": "o/r"}},
    }
    routes = {
        REPO_URL: jr({"default_branch": "main"}),
        WF_URL: jr({"id": 7, "path": ".github/workflows/run-bot.yml"}),
        RESTORE_RUNS_URL: jr(
            {
                "workflow_runs": [
                    {
                        "id": 10,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "path": ".github/workflows/run-bot.yml",
                    }
                ]
            }
        ),
        f"{API}/repos/o/r/actions/runs/10/artifacts?per_page=100": jr({"artifacts": [artifact]}),
    }
    zip_url = f"{API}/repos/o/r/actions/artifacts/99/zip"
    cdn = "https://pipelines.example/zip/99"

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> Any:
        if url == zip_url:
            return FakeResponse(302, headers={"Location": cdn})
        if url == cdn:
            return FakeResponse(200, body=zip_bytes)
        return routes[url]

    session = FakeSession(handler)
    dest = tmp_path / "data" / "state.db"
    restored = await restore_state.restore(
        session, repo="o/r", token="tok", key=fernet_key, ref="main", dest=dest
    )
    assert restored == restore_state.ArtifactInfo(99, "bale-state-10-1-7", "2026-01-02T00:00:00Z", 10)
    connection = sqlite3.connect(dest)
    try:
        assert connection.execute("SELECT quality FROM settings WHERE user_id=10").fetchone()[0] == "1080"
    finally:
        connection.close()
    assert session.calls[-1]["headers"] == {"User-Agent": "bale-bot-state-restore"}

    with pytest.raises(restore_state.RestoreError):
        await restore_state.restore(session, repo="bad repo", token="t", key=fernet_key, ref=None, dest=dest)
    with pytest.raises(restore_state.RestoreError):
        await restore_state.restore(session, repo="o/r", token="", key=fernet_key, ref=None, dest=dest)
    with pytest.raises(ConfigError):
        await restore_state.restore(session, repo="o/r", token="t", key="bad", ref=None, dest=dest)

    wrong_ref_calls: list[str] = []

    def wrong_ref_handler(method: str, url: str, kwargs: dict[str, Any]) -> Any:
        wrong_ref_calls.append(url)
        return jr({"default_branch": "main"})

    with pytest.raises(restore_state.RestoreError) as exc:
        await restore_state.restore(
            FakeSession(wrong_ref_handler), repo="o/r", token="t", key=fernet_key, ref="dev", dest=dest
        )
    assert "شاخه پیش‌فرض" in str(exc.value)
    assert wrong_ref_calls == [REPO_URL]

    none_session = FakeSession(
        lambda method, url, kwargs: {
            REPO_URL: jr({"default_branch": "main"}),
            WF_URL: jr({"id": 7, "path": ".github/workflows/run-bot.yml"}),
            RESTORE_RUNS_URL: jr({"workflow_runs": []}),
        }[url]
    )
    fresh_dest = tmp_path / "fresh" / "state.db"
    assert await restore_state.restore(
        none_session, repo="o/r", token="t", key=fernet_key, ref=None, dest=fresh_dest
    ) is None
    assert not fresh_dest.exists()


def test_restore_state_main(tmp_path: Path, fernet_key: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    dest = tmp_path / "state.db"

    monkeypatch.delenv("STATE_ENCRYPTION_KEY", raising=False)
    assert restore_state.main(["--repo", "o/r", "--dest", str(dest)]) == 2
    assert "STATE_ENCRYPTION_KEY" in capsys.readouterr().err

    monkeypatch.setenv("STATE_ENCRYPTION_KEY", fernet_key)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert restore_state.main(["--repo", "o/r", "--dest", str(dest)]) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    calls: list[dict[str, Any]] = []
    outcome: dict[str, Any] = {"result": None}

    async def fake_restore(session: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        if isinstance(outcome["result"], BaseException):
            raise outcome["result"]
        return outcome["result"]

    monkeypatch.setattr(restore_state, "restore", fake_restore)
    monkeypatch.setenv("GITHUB_REF_NAME", "main")

    assert restore_state.main(["--repo", "o/r", "--dest", str(dest), "--workflow", "run-bot.yml"]) == 0
    assert "نقطه بازیابی قبلی پیدا نشد" in capsys.readouterr().out
    assert calls[-1]["repo"] == "o/r"
    assert calls[-1]["token"] == "tok"
    assert calls[-1]["key"] == fernet_key
    assert calls[-1]["ref"] == "main"
    assert calls[-1]["dest"] == dest
    assert calls[-1]["workflow_file"] == "run-bot.yml"

    outcome["result"] = restore_state.ArtifactInfo(99, "bale-state-10-1-7", "2026-01-02T00:00:00Z", 10)
    assert restore_state.main(["--repo", "o/r", "--dest", str(dest), "--ref", "main"]) == 0
    out = capsys.readouterr().out
    assert "bale-state-10-1-7" in out and "10" in out

    outcome["result"] = restore_state.RestoreError("broken")
    assert restore_state.main(["--repo", "o/r", "--dest", str(dest)]) == 1
    assert "خطا در بازیابی وضعیت: broken" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# dispatch_next
# ---------------------------------------------------------------------------


def dispatch_session(
    *,
    runs: Any = None,
    repo_body: Any = None,
    workflow_body: Any = None,
    post: Any = (204, b""),
    runs_body: Any = None,
) -> FakeSession:
    routes = {
        REPO_URL: jr({"default_branch": "main"} if repo_body is None else repo_body),
        WF_URL: jr({"id": 7, "path": ".github/workflows/run-bot.yml"} if workflow_body is None else workflow_body),
        DISPATCH_RUNS_URL: jr({"workflow_runs": runs if runs is not None else []} if runs_body is None else runs_body),
    }

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> Any:
        if method == "POST":
            if url != DISPATCH_URL:
                return FakeResponse(404)
            return post if isinstance(post, BaseException) else FakeResponse(post[0], body=post[1])
        return routes[url]

    return FakeSession(handler)


async def test_dispatch_successor_skips_active_other_runs_and_posts_payload() -> None:
    session = dispatch_session(
        runs=[
            {"id": 55, "status": "in_progress"},
            {"id": 56, "status": "completed"},
        ]
    )
    result = await dispatch_next.dispatch_successor(
        session,
        repo="o/r",
        token="tok",
        workflow_file="run-bot.yml",
        ref="main",
        reason="rollover",
        parent_run_id="54",
        current_run_id="55",
    )
    assert result == "dispatched"
    post_call = session.calls[-1]
    assert post_call["method"] == "POST"
    assert post_call["url"] == DISPATCH_URL
    assert post_call["json"] == {"ref": "main", "inputs": {"reason": "rollover", "parent_run_id": "54"}}
    assert post_call["headers"]["Authorization"] == "Bearer tok"

    long_session = dispatch_session(runs=[])
    assert await dispatch_next.dispatch_successor(
        long_session,
        repo="o/r",
        token="tok",
        workflow_file="run-bot.yml",
        ref="main",
        reason="r" * 200,
        parent_run_id="",
        current_run_id="55",
    ) == "dispatched"
    payload = long_session.calls[-1]["json"]
    assert payload["inputs"]["reason"] == "r" * 120
    assert payload["inputs"]["parent_run_id"] == "55"


async def test_dispatch_successor_returns_existing_for_other_active_run() -> None:
    session = dispatch_session(runs=[{"id": 33, "status": "queued"}, {"id": 34, "status": "completed"}])
    result = await dispatch_next.dispatch_successor(
        session,
        repo="o/r",
        token="tok",
        workflow_file="run-bot.yml",
        ref="main",
        reason="rollover",
        parent_run_id="1",
        current_run_id="34",
    )
    assert result == "existing:33:queued"
    assert all(call["method"] == "GET" for call in session.calls)


async def test_dispatch_successor_errors_and_ambiguous_results() -> None:
    async def call(session: FakeSession, **overrides: Any) -> str:
        kwargs: dict[str, Any] = {
            "repo": "o/r",
            "token": "tok",
            "workflow_file": "run-bot.yml",
            "ref": "main",
            "reason": "rollover",
            "parent_run_id": "1",
            "current_run_id": "55",
        }
        kwargs.update(overrides)
        return await dispatch_next.dispatch_successor(session, **kwargs)

    for overrides in (
        {"repo": "bad repo"},
        {"token": ""},
        {"current_run_id": ""},
    ):
        with pytest.raises(dispatch_next.DispatchError):
            await call(dispatch_session(), **overrides)

    with pytest.raises(dispatch_next.DispatchError) as exc_ref:
        await call(dispatch_session(), ref="dev")
    assert "شاخه پیش‌فرض" in str(exc_ref.value)

    with pytest.raises(dispatch_next.DispatchError):
        await call(dispatch_session(repo_body={"default_branch": ""}))
    with pytest.raises(dispatch_next.DispatchError):
        await call(dispatch_session(workflow_body={"id": 7, "path": ".github/workflows/other.yml"}))
    with pytest.raises(dispatch_next.DispatchError):
        await call(dispatch_session(workflow_body={"id": "7"}))
    with pytest.raises(dispatch_next.DispatchError):
        await call(dispatch_session(runs_body={"workflow_runs": "nope"}))

    insufficient = FakeSession(lambda method, url, kwargs: FakeResponse(403))
    with pytest.raises(dispatch_next.DispatchError) as exc_get:
        await call(insufficient)
    assert "403" in str(exc_get.value)

    bad_json = FakeSession(lambda method, url, kwargs: FakeResponse(200, body=b"nope"))
    with pytest.raises(dispatch_next.DispatchError):
        await call(bad_json)

    for status in (400, 403, 422, 429):
        with pytest.raises(dispatch_next.DispatchError):
            await call(dispatch_session(post=(status, b"")))

    for status in (500, 502, 503):
        with pytest.raises(dispatch_next.DispatchAmbiguous):
            await call(dispatch_session(post=(status, b"")))

    for error in (aiohttp.ClientConnectionError("lost"), TimeoutError("slow"), OSError("net")):
        with pytest.raises(dispatch_next.DispatchAmbiguous):
            await call(dispatch_session(post=error))


def test_dispatch_next_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("BOT_ENABLED", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert dispatch_next.main([]) == 0
    assert "غیرفعال" in capsys.readouterr().out

    monkeypatch.setenv("BOT_ENABLED", "false")
    assert dispatch_next.main([]) == 0
    assert "غیرفعال" in capsys.readouterr().out

    monkeypatch.setenv("BOT_ENABLED", "true")
    assert dispatch_next.main([]) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert dispatch_next.main([]) == 2
    capsys.readouterr()

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    assert dispatch_next.main([]) == 2
    capsys.readouterr()

    monkeypatch.setenv("GITHUB_RUN_ID", "55")
    calls: list[dict[str, Any]] = []
    outcome: dict[str, Any] = {"result": "dispatched"}

    async def fake_dispatch(session: Any, **kwargs: Any) -> str:
        calls.append(kwargs)
        if isinstance(outcome["result"], BaseException):
            raise outcome["result"]
        return str(outcome["result"])

    monkeypatch.setattr(dispatch_next, "dispatch_successor", fake_dispatch)

    assert dispatch_next.main([]) == 0
    assert "اجرای بعدی با موفقیت درخواست شد." in capsys.readouterr().out
    assert calls[-1] == {
        "repo": "o/r",
        "token": "tok",
        "workflow_file": "run-bot.yml",
        "ref": "main",
        "reason": "rollover",
        "parent_run_id": "55",
        "current_run_id": "55",
    }

    assert dispatch_next.main(["--repo", "a/b", "--ref", "dev", "--current-run-id", "77", "--workflow", "w.yml", "--reason", "manual"]) == 0
    capsys.readouterr()
    assert calls[-1]["repo"] == "a/b"
    assert calls[-1]["ref"] == "dev"
    assert calls[-1]["current_run_id"] == "77"
    assert calls[-1]["workflow_file"] == "w.yml"
    assert calls[-1]["reason"] == "manual"

    outcome["result"] = "existing:33:queued"
    assert dispatch_next.main([]) == 0
    out = capsys.readouterr().out
    assert "33" in out and "queued" in out

    outcome["result"] = dispatch_next.DispatchAmbiguous("maybe")
    assert dispatch_next.main([]) == 0
    err = capsys.readouterr().err
    assert "هشدار: maybe" in err and "نگهبان" in err

    for error in (dispatch_next.DispatchError("denied"), aiohttp.ClientConnectionError("down"), OSError("net")):
        outcome["result"] = error
        assert dispatch_next.main([]) == 1
        assert "خطا در ارسال اجرای بعدی" in capsys.readouterr().err

    outcome["result"] = "unexpected"
    assert dispatch_next.main([]) == 1
    assert "نتیجه غیرمنتظره: unexpected" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# prune_artifacts
# ---------------------------------------------------------------------------


def prune_session(
    artifacts: Any,
    *,
    list_status: int = 200,
    delete_statuses: dict[int, int] | None = None,
) -> tuple[FakeSession, list[int]]:
    deleted: list[int] = []
    delete_statuses = delete_statuses or {}

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> Any:
        if method == "GET":
            if url != f"{API}/repos/o/r/actions/artifacts?per_page=100":
                return FakeResponse(404)
            return jr({"artifacts": artifacts} if isinstance(artifacts, list) else artifacts, status=list_status)
        artifact_id = int(url.rsplit("/", 1)[1])
        deleted.append(artifact_id)
        return FakeResponse(delete_statuses.get(artifact_id, 204))

    return FakeSession(handler), deleted


async def test_prune_selects_and_deletes_only_stale_unexpired_artifacts() -> None:
    artifacts = [
        {"id": 1, "name": "bale-state-1", "created_at": "2026-01-01T00:00:00Z", "expired": False},
        {"id": 2, "name": "bale-state-2", "created_at": "2026-01-02T00:00:00Z", "expired": False},
        {"id": 3, "name": "bale-state-3", "created_at": "2026-01-03T00:00:00Z", "expired": True},
        {"id": 4, "name": "bale-state-4", "created_at": "2026-01-04T00:00:00Z", "expired": False},
        {"id": 5, "name": "bale-state-5", "created_at": "2026-01-05T00:00:00Z", "expired": False},
        {"id": 6, "name": "bale-state-6", "created_at": "2026-01-06T00:00:00Z", "expired": True},
        {"id": 7, "name": "other-7", "created_at": "2026-01-07T00:00:00Z", "expired": False},
        {"id": "8", "name": "bale-state-8", "created_at": "2026-01-08T00:00:00Z", "expired": False},
        "junk",
    ]
    session, deleted = prune_session(artifacts, delete_statuses={2: 404, 4: 200})
    found, count = await prune_artifacts.prune(
        session, repo="o/r", token="tok", prefix="bale-state-", keep=2, max_delete=2
    )
    assert (found, count) == (6, 2)
    assert deleted == [4, 2]
    assert session.calls[0]["headers"]["Authorization"] == "Bearer tok"

    session0, deleted0 = prune_session(artifacts)
    assert await prune_artifacts.prune(
        session0, repo="o/r", token="tok", prefix="bale-state-", keep=0, max_delete=0
    ) == (6, 0)
    assert deleted0 == []

    session_big, deleted_big = prune_session(artifacts)
    assert await prune_artifacts.prune(
        session_big, repo="o/r", token="tok", prefix="bale-state-", keep=100, max_delete=10
    ) == (6, 0)
    assert deleted_big == []


async def test_prune_errors() -> None:
    artifacts: list[dict[str, Any]] = [
        {"id": 1, "name": "bale-state-1", "created_at": "2026-01-01T00:00:00Z", "expired": False},
        {"id": 2, "name": "bale-state-2", "created_at": "2026-01-02T00:00:00Z", "expired": False},
    ]
    for overrides in ({"repo": "bad repo"}, {"prefix": "a/b"}, {"prefix": "x" * 41}):
        kwargs: dict[str, Any] = {
            "repo": "o/r",
            "token": "tok",
            "prefix": "bale-state-",
            "keep": 1,
            "max_delete": 5,
        }
        kwargs.update(overrides)
        session, _ = prune_session(artifacts)
        with pytest.raises(ValueError):
            await prune_artifacts.prune(session, **kwargs)

    listing_failed, _ = prune_session(artifacts, list_status=500)
    with pytest.raises(RuntimeError):
        await prune_artifacts.prune(listing_failed, repo="o/r", token="tok", prefix="bale-state-", keep=1, max_delete=5)

    for bad_list in ({"artifacts": "nope"}, {}, {"artifacts": None}):
        invalid, _ = prune_session(bad_list)
        with pytest.raises(RuntimeError):
            await prune_artifacts.prune(invalid, repo="o/r", token="tok", prefix="bale-state-", keep=1, max_delete=5)

    delete_failed, deleted = prune_session(artifacts, delete_statuses={1: 500})
    with pytest.raises(RuntimeError):
        await prune_artifacts.prune(delete_failed, repo="o/r", token="tok", prefix="bale-state-", keep=1, max_delete=5)
    assert deleted == [1]


def test_prune_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert prune_artifacts.main([]) == 0
    assert "هشدار" in capsys.readouterr().out

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    calls: list[dict[str, Any]] = []
    outcome: dict[str, Any] = {"result": (5, 2)}

    async def fake_prune(session: Any, **kwargs: Any) -> tuple[int, int]:
        calls.append(kwargs)
        if isinstance(outcome["result"], BaseException):
            raise outcome["result"]
        return outcome["result"]

    monkeypatch.setattr(prune_artifacts, "prune", fake_prune)
    assert prune_artifacts.main(["--prefix", "p-", "--keep", "3", "--max-delete", "4"]) == 0
    out = capsys.readouterr().out
    assert "5" in out and "2" in out
    assert calls[-1] == {"repo": "o/r", "token": "tok", "prefix": "p-", "keep": 3, "max_delete": 4}

    assert prune_artifacts.main([]) == 0
    capsys.readouterr()
    assert calls[-1] == {"repo": "o/r", "token": "tok", "prefix": "bale-state-", "keep": 14, "max_delete": 20}

    for error in (RuntimeError("bad"), OSError("disk"), ValueError("invalid")):
        outcome["result"] = error
        assert prune_artifacts.main([]) == 0
        out = capsys.readouterr().out
        assert "هشدار: پاک‌سازی آرتیفکت‌های قدیمی انجام نشد" in out


# ---------------------------------------------------------------------------
# watchdog
# ---------------------------------------------------------------------------


def wd_opener(
    *,
    repo_body: Any = None,
    workflow_body: Any = None,
    runs_body: Any = None,
    post_result: Any = (204, b""),
    overrides: dict[str, Any] | None = None,
) -> GithubOpener:
    if runs_body is None:
        runs_value: Any = {"workflow_runs": []}
    elif isinstance(runs_body, list):
        runs_value = {"workflow_runs": runs_body}
    else:
        runs_value = runs_body
    routes: dict[str, Any] = {
        REPO_URL: (200, _json_bytes({"default_branch": "main"} if repo_body is None else repo_body)),
        WF_URL: (200, _json_bytes({"id": 7, "path": ".github/workflows/run-bot.yml"} if workflow_body is None else workflow_body)),
        WATCHDOG_RUNS_URL: (200, _json_bytes(runs_value)),
    }
    if overrides:
        routes.update(overrides)
    return GithubOpener(routes, post_result=post_result)


def test_watchdog_dispatches_when_no_active_run_and_last_is_safe() -> None:
    opener = wd_opener(
        runs_body=[
            {"id": 9, "status": "completed", "conclusion": "success", "created_at": "2026-01-02T00:00:00Z", "run_number": 5},
            {"id": 8, "status": "completed", "conclusion": "failure", "created_at": "2026-01-01T00:00:00Z", "run_number": 4},
            {"id": 7, "status": "completed", "conclusion": "skipped", "created_at": "2026-01-03T00:00:00Z", "run_number": 6},
        ]
    )
    result = watchdog.check_and_dispatch(repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener)
    assert result == "dispatched"
    post_requests = [request for request in opener.requests if request.get_method() == "POST"]
    assert len(post_requests) == 1
    request = post_requests[0]
    assert request.full_url == DISPATCH_URL
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"ref": "main", "inputs": {"reason": "watchdog", "parent_run_id": ""}}


def test_watchdog_returns_existing_for_active_runs() -> None:
    for status in ("in_progress", "queued", "waiting", "requested", "pending"):
        opener = wd_opener(runs_body=[{"id": 3, "status": status}])
        assert watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener
        ) == f"existing:3:{status}"
        assert all(request.get_method() == "GET" for request in opener.requests)


@pytest.mark.parametrize("conclusion", sorted(watchdog.BLOCKING_CONCLUSIONS))
def test_watchdog_blocks_after_blocking_conclusion(conclusion: str) -> None:
    opener = wd_opener(
        runs_body=[{"id": 12, "status": "completed", "conclusion": conclusion, "created_at": "2026-01-02T00:00:00Z", "run_number": 1}]
    )
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener
    ) == f"blocked:12:{conclusion}"
    assert all(request.get_method() == "GET" for request in opener.requests)


@pytest.mark.parametrize("conclusion", ["success", "neutral", "skipped", "", None])
def test_watchdog_non_blocking_conclusions_can_dispatch(conclusion: Any) -> None:
    opener = wd_opener(
        runs_body=[{"id": 12, "status": "completed", "conclusion": conclusion, "created_at": "2026-01-02T00:00:00Z", "run_number": 1}]
    )
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener
    ) == "dispatched"


def test_watchdog_uses_newest_completed_run() -> None:
    newer_failure = wd_opener(
        runs_body=[
            {"id": 10, "status": "completed", "conclusion": "success", "created_at": "2026-01-02T00:00:00Z", "run_number": 5},
            {"id": 11, "status": "completed", "conclusion": "failure", "created_at": "2026-01-03T00:00:00Z", "run_number": 4},
        ]
    )
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=newer_failure
    ) == "blocked:11:failure"

    newer_neutral_same_time = wd_opener(
        runs_body=[
            {"id": 20, "status": "completed", "conclusion": "startup_failure", "created_at": "2026-01-02T00:00:00Z", "run_number": 5},
            {"id": 21, "status": "completed", "conclusion": "success", "created_at": "2026-01-02T00:00:00Z", "run_number": 5},
        ]
    )
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=newer_neutral_same_time
    ) == "dispatched"

    newer_number = wd_opener(
        runs_body=[
            {"id": 30, "status": "completed", "conclusion": "success", "created_at": "2026-01-02T00:00:00Z", "run_number": 7},
            {"id": 31, "status": "completed", "conclusion": "timed_out", "created_at": "2026-01-02T00:00:00Z", "run_number": 6},
        ]
    )
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=newer_number
    ) == "dispatched"


def test_watchdog_dry_run_and_wrong_ref_do_not_post() -> None:
    opener = wd_opener()
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener, dry_run=True
    ) == "would-dispatch"
    assert all(request.get_method() == "GET" for request in opener.requests)

    wrong_ref = wd_opener()
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref="dev", opener=wrong_ref
    ) == "wrong-ref:main"
    assert len(wrong_ref.requests) == 1

    any_ref = wd_opener(runs_body=[{"id": 4, "status": "queued"}])
    assert watchdog.check_and_dispatch(
        repo="o/r", token="tok", workflow_file="run-bot.yml", ref=None, opener=any_ref
    ) == "existing:4:queued"


def test_watchdog_validation_and_errors() -> None:
    for kwargs in ({"repo": "bad repo"}, {"token": ""}):
        base: dict[str, Any] = {"repo": "o/r", "token": "tok", "workflow_file": "run-bot.yml", "ref": "main"}
        base.update(kwargs)
        with pytest.raises(watchdog.WatchdogError):
            watchdog.check_and_dispatch(opener=wd_opener(), **base)

    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(repo_body={"default_branch": ""}),
        )
    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(workflow_body={"id": "7"}),
        )
    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(workflow_body={"id": 7, "path": ".github/workflows/other.yml"}),
        )
    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(runs_body={"workflow_runs": "nope"}),
        )
    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(overrides={REPO_URL: (200, b"not json")}),
        )

    for status, fragment in ((401, "401"), (403, "403"), (404, "404"), (429, "429"), (500, "500")):
        with pytest.raises(watchdog.WatchdogError) as exc:
            watchdog.check_and_dispatch(
                repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
                opener=wd_opener(overrides={REPO_URL: (status, b"")}),
            )
        assert fragment in str(exc.value)

    http_error = urllib.error.HTTPError(REPO_URL, 401, "denied", None, None)
    with pytest.raises(watchdog.WatchdogError) as exc_http:
        watchdog.check_and_dispatch(
            repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main",
            opener=wd_opener(overrides={REPO_URL: http_error}),
        )
    assert "401" in str(exc_http.value)

    missing_repo = wd_opener(overrides={REPO_URL: (404, b"")})
    with pytest.raises(watchdog.WatchdogError):
        watchdog.check_and_dispatch(repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=missing_repo)


def test_watchdog_dispatch_failures() -> None:
    for status in (400, 403, 429):
        opener = wd_opener(post_result=(status, b""))
        with pytest.raises(watchdog.WatchdogError):
            watchdog.check_and_dispatch(repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener)

    for status in (500, 502, 503):
        opener = wd_opener(post_result=(status, b""))
        with pytest.raises(watchdog.AmbiguousDispatch):
            watchdog.check_and_dispatch(repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener)

    for error in (urllib.error.URLError("down"), TimeoutError("slow"), OSError("net")):
        opener = wd_opener(post_result=error)
        with pytest.raises(watchdog.AmbiguousDispatch):
            watchdog.check_and_dispatch(repo="o/r", token="tok", workflow_file="run-bot.yml", ref="main", opener=opener)


def test_watchdog_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("BOT_ENABLED", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    assert watchdog.main([]) == 0
    assert "غیرفعال" in capsys.readouterr().out

    monkeypatch.setenv("BOT_ENABLED", "true")
    assert watchdog.main([]) == 2
    assert "GITHUB_TOKEN یا GITHUB_REPOSITORY" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    calls: list[dict[str, Any]] = []
    outcome: dict[str, Any] = {"result": "dispatched"}

    def fake_check(**kwargs: Any) -> str:
        calls.append(kwargs)
        if isinstance(outcome["result"], BaseException):
            raise outcome["result"]
        return str(outcome["result"])

    monkeypatch.setattr(watchdog, "check_and_dispatch", fake_check)
    assert watchdog.main(["--workflow", "run-bot.yml", "--dry-run"]) == 0
    assert "اجرای تازه ربات با موفقیت درخواست شد." in capsys.readouterr().out
    assert calls[-1] == {"repo": "o/r", "token": "tok", "workflow_file": "run-bot.yml", "ref": "main", "dry_run": True}

    assert watchdog.main(["--repo", "a/b", "--ref", "dev"]) == 0
    capsys.readouterr()
    assert calls[-1]["repo"] == "a/b"
    assert calls[-1]["ref"] == "dev"
    assert calls[-1]["dry_run"] is False

    cases = [
        ("would-dispatch", "در حالت آزمایشی"),
        ("existing:8:in_progress", "8"),
        ("blocked:9:failure", "متوقف شد"),
        ("wrong-ref:main", "شاخه پیش‌فرض"),
    ]
    for value, fragment in cases:
        outcome["result"] = value
        assert watchdog.main([]) == 0
        out = capsys.readouterr().out
        assert fragment in out
    outcome["result"] = "blocked:9:failure"
    assert watchdog.main([]) == 0
    assert "failure" in capsys.readouterr().out

    outcome["result"] = watchdog.AmbiguousDispatch("maybe")
    assert watchdog.main([]) == 0
    err = capsys.readouterr().err
    assert "هشدار: maybe" in err and "دوباره بررسی" in err

    for error in (watchdog.WatchdogError("bad"), urllib.error.URLError("down"), OSError("net")):
        outcome["result"] = error
        assert watchdog.main([]) == 1
        assert "خطا در بررسی نگهبان" in capsys.readouterr().err

    outcome["result"] = "weird"
    assert watchdog.main([]) == 1
    assert "نتیجه غیرمنتظره: weird" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# reassemble
# ---------------------------------------------------------------------------


def test_find_parts_validation_and_ordering(tmp_path: Path) -> None:
    for bad_prefix in ("", ".", "..", "a/b", "a\\b", "a\x00b", "x" * 121):
        (tmp_path / "p.zip.001").write_bytes(b"a")
        with pytest.raises(reassemble.ReassembleError):
            reassemble.find_parts(tmp_path, bad_prefix)

    with pytest.raises(reassemble.ReassembleError):
        reassemble.find_parts(tmp_path / "missing", "p")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    (empty_dir / "p.zip.1").write_bytes(b"x")
    (empty_dir / "other.zip.001").write_bytes(b"x")
    (empty_dir / "p.zip.002").mkdir()
    with pytest.raises(reassemble.ReassembleError):
        reassemble.find_parts(empty_dir, "p")

    (empty_dir / "p.zip.000").write_bytes(b"x")
    with pytest.raises(reassemble.ReassembleError):
        reassemble.find_parts(empty_dir, "p")

    gap_dir = tmp_path / "gap"
    gap_dir.mkdir()
    (gap_dir / "p.zip.003").write_bytes(b"c")
    (gap_dir / "p.zip.001").write_bytes(b"a")
    with pytest.raises(reassemble.ReassembleError) as exc:
        reassemble.find_parts(gap_dir, "p")
    assert "غایب" in str(exc.value) and "[2]" in str(exc.value)

    four_digit = tmp_path / "four"
    four_digit.mkdir()
    (four_digit / "p.zip.0002").write_bytes(b"b")
    (four_digit / "p.zip.0001").write_bytes(b"a")
    (four_digit / "junk.txt").write_bytes(b"j")
    parts = reassemble.find_parts(four_digit, "p")
    assert [part.name for part in parts] == ["p.zip.0001", "p.zip.0002"]

    duplicate = tmp_path / "dup"
    duplicate.mkdir()
    (duplicate / "p.zip.001").write_bytes(b"a")
    (duplicate / "p.zip.0001").write_bytes(b"a")
    with pytest.raises(reassemble.ReassembleError):
        reassemble.find_parts(duplicate, "p")


def test_join_parts_hash_checks_and_cleanup(tmp_path: Path) -> None:
    first = tmp_path / "p.zip.001"
    second = tmp_path / "p.zip.002"
    first.write_bytes(b"abc")
    second.write_bytes(b"def")
    output = tmp_path / "out" / "p.zip"
    output.parent.mkdir()
    digest = hashlib.sha256(b"abcdef").hexdigest()

    with pytest.raises(reassemble.ReassembleError):
        reassemble.join_parts([first, second], output, "0" * 64)
    assert not output.exists()
    assert not output.with_name(output.name + ".partial").exists()

    assert reassemble.join_parts([first, second], output, digest.upper()) == digest
    assert output.read_bytes() == b"abcdef"

    output.write_bytes(b"stale")
    assert reassemble.join_parts([first, second], output, None) == digest
    assert output.read_bytes() == b"abcdef"


def test_extract_zip_rejects_unsafe_members(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    archive = tmp_path / "archive.zip"
    archive.write_bytes(make_zip([("dir/", b""), ("dir/a.txt", b"hello"), ("b.bin", b"\x00\x01")]))
    assert reassemble.extract_zip(archive, dest) == 2
    assert (dest / "dir" / "a.txt").read_bytes() == b"hello"
    assert (dest / "b.bin").read_bytes() == b"\x00\x01"

    existing = tmp_path / "existing"
    (existing / "dir").mkdir(parents=True)
    (existing / "dir" / "a.txt").write_bytes(b"keep")
    with pytest.raises(reassemble.ReassembleError) as exc:
        reassemble.extract_zip(archive, existing)
    assert "از قبل وجود دارد" in str(exc.value)
    assert (existing / "dir" / "a.txt").read_bytes() == b"keep"

    for bad_name in ("../evil.txt", "dir/../../evil.txt", "/abs.txt", "C:/evil.txt"):
        bad_archive = tmp_path / "bad.zip"
        bad_archive.write_bytes(make_zip([(bad_name, b"x")]))
        target = tmp_path / "safe"
        with pytest.raises(reassemble.ReassembleError):
            reassemble.extract_zip(bad_archive, target)
        assert not (tmp_path / "evil.txt").exists()

    symlink_archive = tmp_path / "symlink.zip"
    symlink_archive.write_bytes(make_symlink_zip("link"))
    with pytest.raises(reassemble.ReassembleError) as exc_link:
        reassemble.extract_zip(symlink_archive, tmp_path / "safe-link")
    assert "پیوند نمادین" in str(exc_link.value)

    empty_archive = tmp_path / "empty.zip"
    empty_archive.write_bytes(make_zip([]))
    assert reassemble.extract_zip(empty_archive, tmp_path / "empty-dest") == 0

    corrupt = tmp_path / "corrupt.zip"
    corrupt.write_bytes(b"not a zip")
    with pytest.raises(reassemble.ReassembleError):
        reassemble.extract_zip(corrupt, tmp_path / "corrupt-dest")


def _write_parts(directory: Path, prefix: str, data: bytes, pieces: int = 2) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    bounds = [len(data) * index // pieces for index in range(pieces + 1)]
    for index in range(pieces):
        chunk = data[bounds[index] : bounds[index + 1]]
        (directory / f"{prefix}.zip.{index + 1:03d}").write_bytes(chunk)
    return hashlib.sha256(data).hexdigest()


def test_reassemble_main_validation_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parts = tmp_path / "parts"
    parts.mkdir()
    assert reassemble.main(["--prefix", "p", "--sha256", "xyz", "--parts-dir", str(parts)]) == 2
    assert "۶۴ رقم" in capsys.readouterr().err
    assert reassemble.main(["--prefix", "p", "--extract-to", str(tmp_path / "x"), "--parts-dir", str(parts)]) == 2
    assert "الزامی" in capsys.readouterr().err
    assert reassemble.main(["--prefix", "a/b", "--parts-dir", str(parts)]) == 2
    assert "نام پایه ZIP نامعتبر" in capsys.readouterr().err
    assert reassemble.main(["--prefix", "p", "--parts-dir", str(tmp_path / "missing")]) == 1
    assert "پوشه" in capsys.readouterr().err

    assert reassemble.main(["--prefix", "p", "--parts-dir", str(parts)]) == 1
    assert "پیدا نشد" in capsys.readouterr().err

    (parts / "p.zip.001").write_bytes(b"a")
    (parts / "p.zip.003").write_bytes(b"c")
    assert reassemble.main(["--prefix", "p", "--parts-dir", str(parts)]) == 1
    assert "غایب" in capsys.readouterr().err

    wrong = tmp_path / "wrong"
    _write_parts(wrong, "data", b"hello")
    assert reassemble.main(["--prefix", "data", "--sha256", "0" * 64, "--parts-dir", str(wrong)]) == 1
    assert "SHA-256" in capsys.readouterr().err
    assert not (wrong / "data.zip").exists()
    assert not list(wrong.glob("*.partial"))


def test_reassemble_main_success_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw_dir = tmp_path / "raw"
    digest = _write_parts(raw_dir, "bundle", b"hello")
    assert reassemble.main(["--prefix", "bundle.zip", "--parts-dir", str(raw_dir)]) == 0
    out = capsys.readouterr().out
    assert "تعداد بخش‌ها: 2" in out
    assert digest in out
    assert "تأیید نشد" in out
    assert (raw_dir / "bundle.zip").read_bytes() == b"hello"

    zip_bytes = make_zip([("folder/", b""), ("folder/note.txt", b"content")])
    archive_dir = tmp_path / "archive"
    digest_zip = _write_parts(archive_dir, "bundle", zip_bytes)
    extracted = tmp_path / "extracted" / "nested"
    output = tmp_path / "custom" / "final.zip"
    assert reassemble.main(
        [
            "--prefix", "bundle",
            "--sha256", digest_zip.upper(),
            "--parts-dir", str(archive_dir),
            "--output", str(output),
            "--extract-to", str(extracted),
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "با موفقیت تأیید شد" in out
    assert "تعداد فایل استخراج‌شده: 1" in out
    assert output.read_bytes() == zip_bytes
    assert (extracted / "folder" / "note.txt").read_bytes() == b"content"

    bad_zip_dir = tmp_path / "badzip"
    bad_digest = _write_parts(bad_zip_dir, "junk", b"this is not a zip file", pieces=1)
    bad_extract = tmp_path / "bad-extract"
    assert reassemble.main(
        [
            "--prefix", "junk",
            "--sha256", bad_digest,
            "--parts-dir", str(bad_zip_dir),
            "--extract-to", str(bad_extract),
        ]
    ) == 1
    assert "ZIP معتبر" in capsys.readouterr().err
    assert (bad_zip_dir / "junk.zip").exists()
    assert bad_extract.is_dir() and not any(bad_extract.iterdir())


# ---------------------------------------------------------------------------
# create_telegram_session
# ---------------------------------------------------------------------------


def test_session_parse_args_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_API_ID", "99")
    monkeypatch.setenv("TELEGRAM_PROXY", "socks5://p:1080")
    args = create_telegram_session._parse_args([])
    assert args.output == ".telegram-session"
    assert args.api_id == "99"
    assert args.proxy == "socks5://p:1080"
    assert args.force is False

    args2 = create_telegram_session._parse_args(["--output", "x", "--api-id", "42", "--proxy", "http://p:8080", "--force"])
    assert (args2.output, args2.api_id, args2.proxy, args2.force) == ("x", "42", "http://p:8080", True)


def test_session_create_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "session.txt"
    out.write_text("old", encoding="utf-8")
    args = create_telegram_session._parse_args(["--output", str(out), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args)) == 1
    assert "از قبل وجود دارد" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "old"

    fresh = tmp_path / "fresh.txt"
    bad_id = create_telegram_session._parse_args(["--output", str(fresh), "--api-id", "abc"])
    assert asyncio.run(create_telegram_session._create(bad_id)) == 2
    assert "TELEGRAM_API_ID" in capsys.readouterr().err
    assert not fresh.exists()

    zero_id = create_telegram_session._parse_args(["--output", str(fresh), "--api-id", "0"])
    assert asyncio.run(create_telegram_session._create(zero_id)) == 2
    capsys.readouterr()

    monkeypatch.setenv("TELEGRAM_API_HASH", "not-hex")
    bad_hash = create_telegram_session._parse_args(["--output", str(fresh), "--api-id", "123"])
    assert asyncio.run(create_telegram_session._create(bad_hash)) == 2
    assert "TELEGRAM_API_HASH" in capsys.readouterr().err
    assert not fresh.exists()

    monkeypatch.setenv("TELEGRAM_API_HASH", "a" * 32)
    for proxy in ("ftp://proxy:21", "http://proxy"):
        bad_proxy = create_telegram_session._parse_args(["--output", str(fresh), "--api-id", "123", "--proxy", proxy])
        assert asyncio.run(create_telegram_session._create(bad_proxy)) == 2
        assert "پروکسی" in capsys.readouterr().err
        assert not fresh.exists()


def _fake_client(
    *,
    authorized: bool = True,
    save_value: str = "SESSION-SECRET-VALUE",
    me: Any = None,
    start_exc: BaseException | None = None,
) -> tuple[type, list[Any]]:
    instances: list[Any] = []

    class FakeClient:
        def __init__(self, session: Any, api_id: int, api_hash: str, **kwargs: Any) -> None:
            self.session = SimpleNamespace(save=lambda: save_value)
            self.api_id = api_id
            self.api_hash = api_hash
            self.kwargs = kwargs
            self.disconnected = False
            instances.append(self)

        async def start(self) -> None:
            if start_exc is not None:
                raise start_exc

        async def is_user_authorized(self) -> bool:
            return authorized

        async def get_me(self) -> Any:
            return SimpleNamespace(id=77, username="tester") if me is None else me

        async def disconnect(self) -> None:
            self.disconnected = True

    return FakeClient, instances


def test_session_create_success_with_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_cls, instances = _fake_client()
    monkeypatch.setattr(create_telegram_session, "TelegramClient", fake_cls)
    monkeypatch.setenv("TELEGRAM_API_HASH", "A" * 32)
    out = tmp_path / "nested" / "session.txt"
    args = create_telegram_session._parse_args(
        ["--output", str(out), "--api-id", "12345", "--proxy", "http://user:p%40ss@proxy.example:8080"]
    )
    assert asyncio.run(create_telegram_session._create(args)) == 0
    captured = capsys.readouterr()
    assert "SESSION-SECRET-VALUE" not in captured.out + captured.err
    assert "نشست با موفقیت ساخته شد" in captured.out
    assert out.read_text(encoding="utf-8") == "SESSION-SECRET-VALUE"
    client = instances[0]
    assert client.api_id == 12345
    assert client.kwargs["proxy"] == {
        "proxy_type": "http",
        "addr": "proxy.example",
        "port": 8080,
        "rdns": True,
        "username": "user",
        "password": "p@ss",
    }
    assert client.kwargs["timeout"] == 30
    assert client.disconnected is True

    fake_cls_force, force_instances = _fake_client()
    monkeypatch.setattr(create_telegram_session, "TelegramClient", fake_cls_force)
    force_args = create_telegram_session._parse_args(["--output", str(out), "--api-id", "12345", "--force"])
    assert asyncio.run(create_telegram_session._create(force_args)) == 0
    capsys.readouterr()
    assert out.read_text(encoding="utf-8") == "SESSION-SECRET-VALUE"
    assert force_instances[0].kwargs["proxy"] is None


def test_session_create_failures_do_not_leak_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TELEGRAM_API_HASH", "a" * 32)

    unauthorized_cls, unauthorized_instances = _fake_client(authorized=False)
    monkeypatch.setattr(create_telegram_session, "TelegramClient", unauthorized_cls)
    out = tmp_path / "unauth.txt"
    args = create_telegram_session._parse_args(["--output", str(out), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args)) == 1
    captured = capsys.readouterr()
    assert "ورود به تلگرام کامل نشد" in captured.err
    assert not out.exists()
    assert unauthorized_instances[0].disconnected is True

    empty_cls, _ = _fake_client(save_value="")
    monkeypatch.setattr(create_telegram_session, "TelegramClient", empty_cls)
    out2 = tmp_path / "empty.txt"
    args2 = create_telegram_session._parse_args(["--output", str(out2), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args2)) == 1
    assert "نشست ساخته نشد" in capsys.readouterr().err
    assert not out2.exists()

    boom_cls, boom_instances = _fake_client(start_exc=RuntimeError("super-secret-token"))
    monkeypatch.setattr(create_telegram_session, "TelegramClient", boom_cls)
    out3 = tmp_path / "boom.txt"
    args3 = create_telegram_session._parse_args(["--output", str(out3), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args3)) == 1
    captured = capsys.readouterr()
    assert "RuntimeError" in captured.err
    assert "super-secret-token" not in captured.out + captured.err
    assert not out3.exists()
    assert boom_instances[0].disconnected is True

    interrupt_cls, interrupt_instances = _fake_client(start_exc=KeyboardInterrupt())
    monkeypatch.setattr(create_telegram_session, "TelegramClient", interrupt_cls)
    out4 = tmp_path / "interrupt.txt"
    args4 = create_telegram_session._parse_args(["--output", str(out4), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args4)) == 130
    assert "لغو شد" in capsys.readouterr().err
    assert not out4.exists()
    assert interrupt_instances[0].disconnected is True

    ids_cls, _ = _fake_client(me=SimpleNamespace(id=88, username=None))
    monkeypatch.setattr(create_telegram_session, "TelegramClient", ids_cls)
    out5 = tmp_path / "idonly.txt"
    args5 = create_telegram_session._parse_args(["--output", str(out5), "--api-id", "1"])
    assert asyncio.run(create_telegram_session._create(args5)) == 0
    assert "(شناسه 88)" in capsys.readouterr().out
