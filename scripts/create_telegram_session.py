from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telethon import TelegramClient  # noqa: E402
from telethon.sessions import StringSession  # noqa: E402

from bale_bot.services.telegram import TelegramError, parse_proxy_url  # noqa: E402

WARNING = """ساخت نشست کاربری تلگرام

این نشست به حساب کاربری تلگرام شما دسترسی کامل می‌دهد و مانند رمز عبور است.
آن را در هیچ گفتگویی، Issue یا فایلی که commit می‌شود قرار ندهید.
توصیه می‌شود از یک حساب تلگرام مجزا و اختصاصی برای این ربات استفاده کنید.
نشست فقط در فایل خروجی نوشته می‌شود و در گزارش‌ها چاپ نخواهد شد.
برای خروج از حساب در آینده، از بخش دستگاه‌های فعال تلگرام خارج شوید.
"""


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="ساخت نشست رشته‌ای تلگرام به صورت محلی برای استفاده در GitHub Secrets",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="نشست ساخته‌شده را در Secret با نام TELEGRAM_SESSION قرار دهید و فایل محلی را حذف کنید.",
    )
    parser.add_argument("--output", default=".telegram-session", help="فایل خروجی (در .gitignore است)")
    parser.add_argument("--api-id", default=os.environ.get("TELEGRAM_API_ID", "").strip())
    parser.add_argument("--proxy", default=os.environ.get("TELEGRAM_PROXY", "").strip())
    parser.add_argument("--force", action="store_true", help="بازنویسی فایل خروجی موجود")
    return parser.parse_args(argv)


async def _create(args: argparse.Namespace) -> int:
    output = Path(args.output)
    if output.exists() and not args.force:
        print(f"خطا: فایل «{output}» از قبل وجود دارد. برای بازنویسی از --force استفاده کنید.", file=sys.stderr)
        return 1
    api_id_text = args.api_id
    if not api_id_text:
        api_id_text = input("TELEGRAM_API_ID: ").strip()  # noqa: ASYNC250 - interactive local CLI
    try:
        api_id = int(api_id_text)
    except ValueError:
        print("خطا: TELEGRAM_API_ID باید عدد صحیح مثبت باشد.", file=sys.stderr)
        return 2
    if api_id <= 0:
        print("خطا: TELEGRAM_API_ID باید عدد صحیح مثبت باشد.", file=sys.stderr)
        return 2
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not api_hash:
        api_hash = getpass.getpass("TELEGRAM_API_HASH: ").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        print("خطا: TELEGRAM_API_HASH باید ۳۲ رقم هگزادسیمال باشد.", file=sys.stderr)
        return 2
    proxy_config = None
    if args.proxy:
        try:
            proxy_config = parse_proxy_url(args.proxy)
        except TelegramError as exc:
            print(f"خطا: نشانی پروکسی نامعتبر است: {exc.message}", file=sys.stderr)
            return 2

    print(WARNING)
    client = TelegramClient(
        StringSession(),
        api_id,
        api_hash,
        proxy=proxy_config,
        connection_retries=3,
        retry_delay=2,
        timeout=30,
    )
    session_value = ""
    label = ""
    try:
        await client.start()
        if not await client.is_user_authorized():
            print("خطا: ورود به تلگرام کامل نشد.", file=sys.stderr)
            return 1
        me = await client.get_me()
        session_value = client.session.save()
        if not session_value:
            print("خطا: نشست ساخته نشد.", file=sys.stderr)
            return 1
        if me is not None:
            username = getattr(me, "username", None)
            user_id = getattr(me, "id", None)
            if username:
                label = f" (شناسه {user_id}، نام کاربری {username})"
            elif user_id:
                label = f" (شناسه {user_id})"
    except KeyboardInterrupt:
        print("\nعملیات لغو شد.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"خطا در ساخت نشست: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    output.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as sink:
        sink.write(session_value)
    try:
        os.chmod(output, 0o600)
    except OSError:
        pass
    print(f"نشست با موفقیت ساخته شد{label}.")
    print(f"نشست در فایل «{output}» ذخیره شد.")
    print("مقدار این فایل را در GitHub Secret با نام TELEGRAM_SESSION قرار دهید.")
    print("پس از قرار دادن در Secret، فایل محلی را حذف کنید و آن را در جایی به اشتراک نگذارید.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_create(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
