from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time

from .bot import EXIT_CONFIG, EXIT_OK, run_bot
from .config import Config, ConfigError, load_config

DESCRIPTION = """ربات دریافت محتوای بله برای شرایط محدودیت اینترنت.

این ربات روی GitHub Actions اجرا می‌شود؛ هر اجرا حداکثر ۶ ساعت است و
پیش از پایان مهلت، وضعیت رمزنگاری‌شده ذخیره و اجرای بعدی شروع می‌شود.
اجرای این ربات روی GitHub Actions تضمینی نیست، ممکن است GitHub آن را محدود
یا متوقف کند، و ربات نمی‌تواند قطعی کامل اینترنت را دور بزند: هم کاربر باید
به بله دسترسی داشته باشد و هم اجراکننده به بله و سرویس‌های مقصد.

تنظیمات از متغیرهای محیطی خوانده می‌شود (نمونه در .env.example):
BALE_BOT_TOKEN, ALLOWED_USER_IDS, TELEGRAM_API_ID, TELEGRAM_API_HASH,
TELEGRAM_SESSION, STATE_ENCRYPTION_KEY و اختیاری‌ها مثل TELEGRAM_PROXY,
YOUTUBE_PROXY, YOUTUBE_COOKIES, GOOGLE_API_KEY, GOOGLE_CSE_ID, GITHUB_TOKEN.

کدهای خروج:
0  پایان عادی بخش یا رسیدن به مهلت جلسه
2  خطای تنظیمات یا آرگومان‌ها
3  خطای قطعی احراز هویت بله یا تلگرام
4  خطای موقت در راه‌اندازی
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bale-bot",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--segment-seconds",
        type=float,
        default=None,
        help="مدت این بخش اجرا به ثانیه (پیش‌فرض: متغیر SEGMENT_SECONDS یا 3300)",
    )
    parser.add_argument(
        "--deadline-epoch",
        type=float,
        default=None,
        help="مهلت مطلق پایان کل جلسه به زمان یونیکس (پیش‌فرض: متغیر BOT_DEADLINE_EPOCH)",
    )
    parser.add_argument("--log-level", default="INFO", help="سطح گزارش‌گیری (پیش‌فرض: INFO)")
    parser.add_argument("--check-config", action="store_true", help="فقط اعتبار تنظیمات را بررسی کن")
    parser.add_argument("--generate-key", action="store_true", help="ساخت کلید STATE_ENCRYPTION_KEY و خروج")
    return parser


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


async def _run(config: Config, *, segment_seconds: float, deadline_epoch: float | None) -> int:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def _request_shutdown() -> None:
        logging.getLogger(__name__).info("shutdown signal received")
        if task is not None:
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, _request_shutdown)
    try:
        return await run_bot(
            config,
            segment_seconds=segment_seconds,
            deadline_epoch=deadline_epoch,
        )
    except asyncio.CancelledError:
        return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.generate_key:
        from cryptography.fernet import Fernet

        print(Fernet.generate_key().decode("ascii"))
        return EXIT_OK
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    enabled = os.environ.get("BOT_ENABLED", "").strip().lower()
    if not args.check_config and enabled in {"0", "false", "no", "off"}:
        print("ربات غیرفعال است (BOT_ENABLED=false).", file=sys.stderr)
        return EXIT_OK
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"خطای تنظیمات: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if args.check_config:
        print("تنظیمات معتبر است.")
        return EXIT_OK

    segment_seconds = args.segment_seconds
    if segment_seconds is None:
        segment_seconds = _env_float("SEGMENT_SECONDS")
    if segment_seconds is None:
        segment_seconds = 3300.0
    if segment_seconds <= 0 or segment_seconds > 6 * 3600:
        print("خطای آرگومان: مدت بخش اجرا باید بین ۰ و ۶ ساعت باشد.", file=sys.stderr)
        return EXIT_CONFIG
    deadline_epoch = args.deadline_epoch
    if deadline_epoch is None:
        deadline_epoch = _env_float("BOT_DEADLINE_EPOCH")
    if deadline_epoch is not None and deadline_epoch <= 0:
        print("خطای آرگومان: مهلت جلسه نامعتبر است.", file=sys.stderr)
        return EXIT_CONFIG

    if deadline_epoch is not None and deadline_epoch <= time.time():
        print("مهلت جلسه به پایان رسیده است؛ بخشی اجرا نشد.", file=sys.stderr)
        return EXIT_OK

    try:
        return asyncio.run(_run(config, segment_seconds=segment_seconds, deadline_epoch=deadline_epoch))
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
