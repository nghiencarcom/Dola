import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from flow_batch import FlowBatchStore
from muse_batch import MuseBatchStore
import server


class ImageBulkCancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_cancelled_respects_owner_and_status_for_both_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "history.db")
            muse = MuseBatchStore(db)
            flow = FlowBatchStore(db)
            try:
                with sqlite3.connect(db) as connection:
                    for job_id, owner, status in (("own", "a", "cancelled"), ("other", "b", "cancelled"), ("running", "a", "processing")):
                        connection.execute("INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)", (job_id, "batch", "profile", "profile@example.com", owner, "image", "prompt", status, 1))
                        connection.execute("INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,project_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (job_id, "batch", "profile", "profile@example.com", owner, "prompt", "model", "", status, 1, 1))
                ids = ["own", "other", "running"]
                self.assertEqual([row["id"] for row in muse.delete_cancelled_images(ids, "a")], ["own"])
                self.assertEqual(flow.delete_cancelled(ids, "a"), ["own"])
                self.assertIsNotNone(muse.get("other"))
                self.assertIsNotNone(flow.get("running"))
                self.assertEqual([row["id"] for row in muse.delete_cancelled_images(ids)], ["other"])
                self.assertEqual(flow.delete_cancelled(ids), ["other"])
            finally:
                muse._conn.close()

    async def test_flow_cancellation_is_atomic_and_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "flow.db")
            store = FlowBatchStore(db)
            with sqlite3.connect(db) as connection:
                connection.execute("INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,project_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                   ("one", "batch", "profile", "profile@example.com", "owner", "prompt", "model", "", "processing", 1, 1))
            self.assertTrue(store.cancel_active("one"))
            self.assertFalse(store.cancel_active("one"))
            self.assertEqual(store.update("one", status="completed", result_url="https://example.com/image.png")["status"], "cancelled")

    async def test_only_image_jobs_are_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            flow = FlowBatchStore(str(Path(directory) / "flow.db"))
            jobs = {"img": {"media_type": "image"}, "vid": {"media_type": "video"}}
            class Muse:
                def get(self, key):
                    return jobs.get(key)
            cancel = AsyncMock(return_value={"status": "cancelled"})
            with patch.object(server, "muse_batch_store", Muse()), patch.object(server, "flow_batch_store", flow), patch.object(server, "_admin_auth"), patch.object(server, "admin_muse_cancel_job", cancel):
                result = await server.admin_images_cancel(server.ImageBulkCancelRequest(muse_ids=["img", "vid"], flow_ids=[]), x_admin_key="test")
            self.assertEqual(result["cancelled_muse"], ["img"])
            self.assertEqual(result["skipped"], 1)
            cancel.assert_awaited_once()
