import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import flow_batch
import muse_batch
import server


class FlowAndMuseBlockHandlingTests(unittest.IsolatedAsyncioTestCase):
    def _make_page_with_text(self, body_text: str, alert_texts: list[str] | None = None):
        page = Mock()
        body_locator = Mock()
        body_locator.inner_text = AsyncMock(return_value=body_text)
        alert_locator = Mock()
        alert_locator.evaluate_all = AsyncMock(return_value=alert_texts or [])

        def locator_side_effect(selector: str):
            if selector == "body":
                return body_locator
            return alert_locator

        page.locator.side_effect = locator_side_effect
        return page

    async def test_flow_classifies_safety_block_and_ignores_baseline(self):
        before = server._flow_video_failure_match_counts("Welcome to Google Flow", "")[1]
        blocked_page = self._make_page_with_text(
            "Unable to generate this image because it may violate our content policy. Try a different prompt."
        )
        code, excerpt = await server._flow_new_generation_failure_classified(blocked_page, "a cat", before)
        self.assertEqual(code, "FLOW_GENERATION_BLOCKED")
        self.assertIn("content policy", excerpt.lower())

        # Vietnamese block inside alert/snackbar surface
        vi_page = self._make_page_with_text(
            "Google Flow",
            ["Yêu cầu bị chặn vì lý do an toàn. Vui lòng thử câu lệnh khác."],
        )
        code_vi, excerpt_vi = await server._flow_new_generation_failure_classified(vi_page, "prompt", before)
        self.assertEqual(code_vi, "FLOW_GENERATION_BLOCKED")
        self.assertTrue(excerpt_vi)

    async def test_flow_classifies_rate_limit(self):
        before = server._flow_video_failure_match_counts("Google Flow", "")[1]
        page = self._make_page_with_text(
            "Google Flow",
            ["Too many requests. Please try again later."],
        )
        code, excerpt = await server._flow_new_generation_failure_classified(page, "a tree", before)
        self.assertEqual(code, "FLOW_RATE_LIMITED")
        self.assertIn("too many requests", excerpt.lower())

    async def test_flow_classifies_network_and_auth_exceptions(self):
        self.assertEqual(
            server._classify_flow_exception_code(RuntimeError("Profile Google chưa đăng nhập Flow")),
            "FLOW_AUTH_REQUIRED",
        )
        self.assertEqual(
            server._classify_flow_exception_code(RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED")),
            "FLOW_NETWORK_ERROR",
        )

    def test_flow_retry_after_generation_failure_supports_images(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = flow_batch.FlowBatchStore(Path(tmpdir) / "tasks.db")
            store.create_many([{
                "id": "a" * 32,
                "batch_id": "b" * 32,
                "account": "acc-1",
                "account_email": "one@example.com",
                "prompt": "test image",
                "model": "flow-nano-banana-3",
                "media_type": "image",
                "ratio": "1:1",
                "project_id": "proj-1",
            }])
            store.update("a" * 32, status="processing")
            retried = store.retry_after_generation_failure(
                "a" * 32,
                "acc-1",
                "acc-2",
                "two@example.com",
                "retrying image",
                media_type="image",
            )
            self.assertTrue(retried)
            row = store.get("a" * 32)
            self.assertEqual(row["account"], "acc-2")
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["profile_retry_count"], 1)

    def test_flow_can_resume_poll_only_excludes_blocked(self):
        self.assertFalse(flow_batch.FlowBatchStore.can_resume_poll_only({
            "media_type": "video",
            "status": "failed",
            "project_id": "proj-1",
            "failure_code": "FLOW_GENERATION_BLOCKED",
            "submission_state": "polling",
        }))

    def test_muse_image_safety_block_detection(self):
        self.assertTrue(muse_batch._image_blocked_without_output(
            "Yêu cầu ảnh này đã bị chặn bởi bộ lọc an toàn nên chưa tạo được ảnh.",
            "a simple cat",
        ))
        self.assertTrue(muse_batch._image_blocked_without_output(
            "This request violates our content policy and cannot generate an image.",
            "a simple cat",
        ))
        # Must not trigger when only echoed from prompt
        self.assertFalse(muse_batch._image_blocked_without_output(
            "Prompt text: blocked by safety filter",
            "blocked by safety filter",
        ))

    def test_muse_low_res_image_preview_detection(self):
        self.assertTrue(muse_batch._is_low_res_image_preview({"width": 498, "height": 280}))
        self.assertTrue(muse_batch._is_low_res_image_preview({"width": 498, "height": 885}))
        self.assertFalse(muse_batch._is_low_res_image_preview({"width": 2048, "height": 1152}))
        self.assertFalse(muse_batch._is_low_res_image_preview({"width": 1152, "height": 2048}))
        self.assertFalse(muse_batch._is_low_res_image_preview({"width": 0, "height": 0}))

    def test_muse_video_block_variants_seen_in_live_threads(self):
        self.assertTrue(muse_batch._video_blocked_without_output(
            "Video chưa tạo được — hệ thống dựng video đã chặn cảnh này và không xuất ra file MP4, nên toàn bộ cảnh vẫn còn thiếu.",
            "a simple prompt",
        ))
        self.assertTrue(muse_batch._video_blocked_without_output(
            "Lần này công cụ tạo video đã chặn ở bước kiểm tra và không xuất ra MP4, nên toàn bộ clip 5 giây chưa tạo được.",
            "a simple prompt",
        ))


if __name__ == "__main__":
    unittest.main()
