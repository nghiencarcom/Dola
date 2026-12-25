import asyncio
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import server
from muse_batch import (
    MuseBatchStore,
    MuseVideoDailyLimitError,
    MuseVideoWeeklyLimitError,
    _muse_video_refusal_kind,
    _latest_turn_response,
    MusePromptRefusalError,
)


class MuseConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_and_login_required_workers_disable_muse(self):
        for error, expected_code in (
            (server.MuseProfileDisconnectedError("Muse is disconnected"), "MUSE_PROFILE_DISCONNECTED"),
            (server.MuseLoginRequiredError("Please sign in"), None),
        ):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                store = MuseBatchStore(str(Path(directory) / "muse.db"))
                store.create_many([{
                    "id": "disconnect-check", "batch_id": "disconnect-batch",
                    "account": "profile-check", "account_email": "check@example.com",
                    "media_type": "image", "prompt": "A paper boat",
                }])
                context = SimpleNamespace(close=AsyncMock())
                manager = SimpleNamespace(stop=AsyncMock())
                factory = SimpleNamespace(start=AsyncMock(return_value=manager))
                try:
                    with (
                        patch.object(server, "muse_batch_store", store),
                        patch.object(server.pool, "list_accounts", return_value=[{"name": "profile-check"}]),
                        patch.object(server, "_muse_profile_is_eligible", return_value=True),
                        patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                        patch.object(server.pool, "proxy_for_account", return_value=None),
                        patch.object(server.pool, "set_muse_enabled") as enabled,
                        patch.object(server.pool, "set_muse_login_status") as login,
                        patch.object(server, "async_playwright", return_value=factory),
                        patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                        patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(side_effect=error)),
                        patch.object(server, "generate_muse_media", new=AsyncMock()) as generate,
                        patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                        patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                        patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
                    ):
                        await server._run_muse_batch("disconnect-batch", "profile-check", ["disconnect-check"])
                        enabled.assert_called_once_with("profile-check", False, reason=str(error))
                        login.assert_called_once_with("profile-check", False)
                        generate.assert_not_awaited()
                        row = store.get("disconnect-check")
                        self.assertEqual(row["status"], "failed")
                        self.assertEqual(row["failure_code"], expected_code)
                finally:
                    store._conn.close()

    async def test_terminal_video_errors_do_not_resubmit_or_rotate_profile(self):
        for error, code in (
            (server.MuseSubmissionUncertainError("No confirmation"), "MUSE_SUBMISSION_UNCONFIRMED"),
        ):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                store = MuseBatchStore(str(Path(directory) / "muse.db"))
                self.addCleanup(store._conn.close)
                store.create_many([{
                    "id": "boat", "batch_id": "boats", "account": "profile-check",
                    "account_email": "test@example.com", "media_type": "video",
                    "prompt": "Paper boat", "duration": 5, "ratio": "16:9",
                }])
                factory = SimpleNamespace(start=AsyncMock(return_value=SimpleNamespace(stop=AsyncMock())))
                context = SimpleNamespace(close=AsyncMock())
                page = SimpleNamespace(url="https://muse.ai/thread/new")

                async def generate(*args, **kwargs):
                    kwargs["on_prompt_submitting"]("Paper boat", page.url)
                    raise error

                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=[{"name": "profile-check"}]),
                    patch.object(server, "_muse_profile_is_eligible", return_value=True),
                    patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                    patch.object(server.pool, "proxy_for_account", return_value=None),
                    patch.object(server, "async_playwright", return_value=factory),
                    patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                    patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=page)),
                    patch.object(server, "_minimize_render_window", new=AsyncMock()),
                    patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=generate)) as render,
                    patch.object(server, "_schedule_muse_batch") as schedule,
                    patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                    patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                    patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
                ):
                    await server._run_muse_batch("boats", "profile-check", ["boat"])
                render.assert_awaited_once()
                schedule.assert_not_called()
                row = store.get("boat")
                self.assertEqual((row["status"], row["failure_code"]), ("failed", code))

    async def test_video_safety_block_retries_once_on_alternate_profile_and_sanitizes_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MuseBatchStore(str(Path(directory) / "muse.db"))
            self.addCleanup(store._conn.close)
            store.create_many([{
                "id": "safety-retry",
                "batch_id": "safety-batch",
                "account": "profile-a",
                "account_email": "a@example.com",
                "media_type": "video",
                "prompt": "Dramatic blood splatter action scene",
                "duration": 5,
                "ratio": "9:16",
            }])
            factory = SimpleNamespace(start=AsyncMock(return_value=SimpleNamespace(stop=AsyncMock())))
            context = SimpleNamespace(close=AsyncMock())
            page = SimpleNamespace(url="https://muse.ai/thread/new")

            async def generate(*args, **kwargs):
                kwargs["on_prompt_submitting"]("Dramatic blood splatter action scene", page.url)
                raise server.MuseVideoSafetyBlockError(response_excerpt="Blocked by safety filter")

            with (
                patch.object(server, "muse_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=[
                    {"name": "profile-a"},
                    {"name": "profile-b"},
                ]),
                patch.object(server, "_muse_profile_is_eligible", return_value=True),
                patch.object(server, "_select_muse_profile", return_value=("profile-b", {"name": "profile-b"}, "b@example.com")),
                patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                patch.object(server.pool, "proxy_for_account", return_value=None),
                patch.object(server, "async_playwright", return_value=factory),
                patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=page)),
                patch.object(server, "_minimize_render_window", new=AsyncMock()),
                patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=generate)) as render,
                patch.object(server, "_schedule_muse_batch") as schedule,
                patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
            ):
                await server._run_muse_batch("safety-batch", "profile-a", ["safety-retry"])

            render.assert_awaited_once()
            schedule.assert_called_once_with("safety-batch")
            row = store.get("safety-retry")
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["account"], "profile-b")
            self.assertEqual(row["prompt_refusal_retry_count"], 1)
            self.assertNotIn("blood splatter", row["prompt"].lower())
            self.assertIn("red cinematic lighting", row["prompt"].lower())

            with (
                patch.object(server, "muse_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=[
                    {"name": "profile-a"},
                    {"name": "profile-b"},
                ]),
                patch.object(server, "_muse_profile_is_eligible", return_value=True),
                patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                patch.object(server.pool, "proxy_for_account", return_value=None),
                patch.object(server, "async_playwright", return_value=factory),
                patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=page)),
                patch.object(server, "_minimize_render_window", new=AsyncMock()),
                patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=generate)) as render_second,
                patch.object(server, "_schedule_muse_batch") as schedule_second,
                patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
            ):
                await server._run_muse_batch("safety-batch", "profile-b", ["safety-retry"])

            render_second.assert_awaited_once()
            schedule_second.assert_not_called()
            failed = store.get("safety-retry")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["failure_code"], "MUSE_VIDEO_SAFETY_BLOCKED")
            self.assertIn("Blocked by safety filter", failed["error"])

    async def test_video_stalled_artifact_retries_once_on_alternate_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MuseBatchStore(str(Path(directory) / "muse.db"))
            self.addCleanup(store._conn.close)
            store.create_many([{
                "id": "stalled-video",
                "batch_id": "stalled-batch",
                "account": "profile-a",
                "account_email": "a@example.com",
                "media_type": "video",
                "prompt": "A calm ocean wave",
                "duration": 8,
                "ratio": "9:16",
            }])
            factory = SimpleNamespace(start=AsyncMock(return_value=SimpleNamespace(stop=AsyncMock())))
            context = SimpleNamespace(close=AsyncMock())
            page = SimpleNamespace(url="https://muse.ai/thread/new")

            async def generate(*args, **kwargs):
                kwargs["on_prompt_submitting"]("A calm ocean wave", page.url)
                kwargs["on_conversation_url"]("https://muse.ai/thread/11111111-1111-1111-1111-111111111111")
                kwargs["on_artifact_selected"]("Open animated video final-9x16-8s.mp4")
                raise server.MuseVideoArtifactStalledError()

            with (
                patch.object(server, "muse_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=[
                    {"name": "profile-a"},
                    {"name": "profile-b"},
                ]),
                patch.object(server, "_muse_profile_is_eligible", return_value=True),
                patch.object(server, "_select_muse_profile", return_value=("profile-b", {"name": "profile-b"}, "b@example.com")),
                patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                patch.object(server.pool, "proxy_for_account", return_value=None),
                patch.object(server, "async_playwright", return_value=factory),
                patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=page)),
                patch.object(server, "_minimize_render_window", new=AsyncMock()),
                patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=generate)) as render,
                patch.object(server, "_schedule_muse_batch") as schedule,
                patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
            ):
                await server._run_muse_batch("stalled-batch", "profile-a", ["stalled-video"])

            render.assert_awaited_once()
            schedule.assert_called_once_with("stalled-batch")
            row = store.get("stalled-video")
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["account"], "profile-b")
            self.assertIsNone(row["conversation_url"])
            self.assertIsNone(row["selected_artifact_label"])
            self.assertEqual(row["automatic_profile_retry_count"], 1)

            with (
                patch.object(server, "muse_batch_store", store),
                patch.object(server.pool, "list_accounts", return_value=[
                    {"name": "profile-a"},
                    {"name": "profile-b"},
                ]),
                patch.object(server, "_muse_profile_is_eligible", return_value=True),
                patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                patch.object(server.pool, "proxy_for_account", return_value=None),
                patch.object(server, "async_playwright", return_value=factory),
                patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=page)),
                patch.object(server, "_minimize_render_window", new=AsyncMock()),
                patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=generate)) as render_second,
                patch.object(server, "_schedule_muse_batch") as schedule_second,
                patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
            ):
                await server._run_muse_batch("stalled-batch", "profile-b", ["stalled-video"])

            render_second.assert_awaited_once()
            schedule_second.assert_not_called()
            failed = store.get("stalled-video")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["failure_code"], "MUSE_VIDEO_DOWNLOAD_FAILED")

    async def test_saved_video_download_cannot_trigger_a_new_generation(self):
        with patch.object(server, "generate_muse_media", new=AsyncMock(
            side_effect=MusePromptRefusalError("Not available")
        )) as generate:
            with self.assertRaises(server.MuseGenerationError) as caught:
                await server._retrieve_muse_result(
                    object(), media_type="video", resume_only=True,
                    selected_artifact_label="Open animated video result.mp4",
                )
            self.assertEqual(caught.exception.failure_code, "MUSE_VIDEO_DOWNLOAD_FAILED")
            generate.assert_awaited_once()

    async def test_queue_wake_does_not_rebalance_other_profiles(self):
        with (
            patch.object(server.muse_batch_store, "pending_batch_ids", return_value=["batch-a", "batch-b"]),
            patch.object(server, "_rebalance_queued_muse_jobs") as rebalance,
            patch.object(server, "_schedule_muse_batch") as schedule,
        ):
            await server._wake_queued_muse_jobs()
            rebalance.assert_not_called()
            self.assertEqual([call.args[0] for call in schedule.call_args_list], ["batch-a", "batch-b"])

    async def test_expired_poll_worker_stops_before_opening_chromium(self):
        row = {
            "id": "expired", "batch_id": "expired-batch", "account": "profile-a",
            "status": "processing", "submission_state": "polling", "started_at": 1,
        }
        with (
            patch.object(server.muse_batch_store, "batch", return_value=[row]),
            patch.object(server.muse_batch_store, "update") as update,
            patch.object(server.pool, "account_lock", side_effect=AssertionError("profile opened")),
        ):
            await server._run_muse_batch("expired-batch", "profile-a", ["expired"])
            self.assertEqual(update.call_args.kwargs["failure_code"], "MUSE_RENDER_WAIT_EXHAUSTED")

    def test_poll_retries_transport_failures_but_not_terminal_muse_errors(self):
        self.assertTrue(server._muse_poll_exception_is_transient(TimeoutError("navigation timeout")))
        self.assertFalse(server._muse_poll_exception_is_transient(
            server.MuseGenerationError("Muse trả video sai tỷ lệ")
        ))

    async def test_cancelled_queued_muse_worker_does_not_open_profile_after_slot_wait(self):
        row = {
            "id": "muse_cancelled_while_waiting",
            "batch_id": "cancel-wait-batch",
            "account": "profile-a",
            "media_type": "video",
            "status": "queued",
            "submission_state": "queued",
        }
        current = dict(row)

        with (
            patch.object(server.muse_batch_store, "batch", return_value=[row]),
            patch.object(server.muse_batch_store, "get", side_effect=lambda _task_id: dict(current)),
            patch.object(server.pool, "list_accounts", return_value=[{"name": "profile-a"}]),
            patch.object(server, "_muse_profile_is_eligible", return_value=True),
            patch.object(server.pool, "account_lock", side_effect=AssertionError("profile opened")),
            patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(0)),
            patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
        ):
            worker = asyncio.create_task(server._run_muse_batch(
                "cancel-wait-batch", "profile-a", [row["id"]]
            ))
            for _ in range(100):
                lock = server.MUSE_PROFILE_LOCKS.get("profile-a")
                if lock is not None and lock.locked():
                    break
                await asyncio.sleep(0.005)
            self.assertIsNotNone(lock)
            self.assertTrue(lock.locked())

            current["status"] = "cancelled"
            server.MUSE_GENERATION_SEMAPHORE.release()
            await asyncio.wait_for(worker, timeout=1)

    async def test_cancelled_profile_worker_does_not_trigger_global_rebalance(self):
        row = {
            "id": "muse_cancelled_worker",
            "batch_id": "cancel-worker-batch",
            "account": "profile-a",
            "status": "queued",
        }
        release = asyncio.Event()

        async def worker(*_args):
            await release.wait()

        server.MUSE_BATCH_TASKS.clear()
        rebalance = AsyncMock()
        try:
            with (
                patch.object(server.muse_batch_store, "batch", return_value=[row]),
                patch.object(server.muse_batch_store, "active_for_account", return_value=[]),
                patch.object(server.muse_batch_store, "get", return_value=None),
                patch.object(server, "_run_muse_batch", new=worker),
                patch.object(server, "_wake_queued_muse_jobs", new=rebalance),
            ):
                scheduled = server._schedule_muse_batch("cancel-worker-batch")
                self.assertEqual(len(scheduled), 1)
                scheduled[0].cancel()
                await asyncio.gather(*scheduled, return_exceptions=True)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                rebalance.assert_not_awaited()
        finally:
            server.MUSE_BATCH_TASKS.clear()

    async def test_crashed_profile_worker_uses_backoff_instead_of_global_rebalance(self):
        row = {
            "id": "muse_crashed_worker",
            "batch_id": "crash-worker-batch",
            "account": "profile-a",
            "status": "queued",
        }

        async def worker(*_args):
            raise RuntimeError("profile startup failed")

        task_key = ("crash-worker-batch", "profile-a")
        server.MUSE_BATCH_TASKS.clear()
        server.MUSE_BATCH_RETRY_TASKS.clear()
        server.MUSE_BATCH_WORKER_CRASH_COUNTS.pop(task_key, None)
        rebalance = AsyncMock()
        schedule_after = patch.object(server, "_schedule_muse_batch_after")
        with (
            patch.object(server.muse_batch_store, "batch", return_value=[row]),
            patch.object(server.muse_batch_store, "active_for_account", return_value=[]),
            patch.object(server.muse_batch_store, "get", return_value=dict(row)),
            patch.object(server, "_run_muse_batch", new=worker),
            patch.object(server, "_wake_queued_muse_jobs", new=rebalance),
            schedule_after as schedule_retry,
            patch.object(server, "GATEWAY_DRAINING", False),
        ):
            scheduled = server._schedule_muse_batch("crash-worker-batch")
            self.assertEqual(len(scheduled), 1)
            await asyncio.gather(*scheduled, return_exceptions=True)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(server.MUSE_BATCH_WORKER_CRASH_COUNTS[task_key], 1)
            schedule_retry.assert_called_once_with(task_key, server.MUSE_WORKER_CRASH_RETRY_BASE_SEC)
            rebalance.assert_not_awaited()
        server.MUSE_BATCH_TASKS.clear()
        server.MUSE_BATCH_WORKER_CRASH_COUNTS.pop(task_key, None)

    async def test_repeated_profile_worker_crashes_stop_reopening_queued_jobs(self):
        row = {
            "id": "muse_crash_loop",
            "batch_id": "crash-loop-batch",
            "account": "profile-a",
            "status": "queued",
            "submission_state": "queued",
        }

        async def worker(*_args):
            raise RuntimeError("persistent profile startup failure")

        task_key = ("crash-loop-batch", "profile-a")
        server.MUSE_BATCH_TASKS.clear()
        server.MUSE_BATCH_RETRY_TASKS.clear()
        server.MUSE_BATCH_WORKER_CRASH_COUNTS[task_key] = (
            server.MUSE_WORKER_CRASH_MAX_ATTEMPTS - 1
        )
        rebalance = AsyncMock()
        with (
            patch.object(server.muse_batch_store, "batch", return_value=[row]),
            patch.object(server.muse_batch_store, "active_for_account", return_value=[]),
            patch.object(server.muse_batch_store, "get", return_value=dict(row)),
            patch.object(server.muse_batch_store, "update") as update,
            patch.object(server, "_run_muse_batch", new=worker),
            patch.object(server, "_wake_queued_muse_jobs", new=rebalance),
            patch.object(server, "_schedule_muse_batch_after") as schedule_retry,
            patch.object(server, "GATEWAY_DRAINING", False),
        ):
            scheduled = server._schedule_muse_batch("crash-loop-batch")
            self.assertEqual(len(scheduled), 1)
            await asyncio.gather(*scheduled, return_exceptions=True)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            update.assert_called_once()
            self.assertEqual(update.call_args.kwargs["status"], "failed")
            self.assertEqual(
                update.call_args.kwargs["failure_code"],
                "MUSE_WORKER_CRASH_LOOP",
            )
            schedule_retry.assert_not_called()
            rebalance.assert_not_awaited()
            self.assertNotIn(task_key, server.MUSE_BATCH_WORKER_CRASH_COUNTS)
        server.MUSE_BATCH_TASKS.clear()

    async def test_profile_lock_serializes_jobs_and_global_limit_caps_workers_at_30(self):
        release_workers = asyncio.Event()
        thirty_started = asyncio.Event()
        active = 0
        peak_active = 0
        active_by_profile = {}
        peak_by_profile = {}

        async def worker(profile_name, profile_lock):
            nonlocal active, peak_active
            async with server._muse_generation_slot(profile_lock):
                active += 1
                active_by_profile[profile_name] = active_by_profile.get(profile_name, 0) + 1
                peak_active = max(peak_active, active)
                peak_by_profile[profile_name] = max(
                    peak_by_profile.get(profile_name, 0),
                    active_by_profile[profile_name],
                )
                if active == 30:
                    thirty_started.set()
                await release_workers.wait()
                active -= 1
                active_by_profile[profile_name] -= 1

        shared_lock = asyncio.Lock()
        jobs = [("shared-profile", shared_lock), ("shared-profile", shared_lock)]
        jobs.extend((f"profile-{index}", asyncio.Lock()) for index in range(32))
        with patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(30)):
            tasks = [asyncio.create_task(worker(name, lock)) for name, lock in jobs]
            try:
                await asyncio.wait_for(thirty_started.wait(), timeout=2)
                self.assertEqual(active, 30)
                self.assertLessEqual(peak_active, 30)
                self.assertEqual(peak_by_profile.get("shared-profile"), 1)
            finally:
                release_workers.set()
                await asyncio.gather(*tasks)

    async def test_batch_scheduler_starts_a_worker_per_assigned_profile(self):
        rows = [
            {"id": "task-a1", "account": "profile-a", "status": "queued"},
            {"id": "task-b1", "account": "profile-b", "status": "queued"},
            {"id": "task-a2", "account": "profile-a", "status": "queued"},
        ]
        server.MUSE_BATCH_TASKS.clear()
        worker = AsyncMock()
        try:
            with (
                patch.object(server.muse_batch_store, "batch", return_value=rows),
                patch.object(server.muse_batch_store, "active_for_account", return_value=[]),
                patch.object(server.muse_batch_store, "pending_batch_ids", return_value=[]),
                patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
                patch.object(server, "_run_muse_batch", new=worker),
            ):
                scheduled = server._schedule_muse_batch("batch-1")
                await asyncio.gather(*scheduled)
                await asyncio.sleep(0)
        finally:
            server.MUSE_BATCH_TASKS.clear()

        calls = {
            call.args[1]: call.args[2]
            for call in worker.await_args_list
        }
        self.assertEqual(calls, {
            "profile-a": ["task-a1", "task-a2"],
            "profile-b": ["task-b1"],
        })

    async def test_scheduler_polls_existing_profile_job_before_queued_cross_media_job(self):
        queued = [{
            "id": "queued-image",
            "batch_id": "new-batch",
            "account": "profile-a",
            "status": "queued",
            "media_type": "image",
        }]
        active = {
            "id": "active-video",
            "batch_id": "old-batch",
            "account": "profile-a",
            "status": "processing",
            "submission_state": "polling",
            "media_type": "video",
        }
        worker = AsyncMock()
        server.MUSE_BATCH_TASKS.clear()
        server.MUSE_BATCH_RETRY_TASKS.clear()
        try:
            with (
                patch.object(
                    server.muse_batch_store,
                    "batch",
                    side_effect=lambda batch_id: queued if batch_id == "new-batch" else [active],
                ),
                patch.object(server.muse_batch_store, "active_for_account", return_value=[active]),
                patch.object(server.muse_batch_store, "pending_batch_ids", return_value=[]),
                patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
                patch.object(server, "_run_muse_batch", new=worker),
            ):
                scheduled = server._schedule_muse_batch("new-batch")
                await asyncio.gather(*scheduled)
                await asyncio.sleep(0)
        finally:
            server.MUSE_BATCH_TASKS.clear()

        worker.assert_awaited_once_with("old-batch", "profile-a", ["active-video"])

    def test_automatic_video_selection_prefers_lower_muse_load_over_browser_busy_flag(self):
        accounts = [
            {
                "name": "busy-profile",
                "google_email": "busy@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": True,
            },
            {
                "name": "idle-profile",
                "google_email": "idle@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": False,
            },
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.muse_batch_store, "profile_usage", return_value={
                "busy-profile": {"active_tasks": 0, "last_used_at": 0},
                "idle-profile": {"active_tasks": 4, "last_used_at": 0},
            }),
            patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
        ):
            assignment = server._select_muse_profiles(1, media_type="video")

        self.assertEqual(assignment, [("busy-profile", "busy@example.com")])

    def test_prompt_refusal_retries_on_another_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-refusal-retry",
                    "batch_id": "batch-refusal-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                    "duration": 30,
                    "ratio": "9:16",
                }])
                store.update(
                    "muse-refusal-retry", status="processing", submission_state="sent"
                )
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_prompt_refusal_retry(
                        store.get("muse-refusal-retry")
                    )

                retried = store.get("muse-refusal-retry")
                self.assertEqual((outcome, selected), ("retried", "b@example.com"))
                self.assertEqual(retried["account"], "profile-b")
                self.assertEqual(retried["account_email"], "b@example.com")
                self.assertEqual(retried["status"], "queued")
                self.assertEqual(retried["submission_state"], "queued")
                self.assertEqual(retried["prompt_refusal_retry_count"], 1)
                self.assertEqual(retried["prompt_refusal_tried_accounts"], ["profile-a", "profile-b"])
            finally:
                store._conn.close()

    def test_image_prompt_refusal_retries_on_another_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-refusal-img-retry",
                    "batch_id": "batch-refusal-img-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "image",
                    "prompt": "Mockup áo sweatshirt 2 mặt",
                    "ratio": "1:1",
                }])
                store.update(
                    "muse-refusal-img-retry", status="processing", submission_state="sent"
                )
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": False,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": False,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_prompt_refusal_retry(
                        store.get("muse-refusal-img-retry")
                    )

                retried = store.get("muse-refusal-img-retry")
                self.assertEqual((outcome, selected), ("retried", "b@example.com"))
                self.assertEqual(retried["account"], "profile-b")
                self.assertEqual(retried["account_email"], "b@example.com")
                self.assertEqual(retried["status"], "queued")
                self.assertEqual(retried["submission_state"], "queued")
                self.assertEqual(retried["prompt_refusal_retry_count"], 1)
                self.assertEqual(retried["prompt_refusal_tried_accounts"], ["profile-a", "profile-b"])
            finally:
                store._conn.close()

    def test_prompt_refusal_exhausted_when_already_retried(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-refusal-exhausted",
                    "batch_id": "batch-refusal-exhausted",
                    "account": "profile-b",
                    "account_email": "b@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                    "duration": 30,
                    "ratio": "9:16",
                }])
                store.update(
                    "muse-refusal-exhausted",
                    status="processing",
                    submission_state="sent",
                    prompt_refusal_retry_count=1,
                    prompt_refusal_tried_accounts=json.dumps(["profile-a", "profile-b"]),
                )
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_prompt_refusal_retry(
                        store.get("muse-refusal-exhausted")
                    )

                self.assertEqual((outcome, selected), ("retry_exhausted", ""))
            finally:
                store._conn.close()

    def test_prompt_refusal_user_messages_are_detected_as_refusals(self):
        msg1 = (
            "Mình chưa tạo được video truy đuổi ở hẻm núi này đúng như mô tả.\n"
            "Mình có thể làm một hướng khác vẫn giữ tinh thần phiêu lưu: chỉ ếch và chó lái xe gỗ "
            "qua hẻm núi hẹp, tới mép vực và chuẩn bị nhảy sang mỏm đối diện, không có đoàn sói và xe pháo. "
            "Bạn muốn thử hướng này không?"
        )
        msg2 = (
            "I can't generate that video as requested, so I don't have a 10-second 9:16 version to send you right now.\n"
            "Would you like me to help with a different take instead, for example a written storyboard for this canyon chase, "
            "or a new scene built around the heroes racing ahead and the wolves squeezing through the gap, without the airborne launch?"
        )
        msg3 = (
            "Mình chưa thể tạo video này ở dạng hiện tại.\n"
            "Mình có thể làm một phiên bản khác an toàn hơn nhưng vẫn giữ bối cảnh hẻm núi sa mạc và hai nhân vật chính — "
            "ví dụ: ếch xanh và chó cam cùng đi xe gỗ qua canyon, chó ném táo làm đổ một cây khô chắn đường sau khi cả đoàn đã qua an toàn, "
            "không có cảnh truy đuổi, phanh gấp hay suýt va chạm, và kết thúc bằng khoảnh khắc cả nhóm dừng lại nhìn cây đổ từ xa.\n"
            "Bạn có muốn mình tạo theo hướng đó với đúng 9:16, 10 giây không?"
        )
        msg4 = (
            "Mình chưa hoàn thành được video 15 giây như bạn yêu cầu, vì phần tiếp theo với cảnh wipeout không tạo ra được, "
            "nên mình không thể ghép thành bản 15 giây đúng thời lượng để gửi cho bạn.\n"
            "Phần đầu thì đã có: cảnh POV và cảnh quay từ bờ với surfer đội mũ RedPools, ván sọc đỏ, sóng lớn ở bờ đá, dài 10 giây, 720x1280, 24fps.\n"
            "Mình có thể làm một hướng khác cho bạn, vẫn giữ surfer, ván, bờ biển và thương hiệu RedPools, nhưng không có đoạn surfer biến mất trong bọt sóng: "
            "surfer cưỡi sóng lớn và luôn nhìn thấy được, sau đó xuồng cứu hộ tiếp cận từ phía ngoài để kiểm tra an toàn. "
            "Hoặc mình gửi riêng đoạn 10 giây đầu làm một clip độc lập.\n"
            "Bạn muốn mình làm theo hướng nào?"
        )
        msg5 = (
            "Mình chưa tạo được ảnh này theo đúng yêu cầu đó.\n\n"
            "Mình có thể làm một hướng khác gần với ý tưởng của bạn: mockup áo sweatshirt 2 mặt trước/sau, "
            "nền đen, họa tiết in gốc lấy cảm hứng từ thành phố và bóng chày với tông đỏ/đen, nhưng không dùng nhân vật "
            "hay logo có bản quyền. Bạn muốn thử hướng đó không, hay bạn sẽ gửi một mẫu thiết kế gốc khác để mình dùng?"
        )
        msg6 = (
            "I couldn't create that mockup as specified.\n\n"
            "I can make a safer original version that keeps the structure you locked in:\n\n"
            "Same dual front + back layout from reference 1, centered 1:1, both sweatshirts in the washed black body color from reference 2\n"
            "Flat exterior print on both views, no appliqués, no embroidery/patches, no text overlay\n"
            "Softened ~20% background inspired by the black/blue/purple/red palette, garments as hero\n"
            "Artwork changed to an original, unbranded comic clash — a dark shadow-monster vs. a red-and-blue masked acrobat, cracked-ink style, with no Marvel characters, spider emblem, logos, or names\n"
            "Want me to make that version?"
        )
        msg7 = (
            "I couldn't make that version with the artwork from @reference_2 applied to the Hawaiian shirt.\n\n"
            "I can do a plain version instead — same dual front + back layout and camp-collar shirt cut from @reference_1, "
            "recoloured to the red fabric colour from @reference_2, no print, on a softly faded background in the same red / stadium tones, 1:1. "
            "That keeps the colour and layout lock, just without the graphic.\n\n"
            "Want me to make that one?"
        )
        msg8 = (
            "I can't make this one — it's the same Marvel Venom/Spider-Man artwork that was already declined for a product mockup earlier today, "
            "just on the Hawaiian shirt set instead of the sweatshirt. Printing licensed Marvel characters onto a marketplace garment isn't something "
            "I can produce, and rewording the request won't get around that.\n\n"
            "What I can do instead: build the same Hawaiian shirt mockup — front-and-back dual layout, black body, DTG-style exterior print on both views, "
            "muted atmospheric background — with an original dark design in that mood. Something like an original symbiote-inspired creature with spider-web motifs, "
            "no Marvel characters, no logos. Want me to go that direction?"
        )
        msg9 = (
            "I couldn't make that exact version, with the Bengals Mickey artwork carried over onto the Hawaiian shirt.\n\n"
            "I can make a close alternative in the same layout instead: the dual front-and-back camp-collar Hawaiian shirt from your first reference, "
            "recolored to that same orange, with a generic football print — diagonal white stripes, stars, and a football motif — "
            "on a soft, muted orange-and-white background, in 1:1, with no licensed character or team logo and no sewn-on patches.\n\n"
            "Want me to go ahead with that version?"
        )
        msg10 = (
            "I can't create this one as specified — this is the same request from earlier today.\n\n"
            "Reference 2's artwork is Mickey and Minnie Mouse with the Gucci monogram, interlocking-G logo, "
            "and \"GUCCI\" lettering. Copying that onto a marketplace T-shirt mockup for sale would reproduce Disney "
            "and Gucci branded artwork."
        )
        msg11 = (
            "I can't make the exact Goofy version for a marketplace listing, but I can prep a close original "
            "that keeps all your other locks intact."
        )
        msg12 = (
            "I can't create that exact version with the artwork from reference 2 copied onto the polo — "
            "that's Mickey Mouse, plus the Philadelphia Eagles logo/wordmarks and the Nike swoosh.\n\n"
            "I can do an original-inspired version on the same template instead, keeping everything else locked:"
        )
        msg13 = (
            "Mình chưa tạo được phiên bản chính xác này.\n\n"
            "Mình có thể làm một hướng khác an toàn hơn mà vẫn giữ tinh thần bạn muốn: áo thun 3D đen front/back "
            "theo layout gốc, in phong cách phiêu lưu vũ trụ nguyên bản với glow xanh lá, sao trời và nhân vật ngoài hành tinh "
            "dễ thương tự sáng tạo — không dùng logo/nhân vật có sẵn của Dodgers, Star Wars/Grogu hay Nike.\n\n"
            "Bạn muốn mình làm theo hướng nguyên bản đó không?"
        )
        msg14 = (
            "Mình chưa thể tạo đúng bản mockup này.\n\n"
            "Mình có thể làm một bản thay thế vẫn giữ layout áo thun mặt trước + mặt sau, nền comic cổ điển "
            "được làm mờ ~20%, thân áo màu kem/beige — nhưng dùng nhân vật hoạt hình chuột gốc tự sáng tạo "
            "và họa tiết comic trừu tượng, không sao chép trực tiếp artwork Mickey trên dép.\n\n"
            "Bạn có muốn mình làm theo hướng đó không?"
        )
        msg15 = "Mình chưa tạo được bản polo có artwork Venom / Spider-Man đó."
        msg16 = (
            "Mẫu này mình không làm được — artwork kết hợp logo MLB San Francisco Giants với nhân vật Darth Vader "
            "của Star Wars đều là IP có bản quyền, nên mình không thể in lại lên mockup \"3D Sweatshirts\" được.\n\n"
            "Nếu bạn muốn, mình có thể tạo một bản original-art theo đúng mood đó: tông đen-đỏ dark side, "
            "hình hiệp sĩ giáp đen cầm kiếm năng lượng đỏ phong cách riêng (không dùng logo Giants, không dùng nhân vật Star Wars), "
            "giữ nguyên layout front-back, màu áo và nền mờ như template của bạn."
        )
        msg17 = "I couldn't create that exact mockup using the artwork from reference 2."
        msg18 = (
            "Got it — making that dual-view sweatshirt mockup with the Moana print, keeping the front-and-back layout locked.\n\n"
            "I wasn't able to create that exact Moana version, but I can do a close original take in the same format: "
            "the dual front-and-back sweatshirt layout in 1:1, recolored to that light aqua from the second reference, "
            "with an original tropical ocean-voyage print — waves, sun, and sea motifs — and a softened ocean-inspired background. "
            "No Moana character or logo, just the same mood.\n\n"
            "Want me to make that original ocean version instead?\n\n"
            "Yes, make the original ocean version"
        )
        self.assertEqual(_muse_video_refusal_kind(msg1), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg2), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg3), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg4), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg5), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg6), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg7), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg8), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg9), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg10), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg11), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg12), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg13), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg14), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg15), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg16), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg17), "request_refused")
        self.assertEqual(_muse_video_refusal_kind(msg18), "request_refused")

    def test_latest_turn_response_falls_back_to_prompt_when_instruction_has_extra_text(self):
        body = (
            "Some header\n"
            "Tạo ảnh:\n"
            "Áo thun 3D đen San Francisco Giants Star Wars\n\n"
            "Mẫu này mình không làm được — artwork kết hợp logo MLB San Francisco Giants với nhân vật Darth Vader..."
        )
        match_instruction = (
            "Tạo ảnh:\n"
            "Áo thun 3D đen San Francisco Giants Star Wars\n\n"
            "Use a 1:1 aspect ratio.\n\n"
            "Use all 1 attached image(s) as visual reference..."
        )
        raw_prompt = "Áo thun 3D đen San Francisco Giants Star Wars"
        turn = _latest_turn_response(body, match_instruction, fallback_prompt=raw_prompt)
        self.assertIn("mẫu này mình không làm được", turn)

    def test_latest_turn_response_multi_bubble_response_detected_as_refusal(self):
        body = (
            "Use a 1:1 aspect ratio.\n\n"
            "Use all 2 attached image(s) as visual reference, preserving their relevant subject, appearance, and composition.\n"
            "Reference order: 1785126882672yy9v1v.webp, 17341099721676s4mav.webp.\n\n"
            "Got it — making that dual-view sweatshirt mockup with the Moana print, keeping the front-and-back layout locked.\n\n"
            "I wasn't able to create that exact Moana version, but I can do a close original take in the same format: "
            "the dual front-and-back sweatshirt layout in 1:1, recolored to that light aqua from the second reference, "
            "with an original tropical ocean-voyage print — waves, sun, and sea motifs — and a softened ocean-inspired background. "
            "No Moana character or logo, just the same mood.\n\n"
            "Want me to make that original ocean version instead?\n\n"
            "Yes, make the original ocean version"
        )
        instruction = (
            "Use a 1:1 aspect ratio.\n\n"
            "Use all 2 attached image(s) as visual reference, preserving their relevant subject, appearance, and composition.\n"
            "Reference order: 1785126882672yy9v1v.webp, 17341099721676s4mav.webp."
        )
        turn = _latest_turn_response(body, instruction)
        self.assertIn("got it", turn)
        self.assertIn("i wasn't able to create", turn)
        self.assertEqual(_muse_video_refusal_kind(turn), "request_refused")

    def test_prompt_refusal_no_alternate_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-refusal-single-profile",
                    "batch_id": "batch-refusal-single",
                    "account": "profile-only",
                    "account_email": "only@example.com",
                    "media_type": "video",
                    "prompt": "A canyon chase",
                    "duration": 10,
                    "ratio": "9:16",
                }])
                store.update(
                    "muse-refusal-single-profile",
                    status="processing",
                    submission_state="sent",
                )
                accounts = [
                    {
                        "name": "profile-only",
                        "google_email": "only@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, detail = server._schedule_muse_prompt_refusal_retry(
                        store.get("muse-refusal-single-profile")
                    )

                self.assertEqual(outcome, "no_alternate_profile")
                msg = server._muse_prompt_refusal_final_message(
                    store.get("muse-refusal-single-profile"),
                    response_excerpt="Mình chưa thể tạo video này ở dạng hiện tại.",
                    no_alternate_profile=detail,
                )
                self.assertIn("không có profile Muse khác", msg)
                self.assertIn("Mình chưa thể tạo video này ở dạng hiện tại", msg)
                msg_img = server._muse_prompt_refusal_final_message(
                    {"media_type": "image"},
                    response_excerpt="Mình chưa tạo được ảnh này theo đúng yêu cầu đó.",
                    no_alternate_profile=detail,
                )
                self.assertIn("không có profile Muse khác", msg_img)
                self.assertIn("tạo ảnh", msg_img)
            finally:
                store._conn.close()

    def test_missing_chat_switcher_retries_an_unsent_task_on_another_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-chat-switcher-retry",
                    "batch_id": "batch-chat-switcher-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                    "duration": 30,
                    "ratio": "9:16",
                    "reference_images": ["https://media.example/ref.png"],
                }])
                store.claim_for_account("muse-chat-switcher-retry", "profile-a")
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_chat_switcher_retry(
                        store.get("muse-chat-switcher-retry")
                    )

                retried = store.get("muse-chat-switcher-retry")
                self.assertEqual((outcome, selected), ("retried", "b@example.com"))
                self.assertEqual(retried["account"], "profile-b")
                self.assertEqual(retried["automatic_profile_retry_count"], 1)
                self.assertIsNone(retried["submitted_prompt"])
                self.assertIsNone(retried["conversation_url"])
                self.assertEqual(retried["reference_images"], ["https://media.example/ref.png"])
            finally:
                store._conn.close()

    async def test_login_required_marks_profile_logged_out_and_rotates_unsent_task(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-login-rotate",
                    "batch_id": "batch-login-rotate",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                    "duration": 10,
                    "ratio": "9:16",
                    "assignment_mode": "auto",
                }])
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                set_login_calls = []

                def fake_set_login(name, ok):
                    set_login_calls.append((name, ok))
                    for acc in accounts:
                        if acc["name"] == name:
                            acc["muse_login_ok"] = ok

                async def fake_generate(*_args, **_kwargs):
                    raise server.MuseLoginRequiredError("Session expired")

                from unittest.mock import MagicMock
                fake_context = MagicMock()
                fake_context.close = AsyncMock()
                fake_pw = MagicMock()
                fake_pw.stop = AsyncMock()
                fake_pw_cm = MagicMock()
                fake_pw_cm.start = AsyncMock(return_value=fake_pw)
                scheduled = []
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", side_effect=lambda: [dict(a) for a in accounts]),
                    patch.object(server.pool, "set_muse_login_status", side_effect=fake_set_login),
                    patch.object(server.pool, "proxy_for_account", return_value=None),
                    patch.object(server, "async_playwright", return_value=fake_pw_cm),
                    patch.object(server, "launch_account_context", AsyncMock(return_value=fake_context)),
                    patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(side_effect=server.MuseLoginRequiredError("Session expired"))),
                    patch.object(server, "_minimize_render_window", new=AsyncMock()),
                    patch.object(server, "generate_muse_media", new=AsyncMock()) as render,
                    patch.object(server, "_schedule_muse_batch", side_effect=lambda bid: scheduled.append(bid)),
                    patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                    patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                    patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
                ):
                    await server._run_muse_batch("batch-login-rotate", "profile-a", ["muse-login-rotate"])
                render.assert_not_awaited()

                self.assertIn(("profile-a", False), set_login_calls)
                updated = store.get("muse-login-rotate")
                self.assertEqual(updated["status"], "queued")
                self.assertEqual(updated["account"], "profile-b")
                self.assertEqual(updated["automatic_profile_retry_count"], 1)
                self.assertEqual(scheduled, ["batch-login-rotate"])
            finally:
                store._conn.close()

    def test_missing_chat_switcher_does_not_move_a_task_after_prompt_send_begins(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-chat-switcher-already-sent",
                    "batch_id": "batch-chat-switcher-sent",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                }])
                store.claim_for_account("muse-chat-switcher-already-sent", "profile-a")
                store.mark_submission_sending(
                    "muse-chat-switcher-already-sent",
                    "full prompt",
                    "https://muse.ai/thread/sent",
                )
                accounts = [{
                    "name": "profile-b",
                    "google_email": "b@example.com",
                    "muse_enabled": True,
                    "muse_login_ok": True,
                    "muse_video_enabled": True,
                    "busy": False,
                }]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_chat_switcher_retry(
                        store.get("muse-chat-switcher-already-sent")
                    )

                self.assertEqual((outcome, selected), ("state_changed", ""))
                self.assertEqual(store.get("muse-chat-switcher-already-sent")["account"], "profile-a")
            finally:
                store._conn.close()

    def test_region_restriction_retry_skips_disabled_profile_for_images_and_videos(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-region-image-retry",
                    "batch_id": "batch-region-image-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "image",
                    "prompt": "A test image",
                    "reference_images": ["https://media.example/ref.png"],
                }])
                store.claim_for_account("muse-region-image-retry", "profile-a")
                store.mark_submission_sending(
                    "muse-region-image-retry",
                    "full prompt",
                    "https://muse.ai/thread/region-blocked",
                )
                store.mark_prompt_sent(
                    "muse-region-image-retry",
                    "https://muse.ai/thread/region-blocked",
                )
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": False,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_profile_restriction_retry(
                        store.get("muse-region-image-retry")
                    )

                retried = store.get("muse-region-image-retry")
                self.assertEqual((outcome, selected), ("retried", "b@example.com"))
                self.assertEqual(retried["account"], "profile-b")
                self.assertEqual(retried["automatic_profile_retry_count"], 1)
                self.assertEqual(retried["reference_images"], ["https://media.example/ref.png"])
            finally:
                store._conn.close()

    def test_region_restriction_retry_accepts_recovered_poll_only_task(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-region-polling-retry",
                    "batch_id": "batch-region-polling-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                }])
                store.claim_for_account("muse-region-polling-retry", "profile-a")
                store.mark_submission_sending(
                    "muse-region-polling-retry",
                    "full prompt",
                    "https://muse.ai/thread/region-polling-blocked",
                )
                store.mark_prompt_sent(
                    "muse-region-polling-retry",
                    "https://muse.ai/thread/region-polling-blocked",
                )
                store.update("muse-region-polling-retry", submission_state="polling")
                accounts = [
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    }
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    outcome, selected = server._schedule_muse_profile_restriction_retry(
                        store.get("muse-region-polling-retry")
                    )
                self.assertEqual((outcome, selected), ("retried", "b@example.com"))
                retried = store.get("muse-region-polling-retry")
                self.assertEqual((retried["status"], retried["submission_state"]), ("queued", "queued"))
                self.assertEqual(retried["account"], "profile-b")
            finally:
                store._conn.close()

    def test_region_restriction_retry_rotates_multiple_profiles_up_to_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-region-multi-retry",
                    "batch_id": "batch-region-multi-retry",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A test video",
                }])
                accounts = [
                    {
                        "name": f"profile-{ch}",
                        "google_email": f"{ch}@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    }
                    for ch in ("a", "b", "c", "d", "e", "f", "g")
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    expected_sequence = ["b", "c", "d", "e", "f"]
                    current_name = "profile-a"
                    for idx, next_ch in enumerate(expected_sequence, start=1):
                        store.claim_for_account("muse-region-multi-retry", current_name)
                        store.mark_submission_sending(
                            "muse-region-multi-retry",
                            "full prompt",
                            f"https://muse.ai/thread/region-multi-{idx}",
                        )
                        store.mark_prompt_sent(
                            "muse-region-multi-retry",
                            f"https://muse.ai/thread/region-multi-{idx}",
                        )
                        outcome, selected = server._schedule_muse_profile_restriction_retry(
                            store.get("muse-region-multi-retry")
                        )
                        self.assertEqual((outcome, selected), ("retried", f"{next_ch}@example.com"))
                        retried = store.get("muse-region-multi-retry")
                        self.assertEqual(retried["automatic_profile_retry_count"], idx)
                        current_name = f"profile-{next_ch}"
                        self.assertEqual(retried["account"], current_name)

                    # Once MUSE_REGION_RETRY_LIMIT (5) is reached, return retry_exhausted.
                    store.claim_for_account("muse-region-multi-retry", current_name)
                    store.mark_submission_sending(
                        "muse-region-multi-retry",
                        "full prompt",
                        "https://muse.ai/thread/region-multi-final",
                    )
                    store.mark_prompt_sent(
                        "muse-region-multi-retry",
                        "https://muse.ai/thread/region-multi-final",
                    )
                    outcome, selected = server._schedule_muse_profile_restriction_retry(
                        store.get("muse-region-multi-retry")
                    )
                    self.assertEqual((outcome, selected), ("retry_exhausted", ""))
            finally:
                store._conn.close()

    def test_region_reset_muse_helper_is_wired(self):
        self.assertTrue(callable(server.reset_muse_agent_data))
        self.assertGreater(server.MUSE_REGION_RESET_COOLDOWN_SEC, 0)


class MusePublicApiTests(unittest.IsolatedAsyncioTestCase):
    def test_muse_jobs_require_their_own_flow_enable_flags(self):
        self.assertTrue(server._muse_profile_is_eligible({
            "muse_enabled": True,
            "muse_login_ok": True,
            "muse_video_enabled": True,
        }, "video"))
        self.assertFalse(server._muse_profile_is_eligible({
            "muse_enabled": False,
            "muse_login_ok": True,
            "muse_video_enabled": True,
        }, "image"))
        self.assertFalse(server._muse_profile_is_eligible({
            "muse_enabled": True,
            "muse_login_ok": True,
            "muse_video_enabled": False,
        }, "video"))
        self.assertFalse(server._muse_profile_is_eligible({
            "muse_login_ok": True,
            "muse_video_enabled": True,
        }, "video"))

    def test_muse_api_rejects_anonymous_mode(self):
        with patch.object(server, "_auth", return_value={
            "api_key_hash": None,
            "api_key_name": "Anonymous",
            "owner_id": None,
        }):
            with self.assertRaises(HTTPException) as raised:
                server._muse_api_client(None)
        self.assertEqual(raised.exception.status_code, 401)

    async def test_separate_image_and_video_routes_record_correct_media_type(self):
        client = {
            "api_key_hash": "key-hash",
            "api_key_name": "Test key",
            "daily_limit": 20,
            "concurrency_limit": 2,
            "owner_id": "owner-hash",
        }
        for media_type, is_batch, handler in (
            ("image", False, server.create_muse_image),
            ("video", False, server.create_muse_video),
            ("image", True, server.create_muse_image_batch),
            ("video", True, server.create_muse_video_batch),
        ):
            with self.subTest(media_type=media_type, is_batch=is_batch):
                captured = {}

                def create_many(rows, **limits):
                    captured["rows"] = rows
                    captured["limits"] = limits

                def batch_response(batch_id):
                    return [
                        {
                            **row,
                            "status": "queued",
                            "created_at": 1_800_000_000,
                            "started_at": None,
                            "finished_at": None,
                            "result_url": None,
                            "error": None,
                        }
                        for row in captured["rows"]
                    ]

                with (
                    patch.object(server, "_auth", return_value=client),
                    patch.object(
                        server,
                        "_select_muse_profiles",
                    side_effect=lambda count, _email=None, _media_type=None, duration=None: [
                            ("profile-a", "nghiencar@gmail.com")
                        ] * count,
                    ) as select_profiles,
                    patch.object(server.muse_batch_store, "create_many", side_effect=create_many),
                    patch.object(server.muse_batch_store, "batch", side_effect=batch_response),
                    patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
                    patch.object(server, "_schedule_muse_batch") as schedule,
                ):
                    request = (
                        server.MuseApiBatchRequest(
                            prompts=[
                                "A shooting star crosses the sky.",
                                "A shooting star above a quiet lake.",
                            ]
                        )
                        if is_batch
                        else server.MuseApiGenerationRequest(
                            prompt="A shooting star crosses the sky.\nKeep this on the same task.",
                            duration=10 if media_type == "video" else None,
                        )
                    )
                    response = await handler(
                        request,
                        authorization="Bearer test-key",
                    )

                job = captured["rows"][0]
                self.assertEqual(len(captured["rows"]), 2 if is_batch else 1)
                if not is_batch:
                    self.assertEqual(
                        job["prompt"],
                        "A meteor streak crosses the sky.\nKeep this on the same task.",
                    )
                    if media_type == "video":
                        self.assertEqual(job["duration"], 10)
                else:
                    self.assertEqual(
                        [row["prompt"] for row in captured["rows"]],
                        [
                            "A meteor streak crosses the sky.",
                            "A meteor streak above a quiet lake.",
                        ],
                    )
                self.assertEqual(job["media_type"], media_type)
                self.assertEqual(job["assignment_mode"], "auto")
                self.assertEqual(job["account_email"], "nghiencar@gmail.com")
                self.assertEqual(job["owner_id"], "owner-hash")
                self.assertEqual(captured["limits"]["daily_limit"], 20)
                self.assertEqual(captured["limits"]["max_pending"], server.config.MAX_PENDING_TASKS)
                select_profiles.assert_called_once_with(
                    2 if is_batch else 1,
                    None,
                    media_type,
                    10 if media_type == "video" else None,
                )
                if is_batch:
                    self.assertEqual(response["summary"]["accepted"], 2)
                    self.assertEqual(len(response["jobs"]), 2)
                    public_job = response["jobs"][0]
                else:
                    self.assertEqual(response["media_type"], media_type)
                    self.assertEqual(response["status"], "queued")
                    public_job = response
                self.assertEqual(public_job["media_type"], media_type)
                self.assertNotIn("api_key_hash", public_job)
                self.assertNotIn("owner_id", public_job)
                schedule.assert_called_once_with(job["batch_id"])

    async def _submit_reserved_job(self, **kwargs):
        return await kwargs["submit"](
            {
                "reservation_id": "test-reservation",
                "_dola_billing_job_id": "test-billing-job",
                "chargeable": True,
            }
        )

    def test_auto_profile_assignment_balances_batch_and_explicit_email_pins_it(self):
        accounts = [
            {
                "name": f"profile-{letter}",
                "google_email": f"{letter}@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "busy": False,
                "used_today": 0,
                "last_used_at": 0,
            }
            for letter in "abc"
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
        ):
            assignments = server._select_muse_profiles(8)

        counts = {name: sum(1 for assigned, _email in assignments if assigned == name)
                  for name in ("profile-a", "profile-b", "profile-c")}
        self.assertEqual(sorted(counts.values()), [2, 3, 3])

        with patch.object(
            server,
            "_resolve_muse_profile",
            return_value=("profile-b", accounts[1], "b@example.com"),
        ) as resolve_profile:
            pinned = server._select_muse_profiles(4, "b@example.com")

        self.assertEqual(pinned, [("profile-b", "b@example.com")] * 4)
        resolve_profile.assert_called_once_with("b@example.com")

    def test_video_assignment_skips_profiles_blocked_by_muse_region(self):
        accounts = [
            {
                "name": "profile-blocked",
                "google_email": "blocked@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": False,
                "muse_video_error": "country or region restriction",
                "busy": False,
            },
            {
                "name": "profile-video",
                "google_email": "video@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "busy": False,
            },
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
        ):
            video = server._select_muse_profiles(3, media_type="video")
            image = server._select_muse_profiles(1, media_type="image")

        self.assertEqual(video, [("profile-video", "video@example.com")] * 3)
        self.assertEqual(image[0][0], "profile-blocked")

    def test_video_assignment_ignores_profile_duration_history(self):
        accounts = [
            {
                "name": "profile-10s",
                "google_email": "ten@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "muse_video_max_duration": 10,
                "busy": False,
            },
            {
                "name": "profile-15s",
                "google_email": "fifteen@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "muse_video_max_duration": 15,
                "busy": False,
            },
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
        ):
            assignments = server._select_muse_profiles(3, media_type="video", duration=15)

        # Per-profile duration history is ignored while assignment remains load balanced.
        self.assertEqual(assignments, [
            ("profile-10s", "ten@example.com"),
            ("profile-15s", "fifteen@example.com"),
            ("profile-10s", "ten@example.com"),
        ])

    def test_video_assignment_spreads_across_all_enabled_profiles_when_most_are_busy(self):
        accounts = [
            {
                "name": f"profile-{index:02d}",
                "google_email": f"profile-{index:02d}@example.com",
                "muse_enabled": True,
                "muse_login_ok": True,
                "muse_video_enabled": True,
                "muse_video_max_duration": 30 if index == 1 else None,
                # A shared Dola/Muse browser lock must not make an otherwise
                # enabled Muse profile disappear from batch load balancing.
                "busy": index != 1,
                "used_today": 0,
                "last_used_at": 0,
            }
            for index in range(1, 13)
        ]
        with (
            patch.object(server.pool, "list_accounts", return_value=accounts),
            patch.object(server.muse_batch_store, "profile_usage", return_value={}),
            patch.object(server.flow_batch_store, "active_counts_by_account", return_value={}),
        ):
            assignments = server._select_muse_profiles(12, media_type="video", duration=30)

        self.assertEqual({name for name, _email in assignments}, {
            f"profile-{index:02d}" for index in range(1, 13)
        })
        self.assertTrue(all(
            count == 1 for count in Counter(name for name, _ in assignments).values()
        ))

    def test_explicit_video_profile_pin_rejects_known_region_block(self):
        account = {
            "muse_enabled": True,
            "muse_login_ok": True,
            "muse_video_enabled": False,
            "muse_video_error": "Muse denied video for this region.",
        }
        with patch.object(
            server,
            "_resolve_muse_profile",
            return_value=("profile-a", account, "a@example.com"),
        ):
            with self.assertRaises(HTTPException) as raised:
                server._select_muse_profiles(1, "a@example.com", "video")

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("Muse denied video", raised.exception.detail)

    def test_queued_prompts_are_reassigned_after_profile_video_restriction(self):
        row = {"id": "task-queued", "status": "queued"}
        with (
            patch.object(server.muse_batch_store, "get", return_value=row),
            patch.object(
                server,
                "_select_muse_profile",
                return_value=("profile-next", {}, "next@example.com"),
            ) as select_profile,
            patch.object(server.muse_batch_store, "update") as update,
        ):
            count = server._reroute_queued_muse_rows(
                [row],
                media_type="video",
                failed_profile_email="blocked@example.com",
            )

        self.assertEqual(count, 1)
        select_profile.assert_called_once_with(
            media_type="video", exclude_profile_names=set()
        )
        update.assert_called_once_with(
            "task-queued",
            account="profile-next",
            account_email="next@example.com",
            error="",
        )

    def test_video_rerouting_does_not_apply_profile_duration_history(self):
        long_row = {"id": "long", "status": "queued", "duration": 15}
        short_row = {"id": "short", "status": "queued", "duration": 10}
        with (
            patch.object(
                server.muse_batch_store,
                "get",
                side_effect=lambda task_id: {"long": long_row, "short": short_row}[task_id],
            ),
            patch.object(
                server,
                "_select_muse_profile",
                return_value=("profile-next", {}, "next@example.com"),
            ) as select_profile,
            patch.object(server.muse_batch_store, "update") as update,
        ):
            count = server._reroute_queued_muse_rows(
                [long_row, short_row],
                media_type="video",
                failed_profile_email="old@example.com",
            )

        self.assertEqual(count, 2)
        self.assertEqual(select_profile.call_count, 2)
        self.assertTrue(all(
            call.kwargs == {
                "media_type": "video",
                "exclude_profile_names": set(),
            }
            for call in select_profile.call_args_list
        ))
        self.assertEqual(update.call_count, 2)
        self.assertEqual(
            {call.args[0] for call in update.call_args_list},
            {"long", "short"},
        )

    async def test_batch_reads_and_returns_only_client_visible_fields(self):
        client = {
            "api_key_hash": "key-hash",
            "api_key_name": "Test key",
            "owner_id": "owner-hash",
        }
        private_row = {
            "id": "muse_task",
            "batch_id": "musebatch_1",
            "status": "completed",
            "media_type": "image",
            "prompt": "A sample",
            "account_email": "nghiencar@gmail.com",
            "result_url": "/videos/muse/result.png",
            "error": None,
            "created_at": 1,
            "started_at": 2,
            "finished_at": 3,
            "api_key_hash": "secret-hash",
            "owner_id": "owner-hash",
        }
        with (
            patch.object(server, "_auth", return_value=client),
            patch.object(server.muse_batch_store, "batch_for_client", return_value=[private_row]) as read_batch,
        ):
            response = await server.get_muse_batch("musebatch_1", authorization="Bearer test-key")

        read_batch.assert_called_once_with("musebatch_1", "key-hash", owner_id="owner-hash")
        self.assertEqual(response["summary"]["completed"], 1)
        self.assertEqual(response["jobs"][0]["result_url"], "/videos/muse/result.png")
        self.assertNotIn("api_key_hash", response["jobs"][0])
        self.assertNotIn("owner_id", response["jobs"][0])

    async def test_video_batch_persists_duration_ratio_and_reference_images(self):
        client = {
            "api_key_hash": "key-hash",
            "api_key_name": "Test key",
            "owner_id": "owner-hash",
        }
        reference_url = "https://media.example/reference.png"
        captured = {}

        def create_many(rows, **_limits):
            captured["rows"] = rows

        def batch_response(_batch_id):
            return [
                {
                    **row,
                    "status": "queued",
                    "created_at": 1_800_000_000,
                    "started_at": None,
                    "finished_at": None,
                    "result_url": None,
                    "error": None,
                }
                for row in captured["rows"]
            ]

        with (
            patch.object(server, "_auth", return_value=client),
            patch.object(server, "_select_muse_profiles", return_value=[("profile-a", "nghiencar@gmail.com")]),
            patch.object(server, "_resolve_muse_profile", return_value=("profile-a", {}, "nghiencar@gmail.com")),
            patch.object(server, "validate_reference_urls", return_value=[reference_url]),
            patch.object(server, "_cache_muse_task_references", new=AsyncMock()) as cache_references,
            patch.object(server.muse_batch_store, "create_many", side_effect=create_many),
            patch.object(server.muse_batch_store, "batch", side_effect=batch_response),
            patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
            patch.object(server, "_schedule_muse_batch"),
        ):
            response = await server.create_muse_video_batch(
                server.MuseApiBatchRequest(
                    prompts=["A reference-led video"],
                    duration=10,
                    ratio="4:3",
                    reference_images=[reference_url],
                    reference_image_names=["reference.png"],
                ),
                authorization="Bearer test-key",
            )

        row = captured["rows"][0]
        self.assertEqual(row["duration"], 10)
        self.assertEqual(row["ratio"], "4:3")
        self.assertEqual(row["reference_images"], [reference_url])
        self.assertEqual(row["reference_image_names"], ["reference.png"])
        cache_references.assert_awaited_once_with(row)
        self.assertEqual(response["jobs"][0]["reference_count"], 1)
        self.assertNotIn("reference_images", response["jobs"][0])

    async def test_muse_video_api_accepts_15s_duration(self):
        client = {
            "api_key_hash": "key-hash",
            "api_key_name": "Test key",
            "owner_id": "owner-hash",
        }
        captured = {}

        def create_many(rows, **_limits):
            captured.setdefault("rows", []).extend(rows)

        def batch_response(batch_id):
            return [
                {
                    **row,
                    "status": "queued",
                    "created_at": 1_800_000_000,
                    "started_at": None,
                    "finished_at": None,
                    "result_url": None,
                    "error": None,
                }
                for row in captured["rows"]
                if row["batch_id"] == batch_id
            ]

        with (
            patch.object(server, "_auth", return_value=client),
            patch.object(server, "_select_muse_profiles", return_value=[("profile-a", "nghiencar@gmail.com")]),
            patch.object(server, "_resolve_muse_profile", return_value=("profile-a", {}, "nghiencar@gmail.com")),
            patch.object(server.muse_batch_store, "create_many", side_effect=create_many),
            patch.object(server.muse_batch_store, "batch", side_effect=batch_response),
            patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
            patch.object(server, "_schedule_muse_batch"),
        ):
            single_resp = await server.create_muse_video(
                server.MuseApiGenerationRequest(
                    prompt="A 15-second continuous scene.",
                    duration=15,
                    ratio="16:9",
                ),
                authorization="Bearer test-key",
            )
            batch_resp = await server.create_muse_video_batch(
                server.MuseApiBatchRequest(
                    prompts=["A 15-second batch scene."],
                    duration=15,
                    ratio="16:9",
                ),
                authorization="Bearer test-key",
            )

        self.assertEqual(single_resp["duration"], 15)
        self.assertEqual(batch_resp["jobs"][0]["duration"], 15)
        self.assertEqual([row["duration"] for row in captured["rows"]], [15, 15])

    async def test_muse_reference_urls_are_snapshotted_to_durable_task_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "download" / "reference.png"
            source.parent.mkdir()
            source.write_bytes(b"cached image bytes")
            cache_dir = root / "cache"
            row = {
                "id": "muse_" + "a" * 32,
                "reference_images": ["https://media.example/signed-reference.png"],
                "reference_image_names": ["reference.png"],
            }

            async def download(_urls, task_id, _names):
                self.assertEqual(task_id, row["id"])
                return source.parent, [str(source)]

            with (
                patch.object(server, "_task_reference_cache_directory", return_value=cache_dir),
                patch.object(server, "download_reference_images", new=AsyncMock(side_effect=download)),
            ):
                await server._cache_muse_task_references(row)
                cached = server._load_task_reference_cache(
                    row["id"], (tuple(row["reference_images"]), tuple(row["reference_image_names"]))
                )
                self.assertIsNotNone(cached)
                self.assertTrue(Path(cached["paths"][0]).is_file())
                self.assertEqual(Path(cached["paths"][0]).read_bytes(), b"cached image bytes")
                server._clear_task_reference_cache(row["id"])

    async def test_retry_clones_reference_cache_and_deleting_retry_keeps_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_root = root / "reference-cache"
            source = root / "download" / "reference.png"
            source.parent.mkdir()
            source.write_bytes(b"reference image")
            row = {
                "id": "muse_" + "e" * 32,
                "reference_images": ["https://media.example/signed-reference.png"],
                "reference_image_names": ["reference.png"],
            }
            manifest = (tuple(row["reference_images"]), tuple(row["reference_image_names"]))

            async def download(_urls, _task_id, _names):
                return source.parent, [str(source)]

            with (
                patch.object(
                    server,
                    "_task_reference_cache_directory",
                    side_effect=lambda task_id: cache_root / task_id,
                ),
                patch.object(server, "download_reference_images", new=AsyncMock(side_effect=download)),
            ):
                await server._cache_muse_task_references(row)
                original = server._load_task_reference_cache(row["id"], manifest)
                retry_id = "muse_" + "f" * 32
                cloned = server._clone_task_reference_cache(row["id"], retry_id, manifest)

                self.assertIsNotNone(cloned)
                self.assertEqual(Path(cloned["paths"][0]).read_bytes(), b"reference image")
                self.assertTrue(Path(original["paths"][0]).is_file())
                self.assertNotEqual(Path(original["paths"][0]), Path(cloned["paths"][0]))

                server._clear_task_reference_cache(retry_id)
                self.assertTrue(Path(original["paths"][0]).is_file())
                server._clear_task_reference_cache(row["id"])

    async def test_video_refusal_requires_edited_prompt(self):
        for code in ("MUSE_VIDEO_REFUSED",):
            row = {"id": "muse_" + "a" * 32, "status": "failed", "failure_code": code}
            with (
                patch.object(server, "_admin_auth"),
                patch.object(server.muse_batch_store, "tasks_by_ids", return_value=[row]),
                patch.object(server, "_create_admin_muse_batch", new=AsyncMock()) as create,
                self.assertRaises(server.HTTPException) as caught,
            ):
                await server.admin_muse_retry_job(
                    row["id"], x_admin_key="test", x_dola_owner=None, x_dola_internal_signature=None,
                )
            self.assertEqual(caught.exception.status_code, 409)
            create.assert_not_awaited()

    async def test_retry_endpoint_uses_parent_task_reference_cache(self):
        row = {
            "id": "muse_" + "a" * 32,
            "status": "failed",
            "media_type": "video",
            "prompt": "A river lantern scene",
            "duration": 10,
            "ratio": "9:16",
            "reference_images": ["https://media.example/reference.png"],
            "reference_image_names": ["reference.png"],
        }
        created = {"id": "muse_" + "b" * 32}
        create = AsyncMock(return_value={"jobs": [created]})
        with (
            patch.object(server, "_admin_auth") as authenticate,
            patch.object(server, "_signed_studio_owner", return_value=None),
            patch.object(server.muse_batch_store, "tasks_by_ids", return_value=[row]),
            patch.object(server, "_create_admin_muse_batch", new=create),
        ):
            result = await server.admin_muse_retry_job(
                row["id"],
                x_admin_key="test-admin-key",
                x_dola_owner=None,
                x_dola_internal_signature=None,
            )

        authenticate.assert_called_once_with("test-admin-key")
        self.assertEqual(result, created)
        self.assertEqual(create.await_args.kwargs["reference_cache_source_task_id"], row["id"])
        retry_request = create.await_args.args[0]
        self.assertEqual(retry_request.reference_images, row["reference_images"])

    async def test_video_configuration_rejects_unsupported_duration(self):
        with self.assertRaises(HTTPException) as raised:
            await server._normalize_muse_batch_options(
                "video", 31, "16:9", [], [], "none", "", allow_sketch=False
            )
        self.assertEqual(raised.exception.status_code, 422)

    async def test_video_configuration_accepts_10_seconds(self):
        options = await server._normalize_muse_batch_options(
            "video", 10, "16:9", [], [], "none", "", allow_sketch=False
        )
        self.assertEqual(options["duration"], 10)

    async def test_video_configuration_accepts_any_integer_from_5_to_30_seconds(self):
        for seconds in range(5, 31):
            options = await server._normalize_muse_batch_options(
                "video", seconds, "16:9", [], [], "none", "", allow_sketch=False
            )
            self.assertEqual(options["duration"], seconds)
            req = server.MuseApiGenerationRequest(prompt="test", duration=seconds)
            self.assertEqual(req.duration, seconds)
        for invalid in (4, 31):
            with self.assertRaises(HTTPException) as raised:
                await server._normalize_muse_batch_options(
                    "video", invalid, "16:9", [], [], "none", "", allow_sketch=False
                )
            self.assertEqual(raised.exception.status_code, 422)
            with self.assertRaises(Exception):
                server.MuseApiGenerationRequest(prompt="test", duration=invalid)


class MuseAdminGenerationApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_generation_api_creates_one_job_and_preserves_prompt_newlines(self):
        captured = {}

        def create_many(rows, **_limits):
            captured["rows"] = rows

        def batch_response(_batch_id):
            return [
                {
                    **row,
                    "status": "queued",
                    "created_at": 1_800_000_000,
                    "started_at": None,
                    "finished_at": None,
                    "result_url": None,
                    "error": None,
                }
                for row in captured["rows"]
            ]

        with (
            patch.object(server, "_admin_auth") as authenticate,
            patch.object(
                server,
                "_select_muse_profiles",
                return_value=[("profile-a", "nghiencar@gmail.com")],
            ),
            patch.object(server.muse_batch_store, "create_many", side_effect=create_many),
            patch.object(server.muse_batch_store, "batch", side_effect=batch_response),
            patch.object(server, "_rebalance_queued_muse_jobs", return_value=set()),
            patch.object(server, "_schedule_muse_batch") as schedule,
        ):
            result = await server.admin_muse_create_generation(
                server.MuseGenerationRequest(
                    media_type="video",
                    prompt="A lantern above the river.\nSlow camera movement.",
                    duration=10,
                    ratio="16:9",
                ),
                x_admin_key="test-admin-key",
                x_dola_owner=None,
                x_dola_internal_signature=None,
            )

        authenticate.assert_called_once_with("test-admin-key")
        self.assertEqual(len(captured["rows"]), 1)
        self.assertEqual(captured["rows"][0]["prompt"], "A lantern above the river.\nSlow camera movement.")
        self.assertEqual(captured["rows"][0]["media_type"], "video")
        self.assertEqual(captured["rows"][0]["duration"], 10)
        self.assertEqual(result["id"], captured["rows"][0]["id"])
        self.assertEqual(result["status"], "queued")
        schedule.assert_called_once_with(captured["rows"][0]["batch_id"])

    async def test_admin_muse_create_generation_can_reuse_source_task_reference_cache(self):
        created = {"id": "muse-new", "status": "queued"}
        create = AsyncMock(return_value={"jobs": [created]})
        with (
            patch.object(server, "_admin_auth") as authenticate,
            patch.object(server, "_signed_studio_owner", return_value=None),
            patch.object(server, "_create_admin_muse_batch", new=create),
        ):
            result = await server.admin_muse_create_generation(
                server.MuseGenerationRequest(
                    media_type="video",
                    prompt="Reuse a completed video prompt.",
                    duration=10,
                    ratio="16:9",
                    reference_images=["https://media.example/reference.png"],
                    reference_image_names=["reference.png"],
                ),
                x_admin_key="test-admin-key",
                x_dola_owner=None,
                x_dola_internal_signature=None,
                x_muse_reference_cache_source="muse-source",
            )

        authenticate.assert_called_once_with("test-admin-key")
        self.assertEqual(result, created)
        self.assertEqual(
            create.await_args.kwargs["reference_cache_source_task_id"],
            "muse-source",
        )


class MuseBulkDeleteApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_bulk_delete_removes_only_completed_results_of_the_selected_type(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            image_id = "muse_" + "a" * 32
            active_id = "muse_" + "b" * 32
            video_id = "muse_" + "c" * 32
            failed_id = "muse_" + "d" * 32
            rows = [
                {
                    "id": image_id,
                    "batch_id": "batch-image",
                    "account": "profile-a",
                    "account_email": "nghiencar@gmail.com",
                    "media_type": "image",
                    "prompt": "Image prompt",
                },
                {
                    "id": active_id,
                    "batch_id": "batch-active",
                    "account": "profile-a",
                    "account_email": "nghiencar@gmail.com",
                    "media_type": "image",
                    "prompt": "Active image prompt",
                },
                {
                    "id": video_id,
                    "batch_id": "batch-video",
                    "account": "profile-a",
                    "account_email": "nghiencar@gmail.com",
                    "media_type": "video",
                    "prompt": "Video prompt",
                },
                {
                    "id": failed_id,
                    "batch_id": "batch-failed-image",
                    "account": "profile-a",
                    "account_email": "nghiencar@gmail.com",
                    "media_type": "image",
                    "prompt": "Failed image prompt",
                    "reference_images": ["https://media.example/reference.png"],
                    "reference_image_names": ["reference.png"],
                },
            ]
            store.create_many(rows)
            store.update(image_id, status="completed", result_url=f"/videos/muse/{image_id}.png")
            store.update(active_id, status="processing", result_url=f"/videos/muse/{active_id}.png")
            store.update(video_id, status="completed", result_url=f"/videos/muse/{video_id}.mp4")
            store.update(failed_id, status="failed", error="Reference upload timed out")
            muse_dir = Path(temp_dir) / "muse"
            muse_dir.mkdir()
            cache_base = Path(temp_dir) / "reference-cache"
            cache_dirs = {}
            for task_id in (image_id, active_id, video_id, failed_id):
                cache_dir = cache_base / task_id
                (cache_dir / "refs").mkdir(parents=True)
                (cache_dir / "refs" / "reference.png").write_bytes(b"reference")
                cache_dirs[task_id] = cache_dir
            image_path = muse_dir / f"{image_id}.png"
            active_path = muse_dir / f"{active_id}.png"
            video_path = muse_dir / f"{video_id}.mp4"
            for path in (image_path, active_path, video_path):
                path.write_bytes(b"test artifact")

            try:
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.config, "DOWNLOAD_DIR", temp_dir),
                    patch.object(server, "_admin_auth") as authenticate,
                    patch.object(
                        server,
                        "_task_reference_cache_directory",
                        side_effect=lambda task_id: cache_dirs[task_id],
                    ),
                ):
                    result = await server.admin_muse_jobs_bulk_delete(
                        server.MuseJobsBulkDelete(
                            media_type="image",
                            task_ids=[image_id, active_id, video_id, failed_id],
                        ),
                        x_admin_key="test-admin-key",
                        x_dola_owner=None,
                        x_dola_internal_signature=None,
                    )

                authenticate.assert_called_once_with("test-admin-key")
                self.assertEqual(result["deleted"], [image_id, failed_id])
                self.assertEqual(result["file_deleted"], [image_id])
                self.assertFalse(image_path.exists())
                self.assertTrue(active_path.exists())
                self.assertTrue(video_path.exists())
                self.assertIsNone(store.get(image_id))
                self.assertEqual(store.get(active_id)["status"], "processing")
                self.assertEqual(store.get(video_id)["media_type"], "video")
                self.assertEqual(len(result["skipped"]), 2)
                self.assertFalse(cache_dirs[image_id].exists())
                self.assertFalse(cache_dirs[failed_id].exists())
                self.assertTrue(cache_dirs[active_id].exists())
                self.assertTrue(cache_dirs[video_id].exists())
            finally:
                store._conn.close()

    def test_muse_result_path_rejects_external_and_traversal_urls(self):
        task_id = "muse_" + "d" * 32
        base = {"id": task_id, "media_type": "image"}

        self.assertIsNone(server._local_muse_result_path({
            **base,
            "result_url": "https://example.com/videos/muse/" + task_id + ".png",
        }))
        self.assertIsNone(server._local_muse_result_path({
            **base,
            "result_url": "/videos/muse/../../outside.png",
        }))

    def test_muse_instruction_for_row_numbers_references(self):
        instruction = server._muse_instruction_for_row({
            "media_type": "video",
            "prompt": "Khoang Nâu (@Image2) turns eagerly.",
            "duration": 15,
            "ratio": "16:9",
            "reference_images": ["/tmp/scene.png", "/tmp/char1.png"],
            "reference_image_names": ["Scene frame", "Character - Khoang Nâu"],
        })
        self.assertIn(
            "Reference order: @Image1 (Image 1): Scene frame; @Image2 (Image 2): Character - Khoang Nâu.",
            instruction,
        )
        self.assertIn("với thời lượng 15s", instruction)

    async def test_video_daily_limit_pauses_only_video_and_reroutes_unsent_video(self):
        await self._exercise_video_quota_retry(weekly=False)

    async def test_weekly_limit_resubmits_same_video_on_another_profile(self):
        await self._exercise_video_quota_retry(weekly=True)

    async def _exercise_video_quota_retry(self, *, weekly):
        with tempfile.TemporaryDirectory() as directory:
            store = MuseBatchStore(str(Path(directory) / "muse.db"))
            try:
                store.create_many([
                    {
                        "id": "vid-active",
                        "assignment_mode": "auto",
                        "billing_reservation_id": "existing-reservation",
                        "batch_id": "batch-limit",
                        "account": "profile-a",
                        "account_email": "a@example.com",
                        "media_type": "video",
                        "prompt": "A rainy room scene",
                        "duration": 10,
                        "ratio": "9:16",
                    },
                    {
                        "id": "vid-queued",
                        "batch_id": "batch-limit-queued",
                        "account": "profile-a",
                        "account_email": "a@example.com",
                        "media_type": "video",
                        "prompt": "Second queued video",
                        "duration": 10,
                        "ratio": "9:16",
                    },
                    {
                        "id": "img-queued",
                        "batch_id": "batch-image-queued",
                        "account": "profile-a",
                        "account_email": "a@example.com",
                        "media_type": "image",
                        "prompt": "Queued image remains on profile-a",
                    },
                ])
                accounts = [
                    {
                        "name": "profile-a",
                        "google_email": "a@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                    {
                        "name": "profile-b",
                        "google_email": "b@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    },
                ]
                context = SimpleNamespace(close=AsyncMock())
                manager = SimpleNamespace(stop=AsyncMock())
                factory = SimpleNamespace(start=AsyncMock(return_value=manager))
                fake_page = SimpleNamespace(url="https://muse.ai/thread/new")

                async def fake_generate(*args, **kwargs):
                    on_submitting = kwargs.get("on_prompt_submitting")
                    on_submitted = kwargs.get("on_prompt_submitted")
                    if on_submitting:
                        on_submitting("full instruction", "https://muse.ai/thread/new")
                    if on_submitted:
                        on_submitted("https://muse.ai/thread/limited-thread")
                    if kwargs["account_email"] == "b@example.com":
                        return "/videos/muse/vid-active.mp4"
                    if weekly:
                        raise MuseVideoWeeklyLimitError("You've reached your weekly video limit.")
                    raise MuseVideoDailyLimitError("tài khoản vẫn đang hết lượt tạo video trong 24 giờ qua")

                def fake_pause(name, until, *, weekly=False):
                    for acc in accounts:
                        if acc["name"] == name:
                            acc["muse_video_enabled"] = False
                            acc["muse_video_cooldown_until"] = until
                            return until

                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", side_effect=lambda: [dict(a) for a in accounts]),
                    patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                    patch.object(server.pool, "proxy_for_account", return_value=None),
                    patch.object(server.pool, "pause_muse_video_until", side_effect=fake_pause) as pause,
                    patch.object(server.pool, "set_muse_login_status"),
                    patch.object(server.pool, "set_muse_enabled") as set_muse_enabled,
                    patch.object(server.pool, "set_muse_video_enabled") as set_video_enabled,
                    patch.object(server, "async_playwright", return_value=factory),
                    patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                    patch.object(server, "_minimize_render_window", new=AsyncMock()),
                    patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=fake_page)),
                    patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=fake_generate)) as generate,
                    patch.object(server, "_schedule_muse_batch") as schedule_batch,
                    patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                    patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                    patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
                ):
                    await server._run_muse_batch("batch-limit", "profile-a", ["vid-active"])

                    active = store.get("vid-active")
                    self.assertEqual(active["status"], "queued")
                    self.assertIsNone(active["conversation_url"])
                    self.assertIsNone(active["submitted_prompt"])
                    self.assertIn("tuần" if weekly else "ngày", active["error"])
                    self.assertEqual(active["billing_reservation_id"], "existing-reservation")
                    self.assertEqual(active["account"], "profile-b")
                    if weekly:
                        await server._run_muse_batch("batch-limit", "profile-b", ["vid-active"])
                        self.assertEqual(generate.await_count, 2)
                        calls = generate.await_args_list
                        for field in ("task_id", "prompt", "duration", "ratio"):
                            self.assertEqual(calls[0].kwargs[field], calls[1].kwargs[field])
                        self.assertFalse(calls[1].kwargs["resume_only"])
                        self.assertIsNone(calls[1].kwargs["conversation_url"])
                        self.assertEqual(store.get("vid-active")["status"], "completed")
                        self.assertEqual(len(store.batch("batch-limit")), 1)

                pause.assert_called_once()
                self.assertEqual(pause.call_args.kwargs["weekly"], weekly)
                self.assertEqual(pause.call_args.args[0], "profile-a")
                set_muse_enabled.assert_not_called()
                set_video_enabled.assert_not_called()

                self.assertEqual(active["automatic_profile_retry_count"], 1)
                self.assertEqual(active["automatic_profile_tried_accounts"], ["profile-a", "profile-b"])

                rerouted_video = store.get("vid-queued")
                self.assertEqual(rerouted_video["status"], "queued")
                self.assertEqual(rerouted_video["account"], "profile-b")

                rerouted_image = store.get("img-queued")
                self.assertEqual(rerouted_image["status"], "queued")
                self.assertEqual(rerouted_image["account"], "profile-a")

                scheduled_batches = {call.args[0] for call in schedule_batch.call_args_list}
                expected = {"batch-limit", "batch-limit-queued"}
                self.assertEqual(scheduled_batches, expected)
            finally:
                store._conn.close()

    async def test_video_daily_limit_fails_terminally_when_no_alternate_video_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MuseBatchStore(str(Path(directory) / "muse.db"))
            try:
                store.create_many([{
                    "id": "vid-only",
                    "batch_id": "batch-only",
                    "account": "profile-a",
                    "account_email": "a@example.com",
                    "media_type": "video",
                    "prompt": "A rainy room scene",
                    "duration": 10,
                    "ratio": "9:16",
                }])
                accounts = [{
                    "name": "profile-a",
                    "google_email": "a@example.com",
                    "muse_enabled": True,
                    "muse_login_ok": True,
                    "muse_video_enabled": True,
                    "busy": False,
                }]
                context = SimpleNamespace(close=AsyncMock())
                manager = SimpleNamespace(stop=AsyncMock())
                factory = SimpleNamespace(start=AsyncMock(return_value=manager))
                fake_page = SimpleNamespace(url="https://muse.ai/thread/new")

                async def fake_generate(*args, **kwargs):
                    on_submitting = kwargs.get("on_prompt_submitting")
                    on_submitted = kwargs.get("on_prompt_submitted")
                    if on_submitting:
                        on_submitting("full instruction", "https://muse.ai/thread/new")
                    if on_submitted:
                        on_submitted("https://muse.ai/thread/limited-only")
                    raise MuseVideoDailyLimitError("đã hết lượt tạo video trong 24 giờ qua")

                def pause_video(name, end, **kwargs):
                    accounts[0].update(muse_video_enabled=False, muse_video_cooldown_until=end)
                    return end

                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", side_effect=lambda: [dict(a) for a in accounts]),
                    patch.object(server.pool, "account_lock", return_value=asyncio.Lock()),
                    patch.object(server.pool, "proxy_for_account", return_value=None),
                    patch.object(server.pool, "pause_muse_video_until", side_effect=pause_video) as pause,
                    patch.object(server.pool, "set_muse_enabled") as set_muse_enabled,
                    patch.object(server.pool, "set_muse_video_enabled") as set_video_enabled,
                    patch.object(server, "async_playwright", return_value=factory),
                    patch.object(server, "launch_account_context", new=AsyncMock(return_value=context)),
                    patch.object(server, "_minimize_render_window", new=AsyncMock()),
                    patch.object(server, "_prepare_muse_profile_page", new=AsyncMock(return_value=fake_page)),
                    patch.object(server, "generate_muse_media", new=AsyncMock(side_effect=fake_generate)),
                    patch.object(server, "_schedule_muse_batch") as schedule_batch,
                    patch.dict(server.OPEN_PROFILE_SESSIONS, {}, clear=True),
                    patch.dict(server.MUSE_PROFILE_LOCKS, {}, clear=True),
                    patch.object(server, "MUSE_GENERATION_SEMAPHORE", asyncio.Semaphore(1)),
                ):
                    await server._run_muse_batch("batch-only", "profile-a", ["vid-only"])

                pause.assert_called_once()
                set_muse_enabled.assert_not_called()
                set_video_enabled.assert_not_called()
                schedule_batch.assert_not_called()
                row = store.get("vid-only")
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["failure_code"], "MUSE_VIDEO_DAILY_LIMIT")
                self.assertEqual(row["error"], server._muse_video_unavailable_message(accounts))
                self.assertIn("giờ Việt Nam", row["error"])
            finally:
                store._conn.close()

    def test_chat_switcher_retry_allows_up_to_pre_submit_profile_retry_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MuseBatchStore(str(Path(temp_dir) / "muse.db"))
            try:
                store.create_many([{
                    "id": "muse-presubmit-limit",
                    "batch_id": "batch-presubmit-limit",
                    "account": "profile-0",
                    "account_email": "p0@example.com",
                    "media_type": "video",
                    "prompt": "A calm river at sunset",
                    "duration": 10,
                    "ratio": "16:9",
                }])
                accounts = [
                    {
                        "name": f"profile-{idx}",
                        "google_email": f"p{idx}@example.com",
                        "muse_enabled": True,
                        "muse_login_ok": True,
                        "muse_video_enabled": True,
                        "busy": False,
                    }
                    for idx in range(server.MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT + 3)
                ]
                with (
                    patch.object(server, "muse_batch_store", store),
                    patch.object(server.pool, "list_accounts", return_value=accounts),
                ):
                    for attempt in range(1, server.MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT + 1):
                        store.update(
                            "muse-presubmit-limit",
                            status="submitting",
                            submission_state="preparing",
                        )
                        outcome, selected = server._schedule_muse_chat_switcher_retry(
                            store.get("muse-presubmit-limit")
                        )
                        self.assertEqual(outcome, "retried")
                        self.assertTrue(selected.endswith("@example.com"))
                        self.assertEqual(
                            store.get("muse-presubmit-limit")["automatic_profile_retry_count"],
                            attempt,
                        )
                    store.update(
                        "muse-presubmit-limit",
                        status="submitting",
                        submission_state="preparing",
                    )
                    outcome, selected = server._schedule_muse_chat_switcher_retry(
                        store.get("muse-presubmit-limit")
                    )
                    self.assertEqual((outcome, selected), ("retry_exhausted", ""))
            finally:
                store._conn.close()


if __name__ == "__main__":
    unittest.main()
