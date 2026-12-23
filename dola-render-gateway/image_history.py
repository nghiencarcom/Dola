"""Read-only pagination of Muse and Flow image history."""
import argparse
import json
import sqlite3
from pathlib import Path


_ACTIVE_STATUSES = ("queued", "submitting", "processing", "downloading")
_ALLOWED_PROVIDERS = {"all", "muse", "flow"}
_ALLOWED_STATUSES = {"all", "active", "completed", "failed", "cancelled"}


def read_image_history(
    database_path,
    owner_id,
    limit=40,
    offset=0,
    include_owners=False,
    *,
    provider="all",
    status="all",
    search="",
):
    page_limit = min(max(int(limit), 1), 200)
    page_offset = max(int(offset), 0)
    owner = str(owner_id or "").strip() or None
    normalized_provider = str(provider or "all").strip().lower()
    if normalized_provider not in _ALLOWED_PROVIDERS:
        normalized_provider = "all"
    normalized_status = str(status or "all").strip().lower()
    if normalized_status not in _ALLOWED_STATUSES:
        normalized_status = "all"
    normalized_search = str(search or "").strip()[:200]
    like_pattern = f"%{normalized_search}%"

    owner_where = (
        " AND COALESCE(owner_id, '')=''"
        if owner == "unassigned"
        else " AND owner_id=?"
        if owner is not None
        else ""
    )
    owner_params = (owner,) if owner is not None and owner != "unassigned" else ()

    muse_base_where = owner_where
    muse_base_params = list(owner_params)
    flow_base_where = owner_where
    flow_base_params = list(owner_params)
    if normalized_search:
        muse_base_where += (
            " AND (LOWER(COALESCE(id, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(account, '')) LIKE LOWER(?))"
        )
        muse_base_params.extend([like_pattern] * 4)
        flow_base_where += (
            " AND (LOWER(COALESCE(id, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(account, '')) LIKE LOWER(?)"
            " OR LOWER(COALESCE(model, '')) LIKE LOWER(?))"
        )
        flow_base_params.extend([like_pattern] * 5)

    active_placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
    status_where = ""
    status_params: list[str] = []
    if normalized_status == "active":
        status_where = f" AND status IN ({active_placeholders})"
        status_params = list(_ACTIVE_STATUSES)
    elif normalized_status in {"completed", "failed", "cancelled"}:
        status_where = " AND status=?"
        status_params = [normalized_status]

    include_muse = normalized_provider in {"all", "muse"}
    include_flow = normalized_provider in {"all", "flow"}

    union_parts = []
    union_params = []
    base_status_parts = []
    base_status_params = []
    if include_muse:
        union_parts.append(
            "SELECT 'muse' AS source, id, created_at FROM muse_batch_tasks WHERE media_type='image'"
            + muse_base_where
            + status_where
        )
        union_params.extend(muse_base_params + status_params)
        base_status_parts.append(
            "SELECT status FROM muse_batch_tasks WHERE media_type='image'" + muse_base_where
        )
        base_status_params.extend(muse_base_params)
    if include_flow:
        union_parts.append(
            "SELECT 'flow' AS source, id, created_at FROM flow_image_jobs WHERE media_type='image'"
            + flow_base_where
            + status_where
        )
        union_params.extend(flow_base_params + status_params)
        base_status_parts.append(
            "SELECT status FROM flow_image_jobs WHERE media_type='image'" + flow_base_where
        )
        base_status_params.extend(flow_base_params)

    combined = " UNION ALL ".join(union_parts)
    base_status_union = " UNION ALL ".join(base_status_parts)

    database = Path(database_path).expanduser().resolve()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        total = int(connection.execute("SELECT COUNT(*) FROM (" + combined + ")", union_params).fetchone()[0])
        status_counts = {"total": 0, "active": 0, "completed": 0, "failed": 0, "cancelled": 0}
        for srow in connection.execute(
            "SELECT status, COUNT(*) AS cnt FROM (" + base_status_union + ") GROUP BY status",
            base_status_params,
        ).fetchall():
            st = str(srow["status"] or "").strip().lower()
            cnt = int(srow["cnt"] or 0)
            status_counts["total"] += cnt
            if st in _ACTIVE_STATUSES:
                status_counts["active"] += cnt
            elif st in status_counts:
                status_counts[st] += cnt
        active_total = status_counts["active"]

        muse_total = int(
            connection.execute(
                "SELECT COUNT(*) FROM muse_batch_tasks WHERE media_type='image'" + owner_where,
                owner_params,
            ).fetchone()[0]
        )
        muse_latest = connection.execute(
            "SELECT id FROM muse_batch_tasks WHERE media_type='image'"
            + owner_where
            + " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            owner_params,
        ).fetchone()
        flow_latest = connection.execute(
            "SELECT id FROM flow_image_jobs WHERE media_type='image'"
            + owner_where
            + " ORDER BY created_at DESC LIMIT 1",
            owner_params,
        ).fetchone()
        rows = connection.execute(
            "SELECT source, id, created_at FROM (" + combined + ") "
            "ORDER BY created_at DESC, source DESC, id DESC LIMIT ? OFFSET ?",
            (*union_params, page_limit, page_offset),
        ).fetchall()
        owners = []
        if include_owners:
            owners = [dict(row) for row in connection.execute(
                "SELECT COALESCE(owner_id, '') AS owner_id, COUNT(*) AS count FROM ("
                "SELECT owner_id FROM muse_batch_tasks WHERE media_type='image' "
                "UNION ALL SELECT owner_id FROM flow_image_jobs WHERE media_type='image') GROUP BY COALESCE(owner_id, '')"
            ).fetchall()]
        items = []
        for row in rows:
            if row["source"] == "muse":
                data = dict(connection.execute("SELECT * FROM muse_batch_tasks WHERE id=?", (row["id"],)).fetchone())
                try:
                    references = json.loads(data.get("reference_images") or "[]")
                except (TypeError, json.JSONDecodeError):
                    references = []
                job = {key: data.get(key) for key in (
                    "id", "batch_id", "status", "media_type", "prompt", "account_email", "duration", "conversation_url",
                    "result_url", "error", "failure_code", "created_at", "started_at", "finished_at", "owner_id",
                )}
                job.update({
                    "ratio": data.get("ratio") or "9:16",
                    "reference_image_mode": data.get("reference_image_mode") or "none",
                    "reference_count": len(references) if isinstance(references, list) else 0,
                })
            else:
                data = dict(connection.execute("SELECT * FROM flow_image_jobs WHERE id=?", (row["id"],)).fetchone())
                project_id = str(data.get("project_id") or "")
                job = {key: data.get(key) for key in (
                    "id", "batch_id", "status", "prompt", "model", "created_at", "started_at", "finished_at", "owner_id",
                )}
                job.update({
                    "ratio": data.get("ratio") or "16:9",
                    "account_email": data.get("account_email") or data.get("account"),
                    "project_id": project_id,
                    "project_url": f"https://flow.google.com/project/{project_id}" if project_id else "https://flow.google.com/",
                    "result_url": data.get("result_url") or "",
                    "error": data.get("error") or "",
                })
            items.append({"source": row["source"], "job": job})
    return {
        "scope_version": 2,
        "owners": owners,
        "items": items,
        "total": total,
        "active_total": active_total,
        "status_counts": status_counts,
        "limit": page_limit,
        "offset": page_offset,
        "muse_total": muse_total,
        "muse_latest_id": muse_latest[0] if muse_latest else None,
        "flow_latest_id": flow_latest[0] if flow_latest else None,
    }


if __name__ == "__main__":
    import config
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner-id", default="")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(read_image_history(config.DB_PATH, args.owner_id, args.limit, args.offset), ensure_ascii=False))
