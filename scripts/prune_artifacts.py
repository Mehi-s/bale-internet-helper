from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-checkpoint-pruner",
    }


async def prune(
    session: Any,
    *,
    repo: str,
    token: str,
    prefix: str,
    keep: int,
    max_delete: int,
) -> tuple[int, int]:
    if not REPO_RE.fullmatch(repo):
        raise ValueError("invalid repository name")
    if not PREFIX_RE.fullmatch(prefix):
        raise ValueError("invalid artifact prefix")
    keep = max(1, min(keep, 50))
    max_delete = max(0, min(max_delete, 50))
    async with session.get(
        f"{API_ROOT}/repos/{repo}/actions/artifacts?per_page=100",
        headers=_headers(token),
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"artifact list failed with status {response.status}")
        data = await response.json(content_type=None)
    artifacts = data.get("artifacts") if isinstance(data, dict) else None
    if not isinstance(artifacts, list):
        raise RuntimeError("artifact list response was invalid")
    ours: list[tuple[str, int, bool]] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        name = artifact.get("name")
        artifact_id = artifact.get("id")
        if not isinstance(name, str) or not name.startswith(prefix):
            continue
        if not isinstance(artifact_id, int):
            continue
        ours.append((str(artifact.get("created_at") or ""), artifact_id, artifact.get("expired") is True))
    ours.sort(key=lambda item: (item[0], item[1]), reverse=True)
    stale = [item for item in ours[keep:] if not item[2]][:max_delete]
    deleted = 0
    for _, artifact_id, _ in stale:
        async with session.delete(
            f"{API_ROOT}/repos/{repo}/actions/artifacts/{artifact_id}",
            headers=_headers(token),
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status in {200, 202, 204, 404}:
                deleted += 1
            else:
                raise RuntimeError(f"artifact delete failed with status {response.status}")
    return len(ours), deleted


async def _run(args: argparse.Namespace) -> int:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print("هشدار: توکن یا مخزن برای پاک‌سازی آرتیفکت‌ها در دسترس نیست؛ پاک‌سازی انجام نشد.")
        return 0
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=3),
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=60),
        ) as session:
            found, deleted = await prune(
                session,
                repo=repo,
                token=token,
                prefix=args.prefix,
                keep=args.keep,
                max_delete=args.max_delete,
            )
    except (aiohttp.ClientError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
        print(f"هشدار: پاک‌سازی آرتیفکت‌های قدیمی انجام نشد: {exc}")
        return 0
    print(f"آرتیفکت‌های نقطه بازیابی بررسی‌شده: {found}؛ حذف‌شده: {deleted}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="پاک‌سازی محدود آرتیفکت‌های رمزنگاری‌شده قدیمی نقطه بازیابی")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--prefix", default="bale-state-")
    parser.add_argument("--keep", type=int, default=14)
    parser.add_argument("--max-delete", type=int, default=20)
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
