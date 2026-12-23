import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from flow_batch import FlowBatchStore
import server


class FlowPollRecoveryStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "tasks.db"
        self.store = FlowBatchStore(self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _create_job(
        self,
        task_id: str,
        *,
        account: str = "acc-flow-1",
        media_type: str = "video",
        project_id: str = "proj-123",
    ):
        self.store.create_many(
            [
                {
                    "id": task_id,
                    "batch_id": "batch-1",
                    "account": account,
                    "account_email": f"{account}@example.com",
                    "prompt": "Action video prompt",
                    "model": "flow-omni-1.2-flash",
                    "media_type": media_type,
                    "project_id": project_id,
                }
            ]
        )

    def test_recover_after_restart_resumes_video_processing_and_downloading_as_poll_only(self):
        self._create_job("vid-proc", project_id="proj-proc")
        self.store.update("vid-proc", status="processing", submission_state="polling")

        self._create_job("vid-dl", project_id="proj-dl")
        self.store.update("vid-dl", status="downloading", submission_state="polling")

        self._create_job("vid-submitting", project_id="")
        self.store.update("vid-submitting", status="submitting", submission_state="submitting")

        self._create_job("img-proc", media_type="image", project_id="proj-img")
        self.store.update("img-proc", status="processing", submission_state="polling")

        self._create_job("vid-queued", project_id="")

        summary = self.store.recover_after_restart()
        self.assertEqual(summary, {"queued": 1, "polling": 2, "failed": 2})

        resumed_proc = self.store.get("vid-proc")
        self.assertEqual(resumed_proc["status"], "processing")
        self.assertEqual(resumed_proc["submission_state"], "polling")
        self.assertIsNone(resumed_proc["finished_at"])

        resumed_dl = self.store.get("vid-dl")
        self.assertEqual(resumed_dl["status"], "processing")
        self.assertEqual(resumed_dl["submission_state"], "polling")
        self.assertIsNone(resumed_dl["finished_at"])

        self.assertEqual(self.store.get("vid-submitting")["status"], "failed")
        self.assertEqual(self.store.get("img-proc")["status"], "failed")
        self.assertEqual(self.store.get("vid-queued")["status"], "queued")

        polling_rows = self.store.polling_for_account("acc-flow-1")
        self.assertEqual([item["id"] for item in polling_rows], ["vid-proc", "vid-dl"])
        self.assertTrue(self.store.has_pending_for_account("acc-flow-1"))
        self.assertEqual(self.store.pending_accounts(), ["acc-flow-1"])

    def test_resume_poll_only_accepts_post_submit_failures_and_rejects_pre_submit_or_refused(self):
        # Submitted job failing while waiting or downloading 1080p is eligible.
        self._create_job("vid-polling-failed", project_id="proj-ok")
        self.store.update(
            "vid-polling-failed",
            status="failed",
            submission_state="polling",
            error="Chưa xác định được video mới có thể tải trong Flow sau 15 phút.",
        )
        self.assertTrue(FlowBatchStore.can_resume_poll_only(self.store.get("vid-polling-failed")))
        resumed = self.store.resume_poll_only("vid-polling-failed")
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed["status"], "processing")
        self.assertEqual(resumed["submission_state"], "polling")
        self.assertEqual(resumed["failure_code"], "")

        # Legacy 1080p failure before submission_state existed is also eligible.
        self._create_job("vid-legacy-1080p", project_id="proj-1080p")
        self.store.update(
            "vid-legacy-1080p",
            status="failed",
            submission_state="queued",
            error="Không tải được bản 1080p từ Google Flow: Timeout.",
        )
        self.assertTrue(FlowBatchStore.can_resume_poll_only(self.store.get("vid-legacy-1080p")))

        # 10-minute Flow video poll timeout is eligible even with queued submission_state.
        self._create_job("vid-timeout-10m", project_id="proj-10m")
        self.store.update(
            "vid-timeout-10m",
            status="failed",
            submission_state="queued",
            error="Chưa xác định được video mới có thể tải trong Flow sau 10 phút. Mở dự án Flow để kiểm tra trước khi gửi lại.",
        )
        self.assertTrue(FlowBatchStore.can_resume_poll_only(self.store.get("vid-timeout-10m")))

        # Explicit provider refusal or pre-submit reference error is NOT pollable.
        self._create_job("vid-refused", project_id="proj-refused")
        self.store.update(
            "vid-refused",
            status="failed",
            submission_state="polling",
            failure_code="FLOW_GENERATION_REFUSED",
            error="Google Flow từ chối tạo video",
        )
        self.assertFalse(FlowBatchStore.can_resume_poll_only(self.store.get("vid-refused")))
        self.assertIsNone(self.store.resume_poll_only("vid-refused"))

        self._create_job("vid-presubmit", project_id="proj-pre")
        self.store.update(
            "vid-presubmit",
            status="failed",
            submission_state="submitting",
            error="Không thể thêm ảnh tham chiếu vào Google Flow: Google Flow chỉ gắn 2/4 ảnh tham chiếu vào prompt",
        )
        self.assertFalse(FlowBatchStore.can_resume_poll_only(self.store.get("vid-presubmit")))


class FlowPollOnlyWorkerAndApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_or_create_project_waits_for_url_before_falling_back_to_links(self):
        create_btn = MagicMock()
        create_btn.click = AsyncMock()

        page = MagicMock()
        page.url = "https://flow.google.com/"
        page.wait_for_timeout = AsyncMock()
        page.goto = AsyncMock()
        body_locator = MagicMock()
        body_locator.inner_text = AsyncMock(return_value="Create project")
        page.locator = MagicMock(return_value=body_locator)

        old_uuid = "11111111-1111-1111-1111-111111111111"
        new_uuid = "22222222-2222-2222-2222-222222222222"

        # URL updates to the new project after step 2; old project links exist immediately.
        step_counter = {"n": 0}

        async def _fake_wait(*args, **kwargs):
            step_counter["n"] += 1
            if step_counter["n"] == 3:
                page.url = f"https://flow.google.com/project/{new_uuid}"

        page.wait_for_timeout = AsyncMock(side_effect=_fake_wait)

        with patch.object(
            server,
            "_flow_wait_for_home_ready",
            AsyncMock(return_value=([old_uuid], create_btn)),
        ), patch.object(
            server,
            "_flow_project_links",
            AsyncMock(return_value=[old_uuid]),
        ) as links_mock, patch.object(server.pool, "set_flow_login_status"):
            project_id = await server._flow_open_or_create_project(
                page,
                "",
                "acc-flow-1",
                create_new=True,
            )

        self.assertEqual(project_id, new_uuid)
        # Links fallback was not queried during early steps (< 20).
        links_mock.assert_not_awaited()

    async def test_open_poll_only_job_opens_project_without_filling_or_sending(self):
        body_locator = MagicMock()
        body_locator.inner_text = AsyncMock(return_value="Flow project ready")

        page = MagicMock()
        page.url = "https://flow.google.com/project/proj-abc"
        page.goto = AsyncMock()
        page.wait_for_timeout = AsyncMock()
        page.locator = MagicMock(return_value=body_locator)
        page.fill = AsyncMock()

        row = {
            "id": "job-poll-1",
            "account": "acc-flow-1",
            "project_id": "proj-abc",
            "poll_before_sources": ["https://flow/old-vid.mp4"],
            "poll_before_video_cards": [["id:card-1", 0]],
        }

        with patch.object(server, "_flow_disable_agent_mode", AsyncMock()), \
             patch.object(server.pool, "set_flow_login_status"):
            result = await server._flow_open_poll_only_job(page, row)

        out_page, before_sources, project_id, ref_sources, before_cards, failure_counts = result
        self.assertIs(out_page, page)
        self.assertEqual(project_id, "proj-abc")
        self.assertEqual(before_sources, {"https://flow/old-vid.mp4"})
        self.assertEqual(ref_sources, set())
        self.assertEqual(before_cards, {("id:card-1", 0)})
        self.assertEqual(
            len(failure_counts),
            len(server._FLOW_VIDEO_GENERATION_FAILURE_PATTERNS)
            + len(server._FLOW_GENERATION_BLOCKED_PATTERNS)
            + len(server._FLOW_RATE_LIMITED_PATTERNS),
        )
        page.goto.assert_awaited_once_with(
            "https://flow.google.com/project/proj-abc",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        page.fill.assert_not_awaited()

    async def test_admin_flow_video_poll_endpoint_resumes_and_schedules_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_store = FlowBatchStore(Path(tmpdir) / "tasks.db")
            temp_store.create_many(
                [
                    {
                        "id": "a" * 32,
                        "batch_id": "batch-1",
                        "account": "acc-flow-1",
                        "account_email": "acc@example.com",
                        "owner_id": "owner-1",
                        "owner_email": "user@example.com",
                        "prompt": "Prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-xyz",
                    }
                ]
            )
            temp_store.update(
                "a" * 32,
                status="failed",
                submission_state="polling",
                error="Timeout",
            )

            with patch.object(server, "flow_batch_store", temp_store), \
                 patch.object(server, "_admin_auth"), \
                 patch.object(server.pool, "list_accounts", return_value=[{"name": "acc-flow-1"}]), \
                 patch.object(server.store, "owner_email_map", return_value={"owner-1": "user@example.com"}), \
                 patch.object(server, "_schedule_flow_profile") as schedule_mock:
                resp = await server.admin_flow_video_poll_job(
                    "a" * 32,
                    x_admin_key="secret",
                    x_dola_owner=None,
                    x_dola_internal_signature=None,
                )

            self.assertEqual(resp["status"], "processing")
            self.assertEqual(resp["submission_state"], "polling")
            self.assertEqual(resp["owner_email"], "user@example.com")
            schedule_mock.assert_called_once_with("acc-flow-1")

    def test_retry_after_failure_resets_submission_state_and_poll_snapshots(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_store = FlowBatchStore(Path(tmpdir) / "tasks.db")
            temp_store.create_many(
                [
                    {
                        "id": "job-credit-retry",
                        "batch_id": "batch-1",
                        "account": "acc-1",
                        "account_email": "acc1@example.com",
                        "prompt": "Prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-1",
                    },
                    {
                        "id": "job-refused-retry",
                        "batch_id": "batch-1",
                        "account": "acc-1",
                        "account_email": "acc1@example.com",
                        "prompt": "Prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-2",
                    },
                ]
            )
            temp_store.update(
                "job-credit-retry",
                status="processing",
                submission_state="polling",
                poll_before_sources=["https://flow/old.mp4"],
                poll_before_video_cards=[["id:c1", 0]],
            )
            temp_store.update(
                "job-refused-retry",
                status="processing",
                submission_state="polling",
                poll_before_sources=["https://flow/old2.mp4"],
                poll_before_video_cards=[["id:c2", 0]],
            )

            self.assertTrue(
                temp_store.retry_after_credit_exhaustion(
                    "job-credit-retry", "acc-1", "acc-2", "acc2@example.com", "out of credit"
                )
            )
            retried_credit = temp_store.get("job-credit-retry")
            self.assertEqual(retried_credit["status"], "queued")
            self.assertEqual(retried_credit["submission_state"], "queued")
            self.assertEqual(retried_credit["poll_before_sources"], [])
            self.assertEqual(retried_credit["poll_before_video_cards"], [])

            self.assertTrue(
                temp_store.retry_after_video_generation_failure(
                    "job-refused-retry", "acc-1", "acc-2", "acc2@example.com", "refused"
                )
            )
            retried_refused = temp_store.get("job-refused-retry")
            self.assertEqual(retried_refused["status"], "queued")
            self.assertEqual(retried_refused["submission_state"], "queued")
            self.assertEqual(retried_refused["poll_before_sources"], [])
            self.assertEqual(retried_refused["poll_before_video_cards"], [])

    async def test_run_flow_profile_fails_polling_jobs_when_profile_missing_no_loop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_store = FlowBatchStore(Path(tmpdir) / "tasks.db")
            temp_store.create_many(
                [
                    {
                        "id": "job-missing-profile",
                        "batch_id": "batch-1",
                        "account": "deleted-profile",
                        "account_email": "deleted@example.com",
                        "prompt": "Prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-missing",
                    }
                ]
            )
            temp_store.update("job-missing-profile", status="processing", submission_state="polling")

            with patch.object(server, "flow_batch_store", temp_store), \
                 patch.object(server.pool, "list_accounts", return_value=[]), \
                 patch.object(server, "launch_account_context", AsyncMock()) as launch_mock:
                await server._run_flow_profile("deleted-profile")

            launch_mock.assert_not_awaited()
            updated = temp_store.get("job-missing-profile")
            self.assertEqual(updated["status"], "failed")
            self.assertEqual(updated["failure_code"], "FLOW_PROFILE_NOT_FOUND")
            self.assertFalse(temp_store.has_pending_for_account("deleted-profile"))

    async def test_run_flow_profile_still_polls_submitted_video_on_disabled_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_store = FlowBatchStore(Path(tmpdir) / "tasks.db")
            temp_store.create_many(
                [
                    {
                        "id": "job-poll-disabled",
                        "batch_id": "batch-1",
                        "account": "acc-disabled",
                        "account_email": "acc@example.com",
                        "prompt": "Prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-disabled",
                    },
                    {
                        "id": "job-queued-disabled",
                        "batch_id": "batch-1",
                        "account": "acc-disabled",
                        "account_email": "acc@example.com",
                        "prompt": "Queued prompt",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "",
                    },
                ]
            )
            temp_store.update("job-poll-disabled", status="processing", submission_state="polling")

            fake_page = MagicMock()
            fake_page.url = "https://flow.google.com/project/proj-disabled"
            fake_page.is_closed = MagicMock(return_value=False)
            fake_page.close = AsyncMock()
            fake_page.goto = AsyncMock()
            fake_page.wait_for_timeout = AsyncMock()

            fake_context = MagicMock()
            fake_context.pages = [fake_page]
            fake_context.close = AsyncMock()

            fake_manager = MagicMock()
            fake_manager.stop = AsyncMock()
            fake_playwright = MagicMock()
            fake_playwright.start = AsyncMock(return_value=fake_manager)

            disabled_account = {
                "name": "acc-disabled",
                "flow_enabled": False,
                "flow_login_ok": True,
            }

            async def _complete_download(*args, **kwargs):
                temp_store.update(
                    "job-poll-disabled",
                    status="completed",
                    result_url="https://cdn.example.com/done.mp4",
                    download_resolution="1080p",
                )
                return {
                    "result_url": "https://cdn.example.com/done.mp4",
                    "resolution": "1080p",
                    "width": 1920,
                    "height": 1080,
                }

            more_ctrl = MagicMock()
            fake_card = MagicMock()
            with patch.object(server, "flow_batch_store", temp_store), \
                 patch.object(server.pool, "list_accounts", return_value=[disabled_account]), \
                 patch.object(server.pool, "proxy_for_account", return_value=None), \
                 patch.object(server, "async_playwright", return_value=fake_playwright), \
                 patch.object(server, "launch_account_context", AsyncMock(return_value=fake_context)), \
                 patch.object(
                     server,
                     "_flow_open_poll_only_job",
                     AsyncMock(return_value=(fake_page, set(), "proj-disabled", set(), set(), [])),
                 ) as open_poll_mock, \
                 patch.object(server, "_flow_media_sources", AsyncMock(return_value={"https://flow/vid.mp4"})), \
                 patch.object(server, "_flow_video_result_cards", AsyncMock(return_value={("id:v1", 0): (fake_card, True)})), \
                 patch.object(server, "_flow_video_card_menu", AsyncMock(return_value=more_ctrl)), \
                 patch.object(server, "_flow_video_sources", AsyncMock(return_value={"https://flow/vid.mp4"})), \
                 patch.object(server, "_flow_download_video_1080p", side_effect=_complete_download), \
                 patch.object(server, "_flow_raise_if_credit_exhausted", AsyncMock(side_effect=server.FlowCreditExhaustedError())):
                await server._run_flow_profile("acc-disabled")

            open_poll_mock.assert_awaited_once()
            self.assertEqual(temp_store.get("job-queued-disabled")["status"], "failed")
            self.assertEqual(temp_store.get("job-poll-disabled")["status"], "completed")
            self.assertEqual(
                temp_store.get("job-poll-disabled")["result_url"],
                "https://cdn.example.com/done.mp4",
            )


if __name__ == "__main__":
    unittest.main()
