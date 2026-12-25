"""SQLite job queue for sequential video cross-posting."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from config import DB_PATH


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_chat_id INTEGER NOT NULL,
                status_msg_id    INTEGER,
                source_url       TEXT NOT NULL,
                target_account   TEXT NOT NULL,
                platform         TEXT NOT NULL,
                status           TEXT NOT NULL DEFAULT 'pending',
                retries          INTEGER NOT NULL DEFAULT 0,
                remote_post_id   TEXT,
                remote_url       TEXT,
                error_message    TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);"
        )


def enqueue_jobs_batch(
    *,
    telegram_chat_id: int,
    status_msg_id: int | None,
    source_url: str,
    targets: list[tuple[str, str]],
) -> list[int]:
    """Insert one or more jobs in a single SQLite transaction."""
    now = _now_iso()
    job_ids: list[int] = []
    with get_conn() as conn:
        for target_account, platform in targets:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    telegram_chat_id, status_msg_id, source_url,
                    target_account, platform, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    telegram_chat_id,
                    status_msg_id,
                    source_url,
                    target_account,
                    platform,
                    now,
                    now,
                ),
            )
            job_ids.append(int(cur.lastrowid))
    return job_ids


def enqueue_job(
    *,
    telegram_chat_id: int,
    status_msg_id: int | None,
    source_url: str,
    target_account: str,
    platform: str,
) -> int:
    now = _now_iso()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO jobs (
                telegram_chat_id, status_msg_id, source_url,
                target_account, platform, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                telegram_chat_id,
                status_msg_id,
                source_url,
                target_account,
                platform,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def claim_next_job_group() -> list[dict[str, Any]]:
    """Atomically claim the oldest pending job AND any other pending jobs with the same source_url."""
    now = _now_iso()
    with get_conn() as conn:
        first = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'pending'
            ORDER BY id ASC
            LIMIT 1
            """
        ).fetchone()
        if not first:
            return []
        url = first["source_url"]
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'pending' AND source_url = ?
            ORDER BY id ASC
            """,
            (url,),
        ).fetchall()
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE jobs SET status = 'downloading', updated_at = ? WHERE id IN ({placeholders})",
            [now, *ids],
        )
        claimed: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["status"] = "downloading"
            claimed.append(d)
        return claimed


def claim_next_job() -> dict[str, Any] | None:
    """Atomically claim the oldest pending job."""
    now = _now_iso()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'pending'
            ORDER BY id ASC
            LIMIT 1
            """
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE jobs SET status = 'downloading', updated_at = ? WHERE id = ?",
            (now, row["id"]),
        )
        result = dict(row)
        result["status"] = "downloading"
        return result


def update_job(
    job_id: int,
    *,
    status: str | None = None,
    status_msg_id: int | None = None,
    remote_post_id: str | None = None,
    remote_url: str | None = None,
    error_message: str | None = None,
    increment_retries: bool = False,
) -> None:
    fields: list[str] = ["updated_at = ?"]
    values: list[Any] = [_now_iso()]

    if status is not None:
        fields.append("status = ?")
        values.append(status)
    if status_msg_id is not None:
        fields.append("status_msg_id = ?")
        values.append(status_msg_id)
    if remote_post_id is not None:
        fields.append("remote_post_id = ?")
        values.append(remote_post_id)
    if remote_url is not None:
        fields.append("remote_url = ?")
        values.append(remote_url)
    if error_message is not None:
        fields.append("error_message = ?")
        values.append(error_message)
    if increment_retries:
        fields.append("retries = retries + 1")

    values.append(job_id)
    with get_conn() as conn:
        conn.execute(
            f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?",
            values,
        )


def list_recent_jobs(limit: int = 10) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def retry_job(job_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE jobs
            SET status = 'pending', error_message = NULL, updated_at = ?
            WHERE id = ? AND status IN ('failed', 'cancelled')
            """,
            (_now_iso(), job_id),
        )
        return cur.rowcount > 0


def cancel_job(job_id: int) -> bool:
    """Cancel a pending OR currently running job."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE jobs
            SET status = 'cancelled', updated_at = ?
            WHERE id = ? AND status IN ('pending', 'downloading', 'processing', 'uploading')
            """,
            (_now_iso(), job_id),
        )
        return cur.rowcount > 0


def cancel_jobs_by_ids(job_ids: list[int]) -> int:
    """Cancel multiple pending/running jobs in one transaction."""
    if not job_ids:
        return 0
    placeholders = ",".join("?" for _ in job_ids)
    with get_conn() as conn:
        cur = conn.execute(
            f"""
            UPDATE jobs
            SET status = 'cancelled', updated_at = ?
            WHERE id IN ({placeholders})
              AND status IN ('pending', 'downloading', 'processing', 'uploading')
            """,
            [_now_iso(), *job_ids],
        )
        return cur.rowcount


def cancel_all_active_jobs() -> int:
    """Cancel all pending and currently running jobs."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE jobs
            SET status = 'cancelled', updated_at = ?
            WHERE status IN ('pending', 'downloading', 'processing', 'uploading')
            """,
            (_now_iso(),),
        )
        return cur.rowcount


def is_job_cancelled(job_id: int) -> bool:
    """Fast primary-key check for cooperative cancellation in the worker."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return bool(row and row["status"] == "cancelled")
