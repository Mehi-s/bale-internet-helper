from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ACTIVE_STATUSES = {"in_progress", "queued", "waiting", "requested", "pending"}


class DispatchError(Exception):
    pass


class DispatchAmbiguous(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-rollover",
    }


def _status_error(context: str, status: int) -> DispatchError:
    if status in {401, 403}:
        return DispatchError(f"{context}: دسترسی GitHub رد شد (کد {status}).")
    if status == 404:
        return DispatchError(f"{context}: منبع GitHub پیدا نشد (کد 404).")
    return DispatchError(f"{context}: پاسخ ناموفق GitHub (کد {status}).")


async def _get_json(session: Any, url: str, token: str) -> Any:
    async with session.get(
        url,
        headers=_headers(token),
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        if response.status != 200:
            raise _status_error("دریافت اطلاعات از GitHub", int(response.status))
        try:
            return await response.json(content_type=None)
        except Exception as exc:
            raise DispatchError("پاسخ JSON نامعتبر از GitHub.") from exc


async def dispatch_successor(
    session: Any,
    *,
    repo: str,
    token: str,
    workflow_file: str,
    ref: str,
    reason: str,
    parent_run_id: str,
    current_run_id: str,
) -> str:
    if not REPO_RE.fullmatch(repo):
        raise DispatchError("نام مخزن GitHub نامعتبر است.")
    if not token:
        raise DispatchError("توکن GitHub در دسترس نیست.")
    if not current_run_id:
        raise DispatchError("شناسه اجرای فعلی مشخص نیست.")

    repo_data = await _get_json(session, f"{API_ROOT}/repos/{repo}", token)
    default_branch = repo_data.get("default_branch") if isinstance(repo_data, dict) else None
    if not isinstance(default_branch, str) or not default_branch:
        raise DispatchError("شاخه پیش‌فرض مخزن دریافت نشد.")
    if ref != default_branch:
        raise DispatchError(
            f"ارسال اجرای بعدی فقط از شاخه پیش‌فرض «{default_branch}» مجاز است؛ اجرای فعلی روی «{ref}» است."
        )

    workflow = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{quote(workflow_file)}",
        token,
    )
    if not isinstance(workflow, dict) or not isinstance(workflow.get("id"), int):
        raise DispatchError("شناسه گردش‌کار GitHub دریافت نشد.")
    if str(workflow.get("path") or "") != f".github/workflows/{workflow_file}":
        raise DispatchError("مسیر گردش‌کار GitHub با مسیر مورد انتظار مطابقت ندارد.")
    workflow_id = int(workflow["id"])

    runs_data = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/runs"
        f"?branch={quote(default_branch, safe='')}&event=workflow_dispatch&per_page=50",
        token,
    )
    runs = runs_data.get("workflow_runs") if isinstance(runs_data, dict) else None
    if not isinstance(runs, list):
        raise DispatchError("فهرست اجراهای GitHub دریافت نشد.")
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("id"), int):
            continue
        if str(run["id"]) == str(current_run_id):
            continue
        if run.get("status") in ACTIVE_STATUSES:
            return f"existing:{run['id']}:{run.get('status')}"

    payload = {
        "ref": default_branch,
        "inputs": {
            "reason": reason[:120],
            "parent_run_id": str(parent_run_id or current_run_id)[:40],
        },
    }
    url = f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/dispatches"
    try:
        async with session.post(
            url,
            headers=_headers(token),
            json=payload,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=25),
        ) as response:
            status = int(response.status)
            if 200 <= status < 300:
                return "dispatched"
            if status == 429 or 400 <= status < 500:
                raise _status_error("ارسال اجرای بعدی GitHub", status)
            raise DispatchAmbiguous(f"پاسخ نامشخص GitHub هنگام ارسال اجرای بعدی (کد {status}).")
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        raise DispatchAmbiguous("نتیجه درخواست ارسال اجرای بعدی نامشخص است.") from exc


async def _run(args: argparse.Namespace) -> int:
    enabled = os.environ.get("BOT_ENABLED", "").strip().lower()
    if enabled != "true":
        print("ربات غیرفعال است یا BOT_ENABLED برابر true نیست؛ اجرای بعدی ارسال نشد.")
        return 0
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "").strip()
    ref = args.ref or os.environ.get("GITHUB_REF_NAME", "").strip()
    current_run_id = args.current_run_id or os.environ.get("GITHUB_RUN_ID", "").strip()
    parent_run_id = os.environ.get("GITHUB_RUN_ID", "").strip() or current_run_id
    if not token or not repo or not ref or not current_run_id:
        print("خطا: GITHUB_TOKEN، GITHUB_REPOSITORY، GITHUB_REF_NAME یا GITHUB_RUN_ID در دسترس نیست.", file=sys.stderr)
        return 2
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=5),
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=60),
        ) as session:
            result = await dispatch_successor(
                session,
                repo=repo,
                token=token,
                workflow_file=args.workflow,
                ref=ref,
                reason=args.reason,
                parent_run_id=parent_run_id,
                current_run_id=current_run_id,
            )
    except DispatchAmbiguous as exc:
        print(f"هشدار: {exc} اگر اجرای بعدی شروع نشد، نگهبان زمان‌بندی‌شده تلاش می‌کند.", file=sys.stderr)
        return 0
    except (DispatchError, aiohttp.ClientError, TimeoutError, OSError) as exc:
        print(f"خطا در ارسال اجرای بعدی: {exc}", file=sys.stderr)
        return 1
    if result == "dispatched":
        print("اجرای بعدی با موفقیت درخواست شد.")
        return 0
    if result.startswith("existing:"):
        _, run_id, status = result.split(":", 2)
        print(f"اجرای فعال یا در انتظار دیگری وجود دارد (شناسه {run_id}، وضعیت {status})؛ اجرای جدیدی ارسال نشد.")
        return 0
    print(f"نتیجه غیرمنتظره: {result}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ارسال اجرای بعدی گردش‌کار ربات با workflow_dispatch پس از پایان مهلت جلسه"
    )
    parser.add_argument("--workflow", default="run-bot.yml")
    parser.add_argument("--reason", default="rollover")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--ref", default=None)
    parser.add_argument("--current-run-id", default=None)
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
