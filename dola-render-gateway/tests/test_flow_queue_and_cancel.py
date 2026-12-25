import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from flow_batch import FlowBatchStore
import server


class FlowQueueAndCancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_queues_past_five_jobs_and_when_profile_busy_without_429(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FlowBatchStore(Path(directory) / "flow.db")
            accounts = [
                {
                    "name": "flow-busy",
                    "google_email": "busy@example.com",
                    "flow_enabled": True,
                    "flow_login_ok": True,
                },
                {
                    "name": "flow-free",
                    "google_email": "free@example.com",
                    "flow_enabled": True,
                    "flow_login_ok": True,
                },
            ]
            scheduled: list[str] = []
            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=accounts),
                patch.object(
                    server.pool,
                    "account_is_busy",
                    side_effect=lambda name: name == "flow-busy",
                ),
                patch.object(server.muse_batch_store, "profile_usage", return_value={}),
                patch.object(server, "OPEN_PROFILE_SESSIONS", {}),
                patch.object(server, "_ensure_gateway_job_intake_open"),
                patch.object(server, "_schedule_flow_profile", side_effect=scheduled.append),
                patch.object(server.store, "set_owner_email"),
            ):
                created_ids = []
                for idx in range(13):
                    result = await server._enqueue_flow_video(
                        server.FlowVideoGenerationRequest(prompt=f"Video prompt {idx}"),
                        owner_id="owner-1",
                        owner_email="owner@example.com",
                    )
                    created_ids.append(result["jobs"][0]["id"])

                self.assertEqual(len(created_ids), 13)
                counts = store.active_counts_by_account()
                # Non-busy profile takes the first 5 immediate slots, then busy
                # profile also receives queued jobs, balancing overflow load.
                self.assertEqual(counts["flow-free"] + counts["flow-busy"], 13)
                self.assertGreater(counts["flow-free"], 5)
                self.assertGreater(counts["flow-busy"], 0)
                self.assertEqual(
                    len(store.queued_for_account("flow-free", limit=None)),
                    counts["flow-free"],
                )
                self.assertEqual(
                    len(store.queued_for_account("flow-busy", limit=None)),
                    counts["flow-busy"],
                )

                # Single busy profile pinned by email still accepts >5 queued jobs.
                for idx in range(7):
                    img_result = await server._enqueue_flow_image(
                        server.FlowImageGenerationRequest(
                            prompt=f"Image prompt {idx}",
                            account_email="busy@example.com",
                        ),
                        owner_id="owner-1",
                        owner_email="owner@example.com",
                    )
                    self.assertEqual(img_result["jobs"][0]["status"], "queued")

    def test_select_flow_assignments_still_blocks_open_profiles_and_unavailable_pool(self):
        accounts = [
            {
                "name": "flow-open",
                "google_email": "open@example.com",
                "flow_enabled": True,
                "flow_login_ok": True,
            },
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.pool, "account_is_busy", return_value=False),
            patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
            patch.object(server, "OPEN_PROFILE_SESSIONS", {"flow-open": object()}),
        ):
            with self.assertRaises(HTTPException) as ctx:
                server._select_flow_assignments(1)
            self.assertEqual(ctx.exception.status_code, 409)

    async def test_ineligible_and_credit_exhaustion_process_all_queued_jobs_over_five(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FlowBatchStore(Path(directory) / "flow.db")
            rows = [
                {
                    "id": f"job-{idx:02d}",
                    "batch_id": "batch-over-5",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "owner_id": "owner-1",
                    "prompt": f"Prompt {idx}",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "project_id": "",
                }
                for idx in range(8)
            ]
            store.create_many(rows)
            store.update("job-00", status="submitting")

            class Pool:
                def set_flow_enabled(self, *_args, **_kwargs):
                    return None

                def set_flow_video_enabled(self, *_args, **_kwargs):
                    return None

            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server, "pool", Pool()),
                patch.object(
                    server,
                    "_select_flow_assignments",
                    return_value=[("profile-b", "b@example.com")],
                ),
                patch.object(server, "_schedule_flow_profile"),
            ):
                await server._handle_flow_credit_exhaustion("profile-a", "job-00")

            # All 7 queued + 1 active jobs moved to profile-b.
            self.assertEqual(store.queued_for_account("profile-a", limit=None), [])
            self.assertEqual(len(store.queued_for_account("profile-b", limit=None)), 8)

            disabled_account = [
                {
                    "name": "profile-b",
                    "flow_enabled": False,
                    "flow_login_ok": True,
                }
            ]
            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=disabled_account),
            ):
                failure = server._reject_queued_flow_jobs_for_ineligible_profile("profile-b")
            self.assertIsNotNone(failure)
            self.assertEqual(store.queued_for_account("profile-b", limit=None), [])
            for row in rows:
                self.assertEqual(store.get(row["id"])["status"], "failed")

    async def test_public_cancel_and_delete_endpoints_enforce_owner_billing_and_files(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FlowBatchStore(Path(directory) / "flow.db")
            video_id = "0123456789abcdef0123456789abcdef"
            image_id = "fedcba9876543210fedcba9876543210"
            billed_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            done_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            video_file = Path(directory) / f"flow-{video_id}.mp4"
            video_file.write_bytes(b"video-bytes")
            image_file = Path(directory) / f"flow-image-{image_id}.png"
            image_file.write_bytes(b"image-bytes")

            store.create_many([
                {
                    "id": video_id,
                    "batch_id": "b1",
                    "account": "p1",
                    "account_email": "p1@example.com",
                    "owner_id": "owner-a",
                    "prompt": "video prompt",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "project_id": "",
                },
                {
                    "id": image_id,
                    "batch_id": "b2",
                    "account": "p1",
                    "account_email": "p1@example.com",
                    "owner_id": "owner-a",
                    "prompt": "image prompt",
                    "model": "flow-nano-banana-2-1",
                    "media_type": "image",
                    "project_id": "",
                },
                {
                    "id": billed_id,
                    "batch_id": "b3",
                    "account": "p1",
                    "account_email": "p1@example.com",
                    "owner_id": "owner-a",
                    "prompt": "billed video",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "project_id": "",
                    "billing_reservation_id": "res-123",
                    "billing_job_id": "bill-123",
                    "billing_quantity": 1,
                },
                {
                    "id": done_id,
                    "batch_id": "b4",
                    "account": "p1",
                    "account_email": "p1@example.com",
                    "owner_id": "owner-a",
                    "prompt": "completed video",
                    "model": "flow-omni-1.2-flash",
                    "media_type": "video",
                    "project_id": "",
                },
            ])
            store.update(video_id, status="processing", result_url=f"/videos/{video_file.name}")
            store.update(image_id, status="queued", result_url=f"/videos/{image_file.name}")
            store.update(done_id, status="completed")

            def fake_local_path(row):
                url = str(row.get("result_url") or "")
                return Path(directory) / Path(url).name if url else None

            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server, "_local_flow_video_path", side_effect=fake_local_path),
                patch.object(server, "_local_flow_image_path", side_effect=fake_local_path),
                patch.object(server, "_flow_api_client", return_value={"owner_id": "owner-b"}),
            ):
                with self.assertRaises(HTTPException) as other_ctx:
                    await server.delete_flow_job(video_id, authorization="Bearer other")
                self.assertEqual(other_ctx.exception.status_code, 404)
                with self.assertRaises(HTTPException) as other_cancel_ctx:
                    await server.cancel_flow_job(video_id, authorization="Bearer other")
                self.assertEqual(other_cancel_ctx.exception.status_code, 404)

            with (
                patch.object(server, "flow_batch_store", store),
                patch.object(server, "_local_flow_video_path", side_effect=fake_local_path),
                patch.object(server, "_local_flow_image_path", side_effect=fake_local_path),
                patch.object(server, "_flow_api_client", return_value={"owner_id": "owner-a"}),
            ):
                # 1. Cancel active image job without deleting, then idempotent second cancel, then cancel?delete=true.
                cancelled_img = await server.cancel_flow_job(image_id, authorization="Bearer a")
                self.assertTrue(cancelled_img["cancelled"])
                self.assertFalse(cancelled_img["deleted"])
                self.assertEqual(cancelled_img["status"], "cancelled")
                self.assertTrue(image_file.exists())

                idempotent = await server.cancel_flow_job(image_id, authorization="Bearer a")
                self.assertTrue(idempotent["cancelled"])
                self.assertEqual(idempotent["status"], "cancelled")

                deleted_img = await server.cancel_flow_job(image_id, delete=True, authorization="Bearer a")
                self.assertTrue(deleted_img["deleted"])
                self.assertTrue(deleted_img["file_deleted"])
                self.assertFalse(image_file.exists())
                self.assertIsNone(store.get(image_id))

                # 2. DELETE cancels active video job, removes DB row and local file.
                deleted_vid = await server.delete_flow_job(video_id, authorization="Bearer a")
                self.assertTrue(deleted_vid["cancelled"])
                self.assertTrue(deleted_vid["deleted"])
                self.assertTrue(deleted_vid["provider_deleted"])
                self.assertTrue(deleted_vid["file_deleted"])
                self.assertFalse(video_file.exists())
                self.assertIsNone(store.get(video_id))

                # 3. Job with unsettled reserved billing is cancelled but kept pending settlement.
                billed_res = await server.delete_flow_job(billed_id, authorization="Bearer a")
                self.assertTrue(billed_res["cancelled"])
                self.assertFalse(billed_res["deleted"])
                self.assertEqual(store.get(billed_id)["status"], "cancelled")

                # 4. Cancelling an already completed job without delete=True fails with 409.
                with self.assertRaises(HTTPException) as completed_ctx:
                    await server.cancel_flow_job(done_id, authorization="Bearer a")
                self.assertEqual(completed_ctx.exception.status_code, 409)

                # 5. Concurrent deletion after delete_terminal returns [] still reports deleted=True when row is gone.
                store.delete_terminal([done_id], "video", "owner-a")
                with patch.object(store, "delete_terminal", return_value=[]):
                    concurrent_res = await server._delete_flow_job_row(
                        done_id,
                        "video",
                        "owner-a",
                        {"id": done_id, "media_type": "video", "status": "cancelled"},
                    )
                    self.assertTrue(concurrent_res["deleted"])
                    self.assertEqual(concurrent_res["message"], "Đã huỷ và xoá job Flow.")


if __name__ == "__main__":
    unittest.main()
