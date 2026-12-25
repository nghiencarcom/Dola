import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from flow_batch import FlowBatchStore
from muse_batch import MuseBatchStore


class RenderQueueSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "tasks.db"
        self.muse_store = MuseBatchStore(self.db_path)
        self.addCleanup(self.muse_store._conn.close)
        self.flow_store = FlowBatchStore(self.db_path)
        self.addCleanup(self.flow_store.close)
        self.now = time.time()

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("muse_match_1", "batch_a", "acc_alpha", "alpha@example.com", "owner_1", "video", "Golden dragon flying over Hanoi", "completed", self.now - 10),
            )
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("muse_match_2", "batch_a", "acc_beta", "beta@example.com", "owner_1", "video", "Neon cyberpunk alley", "failed", self.now - 5),
            )
            conn.execute(
                "INSERT INTO muse_batch_tasks (id,batch_id,account,account_email,owner_id,media_type,prompt,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("muse_other_owner", "batch_b", "acc_gamma", "gamma@example.com", "owner_2", "video", "Golden dragon in space", "completed", self.now - 1),
            )
            conn.execute(
                "INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,media_type,project_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("flow_match_1", "fb_1", "facc_1", "flow1@example.com", "owner_1", "Sunset ocean wave", "veo-3.1-fast", "video", "proj_1", "completed", self.now - 8, self.now - 8),
            )
            conn.execute(
                "INSERT INTO flow_image_jobs (id,batch_id,account,account_email,owner_id,prompt,model,media_type,project_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("flow_other_1", "fb_1", "facc_2", "flow2@example.com", "owner_1", "Mountain peak snow", "veo-2", "video", "proj_2", "processing", self.now - 2, self.now - 2),
            )

    def test_muse_store_search_recent_count_status_counts(self):
        rows = self.muse_store.recent(owner_id="owner_1", media_type="video", search="golden", compact=True)
        self.assertEqual([r["id"] for r in rows], ["muse_match_1"])
        self.assertEqual(self.muse_store.count(owner_id="owner_1", media_type="video", search="golden"), 1)
        counts = self.muse_store.status_counts(owner_id="owner_1", media_type="video", search="golden")
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["completed"], 1)

        # Match by account email
        email_rows = self.muse_store.recent(owner_id="owner_1", media_type="video", search="beta@example.com")
        self.assertEqual([r["id"] for r in email_rows], ["muse_match_2"])
        self.assertEqual(self.muse_store.count(owner_id="owner_1", media_type="video", status="failed", search="beta"), 1)

    def test_flow_store_search_recent_count_status_counts(self):
        rows = self.flow_store.recent(owner_id="owner_1", media_type="video", search="veo-3.1", compact=True)
        self.assertEqual([r["id"] for r in rows], ["flow_match_1"])
        self.assertEqual(self.flow_store.count(owner_id="owner_1", media_type="video", search="veo-3.1"), 1)
        counts = self.flow_store.status_counts(owner_id="owner_1", media_type="video", search="veo-3.1")
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["completed"], 1)

        # Match by prompt
        prompt_rows = self.flow_store.recent(owner_id="owner_1", media_type="video", search="mountain")
        self.assertEqual([r["id"] for r in prompt_rows], ["flow_other_1"])
        self.assertEqual(self.flow_store.status_counts(owner_id="owner_1", media_type="video", search="mountain")["processing"], 1)

    async def test_server_endpoints_forward_search(self):
        with patch.object(server, "muse_batch_store", self.muse_store), \
             patch.object(server, "flow_batch_store", self.flow_store), \
             patch.object(server, "_admin_auth"), \
             patch.object(server, "_signed_studio_owner", return_value="owner_1"):
            muse_res = await server.admin_muse_jobs(
                limit=50,
                offset=0,
                media_type="video",
                search="dragon",
                compact=True,
                x_admin_key="test",
            )
            self.assertEqual(muse_res["total"], 2)
            self.assertEqual(len(muse_res["jobs"]), 2)
            self.assertEqual(muse_res["status_counts"]["completed"], 2)

            muse_batch_res = await server.admin_muse_jobs(
                limit=50,
                offset=0,
                batch_id="batch_a",
                media_type="video",
                search="cyberpunk",
                compact=True,
                x_admin_key="test",
            )
            self.assertEqual(muse_batch_res["total"], 1)
            self.assertEqual([j["id"] for j in muse_batch_res["jobs"]], ["muse_match_2"])

            flow_res = await server.admin_flow_video_jobs(
                limit=50,
                offset=0,
                compact=True,
                search="sunset",
                x_admin_key="test",
                x_dola_owner="owner_1",
                x_dola_internal_signature="sig",
            )
            self.assertEqual(flow_res["total"], 1)
            self.assertEqual([j["id"] for j in flow_res["jobs"]], ["flow_match_1"])
            self.assertEqual(flow_res["status_counts"]["completed"], 1)


if __name__ == "__main__":
    unittest.main()
