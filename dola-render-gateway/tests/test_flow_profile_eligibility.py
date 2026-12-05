import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flow_batch import FlowBatchStore

import server


class FlowProfileEligibilityTests(unittest.IsolatedAsyncioTestCase):
    def test_image_and_video_assignment_only_select_flow_enabled_logged_in_profiles(self):
        accounts = [
            {
                "name": "flow-disabled",
                "google_email": "disabled@example.com",
                "flow_enabled": False,
                "flow_login_ok": True,
            },
            {
                "name": "flow-unverified",
                "google_email": "unverified@example.com",
                "flow_enabled": True,
                "flow_login_ok": False,
            },
            {
                "name": "flow-ready",
                "google_email": "ready@example.com",
                "flow_enabled": True,
                "flow_login_ok": True,
            },
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.pool, "account_is_busy", return_value=False),
            patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
            patch.object(server, "OPEN_PROFILE_SESSIONS", {}),
        ):
            image_assignment = server._select_flow_assignments(1)
            video_assignment = server._select_flow_assignments(1)

        self.assertEqual(image_assignment, [("flow-ready", "ready@example.com")])
        self.assertEqual(video_assignment, [("flow-ready", "ready@example.com")])

    async def test_worker_fails_queued_job_without_opening_disabled_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FlowBatchStore(Path(directory) / "flow.db")
            store.create_many([{
                "id": "disabled-flow-task",
                "batch_id": "batch-disabled",
                "account": "flow-disabled-worker",
                "account_email": "disabled@example.com",
                "owner_id": "owner",
                "prompt": "A test prompt",
                "model": "omni",
                "project_id": "",
            }])
            account = {
                "name": "flow-disabled-worker",
                "flow_enabled": False,
                "flow_login_ok": True,
            }
            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=[account]),
                patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                patch.object(server, "async_playwright") as playwright,
            ):
                await server._run_flow_profile("flow-disabled-worker")

            job = store.get("disabled-flow-task")
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["failure_code"], "FLOW_PROFILE_DISABLED")
            self.assertIn("không còn được bật", job["error"])
            playwright.assert_not_called()


if __name__ == "__main__":
    unittest.main()
