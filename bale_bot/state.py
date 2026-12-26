from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


class QueueError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class State:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=30000")
        self._migrate()

    def _migrate(self) -> None:
        with self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS updates (
                    update_id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL,
                    processed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    args TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created REAL NOT NULL,
                    started REAL,
                    finished REAL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    progress TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    source_update_id INTEGER UNIQUE
                );
                CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs(status, created);
                CREATE INDEX IF NOT EXISTS jobs_user_created ON jobs(user_id, created);
                CREATE TABLE IF NOT EXISTS choices (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    created REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS choices_created ON choices(created);
                CREATE TABLE IF NOT EXISTS settings (
                    user_id INTEGER PRIMARY KEY,
                    quality TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated REAL NOT NULL
                );
                """
            )
            self.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', '1')")

    def close(self) -> None:
        self.db.close()

    def _meta_get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _meta_set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    @property
    def offset(self) -> int | None:
        raw = self._meta_get("offset")
        return int(raw) if raw is not None else None

    def store_updates(self, updates: list[dict[str, Any]]) -> None:
        if not updates:
            return
        with self.db:
            current = self.offset
            next_offset = current
            for update in updates:
                update_id = update.get("update_id")
                if not isinstance(update_id, int):
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO updates(update_id, payload, processed) VALUES(?, ?, 0)",
                    (update_id, json.dumps(update, ensure_ascii=False, separators=(",", ":"))),
                )
                next_offset = update_id + 1 if next_offset is None else max(next_offset, update_id + 1)
            if next_offset is not None:
                self._meta_set("offset", str(next_offset))

    def pending_updates(self, limit: int = 50) -> list[tuple[int, dict[str, Any]]]:
        rows = self.db.execute(
            "SELECT update_id, payload FROM updates WHERE processed=0 ORDER BY update_id LIMIT ?", (limit,)
        ).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (ValueError, TypeError):
                self.mark_processed(int(row["update_id"]))
                continue
            if isinstance(payload, dict):
                result.append((int(row["update_id"]), payload))
            else:
                self.mark_processed(int(row["update_id"]))
        return result

    def mark_processed(self, update_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE updates SET processed=1 WHERE update_id=?", (update_id,))

    def enqueue(
        self,
        *,
        user_id: int,
        chat_id: int,
        kind: str,
        args: dict[str, Any],
        queue_max: int,
        hourly_limit: int,
        source_update_id: int | None = None,
    ) -> tuple[str, bool]:
        now = self.clock()
        encoded = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > 16_000:
            raise QueueError("too_large", "درخواست بیش از حد طولانی است.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if source_update_id is not None:
                existing = self.db.execute(
                    "SELECT id FROM jobs WHERE source_update_id=?", (source_update_id,)
                ).fetchone()
                if existing is not None:
                    return str(existing["id"]), False
            active_global = self.db.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued','running')"
            ).fetchone()["n"]
            if active_global >= queue_max:
                raise QueueError("queue_full", "صف درخواست‌ها پر است؛ کمی بعد دوباره تلاش کنید.")
            active_user = self.db.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE user_id=? AND status IN ('queued','running')",
                (user_id,),
            ).fetchone()["n"]
            if active_user:
                raise QueueError("user_busy", "یک درخواست شما در حال انجام است. ابتدا آن را تمام کنید یا لغو کنید.")
            recent = self.db.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE user_id=? AND created>? AND status!='cancelled'",
                (user_id, now - 3600),
            ).fetchone()["n"]
            if recent >= hourly_limit:
                raise QueueError("quota", "سهمیه ساعتی شما تکمیل شده است؛ کمی بعد دوباره تلاش کنید.")
            job_id = secrets.token_hex(4)
            self.db.execute(
                "INSERT INTO jobs(id, user_id, chat_id, kind, args, status, created, source_update_id) "
                "VALUES(?, ?, ?, ?, ?, 'queued', ?, ?)",
                (job_id, user_id, chat_id, kind, encoded, now, source_update_id),
            )
            return job_id, True

    def recover_jobs(self, attempt_limit: int) -> list[str]:
        now = self.clock()
        with self.db:
            interrupted = self.db.execute(
                "SELECT id, attempts FROM jobs WHERE status='running'"
            ).fetchall()
            for row in interrupted:
                if int(row["attempts"]) < attempt_limit:
                    self.db.execute(
                        "UPDATE jobs SET status='queued', started=NULL, progress=?, error=? WHERE id=?",
                        ("پس از راه‌اندازی دوباره ادامه داده می‌شود", "قطع موقت اجرای اجراکننده", row["id"]),
                    )
                else:
                    self.db.execute(
                        "UPDATE jobs SET status='failed', finished=?, error=? WHERE id=?",
                        (now, "اجرا پس از چند تلاش قطع شد", row["id"]),
                    )
            rows = self.db.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY created, rowid"
            ).fetchall()
            return [str(row["id"]) for row in rows]

    @staticmethod
    def _decode_job(row: sqlite3.Row) -> dict[str, Any]:
        job = dict(row)
        try:
            job["args"] = json.loads(job["args"])
        except (TypeError, ValueError):
            job["args"] = {}
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        return self._decode_job(row)

    def claim_job(self, job_id: str) -> bool:
        now = self.clock()
        with self.db:
            cursor = self.db.execute(
                "UPDATE jobs SET status='running', attempts=attempts+1, started=?, finished=NULL, "
                "progress='در حال انجام' WHERE id=? AND status='queued'",
                (now, job_id),
            )
            return cursor.rowcount == 1

    def begin_attempt(self, job_id: str) -> bool:
        with self.db:
            cursor = self.db.execute(
                "UPDATE jobs SET attempts=attempts+1, progress='تلاش دوباره' WHERE id=? AND status='running'",
                (job_id,),
            )
            return cursor.rowcount == 1

    def queued_ids(self, limit: int = 20) -> list[str]:
        rows = self.db.execute(
            "SELECT id FROM jobs WHERE status='queued' ORDER BY created, rowid LIMIT ?", (limit,)
        ).fetchall()
        return [str(row["id"]) for row in rows]

    def set_progress(self, job_id: str, text: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET progress=? WHERE id=? AND status='running'", (text[:500], job_id)
            )

    def complete_job(self, job_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status='done', finished=?, progress='تمام شد', error=NULL "
                "WHERE id=? AND status='running'",
                (self.clock(), job_id),
            )

    def fail_job(self, job_id: str, error: str, *, retry: bool = False) -> str:
        now = self.clock()
        safe_error = " ".join(error.split())[:600] or "خطای نامشخص"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT status, attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "running":
                return str(row["status"]) if row is not None else "missing"
            if retry:
                self.db.execute(
                    "UPDATE jobs SET status='queued', started=NULL, error=?, progress=? WHERE id=?",
                    (safe_error, "تلاش دوباره پس از خطای موقت", job_id),
                )
                return "queued"
            self.db.execute(
                "UPDATE jobs SET status='failed', finished=?, error=? WHERE id=?",
                (now, safe_error, job_id),
            )
            return "failed"

    def cancel_job(self, user_id: int, job_id: str) -> str:
        now = self.clock()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT status FROM jobs WHERE id=? AND user_id=?", (job_id, user_id)
            ).fetchone()
            if row is None:
                return "missing"
            status = str(row["status"])
            if status in {"queued", "running"}:
                self.db.execute(
                    "UPDATE jobs SET status='cancelled', finished=?, error=? WHERE id=?",
                    (now, "توسط کاربر لغو شد", job_id),
                )
                return "cancelled"
            return status

    def active_jobs(self, user_id: int | None = None, limit: int = 10) -> list[dict[str, Any]]:
        if user_id is None:
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY created, rowid LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE user_id=? AND status IN ('queued','running') "
                "ORDER BY created, rowid LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._decode_job(row) for row in rows]

    def recent_jobs(self, user_id: int, limit: int = 5) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE user_id=? ORDER BY created DESC, rowid DESC LIMIT ?", (user_id, limit)
        ).fetchall()
        return [self._decode_job(row) for row in rows]

    def queue_counts(self) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT status, COUNT(*) AS n FROM jobs WHERE status IN ('queued','running') GROUP BY status"
        ).fetchall()
        counts = {"queued": 0, "running": 0}
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
        return counts

    def add_choice(self, *, user_id: int, chat_id: int, kind: str, value: dict[str, Any]) -> str:
        now = self.clock()
        choice_id = secrets.token_urlsafe(6)
        with self.db:
            self.db.execute("DELETE FROM choices WHERE created<?", (now - 86400,))
            self.db.execute(
                "INSERT INTO choices(id, user_id, chat_id, kind, value, created) VALUES(?, ?, ?, ?, ?, ?)",
                (choice_id, user_id, chat_id, kind, json.dumps(value, ensure_ascii=False), now),
            )
        return choice_id

    def get_choice(self, choice_id: str, *, user_id: int, chat_id: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM choices WHERE id=? AND user_id=? AND chat_id=? AND created>?",
            (choice_id, user_id, chat_id, self.clock() - 86400),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        try:
            result["value"] = json.loads(result["value"])
        except ValueError:
            return None
        return result

    def delete_choice(self, choice_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM choices WHERE id=?", (choice_id,))

    def get_quality(self, user_id: int, default: str = "480") -> str:
        row = self.db.execute("SELECT quality FROM settings WHERE user_id=?", (user_id,)).fetchone()
        return default if row is None else str(row["quality"])

    def set_quality(self, user_id: int, quality: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO settings(user_id, quality) VALUES(?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET quality=excluded.quality",
                (user_id, quality),
            )

    def set_session(
        self,
        *,
        user_id: int,
        chat_id: int,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        now = self.clock()
        encoded = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE updated<?", (now - 86400,))
            self.db.execute(
                "INSERT INTO sessions(user_id, chat_id, action, payload, updated) VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id, action=excluded.action, "
                "payload=excluded.payload, updated=excluded.updated",
                (user_id, chat_id, action, encoded, now),
            )

    def get_session(self, user_id: int, chat_id: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT action, payload, updated FROM sessions WHERE user_id=? AND chat_id=?",
            (user_id, chat_id),
        ).fetchone()
        if row is None or float(row["updated"]) <= self.clock() - 86400:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            payload = {}
        return {"action": str(row["action"]), "payload": payload}

    def clear_session(self, user_id: int, chat_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE user_id=? AND chat_id=?", (user_id, chat_id))
