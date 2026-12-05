import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flow_batch import FlowBatchStore

import server


class FlowCreditExhaustionTests(unittest.IsolatedAsyncioTestCase):
    def test_flow_credit_detector_ignores_prompt_text_and_normal_credit_mentions(self):
        self.assertTrue(server._flow_credit_exhausted_text("You have 0 AI credits remaining."))
        self.assertTrue(server._flow_credit_exhausted_text("Insufficient credits to generate this image."))
        self.assertTrue(server._flow_credit_exhausted_text("Google Flow báo đã hết credit."))
        self.assertFalse(server._flow_credit_exhausted_text("This generation will use 4 credits."))
        self.assertFalse(server._flow_credit_exhausted_text(
            "Prompt: not enough credits", "Prompt: not enough credits"
        ))

    async def test_flow_credit_error_disables_profile_and_moves_active_and_queued_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FlowBatchStore(str(Path(directory) / "flow.db"))
            rows = store.create_many([
                {
                    "id": "active-job",
                    "batch_id": "batch",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "owner_id": "owner",
                    "prompt": "active prompt",
                    "model": "omni",
                    "project_id": "project-old",
                },
                {
                    "id": "queued-job",
                    "batch_id": "batch",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "owner_id": "owner",
                    "prompt": "queued prompt",
                    "model": "omni",
                    "project_id": "",
                },
            ])
            store.update(rows[0]["id"], status="submitting")

            class Pool:
                def __init__(self):
                    self.disabled = []

                def set_flow_enabled(self, name, enabled, reason=""):
                    self.disabled.append((name, enabled, reason))

            fake_pool = Pool()
            scheduled = []
            try:
                with (
                    patch.object(server, "flow_batch_store", store),
                    patch.object(server, "pool", fake_pool),
                    patch.object(server, "_select_flow_assignments", return_value=[("profile-b", "b@example.com")]),
                    patch.object(server, "_schedule_flow_profile", side_effect=scheduled.append),
                ):
                    await server._handle_flow_credit_exhaustion("profile-a", "active-job")

                active = store.get("active-job")
                queued = store.get("queued-job")
                self.assertEqual(fake_pool.disabled[0][0:2], ("profile-a", False))
                self.assertIn("credit", fake_pool.disabled[0][2].lower())
                self.assertEqual((active["status"], active["account"], active["credit_retry_count"]),
                                 ("queued", "profile-b", 1))
                self.assertEqual((queued["status"], queued["account"]), ("queued", "profile-b"))
                self.assertEqual(scheduled, ["profile-b"])
            finally:
                store._connect().close()


if __name__ == "__main__":
    unittest.main()
