import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import server
from flow_batch import FlowBatchStore
from image_history import read_image_history
from muse_batch import MuseBatchStore


class ImageHistoryPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_hundred_items_per_page(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "history.db")
            muse = MuseBatchStore(database)
            FlowBatchStore(database)
            try:
                with sqlite3.connect(database) as conn:
                    conn.executemany(
                        "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,media_type,prompt,created_at,owner_id) VALUES (?,?,?,?,?,?,?,?)",
                        [(f"m-{i}", "batch", "profile", "a@example.com", "image", "prompt", i, "owner-a") for i in range(205)],
                    )
                first = read_image_history(database, "owner-a", 200, 0)
                second = read_image_history(database, "owner-a", 200, 200)
                self.assertEqual(first["total"], 205)
                self.assertEqual(first["limit"], 200)
                self.assertEqual(len(first["items"]), 200)
                self.assertEqual(len(second["items"]), 5)
                self.assertFalse({item["job"]["id"] for item in first["items"]} & {item["job"]["id"] for item in second["items"]})
            finally:
                muse._conn.close()

    async def test_pages_combined_history_and_scopes_flow_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "history.db")
            muse = MuseBatchStore(database)
            flow = FlowBatchStore(database)
            with sqlite3.connect(database) as conn:
                for job_id, media_type, created_at, owner in (("m-old", "image", 10, "owner-a"), ("m-new", "image", 30, "owner-a"), ("m-other", "image", 35, "owner-b"), ("video", "video", 50, "owner-a")):
                    conn.execute(
                        "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,media_type,prompt,created_at,owner_id) VALUES (?,?,?,?,?,?,?,?)",
                        (job_id, "batch", "profile", "a@example.com", media_type, "prompt", created_at, owner),
                    )
                for job_id, owner, created_at in (("f-own", "owner-a", 20), ("f-other", "owner-b", 40)):
                    conn.execute(
                        "INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,project_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (job_id, "batch", "profile", "a@example.com", owner, "prompt", "model", "project", created_at, created_at),
                    )
            try:
                with patch.object(server, "muse_batch_store", muse), patch.object(server, "flow_batch_store", flow), patch.object(server, "_admin_auth"), patch.object(server, "_signed_studio_owner", return_value="owner-a"):
                    args = {"limit": 2, "x_admin_key": None, "x_dola_owner": "signed-owner", "x_dola_internal_signature": "signature"}
                    first = await server.admin_image_history(offset=0, **args)
                    second = await server.admin_image_history(offset=2, **args)
                    ignored_filter = await server.admin_image_history(offset=0, owner_filter="owner-b", **args)
                self.assertEqual(first["total"], 3)
                self.assertEqual(ignored_filter["total"], 3)
                self.assertEqual([(item["source"], item["job"]["id"]) for item in first["items"]], [("muse", "m-new"), ("flow", "f-own")])
                self.assertEqual(first["items"][1]["job"]["owner_id"], "owner-a")
                self.assertEqual([item["job"]["id"] for item in second["items"]], ["m-old"])
                all_jobs = read_image_history(database, None, 200, 0, True)
                self.assertEqual(all_jobs["total"], 5)
                self.assertEqual({row["owner_id"]: row["count"] for row in all_jobs["owners"]}, {"owner-a": 3, "owner-b": 2})
                other_jobs = read_image_history(database, "owner-b", 200, 0)
                self.assertEqual({item["job"]["id"] for item in other_jobs["items"]}, {"m-other", "f-other"})
            finally:
                muse._conn.close()

    async def test_rejects_invalid_owner_signature(self):
        with patch.object(server, "_admin_auth"), patch.object(server, "_signed_studio_owner", return_value=None):
            with self.assertRaises(HTTPException) as error:
                await server.admin_image_history(limit=40, offset=0, x_admin_key=None, x_dola_owner="invalid", x_dola_internal_signature="bad")
        self.assertEqual(error.exception.status_code, 403)
