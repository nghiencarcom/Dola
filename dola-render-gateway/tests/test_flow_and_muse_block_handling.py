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

    async def test_flow_classifies_vietnamese_failure_and_rate_limit_and_ignores_baseline(self):
        before = server._flow_video_failure_match_counts("Google Flow", "")[1]

        err_page = self._make_page_with_text(
            "Google Flow",
            ["Đã xảy ra lỗi. Vui lòng thử lại."],
        )
        code_err, excerpt_err = await server._flow_new_generation_failure_classified(
            err_page, "một con mèo", before
        )
        self.assertEqual(code_err, "FLOW_GENERATION_REFUSED")
        self.assertIn("xảy ra lỗi", excerpt_err.lower())

        err2_page = self._make_page_with_text("Có lỗi xảy ra khi tải ảnh.")
        code_err2, excerpt_err2 = await server._flow_new_generation_failure_classified(
            err2_page, "một cái cây", before
        )
        self.assertEqual(code_err2, "FLOW_GENERATION_REFUSED")
        self.assertIn("có lỗi xảy ra", excerpt_err2.lower())

        busy_page = self._make_page_with_text(
            "Google Flow",
            ["Hệ thống đang bận. Vui lòng thử lại sau ít phút."],
        )
        code_busy, excerpt_busy = await server._flow_new_generation_failure_classified(
            busy_page, "một bông hoa", before
        )
        self.assertEqual(code_busy, "FLOW_RATE_LIMITED")
        self.assertIn("đang bận", excerpt_busy.lower())

        # Baseline error text already present before submission must be ignored.
        baseline_with_err = server._flow_video_failure_match_counts(
            "Google Flow Đã xảy ra lỗi. Vui lòng thử lại.", ""
        )[1]
        code_same, excerpt_same = await server._flow_new_generation_failure_classified(
            err_page, "một con mèo", baseline_with_err
        )
        self.assertEqual(code_same, "")
        self.assertEqual(excerpt_same, "")

    async def test_flow_save_image_falls_back_to_page_fetch(self):
        import base64
        from io import BytesIO
        from unittest.mock import patch
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (128, 128), (12, 34, 56)).save(buf, format="PNG")
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")

        page = Mock()
        page.evaluate = AsyncMock(return_value={"data": encoded, "type": "image/png"})
        context = Mock()
        context.request = Mock()
        context.request.get = AsyncMock(side_effect=RuntimeError("context request failed"))

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(server.config, "DOWNLOAD_DIR", tmpdir), \
             patch.object(server.config, "PUBLIC_BASE", "http://127.0.0.1:8200"):
            task_id = "c" * 32
            saved_url = await server._flow_save_image(
                page, context, "https://example.com/signed-image.png", task_id
            )
            self.assertEqual(saved_url, f"http://127.0.0.1:8200/videos/flow-image-{task_id}.png")
            self.assertTrue((Path(tmpdir) / f"flow-image-{task_id}.png").is_file())
            context.request.get.assert_awaited_once()
            page.evaluate.assert_awaited_once()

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
