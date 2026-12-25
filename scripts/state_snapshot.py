from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet  # noqa: E402

from bale_bot.config import ConfigError, validate_fernet_key  # noqa: E402

FORMAT_MAGIC = b"BALE-STATE-V1\n"
MAX_STATE_BYTES = 64 * 1024 * 1024


class SnapshotError(Exception):
    pass


def snapshot_database(db_path: Path) -> bytes:
    if not db_path.is_file():
        raise SnapshotError(f"فایل وضعیت پیدا نشد: {db_path}")
    with tempfile.TemporaryDirectory(prefix="bale-state-snapshot-") as tmp:
        backup_path = Path(tmp) / "state.backup.db"
        source = sqlite3.connect(db_path, timeout=30)
        try:
            target = sqlite3.connect(backup_path)
            try:
                source.backup(target)
                target.commit()
            finally:
                target.close()
        finally:
            source.close()
        data = backup_path.read_bytes()
    if not data.startswith(b"SQLite format 3\x00"):
        raise SnapshotError("پشتیبان SQLite معتبر نیست.")
    if len(data) > MAX_STATE_BYTES:
        raise SnapshotError("حجم پایگاه داده وضعیت بیش از حد مجاز است.")
    return data


def encrypt_state(data: bytes, key: str) -> bytes:
    validate_fernet_key(key)
    compressed = zlib.compress(data, 9)
    if len(compressed) > MAX_STATE_BYTES:
        raise SnapshotError("حجم وضعیت فشرده‌شده بیش از حد مجاز است.")
    return Fernet(key.encode("ascii")).encrypt(FORMAT_MAGIC + compressed)


def write_snapshot(db_path: Path, output_path: Path, key: str) -> int:
    data = snapshot_database(db_path)
    encrypted = encrypt_state(data, key)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".snapshot-", dir=output_path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as sink:
            sink.write(encrypted)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, output_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return len(encrypted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ساخت نسخه پشتیبان سازگار از SQLite وضعیت ربات و رمزنگاری آن با Fernet"
    )
    parser.add_argument("--db", default=os.environ.get("STATE_DB", "data/state.db"))
    parser.add_argument("--output", default="checkpoint/state.db.enc")
    args = parser.parse_args(argv)
    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        print("خطا: STATE_ENCRYPTION_KEY تنظیم نشده است.", file=sys.stderr)
        return 2
    try:
        size = write_snapshot(Path(args.db), Path(args.output), key)
    except (ConfigError, SnapshotError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"خطا در ساخت نسخه پشتیبان: {exc}", file=sys.stderr)
        return 1
    print(f"نسخه پشتیبان رمزنگاری‌شده ساخته شد: {args.output} ({size} بایت)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
