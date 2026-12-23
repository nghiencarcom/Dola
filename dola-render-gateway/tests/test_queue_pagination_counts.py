import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flow_batch import FlowBatchStore
from image_history import read_image_history
from muse_batch import MuseBatchStore


_VN_TZ = timezone(timedelta(hours=7))


class QueuePaginationAndCountsTests(unittest.TestCase):
    def test_flow_store_recent_offset_count_and_status_counts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = FlowBatchStore(Path(tmpdir) / "tasks.db")
            rows = [
                {
                    "id": f"{i:032x}",
                    "batch_id": "b" * 32,
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "prompt": f"video {i}",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "ratio": "16:9",
                    "project_id": "proj-1",
                }
                for i in range(1, 6)
            ]
            store.create_many(rows)
            store.update(f"{1:032x}", status="completed")
            store.update(f"{2:032x}", status="failed")
            store.update(f"{3:032x}", status="downloading")
            store.update(f"{4:032x}", status="cancelled")
            # row 5 stays queued

            self.assertEqual(store.count(media_type="video"), 5)
            counts = store.status_counts(media_type="video")
            self.assertEqual(counts["total"], 5)
            self.assertEqual(counts["completed"], 1)
            self.assertEqual(counts["failed"], 1)
            self.assertEqual(counts["downloading"], 1)
            self.assertEqual(counts["cancelled"], 1)
            self.assertEqual(counts["queued"], 1)
            self.assertEqual(counts["active"], 2)

            page1 = store.recent(limit=2, offset=0, media_type="video")
            page2 = store.recent(limit=2, offset=2, media_type="video")
            page3 = store.recent(limit=2, offset=4, media_type="video")
            self.assertEqual(len(page1), 2)
            self.assertEqual(len(page2), 2)
            self.assertEqual(len(page3), 1)
            all_ids = [r["id"] for r in page1 + page2 + page3]
            self.assertEqual(len(set(all_ids)), 5)

    def test_muse_store_recent_offset_and_status_counts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = MuseBatchStore(Path(tmpdir) / "tasks.db")
            rows = [
                {
                    "id": f"muse_{i:04d}",
                    "batch_id": "batch_1",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "media_type": "video",
                    "prompt": f"muse video {i}",
                    "duration": 5,
                    "ratio": "9:16",
                }
                for i in range(1, 6)
            ]
            store.create_many(rows)
            store.update("muse_0001", status="completed")
            store.update("muse_0002", status="failed")
            store.update("muse_0003", status="processing")
            store.update("muse_0004", status="cancelled")

            counts = store.status_counts(media_type="video")
            self.assertEqual(counts["total"], 5)
            self.assertEqual(counts["completed"], 1)
            self.assertEqual(counts["failed"], 1)
            self.assertEqual(counts["processing"], 1)
            self.assertEqual(counts["cancelled"], 1)
            self.assertEqual(counts["queued"], 1)
            self.assertEqual(counts["active"], 2)

            p1 = store.recent(limit=2, offset=0, media_type="video")
            p2 = store.recent(limit=2, offset=2, media_type="video")
            p3 = store.recent(limit=2, offset=4, media_type="video")
            self.assertEqual(len(p1), 2)
            self.assertEqual(len(p2), 2)
            self.assertEqual(len(p3), 1)
            self.assertEqual(len(set(r["id"] for r in p1 + p2 + p3)), 5)

    def test_image_history_server_filters_and_active_total(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "tasks.db"
            flow_store = FlowBatchStore(db_path)
            muse_store = MuseBatchStore(db_path)
            flow_store.create_many([
                {
                    "id": f"{10:032x}",
                    "batch_id": "fb1",
                    "account": "acc-flow",
                    "account_email": "flow@example.com",
                    "owner_id": "owner-a",
                    "prompt": "sunset lighthouse",
                    "model": "flow-nano-banana-3",
                    "media_type": "image",
                    "ratio": "16:9",
                    "project_id": "p1",
                },
                {
                    "id": f"{11:032x}",
                    "batch_id": "fb2",
                    "account": "acc-flow",
                    "account_email": "flow@example.com",
                    "owner_id": "owner-a",
                    "prompt": "green cactus",
                    "model": "flow-nano-banana-2-1",
                    "media_type": "image",
                    "ratio": "1:1",
                    "project_id": "p2",
                },
            ])
            flow_store.update(f"{10:032x}", status="completed")
            # row 11 stays queued (active)
            muse_store.create_many([
                {
                    "id": "muse_img_1",
                    "batch_id": "mb1",
                    "account": "acc-muse",
                    "account_email": "muse@example.com",
                    "owner_id": "owner-a",
                    "media_type": "image",
                    "prompt": "sunset ocean",
                    "ratio": "9:16",
                },
                {
                    "id": "muse_img_2",
                    "batch_id": "mb2",
                    "account": "acc-muse",
                    "account_email": "muse@example.com",
                    "owner_id": "owner-a",
                    "media_type": "image",
                    "prompt": "forest cabin",
                    "ratio": "16:9",
                },
            ])
            muse_store.update("muse_img_1", status="processing")
            muse_store.update("muse_img_2", status="failed")

            all_res = read_image_history(db_path, None, limit=1, offset=0)
            self.assertEqual(all_res["total"], 4)
            self.assertEqual(all_res["active_total"], 2)
            self.assertEqual(len(all_res["items"]), 1)

            flow_only = read_image_history(db_path, None, provider="flow")
            self.assertEqual(flow_only["total"], 2)
            self.assertEqual(flow_only["active_total"], 1)

            active_only = read_image_history(db_path, None, status="active")
            self.assertEqual(active_only["total"], 2)
            self.assertEqual(active_only["active_total"], 2)

            search_res = read_image_history(db_path, None, search="sunset")
            self.assertEqual(search_res["total"], 2)
            self.assertEqual(search_res["active_total"], 1)

            model_res = read_image_history(db_path, None, search="nano-banana-2-1")
            self.assertEqual(model_res["total"], 1)
            self.assertEqual(model_res["items"][0]["source"], "flow")

    def test_date_range_filters_across_months_in_vn_tz(self):
        nov_start = datetime(2026, 11, 1, 0, 0, tzinfo=_VN_TZ).timestamp()
        dec_start = datetime(2026, 12, 1, 0, 0, tzinfo=_VN_TZ).timestamp()
        jan_start = datetime(2027, 1, 1, 0, 0, tzinfo=_VN_TZ).timestamp()
        nov_mid = datetime(2026, 11, 15, 12, 0, tzinfo=_VN_TZ).timestamp()
        # 2026-11-30 18:00 UTC == 2026-12-01 01:00 ICT (must belong to December)
        dec_early_vn = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc).timestamp()
        dec_mid = datetime(2026, 12, 20, 10, 0, tzinfo=_VN_TZ).timestamp()

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "tasks.db"
            muse_store = MuseBatchStore(db_path)
            muse_store.create_many([
                {
                    "id": "muse_nov",
                    "batch_id": "mb_nov",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "media_type": "video",
                    "prompt": "nov video",
                    "duration": 5,
                    "ratio": "9:16",
                    "created_at": nov_mid,
                },
                {
                    "id": "muse_dec_early",
                    "batch_id": "mb_dec",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "media_type": "video",
                    "prompt": "dec early vn",
                    "duration": 5,
                    "ratio": "9:16",
                    "created_at": dec_early_vn,
                },
                {
                    "id": "muse_dec_mid",
                    "batch_id": "mb_dec",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "media_type": "video",
                    "prompt": "dec mid",
                    "duration": 5,
                    "ratio": "9:16",
                    "created_at": dec_mid,
                },
            ])
            muse_store.update("muse_nov", status="failed")
            muse_store.update("muse_dec_early", status="completed")
            muse_store.update("muse_dec_mid", status="completed")
            # Force timestamps in SQLite in case create_many overrides created_at
            with muse_store._lock, muse_store._conn:
                muse_store._conn.execute("UPDATE muse_batch_tasks SET created_at=? WHERE id=?", (nov_mid, "muse_nov"))
                muse_store._conn.execute("UPDATE muse_batch_tasks SET created_at=? WHERE id=?", (dec_early_vn, "muse_dec_early"))
                muse_store._conn.execute("UPDATE muse_batch_tasks SET created_at=? WHERE id=?", (dec_mid, "muse_dec_mid"))

            nov_rows = muse_store.recent(media_type="video", created_after=nov_start, created_before=dec_start)
            self.assertEqual([r["id"] for r in nov_rows], ["muse_nov"])
            self.assertEqual(muse_store.count(media_type="video", created_after=nov_start, created_before=dec_start), 1)
            self.assertEqual(muse_store.status_counts(media_type="video", created_after=nov_start, created_before=dec_start)["failed"], 1)

            dec_rows = muse_store.recent(media_type="video", created_after=dec_start, created_before=jan_start)
            self.assertEqual(set(r["id"] for r in dec_rows), {"muse_dec_early", "muse_dec_mid"})
            self.assertEqual(muse_store.count(media_type="video", created_after=dec_start, created_before=jan_start), 2)
            self.assertEqual(muse_store.status_counts(media_type="video", created_after=dec_start, created_before=jan_start)["completed"], 2)

            flow_store = FlowBatchStore(db_path)
            flow_store.create_many([
                {
                    "id": f"{21:032x}",
                    "batch_id": "fb_nov",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "prompt": "flow nov",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "ratio": "16:9",
                    "project_id": "p1",
                },
                {
                    "id": f"{22:032x}",
                    "batch_id": "fb_dec",
                    "account": "acc-1",
                    "account_email": "one@example.com",
                    "owner_id": "owner-a",
                    "prompt": "flow dec",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "ratio": "16:9",
                    "project_id": "p2",
                },
            ])
            flow_store.update(f"{21:032x}", status="cancelled")
            flow_store.update(f"{22:032x}", status="completed")
            with flow_store._connect() as conn:
                conn.execute("UPDATE flow_image_jobs SET created_at=? WHERE id=?", (nov_mid, f"{21:032x}"))
                conn.execute("UPDATE flow_image_jobs SET created_at=? WHERE id=?", (dec_early_vn, f"{22:032x}"))

            f_nov = flow_store.recent(media_type="video", created_after=nov_start, created_before=dec_start)
            self.assertEqual([r["id"] for r in f_nov], [f"{21:032x}"])
            self.assertEqual(flow_store.count(media_type="video", created_after=nov_start, created_before=dec_start), 1)
            self.assertEqual(flow_store.status_counts(media_type="video", created_after=nov_start, created_before=dec_start)["cancelled"], 1)

            f_dec = flow_store.recent(media_type="video", created_after=dec_start, created_before=jan_start)
            self.assertEqual([r["id"] for r in f_dec], [f"{22:032x}"])
            self.assertEqual(flow_store.count(media_type="video", created_after=dec_start, created_before=jan_start), 1)
            self.assertEqual(flow_store.status_counts(media_type="video", created_after=dec_start, created_before=jan_start)["completed"], 1)


if __name__ == "__main__":
    unittest.main()
