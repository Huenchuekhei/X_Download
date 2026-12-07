"""SQLite WAL-backed queue, account state, batch dispatch, and completed-tweet registry."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from xdl.errors import DriveUploadError, ErrorType, PERMANENT_ERROR_TYPES
from xdl.redact import redact_text


class TaskStatus(str, Enum):
    PENDING_LIGHT = "PENDING_LIGHT"
    PENDING_HEAVY = "PENDING_HEAVY"
    RUNNING_SG1 = "RUNNING_SG1"
    UPLOADING_SG1 = "UPLOADING_SG1"
    DISPATCHED_BOX = "DISPATCHED_BOX"
    COMPLETED = "COMPLETED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    DEAD_LETTER = "DEAD_LETTER"


_ACTIVE_STATUSES = (
    TaskStatus.PENDING_LIGHT.value,
    TaskStatus.PENDING_HEAVY.value,
    TaskStatus.RUNNING_SG1.value,
    TaskStatus.UPLOADING_SG1.value,
    TaskStatus.DISPATCHED_BOX.value,
    TaskStatus.FAILED_RETRYABLE.value,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _norm_username(username: str) -> str:
    return str(username or "").strip().lstrip("@").lower()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if "payload_json" in d:
        try:
            d["payload"] = json.loads(d["payload_json"] or "{}")
        except json.JSONDecodeError:
            d["payload"] = {}
    if "files_json" in d:
        try:
            d["files"] = json.loads(d["files_json"] or "[]")
        except json.JSONDecodeError:
            d["files"] = []
    return d


class QueueStore:
    """Thread-safe SQLite WAL queue and completion ledger for distributed xdl nodes."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=30000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    def _init_schema(self) -> None:
        with self._lock:
            with self._conn:
                self._conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS accounts (
                        username TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL DEFAULT '',
                        protected INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        media_type TEXT NOT NULL DEFAULT 'all',
                        max_duration INTEGER NOT NULL DEFAULT 0,
                        backfill_completed INTEGER NOT NULL DEFAULT 0,
                        last_tweet_id TEXT NOT NULL DEFAULT '',
                        last_synced_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS batches (
                        batch_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'OPEN',
                        worker_node TEXT NOT NULL DEFAULT '',
                        task_count INTEGER NOT NULL DEFAULT 0,
                        estimated_bytes INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        dispatched_at TEXT,
                        completed_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS tasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_kind TEXT NOT NULL DEFAULT 'tweet',
                        dedupe_key TEXT NOT NULL UNIQUE,
                        username TEXT NOT NULL,
                        tweet_id TEXT NOT NULL DEFAULT '',
                        tweet_url TEXT NOT NULL DEFAULT '',
                        tweet_created_at TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL,
                        priority INTEGER NOT NULL DEFAULT 100,
                        is_heavy INTEGER NOT NULL DEFAULT 0,
                        heavy_reason TEXT NOT NULL DEFAULT '',
                        estimated_bytes INTEGER NOT NULL DEFAULT 0,
                        media_count INTEGER NOT NULL DEFAULT 0,
                        max_width INTEGER NOT NULL DEFAULT 0,
                        max_height INTEGER NOT NULL DEFAULT 0,
                        batch_id TEXT REFERENCES batches(batch_id),
                        assigned_node TEXT NOT NULL DEFAULT '',
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        max_retries INTEGER NOT NULL DEFAULT 5,
                        next_retry_at REAL,
                        last_error_type TEXT NOT NULL DEFAULT '',
                        last_error TEXT NOT NULL DEFAULT '',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        started_at TEXT,
                        completed_at TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_tasks_status_priority
                        ON tasks(status, priority, id);
                    CREATE INDEX IF NOT EXISTS idx_tasks_retry_due
                        ON tasks(status, next_retry_at);
                    CREATE INDEX IF NOT EXISTS idx_tasks_username_kind
                        ON tasks(username, task_kind, status);

                    CREATE TABLE IF NOT EXISTS completed_tweets (
                        tweet_id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        tweet_url TEXT NOT NULL DEFAULT '',
                        tweet_created_at TEXT NOT NULL DEFAULT '',
                        drive_primary_url TEXT NOT NULL CHECK(drive_primary_url != ''),
                        files_json TEXT NOT NULL DEFAULT '[]',
                        file_count INTEGER NOT NULL DEFAULT 0,
                        total_bytes INTEGER NOT NULL DEFAULT 0,
                        completed_by TEXT NOT NULL DEFAULT '',
                        completed_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_completed_tweets_user
                        ON completed_tweets(username);

                    CREATE TABLE IF NOT EXISTS scheduler_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> QueueStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------

    def upsert_account(
        self,
        username: str,
        *,
        display_name: str = "",
        protected: bool | None = None,
        enabled: bool | None = None,
        media_type: str | None = None,
        max_duration: int | None = None,
    ) -> dict[str, Any]:
        norm = _norm_username(username)
        if not norm:
            raise ValueError("username must not be empty")
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM accounts WHERE username = ?", (norm,)
                ).fetchone()
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO accounts (
                            username, display_name, protected, enabled,
                            media_type, max_duration, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            norm,
                            display_name.strip(),
                            1 if protected else 0,
                            1 if (enabled is None or enabled) else 0,
                            (media_type or "all").strip() or "all",
                            int(max_duration or 0),
                            now,
                            now,
                        ),
                    )
                else:
                    new_display = display_name.strip() if display_name else existing["display_name"]
                    new_protected = int(bool(protected)) if protected is not None else existing["protected"]
                    new_enabled = int(bool(enabled)) if enabled is not None else existing["enabled"]
                    new_media_type = (
                        (media_type.strip() or existing["media_type"])
                        if media_type is not None
                        else existing["media_type"]
                    )
                    new_max_duration = (
                        int(max_duration) if max_duration is not None else existing["max_duration"]
                    )
                    self._conn.execute(
                        """
                        UPDATE accounts
                           SET display_name = ?,
                               protected = ?,
                               enabled = ?,
                               media_type = ?,
                               max_duration = ?,
                               updated_at = ?
                         WHERE username = ?
                        """,
                        (
                            new_display,
                            new_protected,
                            new_enabled,
                            new_media_type,
                            new_max_duration,
                            now,
                            norm,
                        ),
                    )
                row = self._conn.execute("SELECT * FROM accounts WHERE username = ?", (norm,)).fetchone()
                return _row_to_dict(row) or {}

    def list_accounts(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if enabled_only:
                rows = self._conn.execute(
                    "SELECT * FROM accounts WHERE enabled = 1 ORDER BY username ASC"
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM accounts ORDER BY username ASC").fetchall()
            return [_row_to_dict(r) for r in rows if r is not None]

    def get_account(self, username: str) -> dict[str, Any] | None:
        norm = _norm_username(username)
        if not norm:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE username = ?", (norm,)).fetchone()
            return _row_to_dict(row)

    def mark_account_backfill_completed(self, username: str, completed: bool = True) -> None:
        norm = _norm_username(username)
        if not norm:
            return
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                self.upsert_account(norm)
                self._conn.execute(
                    "UPDATE accounts SET backfill_completed = ?, updated_at = ? WHERE username = ?",
                    (1 if completed else 0, now, norm),
                )

    def update_account_sync_marker(
        self,
        username: str,
        *,
        last_tweet_id: str | None = None,
        last_synced_at: str | None = None,
    ) -> None:
        norm = _norm_username(username)
        if not norm:
            return
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM accounts WHERE username = ?", (norm,)
                ).fetchone()
                if existing is None:
                    self.upsert_account(norm)
                    existing = self._conn.execute(
                        "SELECT * FROM accounts WHERE username = ?", (norm,)
                    ).fetchone()
                new_tweet_id = last_tweet_id if last_tweet_id is not None else existing["last_tweet_id"]
                new_synced = last_synced_at if last_synced_at is not None else now
                self._conn.execute(
                    """
                    UPDATE accounts
                       SET last_tweet_id = ?,
                           last_synced_at = ?,
                           updated_at = ?
                     WHERE username = ?
                    """,
                    (new_tweet_id, new_synced, now, norm),
                )

    # ------------------------------------------------------------------
    # Completed tweets
    # ------------------------------------------------------------------

    def is_tweet_completed(self, tweet_id: str) -> bool:
        tid = str(tweet_id or "").strip()
        if not tid:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM completed_tweets WHERE tweet_id = ?", (tid,)
            ).fetchone()
            return row is not None

    def get_completed_tweet_ids(self, username: str | None = None) -> set[str]:
        with self._lock:
            if username:
                norm = _norm_username(username)
                rows = self._conn.execute(
                    "SELECT tweet_id FROM completed_tweets WHERE username = ?", (norm,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT tweet_id FROM completed_tweets").fetchall()
            return {str(r["tweet_id"]) for r in rows}

    # ------------------------------------------------------------------
    # Batches & task enqueueing
    # ------------------------------------------------------------------

    def create_batch(
        self,
        batch_id: str | None = None,
        *,
        worker_node: str = "box",
        task_ids: list[int] | None = None,
    ) -> str:
        bid = batch_id or f"batch_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                est_bytes = 0
                count = 0
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    row = self._conn.execute(
                        f"SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_bytes), 0) AS bytes FROM tasks WHERE id IN ({placeholders})",
                        tuple(task_ids),
                    ).fetchone()
                    count = int(row["cnt"])
                    est_bytes = int(row["bytes"])
                self._conn.execute(
                    """
                    INSERT INTO batches (batch_id, status, worker_node, task_count, estimated_bytes, created_at)
                    VALUES (?, 'OPEN', ?, ?, ?, ?)
                    """,
                    (bid, worker_node, count, est_bytes, now),
                )
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    self._conn.execute(
                        f"UPDATE tasks SET batch_id = ?, updated_at = ? WHERE id IN ({placeholders})",
                        (bid, now, *task_ids),
                    )
        return bid

    def enqueue_tweet_task(
        self,
        username: str,
        tweet_id: str,
        *,
        tweet_url: str = "",
        tweet_created_at: str = "",
        is_heavy: bool = False,
        heavy_reason: str = "",
        estimated_bytes: int = 0,
        media_count: int = 0,
        max_width: int = 0,
        max_height: int = 0,
        priority: int = 100,
        max_retries: int = 5,
        payload: dict[str, Any] | None = None,
    ) -> int | None:
        norm = _norm_username(username)
        tid = str(tweet_id or "").strip()
        if not norm:
            raise ValueError("username must not be empty")
        if not tid:
            raise ValueError("tweet_id must not be empty")

        dedupe_key = f"tweet:{tid}"
        status = TaskStatus.PENDING_HEAVY.value if is_heavy else TaskStatus.PENDING_LIGHT.value
        now = _utc_now_iso()
        payload_str = json.dumps(payload or {}, ensure_ascii=False)

        with self._lock:
            with self._conn:
                if self.is_tweet_completed(tid):
                    return None
                existing = self._conn.execute(
                    "SELECT id, status FROM tasks WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])

                cur = self._conn.execute(
                    """
                    INSERT INTO tasks (
                        task_kind, dedupe_key, username, tweet_id, tweet_url, tweet_created_at,
                        status, priority, is_heavy, heavy_reason, estimated_bytes,
                        media_count, max_width, max_height, max_retries, payload_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "tweet",
                        dedupe_key,
                        norm,
                        tid,
                        tweet_url.strip(),
                        tweet_created_at.strip(),
                        status,
                        int(priority),
                        1 if is_heavy else 0,
                        heavy_reason.strip(),
                        int(estimated_bytes or 0),
                        int(media_count or 0),
                        int(max_width or 0),
                        int(max_height or 0),
                        max(0, int(max_retries)),
                        payload_str,
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)

    def enqueue_backfill_task(
        self,
        username: str,
        *,
        priority: int = 50,
        max_retries: int = 5,
        payload: dict[str, Any] | None = None,
    ) -> int:
        norm = _norm_username(username)
        if not norm:
            raise ValueError("username must not be empty")

        now = _utc_now_iso()
        payload_str = json.dumps(payload or {}, ensure_ascii=False)
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)

        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    f"""
                    SELECT id FROM tasks
                     WHERE username = ? AND task_kind = 'backfill' AND status IN ({placeholders})
                     ORDER BY id ASC LIMIT 1
                    """,
                    (norm, *_ACTIVE_STATUSES),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])

                dedupe_key = f"backfill:{norm}:{uuid.uuid4().hex[:10]}"
                cur = self._conn.execute(
                    """
                    INSERT INTO tasks (
                        task_kind, dedupe_key, username, status, priority,
                        max_retries, payload_json, created_at, updated_at
                    ) VALUES ('backfill', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dedupe_key,
                        norm,
                        TaskStatus.PENDING_LIGHT.value,
                        int(priority),
                        max(0, int(max_retries)),
                        payload_str,
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Claiming, transitions, completion, and failures
    # ------------------------------------------------------------------

    def claim_next_light_task(
        self,
        *,
        worker_node: str = "sg1",
        include_backfill: bool = True,
    ) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                if include_backfill:
                    row = self._conn.execute(
                        """
                        SELECT * FROM tasks
                         WHERE status = ?
                         ORDER BY priority ASC, id ASC
                         LIMIT 1
                        """,
                        (TaskStatus.PENDING_LIGHT.value,),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        """
                        SELECT * FROM tasks
                         WHERE status = ? AND task_kind = 'tweet'
                         ORDER BY priority ASC, id ASC
                         LIMIT 1
                        """,
                        (TaskStatus.PENDING_LIGHT.value,),
                    ).fetchone()
                if row is None:
                    return None
                self._conn.execute(
                    """
                    UPDATE tasks
                       SET status = ?,
                           assigned_node = ?,
                           started_at = COALESCE(started_at, ?),
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (TaskStatus.RUNNING_SG1.value, worker_node, now, now, row["id"]),
                )
                updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
                return _row_to_dict(updated)

    def mark_task_uploading(self, task_id: int) -> None:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (TaskStatus.UPLOADING_SG1.value, now, int(task_id)),
                )

    def complete_tweet_task(
        self,
        task_id: int,
        *,
        drive_primary_url: str,
        files: list[dict[str, Any]],
        total_bytes: int = 0,
        completed_by: str = "sg1",
    ) -> None:
        primary = drive_primary_url.strip() if isinstance(drive_primary_url, str) else ""
        if not primary:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                "drive_primary_url must be non-empty before marking tweet task completed",
            )
        if not isinstance(files, list) or not files:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                "files must be a non-empty list with verified file_id and web_view_link",
            )
        for idx, file_entry in enumerate(files):
            if not isinstance(file_entry, dict):
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"files[{idx}] must be a dict containing file_id and web_view_link",
                )
            fid = str(file_entry.get("file_id", "") or "").strip()
            link = str(file_entry.get("web_view_link", "") or "").strip()
            if not fid or not link:
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"files[{idx}] missing non-empty file_id or web_view_link",
                )

        now = _utc_now_iso()
        computed_bytes = int(total_bytes or 0)
        if computed_bytes <= 0:
            computed_bytes = sum(int(f.get("size_bytes", 0) or 0) for f in files)

        with self._lock:
            with self._conn:
                task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
                if task is None:
                    raise ValueError(f"Task {task_id} not found")
                tweet_id = str(task["tweet_id"] or "").strip()
                if not tweet_id:
                    raise ValueError(f"Task {task_id} has empty tweet_id")

                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO completed_tweets (
                        tweet_id, username, tweet_url, tweet_created_at,
                        drive_primary_url, files_json, file_count, total_bytes,
                        completed_by, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tweet_id,
                        task["username"],
                        task["tweet_url"],
                        task["tweet_created_at"],
                        primary,
                        json.dumps(files, ensure_ascii=False),
                        len(files),
                        computed_bytes,
                        completed_by,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE tasks
                       SET status = ?,
                           last_error_type = '',
                           last_error = '',
                           next_retry_at = NULL,
                           completed_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (TaskStatus.COMPLETED.value, now, now, int(task_id)),
                )

    def complete_backfill_task(
        self,
        task_id: int,
        *,
        last_tweet_id: str | None = None,
        mark_completed: bool = True,
    ) -> None:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
                if task is None:
                    raise ValueError(f"Task {task_id} not found")
                self._conn.execute(
                    """
                    UPDATE tasks
                       SET status = ?,
                           last_error_type = '',
                           last_error = '',
                           next_retry_at = NULL,
                           completed_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (TaskStatus.COMPLETED.value, now, now, int(task_id)),
                )
                if mark_completed:
                    self.mark_account_backfill_completed(task["username"], completed=True)
                if last_tweet_id is not None:
                    self.update_account_sync_marker(task["username"], last_tweet_id=last_tweet_id, last_synced_at=now)

    def seed_completed_tweet(
        self,
        *,
        tweet_id: str,
        username: str,
        drive_primary_url: str,
        files: list[dict[str, Any]],
        tweet_url: str = "",
        tweet_created_at: str = "",
        total_bytes: int = 0,
        completed_by: str = "drive_seed",
    ) -> bool:
        """Seed a verified completed tweet from Google Drive without an existing task row.

        Returns True if newly inserted, False if already present in completed_tweets.
        """
        tid = str(tweet_id or "").strip()
        if not tid:
            raise ValueError("tweet_id must not be empty")
        norm_user = _norm_username(username)
        if not norm_user:
            raise ValueError("username must not be empty")
        primary = drive_primary_url.strip() if isinstance(drive_primary_url, str) else ""
        if not primary:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                "drive_primary_url must be non-empty when seeding completed_tweets",
            )
        if not isinstance(files, list) or not files:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                "files must be a non-empty list with verified file_id and web_view_link",
            )
        for idx, file_entry in enumerate(files):
            if not isinstance(file_entry, dict):
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"files[{idx}] must be a dict containing file_id and web_view_link",
                )
            fid = str(file_entry.get("file_id", "") or "").strip()
            link = str(file_entry.get("web_view_link", "") or "").strip()
            if not fid or not link:
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"files[{idx}] missing non-empty file_id or web_view_link",
                )

        computed_bytes = int(total_bytes or 0)
        if computed_bytes <= 0:
            computed_bytes = sum(int(f.get("size_bytes", 0) or 0) for f in files)
        resolved_url = (tweet_url or "").strip() or f"https://x.com/{norm_user}/status/{tid}"
        now = _utc_now_iso()

        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO completed_tweets (
                        tweet_id, username, tweet_url, tweet_created_at,
                        drive_primary_url, files_json, file_count, total_bytes,
                        completed_by, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        norm_user,
                        resolved_url,
                        (tweet_created_at or "").strip(),
                        primary,
                        json.dumps(files, ensure_ascii=False),
                        len(files),
                        computed_bytes,
                        completed_by,
                        now,
                    ),
                )
                return cur.rowcount > 0

    def fail_task(
        self,
        task_id: int,
        *,
        error_type: ErrorType | str,
        error_message: str,
        next_retry_at: float | None = None,
        delay_seconds: float | None = None,
        permanent: bool = False,
    ) -> TaskStatus:
        err_val = error_type.value if isinstance(error_type, ErrorType) else str(error_type)
        try:
            err_enum = ErrorType(err_val)
        except ValueError:
            err_enum = ErrorType.UNKNOWN

        safe_err = redact_text(error_message or "")
        now = _utc_now_iso()

        with self._lock:
            with self._conn:
                task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
                if task is None:
                    raise ValueError(f"Task {task_id} not found")

                new_retry_count = int(task["retry_count"]) + 1
                max_retries = int(task["max_retries"])
                is_perm = bool(permanent or (err_enum in PERMANENT_ERROR_TYPES) or (new_retry_count > max_retries))

                if is_perm:
                    new_status = TaskStatus.DEAD_LETTER
                    due_at: float | None = None
                else:
                    new_status = TaskStatus.FAILED_RETRYABLE
                    if next_retry_at is not None:
                        due_at = float(next_retry_at)
                    elif delay_seconds is not None:
                        due_at = time.time() + max(0.0, float(delay_seconds))
                    else:
                        due_at = time.time() + 30.0

                self._conn.execute(
                    """
                    UPDATE tasks
                       SET status = ?,
                           retry_count = ?,
                           next_retry_at = ?,
                           last_error_type = ?,
                           last_error = ?,
                           assigned_node = '',
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        new_status.value,
                        new_retry_count,
                        due_at,
                        err_enum.value,
                        safe_err,
                        now,
                        int(task_id),
                    ),
                )
                return new_status

    def promote_due_retries(self, *, now: float | None = None) -> int:
        now_ts = time.time() if now is None else float(now)
        now_iso = _utc_now_iso()
        with self._lock:
            with self._conn:
                rows = self._conn.execute(
                    """
                    SELECT id, is_heavy FROM tasks
                     WHERE status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    """,
                    (TaskStatus.FAILED_RETRYABLE.value, now_ts),
                ).fetchall()
                for row in rows:
                    target = TaskStatus.PENDING_HEAVY.value if row["is_heavy"] else TaskStatus.PENDING_LIGHT.value
                    self._conn.execute(
                        """
                        UPDATE tasks
                           SET status = ?,
                               next_retry_at = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (target, now_iso, row["id"]),
                    )
                return len(rows)

    # ------------------------------------------------------------------
    # Heavy queue & Box batch dispatch
    # ------------------------------------------------------------------

    def get_pending_heavy_tasks(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if limit is not None and limit > 0:
                rows = self._conn.execute(
                    """
                    SELECT * FROM tasks
                     WHERE status = ?
                     ORDER BY priority ASC, id ASC
                     LIMIT ?
                    """,
                    (TaskStatus.PENDING_HEAVY.value, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM tasks
                     WHERE status = ?
                     ORDER BY priority ASC, id ASC
                    """,
                    (TaskStatus.PENDING_HEAVY.value,),
                ).fetchall()
            return [_row_to_dict(r) for r in rows if r is not None]

    def claim_heavy_batch_for_box(
        self,
        *,
        max_count: int = 50,
        worker_node: str = "box",
        batch_id: str | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                rows = self._conn.execute(
                    """
                    SELECT * FROM tasks
                     WHERE status = ?
                     ORDER BY priority ASC, id ASC
                     LIMIT ?
                    """,
                    (TaskStatus.PENDING_HEAVY.value, max(1, int(max_count))),
                ).fetchall()
                if not rows:
                    return None, []

                bid = batch_id or f"box_{uuid.uuid4().hex[:12]}"
                task_ids = [int(r["id"]) for r in rows]
                est_bytes = sum(int(r["estimated_bytes"] or 0) for r in rows)

                self._conn.execute(
                    """
                    INSERT INTO batches (
                        batch_id, status, worker_node, task_count, estimated_bytes, created_at, dispatched_at
                    ) VALUES (?, 'DISPATCHED', ?, ?, ?, ?, ?)
                    """,
                    (bid, worker_node, len(task_ids), est_bytes, now, now),
                )

                placeholders = ",".join("?" for _ in task_ids)
                self._conn.execute(
                    f"""
                    UPDATE tasks
                       SET status = ?,
                           batch_id = ?,
                           assigned_node = ?,
                           started_at = COALESCE(started_at, ?),
                           updated_at = ?
                     WHERE id IN ({placeholders})
                    """,
                    (TaskStatus.DISPATCHED_BOX.value, bid, worker_node, now, now, *task_ids),
                )
                claimed = self._conn.execute(
                    f"SELECT * FROM tasks WHERE id IN ({placeholders}) ORDER BY priority ASC, id ASC",
                    tuple(task_ids),
                ).fetchall()
                return bid, [_row_to_dict(r) for r in claimed if r is not None]

    def requeue_task_to_heavy(
        self,
        task_id: int,
        *,
        heavy_reason: str = "",
        estimated_bytes: int | None = None,
        media_count: int | None = None,
        max_width: int | None = None,
        max_height: int | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                existing = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
                if existing is None:
                    raise ValueError(f"Task {task_id} not found")
                self._conn.execute(
                    """
                    UPDATE tasks
                       SET is_heavy = 1,
                           status = ?,
                           heavy_reason = ?,
                           estimated_bytes = ?,
                           media_count = ?,
                           max_width = ?,
                           max_height = ?,
                           assigned_node = '',
                           batch_id = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        TaskStatus.PENDING_HEAVY.value,
                        heavy_reason.strip() if heavy_reason else existing["heavy_reason"],
                        int(estimated_bytes) if estimated_bytes is not None else existing["estimated_bytes"],
                        int(media_count) if media_count is not None else existing["media_count"],
                        int(max_width) if max_width is not None else existing["max_width"],
                        int(max_height) if max_height is not None else existing["max_height"],
                        now,
                        int(task_id),
                    ),
                )

    def recover_interrupted_state(self) -> dict[str, int]:
        """Requeue tasks left in RUNNING_SG1, UPLOADING_SG1, or DISPATCHED_BOX after a crash/restart."""
        now = _utc_now_iso()
        requeued_light = 0
        requeued_heavy = 0
        with self._lock:
            with self._conn:
                rows = self._conn.execute(
                    """
                    SELECT id, is_heavy, status FROM tasks
                     WHERE status IN (?, ?, ?)
                    """,
                    (
                        TaskStatus.RUNNING_SG1.value,
                        TaskStatus.UPLOADING_SG1.value,
                        TaskStatus.DISPATCHED_BOX.value,
                    ),
                ).fetchall()
                for row in rows:
                    to_heavy = bool(row["is_heavy"]) or row["status"] == TaskStatus.DISPATCHED_BOX.value
                    target = TaskStatus.PENDING_HEAVY.value if to_heavy else TaskStatus.PENDING_LIGHT.value
                    if to_heavy:
                        requeued_heavy += 1
                    else:
                        requeued_light += 1
                    self._conn.execute(
                        """
                        UPDATE tasks
                           SET status = ?,
                               assigned_node = '',
                               batch_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (target, now, row["id"]),
                    )
                self._conn.execute(
                    "UPDATE batches SET status = 'INTERRUPTED' WHERE status = 'DISPATCHED'"
                )
        return {
            "requeued_light": requeued_light,
            "requeued_heavy": requeued_heavy,
            "total_recovered": requeued_light + requeued_heavy,
        }

    # ------------------------------------------------------------------
    # Scheduler state & introspection
    # ------------------------------------------------------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM scheduler_state WHERE key = ?", (str(key),)
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_state(self, key: str, value: str) -> None:
        now = _utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO scheduler_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (str(key), str(value), now),
                )

    def summary(self) -> dict[str, Any]:
        with self._lock:
            by_status = {status.value: 0 for status in TaskStatus}
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status"
            ).fetchall()
            for row in rows:
                by_status[str(row["status"])] = int(row["cnt"])
            completed_count = int(
                self._conn.execute("SELECT COUNT(*) AS cnt FROM completed_tweets").fetchone()["cnt"]
            )
            account_count = int(
                self._conn.execute("SELECT COUNT(*) AS cnt FROM accounts").fetchone()["cnt"]
            )
            return {
                "total_tasks": sum(by_status.values()),
                "completed_tweets": completed_count,
                "accounts": account_count,
                "by_status": by_status,
            }

    def list_failed_tasks(
        self,
        *,
        include_dead_letter: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        statuses = [TaskStatus.FAILED_RETRYABLE.value]
        if include_dead_letter:
            statuses.append(TaskStatus.DEAD_LETTER.value)
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM tasks
                 WHERE status IN ({placeholders})
                 ORDER BY updated_at DESC, id DESC
                 LIMIT ?
                """,
                (*statuses, max(1, int(limit))),
            ).fetchall()
            return [_row_to_dict(r) for r in rows if r is not None]

    def reset_failed_tasks_for_retry(
        self,
        task_ids: list[int] | None = None,
        *,
        include_dead_letter: bool = True,
    ) -> int:
        statuses = [TaskStatus.FAILED_RETRYABLE.value]
        if include_dead_letter:
            statuses.append(TaskStatus.DEAD_LETTER.value)
        status_ph = ",".join("?" for _ in statuses)
        now = _utc_now_iso()

        with self._lock:
            with self._conn:
                if task_ids is not None:
                    if not task_ids:
                        return 0
                    id_ph = ",".join("?" for _ in task_ids)
                    rows = self._conn.execute(
                        f"SELECT id, is_heavy FROM tasks WHERE id IN ({id_ph}) AND status IN ({status_ph})",
                        (*[int(t) for t in task_ids], *statuses),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        f"SELECT id, is_heavy FROM tasks WHERE status IN ({status_ph})",
                        tuple(statuses),
                    ).fetchall()

                for row in rows:
                    target = TaskStatus.PENDING_HEAVY.value if row["is_heavy"] else TaskStatus.PENDING_LIGHT.value
                    self._conn.execute(
                        """
                        UPDATE tasks
                           SET status = ?,
                               retry_count = 0,
                               next_retry_at = NULL,
                               last_error_type = '',
                               last_error = '',
                               assigned_node = '',
                               batch_id = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (target, now, row["id"]),
                    )
                return len(rows)


__all__ = ["QueueStore", "TaskStatus"]
