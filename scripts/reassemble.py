from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath

MAX_MEMBERS = 5000
MAX_TOTAL_UNCOMPRESSED = 2_000_000_000
HASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ReassembleError(Exception):
    pass


def find_parts(parts_dir: Path, prefix: str) -> list[Path]:
    if not prefix or prefix in {".", ".."} or any(sep in prefix for sep in ("/", "\\", "\x00")):
        raise ReassembleError("نام پایه ZIP نامعتبر است؛ نباید شامل جداکننده مسیر باشد.")
    if len(prefix) > 120:
        raise ReassembleError("نام پایه ZIP بیش از حد طولانی است.")
    pattern = re.compile(rf"^{re.escape(prefix)}\.zip\.(\d{{3,}})$")
    numbered: dict[int, Path] = {}
    if not parts_dir.is_dir():
        raise ReassembleError("پوشه بخش‌ها پیدا نشد.")
    for entry in parts_dir.iterdir():
        if not entry.is_file():
            continue
        match = pattern.match(entry.name)
        if not match:
            continue
        number = int(match.group(1))
        if number < 1 or number in numbered:
            raise ReassembleError("شماره‌گذاری بخش‌های ZIP نامعتبر است.")
        numbered[number] = entry
    if not numbered:
        raise ReassembleError(
            f"هیچ بخشی با الگوی «{prefix}.zip.001» در «{parts_dir}» پیدا نشد."
        )
    count = len(numbered)
    expected = set(range(1, count + 1))
    if set(numbered) != expected:
        missing = sorted(expected - set(numbered))
        extra = sorted(set(numbered) - expected)
        if missing:
            raise ReassembleError(f"بخش‌های ZIP کامل نیستند؛ بخش‌های غایب: {missing[:10]}")
        raise ReassembleError(f"شماره‌گذاری بخش‌های ZIP پیوسته نیست؛ شماره‌های اضافه: {extra[:10]}")
    return [numbered[i] for i in range(1, count + 1)]


def join_parts(parts: list[Path], output: Path, expected_sha256: str | None) -> str:
    digest = hashlib.sha256()
    partial = output.with_name(output.name + ".partial")
    try:
        with partial.open("wb") as sink:
            for part in parts:
                with part.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        sink.write(chunk)
                        digest.update(chunk)
        actual = digest.hexdigest()
        if expected_sha256 is not None and actual != expected_sha256.lower():
            partial.unlink(missing_ok=True)
            raise ReassembleError(
                "SHA-256 فایل پیوسته با مقدار مورد انتظار مطابقت ندارد؛ "
                "احتمال دارد بخشی گم شده، جابه‌جا شده یا تغییر کرده باشد."
            )
        os.replace(partial, output)
        return actual
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _safe_member(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise ReassembleError("نام فایل داخل ZIP نامعتبر است.")
    if re.match(r"^[A-Za-z]:", name):
        raise ReassembleError("نام فایل داخل ZIP نامعتبر است.")
    path = PurePosixPath(name)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ReassembleError("مسیر ناامن داخل ZIP شناسایی شد.")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise ReassembleError("پیوند نمادین داخل ZIP پشتیبانی نمی‌شود.")
    return path


def extract_zip(archive: Path, destination: Path) -> int:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    extracted = 0
    total = 0
    try:
        bundle = zipfile.ZipFile(archive, "r")
    except zipfile.BadZipFile as exc:
        raise ReassembleError("فایل پیوسته یک ZIP معتبر نیست.") from exc
    with bundle:
        infos = bundle.infolist()
        if len(infos) > MAX_MEMBERS:
            raise ReassembleError("تعداد فایل‌های داخل ZIP بیش از حد مجاز است.")
        for info in infos:
            relative = _safe_member(info)
            target = (root / Path(*relative.parts)).resolve()
            if not target.is_relative_to(root):
                raise ReassembleError("مسیر ناامن داخل ZIP شناسایی شد.")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if target.exists():
                raise ReassembleError(f"فایل مقصد از قبل وجود دارد: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with bundle.open(info, "r") as source, target.open("xb") as sink:
                    while chunk := source.read(1024 * 1024):
                        total += len(chunk)
                        if total > MAX_TOTAL_UNCOMPRESSED:
                            raise ReassembleError("حجم استخراج‌شده از سقف مجاز بیشتر است.")
                        sink.write(chunk)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
            extracted += 1
    return extracted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="پیوستن بخش‌های ZIP دانلودشده از ربات بله و بررسی SHA-256"
    )
    parser.add_argument("--prefix", required=True, help="نام پایه ZIP بدون .zip (مثلاً video)")
    parser.add_argument("--sha256", default=None, help="SHA-256 مورد انتظار فایل ZIP کامل")
    parser.add_argument("--parts-dir", default=".", help="پوشه‌ای که بخش‌ها در آن هستند")
    parser.add_argument("--output", default=None, help="مسیر فایل ZIP خروجی (پیش‌فرض: <prefix>.zip)")
    parser.add_argument("--extract-to", default=None, help="پوشه مقصد برای استخراج امن پس از تأیید SHA-256")
    args = parser.parse_args(argv)

    expected = args.sha256
    if expected is not None:
        expected = expected.strip().lower()
        if not HASH_RE.fullmatch(expected):
            print("خطا: مقدار --sha256 باید ۶۴ رقم هگزادسیمال باشد.", file=sys.stderr)
            return 2
    if args.extract_to and expected is None:
        print("خطا: برای استخراج، ارائه --sha256 الزامی است.", file=sys.stderr)
        return 2
    prefix = args.prefix
    if prefix.lower().endswith(".zip"):
        prefix = prefix[:-4]
    if prefix in {"", ".", ".."} or any(sep in prefix for sep in ("/", "\\", "\x00")):
        print("خطا: نام پایه ZIP نامعتبر است.", file=sys.stderr)
        return 2
    parts_dir = Path(args.parts_dir)
    output = Path(args.output) if args.output else parts_dir / f"{prefix}.zip"
    try:
        parts = find_parts(parts_dir, prefix)
        output.parent.mkdir(parents=True, exist_ok=True)
        actual = join_parts(parts, output, expected)
        print(f"تعداد بخش‌ها: {len(parts)}")
        print(f"فایل ZIP ساخته شد: {output}")
        print(f"SHA-256: {actual}")
        if expected is None:
            print("توجه: SHA-256 تأیید نشد چون --sha256 ارائه نشده بود.")
        else:
            print("SHA-256 با موفقیت تأیید شد.")
        if args.extract_to:
            destination = Path(args.extract_to)
            count = extract_zip(output, destination)
            print(f"تعداد فایل استخراج‌شده: {count}")
            print(f"پوشه استخراج: {destination.resolve()}")
        return 0
    except ReassembleError as exc:
        print(f"خطا: {exc}", file=sys.stderr)
        return 1
    except (OSError, zipfile.BadZipFile) as exc:
        print(f"خطای فایل: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
