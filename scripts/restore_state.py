from __future__ import annotations

import argparse
import asyncio
import io
import os
import re
import stat
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet, InvalidToken  # noqa: E402

from bale_bot.config import ConfigError, validate_fernet_key  # noqa: E402

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
ARTIFACT_PREFIX = "bale-state-"
CHECKPOINT_NAME = "state.db.enc"
FORMAT_MAGIC = b"BALE-STATE-V1\n"
MAX_ARTIFACT_BYTES = 128 * 1024 * 1024
MAX_STATE_BYTES = 64 * 1024 * 1024
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class RestoreError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ArtifactInfo:
    artifact_id: int
    name: str
    created_at: str
    run_id: int


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-state-restore",
    }


def _header(headers: Any, name: str) -> str | None:
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return str(value) if value is not None else None


def _status_error(context: str, status: int) -> RestoreError:
    if status in {401, 403}:
        return RestoreError(f"{context}: دسترسی GitHub رد شد (کد {status}).")
    if status == 404:
        return RestoreError(f"{context}: منبع GitHub پیدا نشد (کد 404).")
    if status == 429 or status >= 500:
        return RestoreError(f"{context}: سرویس GitHub موقتاً در دسترس نیست (کد {status}).")
    return RestoreError(f"{context}: پاسخ ناموفق GitHub (کد {status}).")


async def _get_json(
    session: Any,
    url: str,
    token: str,
    *,
    timeout: float = 30,
) -> Any:
    async with session.get(
        url,
        headers=_headers(token),
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as response:
        if response.status != 200:
            raise _status_error("دریافت اطلاعات از GitHub", int(response.status))
        try:
            return await response.json(content_type=None)
        except Exception as exc:
            raise RestoreError("پاسخ JSON نامعتبر از GitHub.") from exc


async def fetch_workflow_id(session: Any, repo: str, token: str, workflow_file: str) -> int:
    data = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{quote(workflow_file)}",
        token,
    )
    if not isinstance(data, dict) or not isinstance(data.get("id"), int):
        raise RestoreError("شناسه گردش‌کار GitHub دریافت نشد.")
    path = str(data.get("path") or "")
    expected = f".github/workflows/{workflow_file}"
    if path != expected:
        raise RestoreError("مسیر گردش‌کار GitHub با مسیر مورد انتظار مطابقت ندارد.")
    return int(data["id"])


async def fetch_default_branch(session: Any, repo: str, token: str) -> str:
    data = await _get_json(session, f"{API_ROOT}/repos/{repo}", token)
    branch = data.get("default_branch") if isinstance(data, dict) else None
    if not isinstance(branch, str) or not branch:
        raise RestoreError("شاخه پیش‌فرض مخزن دریافت نشد.")
    return branch


async def _list_workflow_runs(session: Any, repo: str, token: str, workflow_id: int, branch: str) -> list[dict[str, Any]]:
    query = f"branch={quote(branch, safe='')}&event=workflow_dispatch&status=completed&per_page=30"
    data = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/runs?{query}",
        token,
    )
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        raise RestoreError("فهرست اجراهای GitHub دریافت نشد.")
    return [run for run in runs if isinstance(run, dict)]


def _trusted_run(run: dict[str, Any], repo: str, branch: str, workflow_file: str) -> bool:
    if run.get("event") != "workflow_dispatch":
        return False
    if run.get("head_branch") != branch:
        return False
    repository = run.get("repository") if isinstance(run.get("repository"), dict) else {}
    head_repository = run.get("head_repository") if isinstance(run.get("head_repository"), dict) else {}
    repo_name = str(repository.get("full_name") or "")
    if repo_name and repo_name.lower() != repo.lower():
        return False
    head_name = str(head_repository.get("full_name") or "")
    if head_name and head_name.lower() != repo.lower():
        return False
    path = str(run.get("path") or "")
    if path and path != f".github/workflows/{workflow_file}":
        return False
    return isinstance(run.get("id"), int)


def _trusted_artifact(artifact: dict[str, Any], run_id: int, branch: str, repo: str) -> bool:
    if artifact.get("expired") is True:
        return False
    name = artifact.get("name")
    if not isinstance(name, str) or not name.startswith(ARTIFACT_PREFIX):
        return False
    if not isinstance(artifact.get("id"), int):
        return False
    workflow_run = artifact.get("workflow_run") if isinstance(artifact.get("workflow_run"), dict) else {}
    if workflow_run:
        if workflow_run.get("id") not in (None, run_id):
            return False
        head_branch = workflow_run.get("head_branch")
        if head_branch is not None and head_branch != branch:
            return False
        head_repository = workflow_run.get("head_repository") if isinstance(workflow_run.get("head_repository"), dict) else {}
        full_name = str(head_repository.get("full_name") or "")
        if full_name and full_name.lower() != repo.lower():
            return False
        repository = workflow_run.get("repository") if isinstance(workflow_run.get("repository"), dict) else {}
        repo_name = str(repository.get("full_name") or "")
        if repo_name and repo_name.lower() != repo.lower():
            return False
    return True


async def find_latest_checkpoint(
    session: Any,
    repo: str,
    token: str,
    workflow_id: int,
    branch: str,
    workflow_file: str = "run-bot.yml",
) -> ArtifactInfo | None:
    runs = await _list_workflow_runs(session, repo, token, workflow_id, branch)
    for run in runs:
        if not _trusted_run(run, repo, branch, workflow_file):
            continue
        run_id = int(run["id"])
        data = await _get_json(
            session,
            f"{API_ROOT}/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100",
            token,
        )
        artifacts = data.get("artifacts") if isinstance(data, dict) else None
        if not isinstance(artifacts, list):
            continue
        candidates: list[ArtifactInfo] = []
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                continue
            if not _trusted_artifact(artifact, run_id, branch, repo):
                continue
            candidates.append(
                ArtifactInfo(
                    artifact_id=int(artifact["id"]),
                    name=str(artifact["name"]),
                    created_at=str(artifact.get("created_at") or ""),
                    run_id=run_id,
                )
            )
        if candidates:
            candidates.sort(key=lambda item: (item.created_at, item.artifact_id), reverse=True)
            return candidates[0]
    return None


async def download_artifact_zip(session: Any, repo: str, token: str, artifact_id: int) -> bytes:
    url = f"{API_ROOT}/repos/{repo}/actions/artifacts/{artifact_id}/zip"
    headers = _headers(token)
    for _ in range(4):
        async with session.get(
            url,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as response:
            status = int(response.status)
            if status in {301, 302, 303, 307, 308}:
                location = _header(response.headers, "Location")
                if not location or not location.startswith("https://"):
                    raise RestoreError("مسیر دانلود آرتیفکت GitHub نامعتبر است.")
                url = location
                headers = {"User-Agent": "bale-bot-state-restore"}
                continue
            if status != 200:
                raise _status_error("دانلود آرتیفکت GitHub", status)
            length_header = _header(response.headers, "Content-Length")
            if length_header and length_header.isdigit() and int(length_header) > MAX_ARTIFACT_BYTES:
                raise RestoreError("حجم آرتیفکت GitHub بیش از حد مجاز است.")
            budget = MAX_ARTIFACT_BYTES + 1
            async with asyncio.timeout(120):
                data = await response.content.read(budget)
            if len(data) > MAX_ARTIFACT_BYTES:
                raise RestoreError("حجم آرتیفکت GitHub بیش از حد مجاز است.")
            return data
    raise RestoreError("تعداد تغییر مسیرهای دانلود آرتیفکت بیش از حد مجاز است.")


def extract_checkpoint(zip_bytes: bytes) -> bytes:
    if len(zip_bytes) > MAX_ARTIFACT_BYTES:
        raise RestoreError("حجم آرتیفکت GitHub بیش از حد مجاز است.")
    try:
        bundle = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except (zipfile.BadZipFile, ValueError) as exc:
        raise RestoreError("آرتیفکت دانلودشده یک فایل ZIP معتبر نیست.") from exc
    with bundle:
        infos = bundle.infolist()
        files = [entry for entry in infos if not entry.is_dir()]
        if len(files) != 1:
            raise RestoreError("آرتیفکت باید فقط یک فایل وضعیت داشته باشد.")
        for entry in infos:
            if entry.is_dir():
                dir_path = PurePosixPath(entry.filename.rstrip("/"))
                if dir_path.parts != ("checkpoint",):
                    raise RestoreError("پوشه اضافه یا نامعتبر در آرتیفکت شناسایی شد.")
        info = files[0]
        name = info.filename
        if not name or "\\" in name or "\x00" in name or name.startswith("/"):
            raise RestoreError("نام فایل داخل آرتیفکت نامعتبر است.")
        path = PurePosixPath(name)
        if any(part in {"", ".", ".."} for part in path.parts):
            raise RestoreError("مسیر فایل داخل آرتیفکت نامعتبر است.")
        if path.name != CHECKPOINT_NAME or len(path.parts) > 2:
            raise RestoreError("فایل وضعیت داخل آرتیفکت نامعتبر است.")
        if len(path.parts) == 2 and path.parts[0] != "checkpoint":
            raise RestoreError("مسیر فایل وضعیت داخل آرتیفکت نامعتبر است.")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise RestoreError("پیوند نمادین داخل آرتیفکت پشتیبانی نمی‌شود.")
        if info.file_size > MAX_ARTIFACT_BYTES:
            raise RestoreError("حجم فایل وضعیت بیش از حد مجاز است.")
        try:
            data = bundle.read(info)
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError) as exc:
            raise RestoreError("خواندن فایل وضعیت از آرتیفکت ناموفق بود.") from exc
        if len(data) > MAX_ARTIFACT_BYTES:
            raise RestoreError("حجم فایل وضعیت بیش از حد مجاز است.")
        if not data:
            raise RestoreError("فایل وضعیت خالی است.")
        return data


def decrypt_checkpoint(encrypted: bytes, key: str) -> bytes:
    validate_fernet_key(key)
    try:
        raw = Fernet(key.encode("ascii")).decrypt(encrypted)
    except (InvalidToken, ValueError) as exc:
        raise RestoreError("رمزگشایی فایل وضعیت ناموفق بود؛ فایل نامعتبر یا دستکاری شده است.") from exc
    if not raw.startswith(FORMAT_MAGIC):
        raise RestoreError("نسخه فایل وضعیت پشتیبانی نمی‌شود.")
    compressed = raw[len(FORMAT_MAGIC) :]
    try:
        decompressor = zlib.decompressobj()
        data = decompressor.decompress(compressed, MAX_STATE_BYTES + 1)
        if len(data) > MAX_STATE_BYTES or decompressor.unconsumed_tail:
            raise RestoreError("حجم پایگاه داده وضعیت پس از رمزگشایی بیش از حد مجاز است.")
        if not decompressor.eof:
            raise RestoreError("داده فشرده وضعیت کامل نیست.")
        tail = decompressor.flush()
        if len(data) + len(tail) > MAX_STATE_BYTES:
            raise RestoreError("حجم پایگاه داده وضعیت پس از رمزگشایی بیش از حد مجاز است.")
        data += tail
    except zlib.error as exc:
        raise RestoreError("داده وضعیت پس از رمزگشایی نامعتبر است.") from exc
    if not data.startswith(b"SQLite format 3\x00"):
        raise RestoreError("پایگاه داده بازیابی‌شده یک فایل SQLite معتبر نیست.")
    return data


def write_database(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(dest) + suffix).unlink(missing_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".restore-", dir=dest.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as sink:
            sink.write(data)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, dest)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


async def restore(
    session: Any,
    *,
    repo: str,
    token: str,
    key: str,
    ref: str | None,
    dest: Path,
    workflow_file: str = "run-bot.yml",
) -> ArtifactInfo | None:
    if not REPO_RE.fullmatch(repo):
        raise RestoreError("نام مخزن GitHub نامعتبر است؛ قالب درست: owner/repo")
    if not token:
        raise RestoreError("توکن GitHub در دسترس نیست.")
    validate_fernet_key(key)
    branch = await fetch_default_branch(session, repo, token)
    if ref is not None and ref != branch:
        raise RestoreError(
            f"بازیابی وضعیت فقط از شاخه پیش‌فرض «{branch}» مجاز است؛ اجرای فعلی روی «{ref}» است."
        )
    workflow_id = await fetch_workflow_id(session, repo, token, workflow_file)
    artifact = await find_latest_checkpoint(session, repo, token, workflow_id, branch, workflow_file)
    if artifact is None:
        return None
    zip_bytes = await download_artifact_zip(session, repo, token, artifact.artifact_id)
    encrypted = extract_checkpoint(zip_bytes)
    data = decrypt_checkpoint(encrypted, key)
    write_database(dest, data)
    return artifact


async def _run(args: argparse.Namespace) -> int:
    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        print("خطا: STATE_ENCRYPTION_KEY تنظیم نشده است.", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token:
        print("خطا: GITHUB_TOKEN در دسترس نیست.", file=sys.stderr)
        return 2
    ref = args.ref.strip() if args.ref is not None else os.environ.get("GITHUB_REF_NAME", "").strip() or None
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=5),
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=120),
        ) as session:
            artifact = await restore(
                session,
                repo=repo,
                token=token,
                key=key,
                ref=ref,
                dest=Path(args.dest),
                workflow_file=args.workflow,
            )
    except (RestoreError, ConfigError, aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        print(f"خطا در بازیابی وضعیت: {exc}", file=sys.stderr)
        return 1
    if artifact is None:
        print("نقطه بازیابی قبلی پیدا نشد؛ وضعیت تازه ساخته می‌شود.")
    else:
        print(f"وضعیت از آرتیفکت «{artifact.name}» (اجرای {artifact.run_id}) بازیابی شد.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="بازیابی جدیدترین نقطه بازیابی رمزنگاری‌شده ربات از آرتیفکت‌های GitHub Actions"
    )
    parser.add_argument("--dest", default="data/state.db")
    parser.add_argument("--repo", default=None, help="مالک/نام مخزن (پیش‌فرض: GITHUB_REPOSITORY)")
    parser.add_argument("--ref", default=None, help="شاخه فعلی؛ باید شاخه پیش‌فرض مخزن باشد")
    parser.add_argument("--workflow", default="run-bot.yml")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
