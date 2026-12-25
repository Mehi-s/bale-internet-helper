from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ACTIVE_STATUSES = {"in_progress", "queued", "waiting", "requested", "pending"}
BLOCKING_CONCLUSIONS = {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}


class WatchdogError(Exception):
    pass


class AmbiguousDispatch(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-watchdog",
    }


def _request(
    method: str,
    url: str,
    token: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: float = 30,
    opener: Any = None,
) -> tuple[int, bytes]:
    data = None
    headers = _headers(token)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    open_func = opener or urllib.request.urlopen
    try:
        with open_func(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


def _get_json(token: str, url: str, opener: Any = None) -> Any:
    status, body = _request("GET", url, token, opener=opener)
    if status != 200:
        if status in {401, 403}:
            raise WatchdogError(f"دسترسی GitHub رد شد (کد {status}).")
        if status == 404:
            raise WatchdogError("منبع GitHub پیدا نشد (کد 404).")
        raise WatchdogError(f"دریافت اطلاعات GitHub ناموفق بود (کد {status}).")
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise WatchdogError("پاسخ JSON نامعتبر از GitHub.") from exc


def check_and_dispatch(
    *,
    repo: str,
    token: str,
    workflow_file: str,
    ref: str | None,
    opener: Any = None,
    dry_run: bool = False,
) -> str:
    if not REPO_RE.fullmatch(repo):
        raise WatchdogError("نام مخزن GitHub نامعتبر است.")
    if not token:
        raise WatchdogError("توکن GitHub در دسترس نیست.")
    repo_data = _get_json(token, f"{API_ROOT}/repos/{repo}", opener)
    default_branch = repo_data.get("default_branch") if isinstance(repo_data, dict) else None
    if not isinstance(default_branch, str) or not default_branch:
        raise WatchdogError("شاخه پیش‌فرض مخزن دریافت نشد.")
    if ref and ref != default_branch:
        return f"wrong-ref:{default_branch}"
    workflow = _get_json(
        token,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow_file)}",
        opener,
    )
    if not isinstance(workflow, dict) or not isinstance(workflow.get("id"), int):
        raise WatchdogError("شناسه گردش‌کار GitHub دریافت نشد.")
    if str(workflow.get("path") or "") != f".github/workflows/{workflow_file}":
        raise WatchdogError("مسیر گردش‌کار GitHub با مسیر مورد انتظار مطابقت ندارد.")
    workflow_id = int(workflow["id"])
    runs_data = _get_json(
        token,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/runs"
        f"?branch={urllib.parse.quote(default_branch, safe='')}&event=workflow_dispatch&per_page=30",
        opener,
    )
    runs = runs_data.get("workflow_runs") if isinstance(runs_data, dict) else None
    if not isinstance(runs, list):
        raise WatchdogError("فهرست اجراهای GitHub دریافت نشد.")
    runs = [run for run in runs if isinstance(run, dict) and isinstance(run.get("id"), int)]
    for run in runs:
        if run.get("status") in ACTIVE_STATUSES:
            return f"existing:{run['id']}:{run.get('status')}"
    completed = [run for run in runs if run.get("status") == "completed"]
    completed.sort(
        key=lambda run: (str(run.get("created_at") or ""), int(run.get("run_number") or 0), int(run["id"])),
        reverse=True,
    )
    if completed:
        latest = completed[0]
        conclusion = str(latest.get("conclusion") or "")
        if conclusion in BLOCKING_CONCLUSIONS:
            return f"blocked:{latest['id']}:{conclusion}"
    if dry_run:
        return "would-dispatch"
    dispatch_url = f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/dispatches"
    payload = {"ref": default_branch, "inputs": {"reason": "watchdog", "parent_run_id": ""}}
    try:
        status, _ = _request("POST", dispatch_url, token, payload=payload, timeout=25, opener=opener)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AmbiguousDispatch("نتیجه درخواست ارسال اجرای بعدی نامشخص است.") from exc
    if 200 <= status < 300:
        return "dispatched"
    if status == 429 or 400 <= status < 500:
        raise WatchdogError(f"ارسال اجرای بعدی GitHub ناموفق بود (کد {status}).")
    raise AmbiguousDispatch(f"پاسخ نامشخص GitHub هنگام ارسال اجرای بعدی (کد {status}).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="نگهبان زمان‌بندی‌شده: بررسی اجرای فعال ربات و ارسال اجرای تازه در صورت نیاز"
    )
    parser.add_argument("--workflow", default="run-bot.yml")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--ref", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    enabled = os.environ.get("BOT_ENABLED", "").strip().lower()
    if enabled != "true":
        print("ربات غیرفعال است یا BOT_ENABLED برابر true نیست؛ نگهبان کاری انجام نداد.")
        return 0
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "").strip()
    ref = args.ref or os.environ.get("GITHUB_REF_NAME", "").strip() or None
    if not token or not repo:
        print("خطا: GITHUB_TOKEN یا GITHUB_REPOSITORY در دسترس نیست.", file=sys.stderr)
        return 2
    try:
        result = check_and_dispatch(
            repo=repo,
            token=token,
            workflow_file=args.workflow,
            ref=ref,
            dry_run=args.dry_run,
        )
    except AmbiguousDispatch as exc:
        print(f"هشدار: {exc} در اجرای بعدی دوباره بررسی می‌شود.", file=sys.stderr)
        return 0
    except (WatchdogError, urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"خطا در بررسی نگهبان: {exc}", file=sys.stderr)
        return 1
    if result == "dispatched":
        print("اجرای تازه ربات با موفقیت درخواست شد.")
        return 0
    if result == "would-dispatch":
        print("در حالت آزمایشی: اجرای تازه درخواست می‌شد.")
        return 0
    if result.startswith("existing:"):
        _, run_id, status = result.split(":", 2)
        print(f"اجرای فعال یا در انتظار وجود دارد (شناسه {run_id}، وضعیت {status})؛ کاری انجام نشد.")
        return 0
    if result.startswith("blocked:"):
        _, run_id, conclusion = result.split(":", 2)
        print(
            f"آخرین اجرای تکمیل‌شده (شناسه {run_id}) با نتیجه {conclusion} پایان یافته است؛ "
            "برای جلوگیری از حلقه خطا اجرای خودکار متوقف شد. پس از رفع مشکل، اجرا را دستی شروع کنید."
        )
        return 0
    if result.startswith("wrong-ref:"):
        branch = result.split(":", 1)[1]
        print(f"نگهبان فقط روی شاخه پیش‌فرض «{branch}» عمل می‌کند؛ کاری انجام نشد.")
        return 0
    print(f"نتیجه غیرمنتظره: {result}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
