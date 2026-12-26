from __future__ import annotations

from collections.abc import Iterable
from typing import Any

MENU_HOME = "منوی اصلی"
MENU_HELP = "راهنما"

BTN_YT_SEARCH = "جستجوی یوتیوب"
BTN_YT_VIDEO = "دانلود ویدیوی یوتیوب"
BTN_YT_AUDIO = "دانلود صدای یوتیوب"
BTN_WEB_GOOGLE = "جستجوی وب (گوگل)"
BTN_WEB_DDG = "جستجوی وب (DuckDuckGo)"
BTN_TG = "کانال تلگرام"
BTN_GITHUB = "گیت‌هاب"
BTN_DOWNLOAD = "دانلود فایل"
BTN_READ = "خواندن صفحه وب"
BTN_WIKI = "ویکی‌پدیا"
BTN_RSS = "خوراک RSS"
BTN_STATUS = "وضعیت درخواست‌ها"
BTN_QUEUE = "صف درخواست‌ها"
BTN_CANCEL_JOB = "لغو درخواست"
BTN_SETTINGS = "تنظیمات"

MAIN_MENU_ROWS: tuple[tuple[str, ...], ...] = (
    (BTN_YT_SEARCH, BTN_YT_VIDEO),
    (BTN_YT_AUDIO, BTN_TG),
    (BTN_WEB_GOOGLE, BTN_WEB_DDG),
    (BTN_GITHUB, BTN_DOWNLOAD),
    (BTN_READ, BTN_WIKI),
    (BTN_RSS, BTN_SETTINGS),
    (BTN_STATUS, BTN_QUEUE),
    (BTN_CANCEL_JOB, MENU_HELP),
    (MENU_HOME,),
)

MAIN_MENU_LABELS = frozenset(label for row in MAIN_MENU_ROWS for label in row)


def reply_keyboard(rows: Iterable[Iterable[str]]) -> dict[str, Any]:
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        buttons = [{"text": label} for label in row if isinstance(label, str) and label.strip()]
        if buttons:
            keyboard.append(buttons)
    return {"keyboard": keyboard}


def menu_keyboard() -> dict[str, Any]:
    return reply_keyboard(MAIN_MENU_ROWS)


def session_rows(payload: Any) -> list[list[str]]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get("keyboard")
    if not isinstance(raw, list):
        return []
    rows: list[list[str]] = []
    for row in raw:
        if not isinstance(row, list):
            continue
        labels = [label for label in row if isinstance(label, str) and label.strip()]
        if labels:
            rows.append(labels)
    return rows


def session_keyboard(payload: Any) -> dict[str, Any]:
    rows = session_rows(payload)
    if not any(MENU_HOME in row for row in rows):
        rows.append([MENU_HOME])
    return reply_keyboard(rows)
