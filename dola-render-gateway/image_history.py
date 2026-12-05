"""Read-only pagination of Muse and Flow image history."""
import argparse
import json
import sqlite3
from pathlib import Path


def read_image_history(database_path, owner_id, limit=40, offset=0, include_owners=False):
    page_limit = min(max(int(limit), 1), 200)
    page_offset = max(int(offset), 0)
    owner = str(owner_id or "").strip() or None
    where = " AND COALESCE(owner_id, '')=''" if owner == "unassigned" else " AND owner_id=?" if owner is not None else ""
    params = (owner,) if owner is not None and owner != "unassigned" else ()
    combined = (
        "SELECT 'muse' AS source, id, created_at FROM muse_batch_tasks WHERE media_type='image'" + where + " "
        "UNION ALL SELECT 'flow' AS source, id, created_at FROM flow_image_jobs WHERE media_type='image'"
        + where
    )
    database = Path(database_path).expanduser().resolve()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        total = int(connection.execute("SELECT COUNT(*) FROM (" + combined + ")", params + params).fetchone()[0])
        muse_total = int(connection.execute("SELECT COUNT(*) FROM muse_batch_tasks WHERE media_type='image'" + where, params).fetchone()[0])
        muse_latest = connection.execute("SELECT id FROM muse_batch_tasks WHERE media_type='image'" + where + " ORDER BY created_at DESC, rowid DESC LIMIT 1", params).fetchone()
        flow_latest = connection.execute(
            "SELECT id FROM flow_image_jobs WHERE media_type='image'"
            + where
            + " ORDER BY created_at DESC LIMIT 1",
            params,
        ).fetchone()
        rows = connection.execute(
            "SELECT source, id, created_at FROM (" + combined + ") "
            "ORDER BY created_at DESC, source DESC, id DESC LIMIT ? OFFSET ?",
            (*params, *params, page_limit, page_offset),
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
    return {"scope_version": 2, "owners": owners, "items": items, "total": total, "limit": page_limit, "offset": page_offset,
            "muse_total": muse_total, "muse_latest_id": muse_latest[0] if muse_latest else None,
            "flow_latest_id": flow_latest[0] if flow_latest else None}


if __name__ == "__main__":
    import config
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner-id", default="")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(read_image_history(config.DB_PATH, args.owner_id, args.limit, args.offset), ensure_ascii=False))
