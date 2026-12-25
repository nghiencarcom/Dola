import ast
import os
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

import browser_pool
from flow_batch import FlowBatchStore
from muse_batch import MuseBatchStore


class GatewayLoadOptimizationTests(unittest.TestCase):
    def test_list_account_names_caches_and_invalidates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            accounts_dir = root / "accounts"
            accounts_dir.mkdir()
            (accounts_dir / "alpha").mkdir()
            (accounts_dir / ".hidden").mkdir()
            pool = browser_pool.BrowserPool(
                accounts_dir=str(accounts_dir),
                db_path=str(root / "pool.db"),
                max_concurrency=1,
            )
            try:
                with mock.patch("browser_pool.os.scandir", wraps=os.scandir) as scandir_spy:
                    first = pool.list_account_names()
                    second = pool.list_account_names()
                    self.assertEqual(first, ["alpha"])
                    self.assertEqual(second, ["alpha"])
                    self.assertEqual(scandir_spy.call_count, 1)

                    # Manual invalidation forces a rescan even within TTL.
                    pool.invalidate_account_names_cache()
                    self.assertEqual(pool.list_account_names(), ["alpha"])
                    self.assertEqual(scandir_spy.call_count, 2)

                # Adding a directory updates mtime and refreshes the cache automatically.
                new_dir = accounts_dir / "beta"
                new_dir.mkdir()
                stat_before = os.stat(accounts_dir)
                # Ensure distinct mtime_ns on filesystems with coarse timestamp resolution.
                os.utime(accounts_dir, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000))
                self.assertEqual(pool.list_account_names(), ["alpha", "beta"])
            finally:
                pool._conn.close()

    def test_muse_recent_compact_truncates_prompt_and_omits_submitted_prompt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = MuseBatchStore(str(Path(tmpdir) / "tasks.db"))
            try:
                long_prompt = "A" * 500
                long_submitted = "B" * 800
                task_id = "muse_" + "1" * 32
                store.create_many(
                    [
                        {
                            "id": task_id,
                            "batch_id": "b" * 32,
                            "account": "acc-1",
                            "account_email": "one@example.com",
                            "media_type": "video",
                            "prompt": long_prompt,
                            "duration": 10,
                            "ratio": "9:16",
                            "reference_images": ["https://example.com/ref.png"],
                            "reference_image_names": ["ref.png"],
                            "reference_image_mode": "reference",
                        }
                    ]
                )
                store.claim_for_account(task_id, "acc-1")
                store.mark_submission_sending(
                    task_id, long_submitted, "https://www.muse.ai/thread/abc"
                )

                full_row = store.recent(10, compact=False)[0]
                compact_row = store.recent(10, compact=True)[0]

                self.assertEqual(len(full_row["prompt"]), 500)
                self.assertEqual(len(full_row["submitted_prompt"]), 800)
                self.assertEqual(len(compact_row["prompt"]), 260)
                self.assertGreater(len(compact_row["prompt"]), 240)
                self.assertEqual(compact_row["submitted_prompt"], "")
                self.assertEqual(compact_row["reference_images"], ["https://example.com/ref.png"])
                self.assertEqual(compact_row["conversation_url"], "https://www.muse.ai/thread/abc")
                self.assertEqual(compact_row["status"], "submitting")
            finally:
                store._conn.close()

    def test_flow_store_reuses_connection_without_resource_warning_and_compact_recent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                store = FlowBatchStore(Path(tmpdir) / "tasks.db")
                conn_obj = store._conn
                try:
                    task_id = "f" * 32
                    long_prompt = "C" * 600
                    store.create_many(
                        [
                            {
                                "id": task_id,
                                "batch_id": "b" * 32,
                                "account": "acc-1",
                                "account_email": "one@example.com",
                                "owner_id": "owner-1",
                                "prompt": long_prompt,
                                "model": "flow-omni-1.2-flash",
                                "media_type": "video",
                                "ratio": "16:9",
                                "project_id": "proj-1",
                                "reference_images": ["https://example.com/1.png"],
                            }
                        ]
                    )
                    store.update(
                        task_id,
                        status="failed",
                        submission_state="polling",
                        poll_before_sources=["https://example.com/old.mp4"],
                        poll_before_video_cards=[["card-1", 0]],
                    )
                    self.assertIs(store._conn, conn_obj)
                    self.assertEqual(store.count(media_type="video"), 1)
                    self.assertEqual(store.pending_task_count(), 0)

                    full_row = store.recent(10, media_type="video", compact=False)[0]
                    compact_row = store.recent(10, media_type="video", compact=True)[0]

                    self.assertEqual(len(full_row["prompt"]), 600)
                    self.assertEqual(len(compact_row["prompt"]), 260)
                    self.assertEqual(compact_row["poll_before_sources"], [])
                    self.assertEqual(compact_row["poll_before_video_cards"], [])
                    self.assertEqual(compact_row["reference_images"], ["https://example.com/1.png"])
                    self.assertTrue(FlowBatchStore.can_resume_poll_only(compact_row))
                finally:
                    store.close()
                resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
                self.assertEqual(resource_warnings, [])

    def test_run_muse_batch_show_muse_window_respects_headless_flag(self):
        server_path = Path(__file__).resolve().parent.parent / "server.py"
        source = server_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        run_muse_batch = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_muse_batch"
        )
        assignments = [
            ast.unparse(node.value)
            for node in ast.walk(run_muse_batch)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "show_muse_window" for t in node.targets)
        ]
        self.assertGreaterEqual(len(assignments), 3)
        for expr in assignments:
            self.assertIn("config.MUSE_VIDEO_HEADLESS", expr)
            self.assertIn("not config.MUSE_VIDEO_HEADLESS", expr)
            for headless, media_type, expected in (
                (True, "video", False),
                (True, "image", False),
                (False, "video", True),
                (False, "image", False),
            ):
                fake_config = mock.Mock(MUSE_VIDEO_HEADLESS=headless)
                result = eval(
                    expr,
                    {"config": fake_config},
                    {"rows": [{"media_type": media_type}]},
                )
                self.assertEqual(result, expected, f"expr={expr} headless={headless} media_type={media_type}")


if __name__ == "__main__":
    unittest.main()
