import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import muse_batch as muse
import server
from browser_pool import BrowserPool


class VideoCooldownTests(unittest.TestCase):
    def test_quota_reset_not_lookback(self):
        now = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc).timestamp()
        with patch("muse_batch.time.time", return_value=now):
            for reply, delay in [
                ("Đã hết lượt tạo video trong 24 giờ qua, thử lại sau 2 giờ 15 phút.", 8100),
                ("You've reached your weekly video limit. Try again in 1 day, 3 hours and 20 minutes.", 98400),
                ("You can generate more videos in 15 minutes.", 900),
                ("You’ve reached the weekly limit for video generation. Try again in 02:15:00.", 8100),
                ("Your video limit will reset tomorrow at 6 PM UTC.", 136800),
                ("Hết lượt tạo video. Thử lại lúc 13:30 ngày 22/12/2026 GMT+7.", 95400),
                ("Weekly video limit reached. Resets at 05:00 UTC.", 3600),
                ("You've reached your daily video limit. Try again in 1h30m.", 5400),
                ("Giới hạn tạo video trong 7 ngày đã hết. Thử lại sau 40 phút.", 2400),
                ("Bạn có thể tạo thêm video sau 3 giờ và 10 phút.", 11400),
                ("You’ve reached your weekly video generation limit.", 604800),
                ("Hết lượt tạo video trong 24 giờ qua.", 86400),
            ]:
                with self.subTest(reply=reply):
                    with self.assertRaises(muse.MuseVideoLimitError) as caught:
                        muse._check_muse_video_limit(reply)
                    self.assertEqual(caught.exception.reset_at, now + delay)
        for text in ("Creating your video. Please wait 3 minutes.", "Chưa đủ credit để tạo video.",
                     "The last 24 hours are shown in this video."):
            muse._check_muse_video_limit(text)
        muse._check_muse_video_limit("Weekly video limit reached.", "weekly video limit reached.")

    def test_persist_expire_and_preserve_manual_disable(self):
        with tempfile.TemporaryDirectory() as root:
            db = str(Path(root) / "pool.db")
            folder = str(Path(root) / "accounts")
            pool = BrowserPool(folder, db_path=db)
            pool.create_manual_profile("sample", muse_enabled=True)
            pool.set_muse_login_status("sample", True)
            pool.pause_muse_video_until("sample", 2000)
            pool._conn.close()
            pool = BrowserPool(folder, db_path=db)
            self.addCleanup(pool._conn.close)
            # Setting muse_login_status(False) must also disable muse_enabled.
            pool.create_manual_profile("logged_out", muse_enabled=True)
            pool.set_muse_login_status("logged_out", False)
            logged_out = pool.get_account("logged_out")
            self.assertFalse(logged_out["muse_login_ok"])
            self.assertFalse(logged_out["muse_enabled"])
            self.assertTrue(logged_out["muse_disabled_reason"])
            with patch("browser_pool.time.time", return_value=1900):
                self.assertEqual(pool.pause_muse_video_until("sample", 1950), 2000)
                record = pool.get_account("sample")
                self.assertTrue(server._muse_profile_is_eligible(record, "image"))
                self.assertFalse(server._muse_profile_is_eligible(record, "video"))
                with patch.object(server, "pool", pool):
                    with self.assertRaises(server.HTTPException) as exc:
                        server._select_muse_profiles(1, media_type="video")
                    self.assertIn("Hiện tại đã hết tài khoản Muse tạo video. Vui lòng thử lại sau", exc.exception.detail)
            with patch("browser_pool.time.time", return_value=2000):
                self.assertTrue(server._muse_profile_is_eligible(pool.get_account("sample"), "video"))
                pool.pause_muse_video_until("sample", 2100)
                pool.set_muse_video_enabled("sample", False, "manual")
            with patch("browser_pool.time.time", return_value=2101):
                record = pool.get_account("sample")
                self.assertFalse(record["muse_video_enabled"])
                self.assertEqual(record["muse_video_error"], "manual")
                self.assertEqual(record["muse_video_cooldown_until"], 0)

    def test_weekly_video_only_preserves_flow_and_manual_preferences(self):
        with tempfile.TemporaryDirectory() as root:
            pool = BrowserPool(str(Path(root) / "accounts"), db_path=str(Path(root) / "pool.db"))
            self.addCleanup(pool._conn.close)
            pool.create_manual_profile("sample", muse_enabled=True, flow_enabled=True)
            pool.set_muse_login_status("sample", True)
            pool.pause_muse_video_until("sample", 2000, weekly=True)
            with patch("browser_pool.time.time", return_value=1999):
                record = pool.get_account("sample")
                self.assertTrue(record["muse_enabled"])
                self.assertFalse(record["muse_video_enabled"])
                self.assertTrue(server._muse_profile_is_eligible(record, "image"))
                self.assertTrue(record["flow_enabled"])
                self.assertFalse(record["muse_disabled_reason"])
                self.assertEqual(record["muse_video_cooldown_until"], 2000)
            with patch("browser_pool.time.time", return_value=2000):
                record = pool.get_account("sample")
                self.assertTrue(record["muse_enabled"])
                self.assertTrue(record["muse_video_enabled"])
                pool.pause_muse_video_until("sample", 2100, weekly=True)
                pool.set_muse_enabled("sample", False, reason="manual")
            with patch("browser_pool.time.time", return_value=2101):
                record = pool.get_account("sample")
                self.assertFalse(record["muse_enabled"])
                self.assertEqual(record["muse_disabled_reason"], "manual")

    def test_weekly_retry_skips_paused_and_tried_profiles_and_preserves_references(self):
        with tempfile.TemporaryDirectory() as folder:
            store = muse.MuseBatchStore(str(Path(folder) / "jobs.db"))
            self.addCleanup(store._conn.close)
            refs = ["https://example.test/scene.jpg", "https://example.test/character.jpg"]
            store.create_many([{
                "id": "weekly-test", "account": "a", "account_email": "a@example.test",
                "batch_id": "batch", "prompt": "Snow", "media_type": "video", "duration": 15,
                "ratio": "16:9", "reference_images": refs, "reference_image_names": ["scene", "character"],
                "assignment_mode": "auto",
            }])
            accounts = [
                dict(name=name, email=f"{name}@example.test", muse_enabled=name != "b",
                     muse_video_enabled=name != "c", muse_login_ok=name != "d")
                for name in "abcdef"
            ]
            with (
                patch.object(server, "muse_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=accounts),
                patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
            ):
                for name, target in (("a", "e"), ("e", "f"), ("f", None)):
                    self.assertTrue(store.claim_for_account("weekly-test", name))
                    url = "https://muse.ai/thread/limited-" + name
                    self.assertTrue(store.mark_submission_sending("weekly-test", "Snow", url))
                    self.assertTrue(store.mark_prompt_sent("weekly-test", url))
                    row = store.get("weekly-test")
                    outcome, _ = server._schedule_muse_video_quota_retry(row, weekly=True)
                    current = store.get("weekly-test")
                    self.assertEqual(current["reference_images"], refs)
                    self.assertEqual(current["reference_image_names"], ["scene", "character"])
                    if target:
                        self.assertEqual(outcome, "retried")
                        self.assertEqual(current["account"], target)
                        self.assertEqual(server._schedule_muse_video_quota_retry(row, weekly=True)[0], "state_changed")
                    else:
                        self.assertEqual(outcome, "no_alternate_profile")
                        self.assertEqual(current["automatic_profile_retry_count"], 2)

    def test_weekly_retry_guards(self):
        base = dict(id="test", account="a", media_type="video", status="processing",
                    submission_state="sent", submitted_prompt="Snow", conversation_url="https://muse.ai/thread/test")
        for change, expected in [
            ({"assignment_mode": "pinned"}, "state_changed"),
            ({"selected_artifact_label": "final.mp4"}, "state_changed"),
            ({"result_url": "/videos/muse/test.mp4"}, "state_changed"),
            ({"status": "cancelled"}, "state_changed"),
            ({"automatic_profile_retry_count": muse.MUSE_VIDEO_QUOTA_RETRY_LIMIT}, "retry_exhausted"),
        ]:
            with (
                self.subTest(change=change),
                patch.object(server.muse_batch_store, "get", return_value={**base, **change}),
                patch.object(server, "_select_muse_profile") as select,
            ):
                self.assertEqual(server._schedule_muse_video_quota_retry(base, weekly=True)[0], expected)
                select.assert_not_called()

    def test_empty_pool_message_uses_first_restorable_deadline_for_both_selectors(self):
        now = datetime(2030, 1, 1, 18, tzinfo=timezone.utc).timestamp()
        accounts = [
            dict(muse_enabled=False, muse_weekly_until=now + 7200),
            dict(muse_enabled=True, muse_video_enabled=False, muse_video_cooldown_until=now + 10800),
            dict(muse_enabled=False, muse_video_cooldown_until=now + 60, muse_video_resume_at=0),
            dict(muse_enabled=False, muse_login_ok=False, muse_weekly_until=now + 30),
            dict(muse_enabled=False, muse_weekly_until=now - 1),
        ]
        expected = ("Hiện tại đã hết tài khoản Muse tạo video. Vui lòng thử lại sau "
                    "03:00:00 ngày 02/01/2030 (dự kiến, giờ Việt Nam).")
        with patch("server.time.time", return_value=now), patch.object(server.pool, "list_accounts", return_value=accounts):
            with self.assertRaises(server.HTTPException) as submit:
                server._select_muse_profiles(1, media_type="video")
            with self.assertRaises(server.HTTPException) as retry:
                server._select_muse_profile(media_type="video")
        self.assertEqual(submit.exception.status_code, 409)
        self.assertEqual(submit.exception.detail, expected)
        self.assertEqual(retry.exception.detail, expected)
        self.assertIn("chưa có thời gian dự kiến", server._muse_video_unavailable_message([]))

    def test_weekly_limit_matches_live_qiguaige_reply_with_curly_apostrophe_and_vietnamese_phrase(self):
        reply = (
            "You’ve reached your weekly video generation limit. Upgrade now to create more videos.\n"
            "Upgrade\n"
            "Video chưa render được lần này — hạn mức tạo video trong 7 ngày qua đã hết, "
            "nên chưa có file MP4 10 giây, 9:16 để gửi."
        )
        with self.assertRaises(muse.MuseVideoWeeklyLimitError):
            muse._check_muse_video_limit(reply)
        with self.assertRaises(muse.MuseVideoWeeklyLimitError):
            muse._check_muse_video_limit(
                "Video chưa render được lần này — hạn mức tạo video trong 7 ngày qua đã hết."
            )
