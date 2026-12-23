import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from flow_batch import FlowBatchStore
import server
from store import TaskStore


class RenderQueueOpenChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_queue_job_page_reuses_active_flow_worker_window(self):
        fake_page = MagicMock()
        fake_page.is_closed.return_value = False
        fake_page.url = "https://flow.google.com/project/proj-123"
        fake_page.goto = AsyncMock()
        fake_page.wait_for_timeout = AsyncMock()
        fake_page.bring_to_front = AsyncMock()

        fake_context = MagicMock()
        fake_context.new_page = AsyncMock(return_value=fake_page)

        worker_session = {
            "context": fake_context,
            "queue_job_pages": {},
            "keep_open_for_inspection": False,
            "closing": False,
        }

        with (
            patch.dict(server.FLOW_ACTIVE_PROFILE_SESSIONS, {"flow-acc": worker_session}, clear=True),
            patch.object(server, "_open_account_profile", AsyncMock()) as open_profile,
            patch.object(server, "_restore_visible_window", AsyncMock()) as restore_window,
        ):
            result = await server._open_queue_job_page(
                "flow-acc",
                "flow",
                "job-1",
                "https://flow.google.com/project/proj-123",
            )

        open_profile.assert_not_awaited()
        fake_context.new_page.assert_awaited_once()
        fake_page.goto.assert_awaited_once_with(
            "https://flow.google.com/project/proj-123",
            wait_until="domcontentloaded",
            timeout=90000,
        )
        restore_window.assert_awaited_once_with(fake_context, page=fake_page)
        fake_page.bring_to_front.assert_awaited_once()
        self.assertTrue(worker_session["keep_open_for_inspection"])
        self.assertIs(worker_session["queue_job_pages"]["flow:job-1"], fake_page)
        self.assertTrue(result["ok"])
        self.assertTrue(result["shared_worker_window"])
        self.assertEqual(result["profile"], "flow-acc")

    async def test_flow_open_chat_matches_exact_account_first_then_email(self):
        with tempfile.TemporaryDirectory() as directory:
            flow_store = FlowBatchStore(Path(directory) / "flow.db")
            flow_store.create_many(
                [
                    {
                        "id": "job-exact",
                        "batch_id": "b1",
                        "account": "acc-two",
                        "account_email": "shared@example.com",
                        "prompt": "p1",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-exact-1",
                    },
                    {
                        "id": "job-email",
                        "batch_id": "b1",
                        "account": "acc-renamed",
                        "account_email": "shared@example.com",
                        "prompt": "p2",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-email-2",
                    },
                ]
            )
            accounts = [
                {"name": "acc-one", "google_email": "shared@example.com"},
                {"name": "acc-two", "google_email": "shared@example.com"},
            ]
            open_mock = AsyncMock(return_value={"ok": True, "profile": "acc-two"})
            with (
                patch.object(server, "flow_batch_store", flow_store),
                patch.object(server.pool, "list_accounts", return_value=accounts),
                patch.object(server, "_admin_auth"),
                patch.object(server, "_signed_studio_owner", return_value=None),
                patch.object(server, "_open_queue_job_page", open_mock),
            ):
                await server.admin_open_render_queue_job_chat(
                    "flow",
                    "job-exact",
                    x_admin_key=None,
                    x_dola_owner=None,
                    x_dola_internal_signature=None,
                )
                open_mock.assert_awaited_with(
                    "acc-two",
                    "flow",
                    "job-exact",
                    "https://flow.google.com/project/proj-exact-1",
                )

                open_mock.reset_mock()
                await server.admin_open_render_queue_job_chat(
                    "flow",
                    "job-email",
                    x_admin_key=None,
                    x_dola_owner=None,
                    x_dola_internal_signature=None,
                )
                open_mock.assert_awaited_with(
                    "acc-one",
                    "flow",
                    "job-email",
                    "https://flow.google.com/project/proj-email-2",
                )

    async def test_flow_open_chat_formats_busy_error_in_vietnamese(self):
        with tempfile.TemporaryDirectory() as directory:
            flow_store = FlowBatchStore(Path(directory) / "flow.db")
            flow_store.create_many(
                [
                    {
                        "id": "job-busy",
                        "batch_id": "b1",
                        "account": "acc-busy",
                        "account_email": "busy@example.com",
                        "prompt": "p1",
                        "model": "flow-omni-1.2-flash",
                        "media_type": "video",
                        "project_id": "proj-busy-1",
                    }
                ]
            )
            accounts = [{"name": "acc-busy", "google_email": "busy@example.com"}]
            with (
                patch.object(server, "flow_batch_store", flow_store),
                patch.object(server.pool, "list_accounts", return_value=accounts),
                patch.object(server, "_admin_auth"),
                patch.object(server, "_signed_studio_owner", return_value=None),
                patch.object(
                    server,
                    "_open_queue_job_page",
                    AsyncMock(
                        side_effect=RuntimeError(
                            "account profile is busy; wait for the current operation to finish"
                        )
                    ),
                ),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await server.admin_open_render_queue_job_chat(
                        "flow",
                        "job-busy",
                        x_admin_key=None,
                        x_dola_owner=None,
                        x_dola_internal_signature=None,
                    )
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("Profile acc-busy đang bận tác vụ khác", ctx.exception.detail)

    async def test_dola_task_list_endpoints_include_chat_url(self):
        with tempfile.TemporaryDirectory() as directory:
            task_store = TaskStore(Path(directory) / "tasks.db")
            task_store.create(
                "video_test_1",
                "seedance-2.5",
                "Prompt test",
                "16:9",
                10,
                owner_id="a" * 64,
            )
            task_store.update("video_test_1", conversation_id="123456789012")
            with (
                patch.object(server, "store", task_store),
                patch.object(server, "_admin_auth"),
                patch.object(server, "_run_fast", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            ):
                admin_payload = await server.admin_tasks(limit=10, offset=0, include_owners=False)
                client_payload = await server.client_tasks(
                    limit=10, offset=0, x_dola_owner="a" * 64
                )
            self.assertEqual(
                admin_payload["tasks"][0]["chat_url"],
                "https://www.dola.com/chat/123456789012",
            )
            self.assertEqual(
                client_payload["tasks"][0]["chat_url"],
                "https://www.dola.com/chat/123456789012",
            )
