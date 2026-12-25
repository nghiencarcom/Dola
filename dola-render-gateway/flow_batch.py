"""Persistent, account-scoped media jobs for Google Flow."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


class FlowProfileCapacityError(RuntimeError):
    """Raised when a profile already has its maximum active Flow jobs."""


def _status_filter_clause(status: str | None) -> tuple[str | None, list[str]]:
    norm = str(status or "").strip().lower()
    if not norm or norm == "all":
        return None, []
    if norm in {"processing", "active"}:
        return "status IN ('queued', 'submitting', 'processing', 'downloading')", []
    if norm in {"completed", "failed", "cancelled", "queued", "submitting"}:
        return "status=?", [norm]
    return None, []


class FlowBatchStore:
    ACTIVE_STATUSES = ("queued", "submitting", "processing", "downloading")
    MAX_CREDIT_PROFILE_SWITCHES = 10
    MAX_PRE_SUBMIT_PROFILE_SWITCHES = 3

    _COMPACT_RECENT_COLUMNS = (
        "id, batch_id, account, account_email, owner_id, owner_email, "
        "substr(prompt, 1, 260) AS prompt, model, media_type, ratio, duration, "
        "resolution, download_resolution, project_id, "
        "reference_images, '[]' AS reference_image_names, reference_mode, "
        "status, submission_state, '[]' AS poll_before_sources, "
        "'[]' AS poll_before_video_cards, result_url, error, failure_code, "
        "credit_retry_count, credit_tried_accounts, profile_retry_count, "
        "generation_retry_count, profile_tried_accounts, "
        "billing_reservation_id, billing_job_id, billing_quantity, "
        "billing_chargeable, billing_status, "
        "created_at, started_at, finished_at, updated_at"
    )

    def __init__(self, database_path: str | Path):
        self.database_path = str(database_path)
        self._lock = threading.RLock()
        Path(self.database_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.database_path, timeout=30, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA cache_size=-16000")
        self._initialize()

    @contextmanager
    def _connect(self):
        with self._lock, self._conn:
            yield self._conn

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _initialize(self):
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_image_jobs (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    account_email TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    owner_email TEXT NOT NULL DEFAULT '',
                    prompt TEXT NOT NULL,
                    model TEXT NOT NULL,
                    media_type TEXT NOT NULL DEFAULT 'image',
                    ratio TEXT NOT NULL DEFAULT '16:9',
                    duration INTEGER,
                    resolution TEXT NOT NULL DEFAULT '720p',
                    download_resolution TEXT NOT NULL DEFAULT '720p',
                    project_id TEXT NOT NULL,
                    reference_images TEXT NOT NULL DEFAULT '[]',
                    reference_image_names TEXT NOT NULL DEFAULT '[]',
                    reference_mode TEXT NOT NULL DEFAULT 'ingredients',
                    status TEXT NOT NULL DEFAULT 'queued',
                    submission_state TEXT NOT NULL DEFAULT 'queued',
                    poll_before_sources TEXT NOT NULL DEFAULT '[]',
                    poll_before_video_cards TEXT NOT NULL DEFAULT '[]',
                    result_url TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    failure_code TEXT NOT NULL DEFAULT '',
                    credit_retry_count INTEGER NOT NULL DEFAULT 0,
                    credit_tried_accounts TEXT NOT NULL DEFAULT '[]',
                    profile_retry_count INTEGER NOT NULL DEFAULT 0,
                    generation_retry_count INTEGER NOT NULL DEFAULT 0,
                    profile_tried_accounts TEXT NOT NULL DEFAULT '[]',
                    billing_reservation_id TEXT NOT NULL DEFAULT '',
                    billing_job_id TEXT NOT NULL DEFAULT '',
                    billing_quantity INTEGER NOT NULL DEFAULT 0,
                    billing_chargeable INTEGER NOT NULL DEFAULT 1,
                    billing_status TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    updated_at REAL NOT NULL
                )
                """
            )
            existing_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(flow_image_jobs)")
            }
            for column, definition in (
                ("owner_email", "TEXT NOT NULL DEFAULT ''"),
                ("reference_images", "TEXT NOT NULL DEFAULT '[]'"),
                ("reference_image_names", "TEXT NOT NULL DEFAULT '[]'"),
                ("reference_mode", "TEXT NOT NULL DEFAULT 'ingredients'"),
                ("media_type", "TEXT NOT NULL DEFAULT 'image'"),
                ("duration", "INTEGER"),
                ("resolution", "TEXT NOT NULL DEFAULT '720p'"),
                ("download_resolution", "TEXT NOT NULL DEFAULT '720p'"),
                ("failure_code", "TEXT NOT NULL DEFAULT ''"),
                ("credit_retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("credit_tried_accounts", "TEXT NOT NULL DEFAULT '[]'"),
                ("profile_retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("generation_retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("profile_tried_accounts", "TEXT NOT NULL DEFAULT '[]'"),
                ("billing_reservation_id", "TEXT NOT NULL DEFAULT ''"),
                ("billing_job_id", "TEXT NOT NULL DEFAULT ''"),
                ("billing_quantity", "INTEGER NOT NULL DEFAULT 0"),
                ("billing_chargeable", "INTEGER NOT NULL DEFAULT 1"),
                ("billing_status", "TEXT NOT NULL DEFAULT ''"),
                ("submission_state", "TEXT NOT NULL DEFAULT 'queued'"),
                ("poll_before_sources", "TEXT NOT NULL DEFAULT '[]'"),
                ("poll_before_video_cards", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if column not in existing_columns:
                    connection.execute(
                        f"ALTER TABLE flow_image_jobs ADD COLUMN {column} {definition}"
                    )
            # Keep the general profile-rotation count in sync with past credit
            # rotations so later fallback logic does not reuse those profiles.
            connection.execute(
                "UPDATE flow_image_jobs SET profile_retry_count=credit_retry_count "
                "WHERE profile_retry_count<credit_retry_count"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_flow_image_jobs_account_status "
                "ON flow_image_jobs(account, status, created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_flow_image_jobs_owner_created "
                "ON flow_image_jobs(owner_id, created_at DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_flow_image_jobs_media_created "
                "ON flow_image_jobs(media_type, created_at DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_flow_image_jobs_media_owner_created "
                "ON flow_image_jobs(media_type, owner_id, created_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_profile_projects (
                    account TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    @staticmethod
    def _dict(row):
        return dict(row) if row else None

    def create_many(self, rows: list[dict], *, max_active_per_account: int | None = None):
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            added_per_account: dict[str, int] = {}
            enforce_limit = max_active_per_account is not None and int(max_active_per_account) > 0
            max_limit = int(max_active_per_account) if enforce_limit else 0
            for row in rows:
                account = str(row.get("account") or "").strip()
                if not account:
                    raise ValueError("Flow job requires a profile")
                if enforce_limit:
                    if account not in added_per_account:
                        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
                        active = connection.execute(
                            f"SELECT COUNT(*) FROM flow_image_jobs WHERE account=? AND status IN ({placeholders})",
                            (account, *self.ACTIVE_STATUSES),
                        ).fetchone()[0]
                        added_per_account[account] = int(active or 0)
                    if added_per_account[account] >= max_limit:
                        raise FlowProfileCapacityError(
                            f"Profile {row.get('account_email') or account} đã có "
                            f"{max_limit} job Flow đang chạy"
                        )
                    added_per_account[account] += 1

            connection.executemany(
                """
                INSERT INTO flow_image_jobs (
                    id, batch_id, account, account_email, owner_id, owner_email, prompt,
                    model, media_type, ratio, duration, resolution, download_resolution, project_id,
                    reference_images, reference_image_names, reference_mode,
                    billing_reservation_id, billing_job_id, billing_quantity,
                    billing_chargeable, billing_status, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                [(
                    str(row["id"]),
                    str(row["batch_id"]),
                    str(row["account"]),
                    str(row.get("account_email") or ""),
                    str(row.get("owner_id") or ""),
                    str(row.get("owner_email") or ""),
                    str(row["prompt"]),
                    str(row["model"]),
                    str(row.get("media_type") or "image"),
                    str(row.get("ratio") or "16:9"),
                    int(row["duration"]) if row.get("duration") is not None else None,
                    str(row.get("resolution") or "720p"),
                    str(
                        row.get("download_resolution")
                        or ("1080p" if str(row.get("media_type") or "image") == "video" else "720p")
                    ),
                    str(row["project_id"]),
                    json.dumps(row.get("reference_images") or [], ensure_ascii=False),
                    json.dumps(row.get("reference_image_names") or [], ensure_ascii=False),
                    str(row.get("reference_mode") or "ingredients"),
                    str(row.get("billing_reservation_id") or ""),
                    str(row.get("billing_job_id") or ""),
                    max(0, int(row.get("billing_quantity") or 0)),
                    1 if row.get("billing_chargeable") is not False else 0,
                    "reserved" if row.get("billing_reservation_id") else "",
                    now,
                    now,
                ) for row in rows],
            )
        return [self.get(str(row["id"])) for row in rows]

    def update(self, task_id: str, **fields):
        allowed = {
            "account", "account_email", "project_id", "status", "submission_state",
            "poll_before_sources", "poll_before_video_cards", "result_url",
            "download_resolution", "error", "failure_code", "credit_retry_count",
            "credit_tried_accounts", "profile_retry_count", "generation_retry_count",
            "profile_tried_accounts",
            "billing_status", "started_at", "finished_at", "updated_at"
        }
        updates = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in {"poll_before_sources", "poll_before_video_cards"} and isinstance(value, (list, set, tuple)):
                updates[key] = json.dumps(list(value), ensure_ascii=False)
            else:
                updates[key] = value
        if not updates:
            return self.get(task_id)
        updates.setdefault("updated_at", time.time())
        assignments = ", ".join(f"{key}=?" for key in updates)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE flow_image_jobs SET {assignments} WHERE id=? AND status != 'cancelled'",
                (*updates.values(), task_id),
            )
        return self.get(task_id)

    def set_billing_status(self, task_id: str, status: str):
        normalized = str(status or "").strip().lower()
        if normalized not in {"committed", "released"}:
            raise ValueError("Invalid Flow credit settlement status")
        with self._connect() as connection:
            connection.execute(
                "UPDATE flow_image_jobs SET billing_status=?, updated_at=? "
                "WHERE id=? AND billing_reservation_id != '' AND billing_status='reserved'",
                (normalized, time.time(), str(task_id)),
            )
        return self.get(task_id)

    def retry_after_credit_exhaustion(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        error_message: str,
    ) -> bool:
        """Move an explicitly rejected Flow job to one untried profile."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, account, result_url, credit_retry_count, credit_tried_accounts, "
                "profile_retry_count, profile_tried_accounts "
                "FROM flow_image_jobs WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            if str(row["status"] or "") not in {"submitting", "processing"} or row["result_url"]:
                return False
            credit_retry_count = max(0, int(row["credit_retry_count"] or 0))
            profile_retry_count = max(0, int(row["profile_retry_count"] or 0))
            if credit_retry_count >= self.MAX_CREDIT_PROFILE_SWITCHES:
                return False
            try:
                tried = json.loads(row["profile_tried_accounts"] or "[]")
            except (TypeError, json.JSONDecodeError):
                tried = []
            try:
                credit_tried = json.loads(row["credit_tried_accounts"] or "[]")
            except (TypeError, json.JSONDecodeError):
                credit_tried = []
            tried = list(dict.fromkeys(
                str(value).strip()
                for value in [
                    *(tried if isinstance(tried, list) else []),
                    *(credit_tried if isinstance(credit_tried, list) else []),
                    expected_account,
                ]
                if str(value).strip()
            ))
            if next_account in tried:
                return False
            tried.append(next_account)
            next_credit_retry_count = credit_retry_count + 1
            next_profile_retry_count = max(profile_retry_count, credit_retry_count) + 1
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='queued', account=?, account_email=?, "
                "project_id='', submission_state='queued', poll_before_sources='[]', "
                "poll_before_video_cards='[]', result_url='', download_resolution='1080p', error=?, "
                "failure_code='', credit_retry_count=?, credit_tried_accounts=?, "
                "profile_retry_count=?, profile_tried_accounts=?, "
                "started_at=NULL, finished_at=NULL, updated_at=? "
                "WHERE id=? AND account=? AND status IN ('submitting','processing') "
                "AND result_url='' AND credit_retry_count=? AND profile_retry_count=?",
                (
                    next_account,
                    next_email,
                    str(error_message or "Google Flow hết credit ở profile trước; đang thử profile Flow khác.")[:500],
                    next_credit_retry_count,
                    json.dumps(tried, ensure_ascii=False),
                    next_profile_retry_count,
                    json.dumps(tried, ensure_ascii=False),
                    now,
                    str(task_id),
                    expected_account,
                    credit_retry_count,
                    profile_retry_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_generation_failure(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        error_message: str,
        *,
        media_type: str | None = None,
    ) -> bool:
        """Requeue one explicitly failed Flow image or video on a different profile."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, account, media_type, result_url, credit_retry_count, "
                "credit_tried_accounts, profile_retry_count, generation_retry_count, "
                "profile_tried_accounts "
                "FROM flow_image_jobs WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if (
                not row
                or str(row["account"] or "") != expected_account
                or (media_type is not None and str(row["media_type"] or "") != media_type)
                or str(row["status"] or "") not in {"submitting", "processing"}
                or str(row["result_url"] or "")
            ):
                return False
            if max(
                0,
                int(row["credit_retry_count"] or 0),
                int(row["generation_retry_count"] or 0),
            ) >= 1:
                return False
            tried_values = []
            for key in ("profile_tried_accounts", "credit_tried_accounts"):
                try:
                    decoded = json.loads(row[key] or "[]")
                except (TypeError, json.JSONDecodeError):
                    decoded = []
                if isinstance(decoded, list):
                    tried_values.extend(decoded)
            tried = list(dict.fromkeys(
                str(value).strip()
                for value in [*tried_values, expected_account]
                if str(value).strip()
            ))
            if next_account in tried:
                return False
            tried.append(next_account)
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='queued', account=?, account_email=?, "
                "project_id='', submission_state='queued', poll_before_sources='[]', "
                "poll_before_video_cards='[]', result_url='', error=?, failure_code='', "
                "generation_retry_count=generation_retry_count+1, "
                "profile_retry_count=profile_retry_count+1, "
                "profile_tried_accounts=?, started_at=NULL, "
                "finished_at=NULL, updated_at=? "
                "WHERE id=? AND account=? AND status IN ('submitting', 'processing') "
                "AND result_url='' AND credit_retry_count=0 AND generation_retry_count=0",
                (
                    next_account,
                    next_email,
                    str(error_message or "Google Flow báo tạo không thành công; đang thử profile Flow khác.")[:500],
                    json.dumps(tried, ensure_ascii=False),
                    now,
                    str(task_id),
                    expected_account,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_video_generation_failure(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        error_message: str,
    ) -> bool:
        """Requeue one explicitly failed Flow video on a different profile."""
        return self.retry_after_generation_failure(
            task_id,
            expected_account,
            next_account,
            next_email,
            error_message,
            media_type="video",
        )

    def retry_after_pre_submit_error(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        error_message: str,
        *,
        max_retries: int | None = None,
    ) -> bool:
        """Move a Flow job that failed before send-click to an untried profile."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        limit = (
            self.MAX_PRE_SUBMIT_PROFILE_SWITCHES
            if max_retries is None
            else max(1, int(max_retries))
        )
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, account, result_url, submission_state, credit_retry_count, "
                "credit_tried_accounts, profile_retry_count, profile_tried_accounts "
                "FROM flow_image_jobs WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if (
                not row
                or str(row["account"] or "") != expected_account
                or str(row["status"] or "") not in {"queued", "submitting"}
                or str(row["submission_state"] or "queued").strip().lower() not in {"queued", "submitting"}
                or str(row["result_url"] or "")
            ):
                return False
            profile_retry_count = max(0, int(row["profile_retry_count"] or 0))
            if profile_retry_count >= limit:
                return False
            tried_values = []
            for key in ("profile_tried_accounts", "credit_tried_accounts"):
                try:
                    decoded = json.loads(row[key] or "[]")
                except (TypeError, json.JSONDecodeError):
                    decoded = []
                if isinstance(decoded, list):
                    tried_values.extend(decoded)
            tried = list(dict.fromkeys(
                str(value).strip()
                for value in [*tried_values, expected_account]
                if str(value).strip()
            ))
            if next_account in tried:
                return False
            tried.append(next_account)
            next_retry_count = profile_retry_count + 1
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='queued', account=?, account_email=?, "
                "project_id='', submission_state='queued', poll_before_sources='[]', "
                "poll_before_video_cards='[]', result_url='', error=?, failure_code='', "
                "profile_retry_count=?, profile_tried_accounts=?, "
                "started_at=NULL, finished_at=NULL, updated_at=? "
                "WHERE id=? AND account=? AND status IN ('queued', 'submitting') "
                "AND submission_state IN ('queued', 'submitting') "
                "AND result_url='' AND profile_retry_count=?",
                (
                    next_account,
                    next_email,
                    str(error_message or "Google Flow lỗi trước khi gửi prompt; đang thử profile Flow khác.")[:500],
                    next_retry_count,
                    json.dumps(tried, ensure_ascii=False),
                    now,
                    str(task_id),
                    expected_account,
                    profile_retry_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def reassign_queued(self, task_id: str, from_account: str, to_account: str, to_email: str, error_message: str = "") -> bool:
        """Move an unsent job away from a profile whose Flow pool was disabled."""
        now = time.time()
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET account=?, account_email=?, project_id='', "
                "submission_state='queued', poll_before_sources='[]', poll_before_video_cards='[]', "
                "error=?, updated_at=? WHERE id=? AND account=? AND status='queued'",
                (
                    str(to_account or "").strip(),
                    str(to_email or "").strip(),
                    str(error_message or "")[:500],
                    now,
                    str(task_id),
                    str(from_account or "").strip(),
                ),
            )
        return int(cursor.rowcount or 0) == 1

    def fail_queued(self, task_id: str, expected_account: str, error: str, failure_code: str = "") -> bool:
        """Fail an unsent task when no enabled Flow profile can take it."""
        now = time.time()
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='failed', error=?, failure_code=?, "
                "finished_at=?, updated_at=? WHERE id=? AND account=? AND status='queued'",
                (str(error or "")[:500], str(failure_code or "")[:120], now, now,
                 str(task_id), str(expected_account or "").strip()),
            )
        return int(cursor.rowcount or 0) == 1

    def cancel_active(self, task_id: str, *, error: str = "Đã dừng bởi quản trị viên"):
        now = time.time()
        reason = str(error or "Đã dừng bởi quản trị viên")[:500]
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='cancelled', error=?, finished_at=?, updated_at=? "
                "WHERE id=? AND status IN ('queued', 'submitting', 'processing', 'downloading')",
                (reason, now, now, task_id),
            )
            return cursor.rowcount == 1

    def delete_cancelled(self, task_ids: list[str], owner_id: str | None = None):
        ids = list(dict.fromkeys(str(value).strip() for value in task_ids if str(value).strip()))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where = (
            f"id IN ({placeholders}) AND status='cancelled' "
            "AND (billing_reservation_id='' OR billing_status IN ('committed', 'released'))"
            + (" AND owner_id=?" if owner_id else "")
        )
        params = [*ids, *([owner_id] if owner_id else [])]
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(f"SELECT id FROM flow_image_jobs WHERE {where}", params).fetchall()
            connection.execute(f"DELETE FROM flow_image_jobs WHERE {where}", params)
            return [row["id"] for row in rows]

    def delete_terminal(
        self,
        task_ids: list[str],
        media_type: str,
        owner_id: str | None = None,
        *,
        allow_unsettled_billing: bool = False,
    ):
        """Remove selected terminal Flow jobs in the requested owner/media scope."""
        ids = list(dict.fromkeys(str(value).strip() for value in task_ids if str(value).strip()))
        if not ids or media_type not in {"image", "video"}:
            return []
        placeholders = ",".join("?" for _ in ids)
        where = (
            f"id IN ({placeholders}) AND media_type=? "
            "AND status IN ('completed', 'failed', 'cancelled') "
        )
        if not allow_unsettled_billing:
            where += "AND (billing_reservation_id='' OR billing_status IN ('committed', 'released'))"
        params: list[object] = [*ids, media_type]
        if owner_id:
            where += " AND owner_id=?"
            params.append(owner_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(f"SELECT * FROM flow_image_jobs WHERE {where}", params).fetchall()
            connection.execute(f"DELETE FROM flow_image_jobs WHERE {where}", params)
            return [self._decode_references(self._dict(row)) for row in rows]

    def delete_expired_images(self, cutoff_timestamp: float, limit: int = 500) -> list[dict]:
        """Remove up to ``limit`` terminal Flow image rows older than ``cutoff_timestamp``."""
        batch_limit = max(1, int(limit))
        cutoff = float(cutoff_timestamp)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT * FROM flow_image_jobs "
                "WHERE media_type='image' "
                "AND status IN ('completed', 'failed', 'cancelled') "
                "AND COALESCE(finished_at, created_at) < ? "
                "AND (COALESCE(billing_reservation_id, '')='' OR billing_status IN ('committed', 'released')) "
                "ORDER BY COALESCE(finished_at, created_at) ASC, id ASC "
                "LIMIT ?",
                (cutoff, batch_limit),
            ).fetchall()
            if rows:
                ids = [row["id"] for row in rows]
                placeholders = ",".join("?" for _ in ids)
                connection.execute(f"DELETE FROM flow_image_jobs WHERE id IN ({placeholders})", ids)
            return [self._decode_references(self._dict(row)) for row in rows]

    def delete_matching_images(
        self,
        *,
        owner_id: str | None = None,
        status: str = "all",
        search: str = "",
        limit: int = 500,
    ) -> list[dict]:
        """Remove up to ``limit`` terminal Flow image rows matching the given filters."""
        batch_limit = max(1, int(limit))
        normalized_status = str(status or "all").strip().lower()
        normalized_search = str(search or "").strip()[:200]
        where = (
            "media_type='image' "
            "AND (COALESCE(billing_reservation_id, '')='' OR billing_status IN ('committed', 'released'))"
        )
        params: list[object] = []
        if normalized_status in {"completed", "failed", "cancelled"}:
            where += " AND status=?"
            params.append(normalized_status)
        else:
            where += " AND status IN ('completed', 'failed', 'cancelled')"
        if owner_id == "unassigned":
            where += " AND COALESCE(owner_id, '')=''"
        elif owner_id:
            where += " AND owner_id=?"
            params.append(owner_id)
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            where += (
                " AND (LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(model, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 5)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"SELECT * FROM flow_image_jobs WHERE {where} ORDER BY created_at ASC, id ASC LIMIT ?",
                [*params, batch_limit],
            ).fetchall()
            if rows:
                ids = [row["id"] for row in rows]
                placeholders = ",".join("?" for _ in ids)
                connection.execute(f"DELETE FROM flow_image_jobs WHERE id IN ({placeholders})", ids)
            return [self._decode_references(self._dict(row)) for row in rows]

    def get_profile_project(self, account: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM flow_profile_projects WHERE account=?",
                (str(account or "").strip(),),
            ).fetchone()
            if not row:
                row = connection.execute(
                    "SELECT project_id FROM flow_image_jobs "
                    "WHERE account=? AND project_id<>'' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (str(account or "").strip(),),
                ).fetchone()
        return str(row[0] or "") if row else ""

    def set_profile_project(self, account: str, project_id: str) -> str:
        account_name = str(account or "").strip()
        resolved_project_id = str(project_id or "").strip()
        if not account_name or not resolved_project_id:
            return resolved_project_id
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO flow_profile_projects (account, project_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    project_id=excluded.project_id,
                    updated_at=excluded.updated_at
                """,
                (account_name, resolved_project_id, time.time()),
            )
        return resolved_project_id

    def get(self, task_id: str):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE id=?", (task_id,)
            ).fetchone()
        return self._decode_references(self._dict(row))

    def get_for_owner(self, task_id: str, owner_id: str):
        normalized_owner = str(owner_id or "").strip()
        if not normalized_owner:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE id=? AND owner_id=?",
                (str(task_id), normalized_owner),
            ).fetchone()
        return self._decode_references(self._dict(row))

    @staticmethod
    def _decode_references(item):
        if not item:
            return item
        for key in (
            "reference_images",
            "reference_image_names",
            "poll_before_sources",
            "poll_before_video_cards",
        ):
            raw_value = item.get(key)
            if isinstance(raw_value, list):
                item[key] = raw_value
                continue
            try:
                values = json.loads(raw_value or "[]")
            except (TypeError, json.JSONDecodeError):
                values = []
            item[key] = values if isinstance(values, list) else []
        try:
            tried = json.loads(item.get("credit_tried_accounts") or "[]")
        except (TypeError, json.JSONDecodeError):
            tried = []
        item["credit_tried_accounts"] = tried if isinstance(tried, list) else []
        try:
            item["credit_retry_count"] = max(0, int(item.get("credit_retry_count") or 0))
        except (TypeError, ValueError):
            item["credit_retry_count"] = 0
        try:
            profile_tried = json.loads(item.get("profile_tried_accounts") or "[]")
        except (TypeError, json.JSONDecodeError):
            profile_tried = []
        item["profile_tried_accounts"] = profile_tried if isinstance(profile_tried, list) else []
        try:
            item["profile_retry_count"] = max(0, int(item.get("profile_retry_count") or 0))
        except (TypeError, ValueError):
            item["profile_retry_count"] = 0
        try:
            item["generation_retry_count"] = max(0, int(item.get("generation_retry_count") or 0))
        except (TypeError, ValueError):
            item["generation_retry_count"] = 0
        return item

    def batch(self, batch_id: str):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE batch_id=? ORDER BY created_at DESC, id",
                (batch_id,),
            ).fetchall()
        return [self._decode_references(self._dict(row)) for row in rows]

    def recent(
        self,
        limit: int = 100,
        *,
        owner_id: str | None = None,
        media_type: str | None = None,
        offset: int = 0,
        status: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
        compact: bool = False,
    ):
        bounded = min(max(int(limit or 100), 1), 500)
        page_offset = max(0, int(offset or 0))
        conditions = []
        params: list[object] = []
        if owner_id is not None:
            conditions.append("owner_id=?")
            params.append(str(owner_id))
        if media_type in {"image", "video"}:
            conditions.append("media_type=?")
            params.append(media_type)
        status_clause, status_params = _status_filter_clause(status)
        if status_clause:
            conditions.append(status_clause)
            params.extend(status_params)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(model, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 5)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        select_cols = self._COMPACT_RECENT_COLUMNS if compact else "*"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT {select_cols} FROM flow_image_jobs{where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (*params, bounded, page_offset),
            ).fetchall()
        return [self._decode_references(self._dict(row)) for row in rows]

    def count(
        self,
        *,
        owner_id: str | None = None,
        media_type: str | None = None,
        status: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
    ) -> int:
        conditions = []
        params: list[object] = []
        if owner_id is not None:
            conditions.append("owner_id=?")
            params.append(str(owner_id))
        if media_type in {"image", "video"}:
            conditions.append("media_type=?")
            params.append(media_type)
        status_clause, status_params = _status_filter_clause(status)
        if status_clause:
            conditions.append(status_clause)
            params.extend(status_params)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(model, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 5)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM flow_image_jobs{where}",
                params,
            ).fetchone()
        return int(row[0] or 0) if row else 0

    def status_counts(
        self,
        *,
        owner_id: str | None = None,
        media_type: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
    ) -> dict[str, int]:
        conditions = []
        params: list[object] = []
        if owner_id is not None:
            conditions.append("owner_id=?")
            params.append(str(owner_id))
        if media_type in {"image", "video"}:
            conditions.append("media_type=?")
            params.append(media_type)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(model, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 5)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        counts = {
            "total": 0,
            "queued": 0,
            "submitting": 0,
            "processing": 0,
            "downloading": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "active": 0,
        }
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT status, COUNT(*) AS cnt FROM flow_image_jobs{where} GROUP BY status",
                params,
            ).fetchall()
        for row in rows:
            status = str(row["status"] or "").strip().lower()
            cnt = int(row["cnt"] or 0)
            counts["total"] += cnt
            if status in counts:
                counts[status] += cnt
        counts["active"] = (
            counts["queued"] + counts["submitting"] + counts["processing"] + counts["downloading"]
        )
        return counts

    def owner_summaries(self, media_type: str | None = None) -> list[dict]:
        conditions = ["owner_id IS NOT NULL", "owner_id<>''"]
        params: list[object] = []
        if media_type in {"image", "video"}:
            conditions.append("media_type=?")
            params.append(media_type)
        where = " WHERE " + " AND ".join(conditions)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT owner_id, COUNT(*) AS job_count, MAX(owner_email) AS owner_email "
                f"FROM flow_image_jobs{where} "
                "GROUP BY owner_id ORDER BY job_count DESC, owner_id ASC",
                params,
            ).fetchall()
        return [
            {
                "owner_id": str(row["owner_id"]),
                "count": int(row["job_count"] or 0),
                "owner_email": str(row["owner_email"] or "").strip().lower(),
            }
            for row in rows
        ]

    def pending_billing(self, *, owner_id: str | None = None, media_type: str = "image", limit: int = 200):
        bounded = min(max(int(limit or 200), 1), 500)
        conditions = ["billing_reservation_id != ''", "billing_status='reserved'", "media_type=?"]
        params: list[object] = [media_type]
        if owner_id:
            conditions.append("owner_id=?")
            params.append(str(owner_id))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE " + " AND ".join(conditions)
                + " ORDER BY created_at DESC LIMIT ?",
                (*params, bounded),
            ).fetchall()
        return [self._decode_references(self._dict(row)) for row in rows]

    def active_count(self, account: str):
        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
        with self._connect() as connection:
            count = connection.execute(
                f"SELECT COUNT(*) FROM flow_image_jobs WHERE account=? AND status IN ({placeholders})",
                (str(account), *self.ACTIVE_STATUSES),
            ).fetchone()[0]
        return int(count or 0)

    def active_counts_by_account(self) -> dict[str, int]:
        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT account, COUNT(*) AS active_count FROM flow_image_jobs "
                f"WHERE status IN ({placeholders}) GROUP BY account",
                self.ACTIVE_STATUSES,
            ).fetchall()
        return {
            str(row["account"]): int(row["active_count"] or 0)
            for row in rows
            if str(row["account"] or "").strip()
        }

    def pending_task_count(self):
        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
        with self._connect() as connection:
            count = connection.execute(
                f"SELECT COUNT(*) FROM flow_image_jobs WHERE status IN ({placeholders})",
                self.ACTIVE_STATUSES,
            ).fetchone()[0]
        return int(count or 0)

    def pending_batch_ids(self):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT batch_id FROM flow_image_jobs WHERE status='queued' "
                "GROUP BY batch_id ORDER BY MIN(created_at)"
            ).fetchall()
        return [str(row[0]) for row in rows]

    @staticmethod
    def can_resume_poll_only(row: dict | None) -> bool:
        if not row or str(row.get("media_type") or "image") != "video":
            return False
        if str(row.get("status") or "").strip().lower() != "failed":
            return False
        if not str(row.get("project_id") or "").strip():
            return False
        failure_code = str(row.get("failure_code") or "").strip().upper()
        if failure_code in {
            "FLOW_GENERATION_REFUSED",
            "FLOW_GENERATION_BLOCKED",
            "FLOW_PROFILE_DISABLED",
        }:
            return False
        submission_state = str(row.get("submission_state") or "").strip().lower()
        if submission_state == "polling":
            return True
        error_text = str(row.get("error") or "")
        pre_submit_markers = (
            "ảnh tham chiếu",
            "cấu hình video",
            "chưa đăng nhập",
            "nút tạo dự án",
        )
        if any(marker in error_text for marker in pre_submit_markers):
            return False
        post_submit_markers = (
            "1080p",
            "sau 10 phút",
            "sau 15 phút",
            "Gateway đã khởi động lại",
            "Target page, context or browser has been closed",
            "Không thể đọc kết quả Google Flow",
        )
        return any(marker in error_text for marker in post_submit_markers)

    def queued_for_account(self, account: str, limit: int | None = 5):
        with self._connect() as connection:
            if limit is None:
                rows = connection.execute(
                    "SELECT * FROM flow_image_jobs WHERE account=? AND status='queued' "
                    "ORDER BY created_at, id",
                    (str(account),),
                ).fetchall()
            else:
                bounded = max(1, int(limit or 5))
                rows = connection.execute(
                    "SELECT * FROM flow_image_jobs WHERE account=? AND status='queued' "
                    "ORDER BY created_at, id LIMIT ?",
                    (str(account), bounded),
                ).fetchall()
        return [self._decode_references(self._dict(row)) for row in rows]

    def polling_for_account(
        self,
        account: str,
        limit: int = 5,
        *,
        exclude_ids: set[str] | None = None,
    ):
        bounded = min(max(int(limit or 5), 1), 5)
        excluded = {str(item) for item in (exclude_ids or set()) if item}
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE account=? AND media_type='video' "
                "AND status='processing' AND submission_state='polling' AND project_id != '' "
                "ORDER BY created_at, id",
                (str(account),),
            ).fetchall()
        results = []
        for row in rows:
            decoded = self._decode_references(self._dict(row))
            if not decoded or decoded["id"] in excluded:
                continue
            results.append(decoded)
            if len(results) >= bounded:
                break
        return results

    def has_pending_for_account(
        self,
        account: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> bool:
        return bool(
            self.queued_for_account(account, limit=1)
            or self.polling_for_account(account, limit=1, exclude_ids=exclude_ids)
        )

    def pending_accounts(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT account FROM flow_image_jobs "
                "WHERE account != '' AND ("
                "status='queued' OR "
                "(media_type='video' AND status='processing' AND submission_state='polling' AND project_id != '')"
                ") ORDER BY account"
            ).fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").strip()]

    def resume_poll_only(self, task_id: str) -> dict | None:
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM flow_image_jobs WHERE id=?",
                (str(task_id),),
            ).fetchone()
            decoded = self._decode_references(self._dict(row))
            if not self.can_resume_poll_only(decoded):
                return None
            connection.execute(
                "UPDATE flow_image_jobs SET status='processing', submission_state='polling', "
                "error='Gateway đang mở lại dự án Flow để poll tiếp; không gửi lại prompt.', "
                "failure_code='', finished_at=NULL, updated_at=? WHERE id=?",
                (now, str(task_id)),
            )
        return self.get(str(task_id))

    def active_for_account(self, account: str):
        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM flow_image_jobs WHERE account=? AND status IN ({placeholders}) "
                "ORDER BY created_at, id",
                (str(account), *self.ACTIVE_STATUSES),
            ).fetchall()
        return [self._decode_references(self._dict(row)) for row in rows]

    def recover_after_restart(self):
        """Resume confirmed submitted video jobs in poll-only mode; never resend uncertain submits."""
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            polling_cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='processing', submission_state='polling', "
                "error='Gateway đã khởi động lại; đang tự động mở lại dự án Flow để poll tiếp (không gửi lại prompt).', "
                "finished_at=NULL, updated_at=? "
                "WHERE media_type='video' AND status IN ('processing','downloading') AND project_id != ''",
                (now,),
            )
            failed_cursor = connection.execute(
                "UPDATE flow_image_jobs SET status='failed', "
                "error='Gateway đã khởi động lại trong lúc Flow xử lý hoặc tải 1080p; hãy kiểm tra dự án Flow trước khi gửi lại.', "
                "finished_at=?, updated_at=? "
                "WHERE status='submitting' "
                "OR (status IN ('processing','downloading') AND (media_type != 'video' OR project_id = ''))",
                (now, now),
            )
            queued = connection.execute(
                "SELECT COUNT(*) FROM flow_image_jobs WHERE status='queued'"
            ).fetchone()[0]
        return {
            "queued": int(queued or 0),
            "polling": int(polling_cursor.rowcount or 0),
            "failed": int(failed_cursor.rowcount or 0),
        }
