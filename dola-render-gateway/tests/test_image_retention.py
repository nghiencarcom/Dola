import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from flow_batch import FlowBatchStore
from muse_batch import MuseBatchStore


class ImageRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.db_path = self.root / "tasks.db"
        self.download_dir = self.root / "downloads"
        self.muse_dir = self.download_dir / "muse"
        self.muse_dir.mkdir(parents=True)
        self.muse_store = MuseBatchStore(self.db_path)
        self.addCleanup(self.muse_store._conn.close)
        self.flow_store = FlowBatchStore(self.db_path)
        self.addCleanup(self.flow_store.close)

        self.now = time.time()
        self.old_ts = self.now - (4 * 86400)
        self.recent_ts = self.now - (2 * 86400)

    def _insert_muse(
        self,
        task_id,
        *,
        media_type="image",
        status="completed",
        created_at=None,
        finished_at=None,
        result_url="",
        billing_reservation_id="",
        billing_status="",
    ):
        created = self.old_ts if created_at is None else created_at
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO muse_batch_tasks "
                "(id,batch_id,account,account_email,owner_id,media_type,prompt,status,"
                "result_url,billing_reservation_id,billing_status,created_at,finished_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    "batch_1",
                    "profile_1",
                    "test@example.com",
                    "owner_1",
                    media_type,
                    "prompt",
                    status,
                    result_url,
                    billing_reservation_id,
                    billing_status,
                    created,
                    finished_at,
                ),
            )

    def _insert_flow(
        self,
        task_id,
        *,
        media_type="image",
        status="completed",
        created_at=None,
        finished_at=None,
        result_url="",
        billing_reservation_id="",
        billing_status="",
    ):
        created = self.old_ts if created_at is None else created_at
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO flow_image_jobs "
                "(id,batch_id,account,account_email,owner_id,prompt,model,media_type,"
                "project_id,status,result_url,billing_reservation_id,billing_status,"
                "created_at,finished_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    "batch_1",
                    "profile_1",
                    "test@example.com",
                    "owner_1",
                    "prompt",
                    "imagen",
                    media_type,
                    "proj_1",
                    status,
                    result_url,
                    billing_reservation_id,
                    billing_status,
                    created,
                    finished_at,
                    created,
                ),
            )

    def _create_ref_cache(self, task_id: str) -> Path:
        cache_dir = server._task_reference_cache_directory(task_id)
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "ref.png").write_bytes(b"ref")
        return cache_dir

    async def test_prunes_expired_terminal_images_and_files_only(self):
        muse_completed = "muse_" + "a" * 32
        muse_failed = "muse_" + "b" * 32
        muse_cancelled = "muse_" + "c" * 32
        muse_recent = "muse_" + "d" * 32
        muse_active = "muse_" + "e" * 32
        muse_video = "muse_" + "f" * 32
        muse_unsettled = "muse_" + "1" * 32

        flow_completed = "a" * 32
        flow_failed = "b" * 32
        flow_cancelled = "c" * 32
        flow_recent = "d" * 32
        flow_active = "e" * 32
        flow_video = "f" * 32
        flow_unsettled = "1" * 32

        muse_file = self.muse_dir / f"{muse_completed}.png"
        muse_file.write_bytes(b"muse-img")
        muse_recent_file = self.muse_dir / f"{muse_recent}.png"
        muse_recent_file.write_bytes(b"muse-recent")

        flow_file = self.download_dir / f"flow-image-{flow_completed}.png"
        flow_file.write_bytes(b"flow-img")
        flow_recent_file = self.download_dir / f"flow-image-{flow_recent}.png"
        flow_recent_file.write_bytes(b"flow-recent")

        self._insert_muse(muse_completed, status="completed", finished_at=self.old_ts, result_url=f"/videos/muse/{muse_completed}.png")
        self._insert_muse(muse_failed, status="failed", finished_at=self.old_ts)
        self._insert_muse(muse_cancelled, status="cancelled", finished_at=None, created_at=self.old_ts)
        self._insert_muse(muse_recent, status="completed", finished_at=self.recent_ts, result_url=f"/videos/muse/{muse_recent}.png")
        self._insert_muse(muse_active, status="processing", created_at=self.old_ts)
        self._insert_muse(muse_video, media_type="video", status="completed", finished_at=self.old_ts)
        self._insert_muse(muse_unsettled, status="completed", finished_at=self.old_ts, billing_reservation_id="res_1", billing_status="reserved")

        self._insert_flow(flow_completed, status="completed", finished_at=self.old_ts, result_url=f"/videos/flow-image-{flow_completed}.png")
        self._insert_flow(flow_failed, status="failed", finished_at=self.old_ts)
        self._insert_flow(flow_cancelled, status="cancelled", finished_at=None, created_at=self.old_ts)
        self._insert_flow(flow_recent, status="completed", finished_at=self.recent_ts, result_url=f"/videos/flow-image-{flow_recent}.png")
        self._insert_flow(flow_active, status="queued", created_at=self.old_ts)
        self._insert_flow(flow_video, media_type="video", status="completed", finished_at=self.old_ts)
        self._insert_flow(flow_unsettled, status="completed", finished_at=self.old_ts, billing_reservation_id="res_2", billing_status="reserved")

        with patch.object(server.config, "DB_PATH", str(self.db_path)), \
             patch.object(server.config, "DOWNLOAD_DIR", str(self.download_dir)), \
             patch.object(server, "muse_batch_store", self.muse_store), \
             patch.object(server, "flow_batch_store", self.flow_store):
            expired_cache = self._create_ref_cache(muse_completed)
            recent_cache = self._create_ref_cache(muse_recent)
            flow_expired_cache = self._create_ref_cache(flow_failed)

            result = await server._prune_expired_image_history(
                retention_days=3, now=self.now, batch_size=2
            )

        self.assertFalse(result["disabled"])
        self.assertEqual(result["muse_deleted"], 3)
        self.assertEqual(result["flow_deleted"], 3)
        self.assertEqual(result["files_deleted"], 2)
        self.assertEqual(result["file_errors"], 0)

        self.assertFalse(muse_file.exists())
        self.assertFalse(flow_file.exists())
        self.assertTrue(muse_recent_file.exists())
        self.assertTrue(flow_recent_file.exists())
        self.assertFalse(expired_cache.exists())
        self.assertFalse(flow_expired_cache.exists())
        self.assertTrue(recent_cache.exists())

        with sqlite3.connect(self.db_path) as conn:
            remaining_muse = {row[0] for row in conn.execute("SELECT id FROM muse_batch_tasks").fetchall()}
            remaining_flow = {row[0] for row in conn.execute("SELECT id FROM flow_image_jobs").fetchall()}

        self.assertEqual(remaining_muse, {muse_recent, muse_active, muse_video, muse_unsettled})
        self.assertEqual(remaining_flow, {flow_recent, flow_active, flow_video, flow_unsettled})

    async def test_disabled_when_retention_days_is_zero(self):
        muse_completed = "muse_" + "2" * 32
        self._insert_muse(muse_completed, status="completed", finished_at=self.old_ts)
        with patch.object(server, "muse_batch_store", self.muse_store), \
             patch.object(server, "flow_batch_store", self.flow_store):
            result = await server._prune_expired_image_history(retention_days=0, now=self.now)
        self.assertTrue(result["disabled"])
        self.assertEqual(result["muse_deleted"], 0)
        self.assertEqual(result["flow_deleted"], 0)
        self.assertIsNotNone(self.muse_store.get(muse_completed))

    async def test_bulk_delete_matching_images_filters_and_scope(self):
        muse_a = "muse_" + "3" * 32
        muse_b = "muse_" + "4" * 32
        muse_active = "muse_" + "5" * 32
        muse_unsettled = "muse_" + "6" * 32
        flow_a = "3" * 32
        flow_other_owner = "4" * 32

        muse_a_file = self.muse_dir / f"{muse_a}.png"
        muse_a_file.write_bytes(b"a")
        flow_a_file = self.download_dir / f"flow-image-{flow_a}.png"
        flow_a_file.write_bytes(b"fa")

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,result_url,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (muse_a, "b", "p", "e@x", "owner_1", "image", "cat portrait", "completed", f"/videos/muse/{muse_a}.png", self.now, self.now),
            )
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,result_url,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (muse_b, "b", "p", "e@x", "owner_1", "image", "dog portrait", "failed", "", self.now, self.now),
            )
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,result_url,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (muse_active, "b", "p", "e@x", "owner_1", "image", "cat running", "processing", "", self.now, None),
            )
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,result_url,billing_reservation_id,billing_status,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (muse_unsettled, "b", "p", "e@x", "owner_1", "image", "cat billed", "completed", "", "r1", "reserved", self.now, self.now),
            )
            conn.execute(
                "INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,media_type,project_id,status,result_url,created_at,finished_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (flow_a, "b", "p", "e@x", "owner_1", "cat flow", "imagen", "image", "proj", "completed", f"/videos/flow-image-{flow_a}.png", self.now, self.now, self.now),
            )
            conn.execute(
                "INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,media_type,project_id,status,result_url,created_at,finished_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (flow_other_owner, "b", "p", "e@x", "owner_2", "cat other", "imagen", "image", "proj", "completed", "", self.now, self.now, self.now),
            )

        with patch.object(server.config, "DB_PATH", str(self.db_path)), \
             patch.object(server.config, "DOWNLOAD_DIR", str(self.download_dir)), \
             patch.object(server.config, "IMAGE_RETENTION_BATCH_SIZE", 1), \
             patch.object(server, "muse_batch_store", self.muse_store), \
             patch.object(server, "flow_batch_store", self.flow_store), \
             patch.object(server, "_admin_auth"), \
             patch.object(server, "_signed_studio_owner", return_value="owner_1"):
            res = await server.admin_images_bulk_delete(
                server.ImageHistoryBulkDeleteRequest(
                    provider="all",
                    status="completed",
                    search="cat",
                    admin_scope=False,
                ),
                x_admin_key="test",
                x_dola_owner="owner_1",
                x_dola_internal_signature="sig",
            )

        self.assertEqual(res["muse_deleted"], 1)
        self.assertEqual(res["flow_deleted"], 1)
        self.assertEqual(res["total_deleted"], 2)
        self.assertEqual(res["files_deleted"], 2)
        self.assertFalse(muse_a_file.exists())
        self.assertFalse(flow_a_file.exists())
        self.assertIsNotNone(self.muse_store.get(muse_b))
        self.assertIsNotNone(self.muse_store.get(muse_active))
        self.assertIsNotNone(self.muse_store.get(muse_unsettled))
        self.assertIsNotNone(self.flow_store.get(flow_other_owner))

        # Admin scope deletes remaining terminal jobs across owners
        with patch.object(server.config, "DB_PATH", str(self.db_path)), \
             patch.object(server.config, "DOWNLOAD_DIR", str(self.download_dir)), \
             patch.object(server.config, "IMAGE_RETENTION_BATCH_SIZE", 1), \
             patch.object(server, "muse_batch_store", self.muse_store), \
             patch.object(server, "flow_batch_store", self.flow_store), \
             patch.object(server, "_admin_auth"), \
             patch.object(server, "_signed_studio_owner", return_value="owner_1"):
            res2 = await server.admin_images_bulk_delete(
                server.ImageHistoryBulkDeleteRequest(
                    provider="all",
                    status="all",
                    search="",
                    admin_scope=True,
                ),
                x_admin_key="test",
                x_dola_owner="owner_1",
                x_dola_internal_signature="sig",
            )

        self.assertEqual(res2["muse_deleted"], 1)
        self.assertEqual(res2["flow_deleted"], 1)
        self.assertIsNotNone(self.muse_store.get(muse_active))
        self.assertIsNotNone(self.muse_store.get(muse_unsettled))


if __name__ == "__main__":
    unittest.main()
