"""Dola Pool: OpenAI-compatible Video API (FastAPI) and Admin Dashboard.

Endpoints (Asynchronous 2-stage):
POST /v1/{muse,flow}/videos/generations -> Create task (status=queued)
GET  /v1/{muse,flow}/jobs/<id> -> Query task status
GET  /v1/videos/<id>         -> Query legacy video status
GET  /videos/<file>          -> Static video download server

Admin Dashboard: GET / -> web/index.html; Admin API /api/admin/*
"""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import hmac
import json
import math
import os
import random
import re
import signal
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
import uuid
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, quote, unquote, urlparse

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from PIL import Image as PILImage

import config
from image_history import read_image_history
from muse_image_credit import settle_image_credit
from muse_remail_login import fetch_remail_items, poll_remail_verification_code
from seedance_video_credit import settle_seedance_video_credit
from prompt_format import video_prompt, pro_video_prompt, strip_generated_video_envelope
from prompt_format import ensure_sketch_color_restoration, SKETCH_COLOR_RESTORATION_MARKER
from prompt_safety import rewrite_sensitive_prompt
from sketch_fallback import SketchFallbackError, create_pencil_sketches
from browser import (
    check_login_state_details,
    _page_has_logged_out_marker,
    has_dola_session,
    launch_account_context,
    _minimize_render_window,
    _restore_visible_window,
)
from add_account import add_account_flow, relogin_existing_account_flow
from browser_pool import (
    DEFAULT_MUSE_PROFILE_EMAIL,
    AllAccountsLimitedError,
    AllAccountsQuotaBlockedError,
    BrowserPool,
)
from credential_store import AccountCredentialStore, CredentialStoreError
from flow_batch import FlowBatchStore, FlowProfileCapacityError
from media import (
    ReferenceImageSizeError,
    download_reference_images,
    optimize_flow_reference_images,
    optimize_muse_reference_images,
    validate_reference_urls,
)
from muse_batch import (
    MuseAspectRatioMismatchError,
    MuseArtifactMismatchError,
    MuseBatchStore,
    MuseCreditExhaustedError,
    MuseChatSwitcherUnavailableError,
    MuseDurationMismatchError,
    MuseGenerationError,
    MuseLoginRequiredError,
    MuseProfileDisconnectedError,
    MusePendingTaskLimitExceeded,
    MuseImageRenderTimeoutError,
    MuseImageSafetyBlockError,
    MusePromptIncompleteError,
    MusePromptNotVisibleError,
    MusePromptRefusalError,
    MuseReferenceUploadError,
    MuseReferenceImageRefusalError,
    MuseThreadUrlUnavailableError,
    MuseUntrackedRenderPendingError,
    MuseVideoArtifactStalledError,
    MuseVideoSafetyBlockError,
    MuseUpstreamGenerationError,
    MuseVideoDailyLimitError,
    MuseVideoLimitError,
    MuseVideoWeeklyLimitError,
    MUSE_IMAGE_RENDER_TIMEOUT_SEC,
    MUSE_REFERENCE_IMAGE_RETRY_LIMIT,
    MUSE_VIDEO_QUOTA_RETRY_LIMIT,
    MuseRenderPendingError,
    MUSE_PROMPT_RECOVERY_PENDING_MESSAGE,
    MUSE_RENDER_PENDING_MESSAGE,
    MUSE_VIDEO_RENDER_TIMEOUT_SEC,
    MuseSubmissionUncertainError,
    MuseTaskQuotaExceeded,
    MuseUnsupportedMediaError,
    MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE,
    MUSE_NEW_THREAD_LOAD_TIMEOUT_MS,
    MUSE_NEW_THREAD_URL,
    _is_muse_thread_url,
    _navigate_muse_new_thread,
    _muse_upstream_video_failure,
    reset_muse_agent_data,
    _build_muse_generation_instruction,
    _build_muse_reference_instruction,
    _visible_composer,
    generate_muse_media,
)
from patchright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright
from profile_identity import google_emails_match
from proxy_manager import (
    MAX_PROXYFB_LINES,
    MAX_TEST_ITEMS,
    ProxyFBError,
    ProxyValidationError,
)
from store import PendingTaskLimitExceeded, TaskQuotaExceeded, TaskStore
from video_worker import (
    PostSubmitRateLimitError,
    RateLimitError,
    VideoDownloadError,
    VideoValidationError,
)
from video_worker_ui import (
    _extension_requires_legacy_handshake,
    _wait_for_extension_ready,
    _reload_before_submit,
    _is_content_policy_rejection_error,
    _is_duration_capability_error,
    _terminal_provider_response_error,
    AccountLimitedError,
    CannotAnswerQuestionError,
    CONTENT_POLICY_FINAL_MESSAGE,
    ContentPolicyFinalRefusalError,
    ContentPolicyRejectedError,
    CONTENT_POLICY_NO_RETRY_MESSAGE,
    CreditInsufficientError,
    DurationCapabilityMismatchError,
    FastModeFallbackError,
    FreshChatRetryError,
    ImageLikenessRejectedError,
    NoVideoCreationError,
    PostSubmitAccountLimitError,
    PostSubmitCreditError,
    ProfileRotationRetryError,
    ProviderBusyError,
    ProviderGenerationRejectedError,
    ProviderTaskIdEmptyError,
    ReferenceImageUploadTimeoutError,
    RenderStillProcessingError,
    RiskControlError,
    SessionExpiredError,
    SomethingWentWrongError,
)

Path(config.DOWNLOAD_DIR).mkdir(parents=True, exist_ok=True)
Path("web").mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="MaiVideo Generation API",
    version="1.0.0",
    description="""
Tạo ảnh và video qua Muse.ai hoặc Google Flow. Lấy API key ở Cài đặt → API cá nhân trong MaiVideo Studio.
Sử dụng `Authorization: Bearer YOUR_API_KEY` cho các endpoint công khai.

## Muse Image và Video

Muse dùng các profile Chromium đã bật trong **Tài khoản Muse và Flow**. Không truyền `account_email` để Gateway tự cân bằng từng job theo tải giữa các profile đã đăng nhập Muse; nếu cần, truyền `account_email` để ghim request vào một profile. Profile bị Muse từ chối video theo khu vực được loại riêng khỏi điều phối video; có thể bật lại trong **Tài khoản Muse và Flow** sau khi quyền hoặc khu vực thay đổi, và profile vẫn dùng được cho tạo ảnh. Các endpoint `POST /v1/muse/images/generations` và `POST /v1/muse/videos/generations` nhận một trường chuỗi `prompt`, gồm cả khi nội dung prompt có xuống dòng, và tạo đúng một tác vụ. Các endpoint `POST /v1/muse/images/batches` và `POST /v1/muse/videos/batches` nhận mảng `prompts` từ 1 đến 100 phần tử; mỗi phần tử là một tác vụ và được cân bằng độc lập khi không ghim profile. Cả tạo ảnh và tạo video Muse đều chỉ cần `Authorization: Bearer <API_KEY>`, không cần `X-MaiVideo-Auth-Token` và không trừ credit MaiVideo. Video Muse hỗ trợ thời lượng từ 5 đến 30 giây (5–30s); mặc định là 10 giây. Poll `GET /v1/muse/jobs/{task_id}` hoặc `GET /v1/muse/batches/{batch_id}` bằng API key cá nhân. Kết quả `result_url` là đường dẫn tương đối trên API base URL.

Tác vụ chạy qua giao diện web Muse trong Chromium, không phải API chính thức của Meta. Tài khoản Muse cần được đăng nhập và có quyền tạo loại media tương ứng.

## Google Flow

Google Flow dùng các profile đã bật và xác minh đăng nhập. Bỏ qua `account_email` để Gateway tự chọn profile khả dụng, hoặc truyền `account_email` để ghim profile.
- `POST /v1/flow/images/generations` (model `flow-nano-banana-3`, `flow-nano-banana-2-1`, `flow-nano-banana-2-lite`): chỉ cần `Authorization: Bearer <API_KEY>`, không cần `X-MaiVideo-Auth-Token` và không trừ credit MaiVideo. Mỗi profile chạy tối đa 5 tab Flow song song; các job vượt ngưỡng tự động xếp hàng đợi.
- `POST /v1/flow/videos/generations` (model `flow-omni-1.2-flash`, `duration` 5–15s, `resolution` `720p`, `reference_mode` `ingredients` hoặc `frames` gồm đúng 2 ảnh): chỉ cần `Authorization: Bearer <API_KEY>`, không cần `X-MaiVideo-Auth-Token` và không trừ credit MaiVideo. Mỗi profile chạy tối đa 5 tab Flow song song; các job vượt ngưỡng tự động xếp hàng đợi.
- Poll `GET /v1/flow/jobs/{task_id}`, huỷ `POST /v1/flow/jobs/{task_id}/cancel`, hoặc huỷ & xoá `DELETE /v1/flow/jobs/{task_id}` chỉ cần `Authorization: Bearer <API_KEY>`.
""".strip(),
    openapi_tags=[
        {"name": "Video", "description": "Tra cứu video đã tạo trước đây."},
        {"name": "Muse", "description": "Tạo ảnh/video Muse qua profile Chromium đã kết nối, theo dõi batch và task."},
        {"name": "Flow", "description": "Tạo ảnh/video Google Flow bằng API key cá nhân, theo dõi, huỷ và xoá job theo chủ tài khoản."},
        {"name": "System", "description": "Kiểm tra trạng thái Gateway."},
    ],
)


def _custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    schemes["BearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "API key",
        "description": "Dán API key được tạo trong MaiVideo Studio → Cài đặt → API cá nhân.",
    }
    for path, operations in schema.get("paths", {}).items():
        if path.startswith(("/v1/videos/", "/v1/muse/", "/v1/flow/")):
            for operation in operations.values():
                if isinstance(operation, dict):
                    operation.setdefault("security", [{"BearerAuth": []}])
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _custom_openapi
app.add_middleware(GZipMiddleware, minimum_size=1024)

FAST_ADMIN_EXECUTOR = ThreadPoolExecutor(max_workers=config.FAST_EXECUTOR_WORKERS, thread_name_prefix="dola-fast")
SLOW_IO_EXECUTOR = ThreadPoolExecutor(max_workers=config.SLOW_IO_EXECUTOR_WORKERS, thread_name_prefix="dola-slow-io")


async def _run_fast(func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    call = functools.partial(func, *args, **kwargs) if (args or kwargs) else func
    return await loop.run_in_executor(FAST_ADMIN_EXECUTOR, call)


async def _run_slow_io(func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    call = functools.partial(func, *args, **kwargs) if (args or kwargs) else func
    return await loop.run_in_executor(SLOW_IO_EXECUTOR, call)


def _pool_account_by_name(name: str) -> dict | None:
    getter = getattr(pool, "get_account", None)
    if callable(getter):
        account = getter(name)
        if account is None or isinstance(account, dict):
            return account
    return next(
        (item for item in pool.list_accounts() if str(item.get("name") or "") == name),
        None,
    )

store = TaskStore(config.DB_PATH)
pool = BrowserPool(max_concurrency=config.MAX_CONCURRENCY)
credential_store = AccountCredentialStore()
muse_batch_store = MuseBatchStore(config.DB_PATH)
flow_batch_store = FlowBatchStore(config.DB_PATH)

_legacy_video_blocks = muse_batch_store.legacy_video_restrictions()
_legacy_video_profiles = (
    {item.get("name"): item for item in pool.list_accounts()}
    if _legacy_video_blocks
    else {}
)
for legacy_block in _legacy_video_blocks:
    profile_name = str(legacy_block.get("account") or "").strip()
    profile = _legacy_video_profiles.get(profile_name)
    if not profile:
        continue
    if not profile.get("muse_video_configured"):
        pool.set_muse_video_enabled(
            profile_name,
            False,
            "Muse đã từ chối tạo video cho profile này trước đây: "
            + str(legacy_block.get("error") or "")[:300],
        )

MUSE_DEFAULT_PROFILE_EMAIL = DEFAULT_MUSE_PROFILE_EMAIL
MUSE_ALLOWED_RATIOS = {"9:16", "16:9", "1:1", "4:3", "3:4"}
MUSE_ALLOWED_DURATIONS = set(range(5, 31))
MUSE_BATCH_TASKS: dict[tuple[str, str], asyncio.Task] = {}
MUSE_BATCH_RETRY_TASKS: dict[tuple[str, str], asyncio.Task] = {}
MUSE_BATCH_CANCEL_WAKE_TASKS: dict[tuple[str, str], asyncio.Task] = {}
MUSE_BATCH_WORKER_CRASH_COUNTS: dict[tuple[str, str], int] = {}
GATEWAY_DRAINING = config.DRAIN_ON_EMPTY
GATEWAY_DRAIN_LOOP: asyncio.AbstractEventLoop | None = None
GATEWAY_DRAIN_MONITOR_TASK: asyncio.Task | None = None
MUSE_PROMPT_RECOVERY_RETRY_SEC = 60
MUSE_POLL_ONLY_MAX_ATTEMPTS = 3
# Per-task deadline survives poll workers and Gateway restarts (started_at is durable).
MUSE_RENDER_MAX_WAIT_SEC = 10 * 60
MUSE_CANCEL_WORKER_WAKE_SEC = 3
MUSE_WORKER_CRASH_RETRY_BASE_SEC = 5
MUSE_WORKER_CRASH_RETRY_MAX_SEC = 60
MUSE_WORKER_CRASH_MAX_ATTEMPTS = 3
MUSE_REFERENCE_UPLOAD_PROFILE_RETRY_LIMIT = 2
MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT = 5
MUSE_PROFILE_LOCKS: dict[str, asyncio.Lock] = {}
# Keep profile load snapshots and queue inserts atomic across Muse and Flow.
MEDIA_PROFILE_SELECTION_LOCK = asyncio.Lock()
MUSE_BATCH_SELECTION_LOCK = MEDIA_PROFILE_SELECTION_LOCK
MUSE_GENERATION_SEMAPHORE = asyncio.Semaphore(config.MUSE_MAX_CONCURRENCY)
FLOW_GENERATION_SEMAPHORE = asyncio.Semaphore(config.FLOW_MAX_CONCURRENCY)
MUSE_LOGIN_SEMAPHORE = asyncio.Semaphore(config.LOGIN_CONCURRENCY)
PLAYWRIGHT_DRIVER_POOL_SIZE = max(
    1, min(16, int(os.getenv("DOLA_PLAYWRIGHT_DRIVER_POOL_SIZE", "4")))
)


def _is_playwright_driver_broken_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in text
        for marker in (
            "connection closed",
            "brokenpipe",
            "broken pipe",
            "epipe",
            "targetclosed",
            "driver has exited",
            "event loop is closed",
        )
    )


class _SharedPlaywrightDriverPool:
    """Share a bounded pool of Patchright driver processes across Chromium contexts."""

    def __init__(self, size: int = 4):
        self.size = max(1, int(size or 1))
        self._slots: list[dict[str, object]] = [
            {"index": idx, "lock": None, "lock_loop": None, "manager": None, "leases": 0, "dirty": False}
            for idx in range(self.size)
        ]

    def _slot_lock(self, slot: dict[str, object]) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if slot["lock"] is None or slot["lock_loop"] is not loop:
            slot["lock"] = asyncio.Lock()
            slot["lock_loop"] = loop
        return slot["lock"]

    def _pick_slot(self) -> dict[str, object]:
        healthy = [slot for slot in self._slots if not slot["dirty"]]
        candidates = healthy or self._slots
        return min(candidates, key=lambda slot: (slot["leases"], slot["index"]))

    async def acquire(self) -> tuple[int, object]:
        slot = self._pick_slot()
        slot["leases"] += 1
        lock = self._slot_lock(slot)
        try:
            async with lock:
                if slot["manager"] is None:
                    slot["manager"] = await async_playwright().start()
                    slot["dirty"] = False
                return slot["index"], slot["manager"]
        except BaseException:
            slot["leases"] = max(0, slot["leases"] - 1)
            raise

    async def release(self, slot_index: int | None, *, broken: bool = False) -> None:
        if slot_index is None or not (0 <= int(slot_index) < self.size):
            return
        slot = self._slots[int(slot_index)]
        slot["leases"] = max(0, slot["leases"] - 1)
        if broken:
            slot["dirty"] = True
        if slot["dirty"] and slot["leases"] == 0:
            lock = self._slot_lock(slot)
            async with lock:
                if slot["leases"] == 0 and slot["manager"] is not None:
                    mgr = slot["manager"]
                    slot["manager"] = None
                    slot["dirty"] = False
                    try:
                        await mgr.stop()
                    except Exception:
                        pass

    async def stop_all(self) -> None:
        for slot in self._slots:
            if slot["manager"] is None and slot["leases"] == 0 and not slot["dirty"]:
                continue
            lock = self._slot_lock(slot)
            async with lock:
                mgr = slot["manager"]
                slot["manager"] = None
                slot["leases"] = 0
                slot["dirty"] = False
            if mgr is not None:
                try:
                    await mgr.stop()
                except Exception:
                    pass


_PLAYWRIGHT_DRIVER_POOL = _SharedPlaywrightDriverPool(PLAYWRIGHT_DRIVER_POOL_SIZE)
_HEALTH_READY_CACHE: dict[str, object] = {"at": 0.0, "counts": None}
_HEALTH_READY_CACHE_TTL_SEC = 2.0
_HEALTH_READY_STALE_MAX_SEC = 15.0
FLOW_MAX_ACTIVE_PER_PROFILE = 5
FLOW_PROFILE_START_TIMEOUT_MS = 60_000
FLOW_HOME_READY_TIMEOUT_MS = 45_000
FLOW_HOME_READY_POLL_INTERVAL_MS = 500
FLOW_VIDEO_MODEL = "flow-omni-1.2-flash"
FLOW_VIDEO_MODEL_LABEL = "Omni 1.2 Flash"
FLOW_VIDEO_MODEL_LABEL_ALIASES = ("Omni 1.2 Flash", "Omni Flash 1.2")
FLOW_VIDEO_DURATIONS = set(range(5, 16))
FLOW_VIDEO_RESOLUTION = "720p"
FLOW_VIDEO_DOWNLOAD_RESOLUTION = "1080p"
FLOW_VIDEO_DOWNLOAD_TIMEOUT_MS = 10 * 60 * 1000
FLOW_IMAGE_UPLOAD_TIMEOUT_MS = 60_000
FLOW_ACTION_TIMEOUT_MS = 10_000
FLOW_VIDEO_STEP_DELAY_MIN_MS = max(0, int(os.getenv("FLOW_VIDEO_STEP_DELAY_MIN_MS", "3000")))
FLOW_VIDEO_STEP_DELAY_MAX_MS = max(
    FLOW_VIDEO_STEP_DELAY_MIN_MS,
    int(os.getenv("FLOW_VIDEO_STEP_DELAY_MAX_MS", "5000")),
)
FLOW_POLL_INTERVAL_SEC = max(3, int(os.getenv("FLOW_POLL_INTERVAL_SEC", "10")))
FLOW_VIDEO_POLL_TIMEOUT_SEC = 600
FLOW_ALLOWED_MODELS = {
    "flow-nano-banana-3": "Nano Banana 3",
    "flow-nano-banana-2-1": "Nano Banana 2.1",
    "flow-nano-banana-2-lite": "Nano Banana 2 Lite",
}
FLOW_ALLOWED_RATIOS = {"9:16", "16:9", "1:1", "4:3", "3:4"}
FLOW_PROFILE_TASKS: dict[str, asyncio.Task] = {}
FLOW_PROFILE_LOCKS: dict[str, asyncio.Lock] = {}
FLOW_BATCH_SELECTION_LOCK = MEDIA_PROFILE_SELECTION_LOCK


async def _drain_gateway_after_pending_jobs():
    while GATEWAY_DRAINING:
        try:
            counts = await asyncio.to_thread(_pending_task_counts)
            pending = int(counts.get("pending_tasks") or 0)
        except Exception as exc:
            print(f"[gateway-drain] cannot read pending task counts: {str(exc)[:200]}", flush=True)
            await asyncio.sleep(5)
            continue
        if pending <= 0:
            print("[gateway-drain] queue is empty; shutting down Gateway", flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        await asyncio.sleep(5)


def _ensure_gateway_drain_monitor():
    global GATEWAY_DRAIN_MONITOR_TASK
    loop = GATEWAY_DRAIN_LOOP
    if not GATEWAY_DRAINING or loop is None or not loop.is_running():
        return
    if GATEWAY_DRAIN_MONITOR_TASK is None or GATEWAY_DRAIN_MONITOR_TASK.done():
        GATEWAY_DRAIN_MONITOR_TASK = loop.create_task(_drain_gateway_after_pending_jobs())


def _request_gateway_drain(signum, frame):
    global GATEWAY_DRAINING
    GATEWAY_DRAINING = True
    loop = GATEWAY_DRAIN_LOOP
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(_ensure_gateway_drain_monitor)


def _request_gateway_resume(signum, frame):
    global GATEWAY_DRAINING
    GATEWAY_DRAINING = False


if hasattr(signal, "SIGUSR1"):
    try:
        signal.signal(signal.SIGUSR1, _request_gateway_drain)
    except ValueError:
        pass  # Importing the app outside its main thread should remain possible.
if hasattr(signal, "SIGUSR2"):
    try:
        signal.signal(signal.SIGUSR2, _request_gateway_resume)
    except ValueError:
        pass

class VideoStaticFiles(StaticFiles):
    """Serve videos inline by default and as attachments for explicit downloads."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        query = parse_qs(bytes(scope.get("query_string", b"")).decode("latin-1"))
        if query.get("download", [""])[0] == "1" and response.status_code in (200, 206):
            requested = str(query.get("filename", ["video.mp4"])[0])[:180]
            filename = re.sub(r'[\\/\r\n\u0000-\u001f\u007f";]', "_", requested).strip()
            filename = filename or "video.mp4"
            ascii_filename = filename.encode("ascii", "ignore").decode("ascii") or "video.mp4"
            ascii_filename = re.sub(r'[\\/\r\n\u0000-\u001f\u007f";]', "_", ascii_filename)
            response.headers["Content-Disposition"] = (
                f'attachment; filename="{ascii_filename}"; '
                f"filename*=UTF-8''{quote(filename, safe='')}"
            )
        return response


app.mount("/videos", VideoStaticFiles(directory=config.DOWNLOAD_DIR), name="videos")


@app.middleware("http")
async def no_cache_video_downloads(request, call_next):
    """Keep a prior watermarked response from being reused by a tunnel/CDN."""
    response = await call_next(request)
    if request.url.path.startswith("/videos/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response

# Background jobs (add/verify/profile-sync), in-memory
JOBS: dict[str, dict] = {}
LOGIN_TASKS: dict[str, asyncio.Task] = {}
ACTIVE_LOGIN_JOB_STATUSES = {"queued", "running"}


def _is_active_job(job: dict | None) -> bool:
    return bool(job and job.get("status") in ACTIVE_LOGIN_JOB_STATUSES)


def _login_job_is_active(name: str) -> bool:
    """Return whether a real login worker owns this profile right now.

    Profile synchronization uses the same per-profile ``JOBS`` slot as login
    jobs.  Checking both the slot and the task map closes the small scheduling
    window between queuing a login and its coroutine starting.
    """
    job = JOBS.get(name, {})
    if job.get("kind") != "profile-sync" and _is_active_job(job):
        return True
    task = LOGIN_TASKS.get(name)
    return task is not None and not task.done()


def _new_login_job(kind: str) -> dict:
    return {
        "kind": kind,
        "status": "queued",
        "error": "",
        "queued_at": time.time(),
        "started_at": 0,
        "finished_at": 0,
        "id": uuid.uuid4().hex,
    }


def _update_job_if_current(name: str, job_id: str, **updates) -> bool:
    """Update a background job only while it is still the current job."""
    current = JOBS.get(name, {})
    if job_id and current.get("id") != job_id:
        return False
    JOBS[name] = {**current, **updates}
    return True


def _start_login_job(name: str, coroutine, job_id: str | None = None):
    job_id = job_id or JOBS.get(name, {}).get("id")
    task = asyncio.create_task(coroutine)
    LOGIN_TASKS[name] = task
    def clear(done):
        if LOGIN_TASKS.get(name) is done:
            LOGIN_TASKS.pop(name, None)
        if done.cancelled():
            return
        try:
            error = done.exception()
        except asyncio.CancelledError:
            return
        if error is None:
            return
        current = JOBS.get(name, {})
        if job_id and current.get("id") != job_id:
            return
        if _is_active_job(current):
            JOBS[name] = {
                **current,
                "status": "failed",
                "error": str(error)[:300],
                "finished_at": time.time(),
            }
            print(
                f"[admin] Login worker crashed name={name}: {str(error)[:240]}",
                flush=True,
            )
    task.add_done_callback(clear)
    return task

# A profile-sync task is intentionally separate from the interactive profile
# session.  The browser must be fully released before a headless verifier can
# open the same persistent profile, and the result should remain visible to
# the dashboard while that hand-off is happening.
PROFILE_SYNC_TASKS: dict[str, asyncio.Task] = {}

# Interactive admin profile sessions, in-memory.  The lock is deliberately
# held for the lifetime of the visible Chromium window so a render cannot
# start using the same persistent profile while an operator is inspecting it.
OPEN_PROFILE_SESSIONS: dict[str, dict] = {}
FLOW_ACTIVE_PROFILE_SESSIONS: dict[str, dict] = {}
OPEN_PROFILE_GUARD = asyncio.Lock()

# A poll window uses a short-lived Chromium context. When Dola is still
# rendering, the task remains durable in SQLite and this map schedules the
# next context without creating a second conversation.
VIDEO_POLL_TASKS: dict[str, asyncio.Task] = {}

# Keep references to the top-level generation/recovery workers so an admin
# can stop a stuck local Chromium session instead of only removing its row
# from SQLite. Poll windows are tracked separately above because they hand
# off to one another while an accepted Dola conversation is still rendering.
VIDEO_WORKER_TASKS: dict[str, asyncio.Task] = {}
VIDEO_CANCELLED_TASKS: set[str] = set()
TASK_REFERENCE_IMAGE_CACHE: dict[str, dict] = {}
ACTIVE_VIDEO_STATUSES = {"queued", "submitting", "processing"}

# Keep new-account and relogin OAuth flows bounded so each profile has its own
# Chromium while no more than the configured number of login windows overlap.
ACCOUNT_LOGIN_SEMAPHORE = asyncio.Semaphore(config.LOGIN_CONCURRENCY)
ACCOUNT_ADD_LAST_FINISHED = 0.0

SIZE_TO_RATIO = {
    "1280x720": "16:9", "1920x1080": "16:9",
    "720x1280": "9:16", "1080x1920": "9:16",
    "1024x1024": "1:1", "1440x1080": "4:3", "1080x1440": "3:4",
}
SUPPORTED_DURATIONS = (5, 10, 15)
ENABLED_MODEL_KEYS = {
    "seedance_2.0", "seedance_v2.0", "seedance_20", "seedance_v20",
    "seedance_2.5", "seedance_v2.5", "seedance_25", "seedance_v25",
}
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
OWNER_ID_RE = re.compile(r"^[0-9a-f]{64}$")


def _normalize_owner_id(value, *, required=False):
    """Validate the Studio's opaque MaiVideo-owner identifier."""
    owner_id = str(value or "").strip().lower()
    if not owner_id:
        if required:
            raise HTTPException(401, "missing task owner")
        return None
    if not OWNER_ID_RE.fullmatch(owner_id):
        raise HTTPException(400, "invalid task owner")
    return owner_id


def _normalize_owner_email(value) -> str:
    email = str(value or "").strip().lower()
    if not email or len(email) > 320:
        return ""
    if "@" not in email or any(ch.isspace() for ch in email):
        return ""
    return email


render_pool = pool

# A risk-controlled profile is temporarily unavailable, rather than logged
# out. This task checks expired cooldowns in the background and restores only
# profiles whose persisted Dola session is valid again.
RISK_RECOVERY_TASK: asyncio.Task | None = None
# Rotating ProxyFB keys are refreshed in the background before their endpoint
# lifetime expires, so opening a profile normally only consumes the cached
# fresh endpoint and does not need to call changeProxy synchronously.
PROXY_ROTATION_TASK: asyncio.Task | None = None
IMAGE_RETENTION_TASK: asyncio.Task | None = None
STARTUP_RECOVERY_TASK: asyncio.Task | None = None


async def _risk_control_recovery_loop():
    # Let Uvicorn answer its readiness probe before an expired risk profile is
    # reopened. The profile check also runs off the main event loop, but this
    # grace period avoids competing with durable task recovery during a cold
    # restart.
    await asyncio.sleep(config.STARTUP_RECOVERY_DELAY_SEC)
    while True:
        try:
            # Risk verification opens Chromium and should wait until the
            # render queue is idle. Starting it beside a batch of 20 video
            # workers can otherwise exhaust browser/CPU resources and make
            # the Gateway appear dead even though the checks are auxiliary.
            pending = await asyncio.to_thread(store.pending_task_count)
            if pending:
                await asyncio.sleep(config.RISK_CONTROL_RECOVERY_INTERVAL_SEC)
                continue
            await pool.recover_expired_risk_accounts()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Recovery is auxiliary; a transient browser/SQLite failure must
            # not stop the API or video workers.
            print(
                f"[risk-recovery] kiểm tra profile hết cooldown thất bại: {str(exc)[:240]}",
                flush=True,
            )
        await asyncio.sleep(config.RISK_CONTROL_RECOVERY_INTERVAL_SEC)


async def _proxy_rotation_loop():
    """Keep ProxyFB endpoints fresh without changing an active render's route."""
    while True:
        try:
            # ProxyFB rotates a shared leased endpoint. Chromium keeps the
            # proxy it started with, so refreshing a key during an active
            # render disconnects every browser currently using that key from
            # Dola. Defer those keys until their browser contexts release them.
            async with pool._dispatch_selection_lock:
                active_proxy_ids = {
                    proxy_id
                    for proxy_id, active_count in pool._active_proxy_dispatches.items()
                    if active_count > 0
                }
            result = await _run_slow_io(
                pool.proxy_manager.rotate_due_proxyfb,
                active_proxy_ids,
            )
            rotated = result.get("rotated", [])
            deferred = result.get("deferred", [])
            failed = result.get("failed", [])
            if rotated or deferred or failed:
                print(
                    f"[proxy-rotation] checked={result.get('checked', 0)} "
                    f"rotated={len(rotated)} deferred_active={len(deferred)} "
                    f"failed={len(failed)}",
                    flush=True,
                )
                for item in failed:
                    print(
                        f"[proxy-rotation] {item.get('name', item.get('proxy_id'))}: "
                        f"{str(item.get('error') or '')[:240]}",
                        flush=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Rotation is auxiliary. A transient ProxyFB/API/SQLite failure
            # must not stop the Gateway; the next short scan retries it.
            print(
                f"[proxy-rotation] kiểm tra tự động thất bại: {str(exc)[:240]}",
                flush=True,
            )
        await asyncio.sleep(config.PROXYFB_ROTATION_CHECK_INTERVAL_SEC)


def _cleanup_expired_image_files(muse_rows: list[dict], flow_rows: list[dict]) -> tuple[int, int]:
    """Remove saved result files and reference caches for expired image rows."""
    files_deleted = 0
    file_errors = 0
    for row in muse_rows:
        task_id = str(row.get("id") or "")
        path = _local_muse_result_path(row)
        if path is not None and path.exists() and path.is_file():
            try:
                path.unlink()
                files_deleted += 1
            except OSError:
                file_errors += 1
        _clear_task_reference_cache(task_id)
    for row in flow_rows:
        task_id = str(row.get("id") or "")
        path = _local_flow_image_path(row)
        if path is not None and path.exists() and path.is_file():
            try:
                path.unlink()
                files_deleted += 1
            except OSError:
                file_errors += 1
        _clear_task_reference_cache(task_id)
    return files_deleted, file_errors


async def _prune_expired_image_history(
    *,
    retention_days: int | None = None,
    now: float | None = None,
    batch_size: int | None = None,
) -> dict:
    """Delete terminal Muse and Flow image rows older than ``retention_days``."""
    days = config.IMAGE_RETENTION_DAYS if retention_days is None else int(retention_days)
    if days <= 0:
        return {
            "disabled": True,
            "retention_days": 0,
            "muse_deleted": 0,
            "flow_deleted": 0,
            "files_deleted": 0,
            "file_errors": 0,
        }
    cutoff = (time.time() if now is None else float(now)) - (days * 86400)
    chunk_limit = max(1, int(config.IMAGE_RETENTION_BATCH_SIZE if batch_size is None else batch_size))
    muse_deleted = 0
    flow_deleted = 0
    files_deleted = 0
    file_errors = 0
    while True:
        muse_rows = await _run_slow_io(muse_batch_store.delete_expired_images, cutoff, chunk_limit)
        if not muse_rows:
            break
        muse_deleted += len(muse_rows)
        deleted_count, error_count = await _run_slow_io(_cleanup_expired_image_files, muse_rows, [])
        files_deleted += deleted_count
        file_errors += error_count
        if len(muse_rows) < chunk_limit:
            break
    while True:
        flow_rows = await _run_slow_io(flow_batch_store.delete_expired_images, cutoff, chunk_limit)
        if not flow_rows:
            break
        flow_deleted += len(flow_rows)
        deleted_count, error_count = await _run_slow_io(_cleanup_expired_image_files, [], flow_rows)
        files_deleted += deleted_count
        file_errors += error_count
        if len(flow_rows) < chunk_limit:
            break
    return {
        "disabled": False,
        "retention_days": days,
        "cutoff": cutoff,
        "muse_deleted": muse_deleted,
        "flow_deleted": flow_deleted,
        "files_deleted": files_deleted,
        "file_errors": file_errors,
    }


async def _image_retention_loop():
    """Periodically prune terminal Muse and Flow image history older than N days."""
    if config.IMAGE_RETENTION_DAYS <= 0:
        return
    await asyncio.sleep(config.STARTUP_RECOVERY_DELAY_SEC)
    while True:
        try:
            result = await _prune_expired_image_history()
            if (
                result.get("muse_deleted")
                or result.get("flow_deleted")
                or result.get("files_deleted")
                or result.get("file_errors")
            ):
                print(
                    f"[image-retention] days={result['retention_days']} "
                    f"muse_deleted={result['muse_deleted']} "
                    f"flow_deleted={result['flow_deleted']} "
                    f"files_deleted={result['files_deleted']} "
                    f"file_errors={result['file_errors']}",
                    flush=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(
                f"[image-retention] dọn dẹp ảnh quá hạn thất bại: {str(exc)[:240]}",
                flush=True,
            )
        await asyncio.sleep(config.IMAGE_RETENTION_CHECK_INTERVAL_SEC)


def _profile_sync_job_is_current(name: str, sync_id: str) -> bool:
    job = JOBS.get(name, {})
    return (
        job.get("id") == sync_id
        and job.get("kind") == "profile-sync"
        and job.get("status") in ACTIVE_LOGIN_JOB_STATUSES
        and not _login_job_is_active(name)
    )


def _profile_sync_targets(name: str) -> tuple[str, ...]:
    """Return only the providers enabled for this profile's session sync."""
    account = _pool_account_by_name(name)
    if account is None:
        return ()
    targets = []
    if account.get("muse_enabled"):
        targets.append("muse")
    if account.get("flow_enabled"):
        targets.append("flow")
    return tuple(targets)


async def _cancel_profile_sync_for_login(name: str):
    """Stop the auxiliary close-profile verifier before queuing OAuth."""
    task = PROFILE_SYNC_TASKS.get(name)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    current = JOBS.get(name, {})
    if current.get("kind") == "profile-sync" and _is_active_job(current):
        if JOBS.get(name) is current:
            JOBS.pop(name, None)
        print(
            f"[admin] Cancelled profile-sync before login name={name}",
            flush=True,
        )


async def _run_profile_sync(
    name: str,
    session: dict,
    sync_id: str,
    targets: tuple[str, ...],
) -> bool | None:
    """Refresh enabled provider login metadata after an interactive profile closes."""
    await asyncio.sleep(config.PROFILE_SYNC_RETRY_DELAY_SEC)
    if not _profile_sync_job_is_current(name, sync_id):
        print(
            f"[admin] Profile {name} sync skipped because a login job owns the profile",
            flush=True,
        )
        return None
    started_at = time.time()
    results: dict[str, bool] = {}
    errors: dict[str, str] = {}
    attempts = config.PROFILE_SYNC_ATTEMPTS
    for target in targets:
        result = False
        last_error = ""
        attempt = 0
        for attempt in range(1, attempts + 1):
            current_job = JOBS.get(name, {})
            if not _profile_sync_job_is_current(name, sync_id):
                print(
                    f"[admin] Profile {name} sync stopped because its job was superseded",
                    flush=True,
                )
                return None
            JOBS[name] = {
                **current_job,
                "status": "running",
                "started_at": started_at,
                "attempt": attempt,
                "target": target,
            }
            try:
                async with ACCOUNT_LOGIN_SEMAPHORE:
                    if target == "muse":
                        result = await _verify_muse_profile_session(name)
                    else:
                        result = await _verify_flow_profile_session(name)
                if result:
                    break
            except Exception as exc:
                last_error = str(exc)[:300]
            if attempt < attempts:
                await asyncio.sleep(config.PROFILE_SYNC_RETRY_DELAY_SEC)
        results[target] = bool(result)
        if not result:
            errors[target] = last_error or (
                "Muse chưa có session hợp lệ"
                if target == "muse"
                else "Google Flow chưa đăng nhập hoặc chưa xác minh được"
            )

    if not _profile_sync_job_is_current(name, sync_id):
        print(
            f"[admin] Profile {name} sync result discarded because its job was superseded",
            flush=True,
        )
        return None
    finished_at = time.time()
    current_job = JOBS.get(name, {})
    if not _profile_sync_job_is_current(name, sync_id):
        return None
    succeeded = all(results.values())
    session["verified_login_ok"] = succeeded
    summary = " · ".join(
        f"{target.upper()}: {'OK' if ok else errors.get(target, 'chưa xác minh')}"
        for target, ok in results.items()
    )
    JOBS[name] = {
        **current_job,
        "status": "success" if succeeded else "failed",
        "ok": succeeded,
        "muse_ok": results.get("muse"),
        "flow_ok": results.get("flow"),
        "targets": list(targets),
        "error": "" if succeeded else summary,
        "attempt": attempt,
        "finished_at": finished_at,
    }
    print(
        f"[admin] Profile {name} closed; provider sync {summary or 'skipped'}",
        flush=True,
    )
    return succeeded


def _start_profile_sync(name: str, session: dict) -> asyncio.Task | None:
    """Starts one post-close verification task and deduplicates callbacks."""
    targets = _profile_sync_targets(name)
    if not targets:
        print(
            f"[admin] Profile {name} close-sync skipped because Muse and Flow are disabled",
            flush=True,
        )
        session["verified_login_ok"] = None
        return None
    if _login_job_is_active(name):
        print(
            f"[admin] Profile {name} close-sync skipped because login is queued/running",
            flush=True,
        )
        return None
    existing = PROFILE_SYNC_TASKS.get(name)
    if existing is not None and not existing.done():
        return existing
    sync_id = uuid.uuid4().hex
    JOBS[name] = {
        "kind": "profile-sync",
        "status": "queued",
        "ok": None,
        "error": "",
        "queued_at": time.time(),
        "started_at": 0,
        "finished_at": 0,
        "attempt": 0,
        "targets": list(targets),
        "id": sync_id,
    }
    task = asyncio.create_task(_run_profile_sync(name, session, sync_id, targets))
    PROFILE_SYNC_TASKS[name] = task

    def clear_task(done_task):
        if PROFILE_SYNC_TASKS.get(name) is done_task:
            PROFILE_SYNC_TASKS.pop(name, None)

    task.add_done_callback(clear_task)
    return task


async def _watch_open_profile(name: str, session: dict):
    """Detects a native Chromium close when Patchright emits no close event."""
    probe_failures = 0
    next_probe_at = 0.0
    try:
        while not session.get("cleaned"):
            await asyncio.sleep(1)
            if session.get("cleaned"):
                return
            context = session.get("context")
            if context is None:
                await _cleanup_open_profile(name, session)
                return
            try:
                pages = context.pages
                open_pages = [page for page in pages if not page.is_closed()]
                if not open_pages:
                    await _cleanup_open_profile(name, session)
                    return
                now = time.monotonic()
                if now >= next_probe_at:
                    next_probe_at = now + 2
                    await asyncio.wait_for(
                        open_pages[0].evaluate("() => document.readyState"),
                        timeout=4,
                    )
                    probe_failures = 0

            except asyncio.CancelledError:
                raise
            except Exception:
                # A transient navigation can briefly reject the probe. Two
                # consecutive failures are enough to identify a disconnected
                # native window without reacting to one slow page load.
                probe_failures += 1
                if probe_failures >= 2:
                    await _cleanup_open_profile(name, session)
                    return
    except asyncio.CancelledError:
        raise


async def _cleanup_open_profile(name: str, session: dict):
    """Releases the profile and starts automatic post-close verification."""
    if session.get("cleaned"):
        return
    session["cleaned"] = True
    if OPEN_PROFILE_SESSIONS.get(name) is session:
        OPEN_PROFILE_SESSIONS.pop(name, None)

    watch_task = session.get("watch_task")
    if watch_task is not None and watch_task is not asyncio.current_task():
        watch_task.cancel()
        try:
            await watch_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    pool_slot = session.get("playwright_pool_slot")
    if pool_slot is not None:
        session["playwright_pool_slot"] = None
        await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot)
    else:
        manager = session.get("playwright")
        if manager is not None:
            try:
                await manager.stop()
            except Exception:
                pass

    lock = session.get("lock")
    if session.get("lock_acquired"):
        session["lock_acquired"] = False
        if lock is not None and lock.locked():
            lock.release()

    # If the operator logged in while the window was open, refresh the
    # persisted account status automatically after the window closes. The
    # verification starts only after the profile lock is released, so it can
    # safely reopen the same persistent profile in headless mode.
    if session.get("verify_on_close") and not session.get("verification_started"):
        session["verification_started"] = True
        sync_task = _start_profile_sync(name, session)
        if sync_task is not None and session.get("wait_for_verify"):
            try:
                session["verified_login_ok"] = await sync_task
            except Exception:
                session["verified_login_ok"] = False
        elif sync_task is None:
            # A login worker has taken ownership of the profile. Do not let a
            # skipped close-sync make the close endpoint report a false login
            # result while the OAuth job is still queued/running.
            session["verified_login_ok"] = None


def _schedule_open_profile_cleanup(name: str, session: dict):
    """Schedules cleanup when the operator closes Chromium manually."""
    if session.get("closing") or session.get("cleaned") or session.get("cleanup_scheduled"):
        return
    session["cleanup_scheduled"] = True
    asyncio.create_task(_cleanup_open_profile(name, session))


async def _open_account_profile(
    name: str,
    allow_job_id: str | None = None,
    target: str = "auto",
) -> dict:
    """Open a persisted profile at an enabled provider's landing page."""
    if target not in {"auto", "muse", "flow", "blank"}:
        raise ValueError("target phải là auto, muse, flow hoặc blank")
    sync_targets = await _run_fast(_profile_sync_targets, name)
    if target == "auto":
        account = (await _run_fast(_pool_account_by_name, name)) or {}
        target = (
            "muse" if "muse" in sync_targets
            else "flow" if account.get("flow_enabled")
            else "blank"
        )
    async with OPEN_PROFILE_GUARD:
        existing = OPEN_PROFILE_SESSIONS.get(name)
        if existing is not None:
            try:
                pages = existing["context"].pages
                page = pages[0] if pages else await existing["context"].new_page()
                await page.bring_to_front()
                return {
                    "already_open": True,
                    "opened_at": existing["opened_at"],
                    "extension_loaded": existing["extension_loaded"],
                    "proxy_id": existing.get("proxy_id"),
                    "proxy_name": existing.get("proxy_name", "Global mặc định"),
                    "proxy_status": existing.get("proxy_status", "default"),
                    "service_target": existing.get("service_target", "blank"),
                    "dola_navigation_ok": existing.get("dola_navigation_ok", True),
                    "dola_navigation_error": existing.get("dola_navigation_error", ""),
                }
            except Exception:
                # A native window may have been closed between requests. Let
                # the normal cleanup path release its lock before reopening.
                await _cleanup_open_profile(name, existing)

        job = JOBS.get(name, {})
        if job.get("status") in {"queued", "running"} and job.get("id") != allow_job_id:
            raise RuntimeError("account login is queued or running")
        if pool.account_is_busy(name):
            raise RuntimeError("account profile is busy; wait for the current operation to finish")

        profile_dir = pool.accounts_dir / name
        if not profile_dir.is_dir():
            raise FileNotFoundError(f"Profile does not exist: {profile_dir}")

        lock = pool.account_lock(name)
        if lock.locked():
            raise RuntimeError("account profile is busy; wait for the current operation to finish")
        await lock.acquire()

        manager = None
        context = None
        dola_navigation_ok = None
        dola_navigation_error = ""
        service_navigation_error = ""
        try:
            # ProxyFB activation and IP checks perform blocking I/O and may
            # wait up to 120 seconds. Keep the HTTP event loop responsive throughout.
            proxy = await _run_slow_io(pool.proxy_for_account, name)
            proxy_metadata = await _run_fast(pool.proxy_manager.account_public, name)
            manager = await async_playwright().start()
            extension_loaded = False
            context = await launch_account_context(
                manager,
                name,
                headless=False,
                use_extension=False,
                hide_window=False,
                proxy=proxy,
            )
            page = context.pages[0] if context.pages else await context.new_page()
            if target == "muse":
                try:
                    await page.goto(
                        "https://muse.ai/",
                        timeout=config.OPEN_PROFILE_NAV_TIMEOUT_SEC * 1000,
                        wait_until="domcontentloaded",
                    )
                    await page.wait_for_timeout(1500)
                except Exception as exc:
                    try:
                        open_pages = [item for item in context.pages if not item.is_closed()]
                    except Exception:
                        open_pages = []
                    if not open_pages:
                        raise
                    service_navigation_error = f"{type(exc).__name__}: {str(exc)[:240]}"
                    print(
                        f"[admin] Profile {name} opened, but Muse navigation did not complete: "
                        f"{service_navigation_error}",
                        flush=True,
                    )
            elif target == "flow":
                try:
                    await page.goto(
                        "https://flow.google.com/",
                        timeout=config.OPEN_PROFILE_NAV_TIMEOUT_SEC * 1000,
                        wait_until="domcontentloaded",
                    )
                    await page.wait_for_timeout(1200)
                except Exception as exc:
                    try:
                        open_pages = [item for item in context.pages if not item.is_closed()]
                    except Exception:
                        open_pages = []
                    if not open_pages:
                        raise
                    service_navigation_error = f"{type(exc).__name__}: {str(exc)[:240]}"
                    print(
                        f"[admin] Profile {name} opened, but Google Flow navigation did not complete: "
                        f"{service_navigation_error}",
                        flush=True,
                    )
            session = {
                "context": context,
                "playwright": manager,
                "lock": lock,
                "lock_acquired": True,
                "opened_at": time.time(),
                "extension_loaded": extension_loaded,
                "service_target": target,
                "sync_targets": sync_targets,
                "verify_on_close": True,
                "proxy_id": proxy_metadata.get("proxy_id"),
                "proxy_name": proxy_metadata.get("proxy_name", "Global mặc định"),
                "proxy_status": proxy_metadata.get("proxy_status", "default"),
                "dola_navigation_ok": dola_navigation_ok,
                "dola_navigation_error": dola_navigation_error,
                "service_navigation_error": service_navigation_error,
            }
            OPEN_PROFILE_SESSIONS[name] = session
            context.on("close", lambda *_args: _schedule_open_profile_cleanup(name, session))
            session["watch_task"] = asyncio.create_task(_watch_open_profile(name, session))
            try:
                await page.bring_to_front()
            except Exception:
                pass
            return {
                "already_open": False,
                "opened_at": session["opened_at"],
                "extension_loaded": extension_loaded,
                "service_target": target,
                "proxy_id": session["proxy_id"],
                "proxy_name": session["proxy_name"],
                "proxy_status": session["proxy_status"],
                "dola_navigation_ok": dola_navigation_ok,
                "dola_navigation_error": dola_navigation_error,
                "service_navigation_error": service_navigation_error,
            }
        except BaseException:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if manager is not None:
                try:
                    await manager.stop()
                except Exception:
                    pass
            if lock.locked():
                lock.release()
            raise


async def _close_open_profile(name: str, verify_on_close: bool = True) -> tuple[bool, bool | None]:
    """Closes a profile opened from the admin dashboard."""
    session = OPEN_PROFILE_SESSIONS.get(name)
    if session is None:
        return False, None
    session["closing"] = True
    session["verify_on_close"] = verify_on_close
    session["wait_for_verify"] = bool(verify_on_close)
    try:
        await session["context"].close()
    except Exception:
        pass
    finally:
        await _cleanup_open_profile(name, session)
    return True, session.get("verified_login_ok")


@app.on_event("shutdown")
async def _close_all_open_profiles():
    """Does not leave native Chromium processes behind on Gateway shutdown."""
    global RISK_RECOVERY_TASK, PROXY_ROTATION_TASK, IMAGE_RETENTION_TASK, STARTUP_RECOVERY_TASK
    global GATEWAY_DRAIN_MONITOR_TASK, GATEWAY_DRAINING
    # Stop accepting work before cancelling workers. Active Dola tasks keep
    # their durable queued/submitting/processing state in SQLite; startup
    # recovery will resubmit only work with no conversation id and poll the
    # existing conversation for accepted work.
    GATEWAY_DRAINING = True
    if STARTUP_RECOVERY_TASK is not None:
        STARTUP_RECOVERY_TASK.cancel()
        await asyncio.gather(STARTUP_RECOVERY_TASK, return_exceptions=True)
        STARTUP_RECOVERY_TASK = None

    video_workers = list({
        *VIDEO_WORKER_TASKS.values(),
        *VIDEO_POLL_TASKS.values(),
    })
    VIDEO_CANCELLED_TASKS.update({
        *VIDEO_WORKER_TASKS.keys(),
        *VIDEO_POLL_TASKS.keys(),
    })
    for task in video_workers:
        if not task.done():
            task.cancel()
    if video_workers:
        # Cancellation leaves durable task rows active for resume_incomplete_tasks()
        # on the next Gateway start. Await finally blocks so SQLite updates,
        # profile reservations, and Chromium contexts are released first.
        await asyncio.gather(*video_workers, return_exceptions=True)
    VIDEO_WORKER_TASKS.clear()
    VIDEO_POLL_TASKS.clear()
    VIDEO_CANCELLED_TASKS.clear()

    flow_workers = list(FLOW_PROFILE_TASKS.values())
    for task in flow_workers:
        if not task.done():
            task.cancel()
    if flow_workers:
        await asyncio.gather(*flow_workers, return_exceptions=True)
    FLOW_PROFILE_TASKS.clear()
    muse_workers = list({
        *MUSE_BATCH_TASKS.values(),
        *MUSE_BATCH_RETRY_TASKS.values(),
    })
    for task in muse_workers:
        if not task.done():
            task.cancel()
    if muse_workers:
        # Muse workers persist unsent jobs as queued and uncertain/sent work as
        # poll-only before closing their Playwright contexts. Await that cleanup
        # so stopping the Gateway cannot leave browser-driver children running.
        await asyncio.gather(*muse_workers, return_exceptions=True)
    MUSE_BATCH_TASKS.clear()
    MUSE_BATCH_RETRY_TASKS.clear()
    if GATEWAY_DRAIN_MONITOR_TASK is not None:
        GATEWAY_DRAIN_MONITOR_TASK.cancel()
        await asyncio.gather(GATEWAY_DRAIN_MONITOR_TASK, return_exceptions=True)
        GATEWAY_DRAIN_MONITOR_TASK = None
    if RISK_RECOVERY_TASK is not None:
        RISK_RECOVERY_TASK.cancel()
        try:
            await RISK_RECOVERY_TASK
        except asyncio.CancelledError:
            pass
        RISK_RECOVERY_TASK = None
    if PROXY_ROTATION_TASK is not None:
        PROXY_ROTATION_TASK.cancel()
        try:
            await PROXY_ROTATION_TASK
        except asyncio.CancelledError:
            pass
        PROXY_ROTATION_TASK = None
    if IMAGE_RETENTION_TASK is not None:
        IMAGE_RETENTION_TASK.cancel()
        try:
            await IMAGE_RETENTION_TASK
        except asyncio.CancelledError:
            pass
        IMAGE_RETENTION_TASK = None
    for name in list(OPEN_PROFILE_SESSIONS):
        await _close_open_profile(name, verify_on_close=False)
    await _PLAYWRIGHT_DRIVER_POOL.stop_all()


def _generated_profile_name(email: str) -> str:
    """Create a stable, filesystem-safe Chromium profile id from an email."""
    normalized = email.strip().lower()
    local = normalized.split("@", 1)[0]
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", local).strip("-_") or "account"
    suffix = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    max_base_length = 32 - len(suffix) - 1
    return base[:max_base_length] + "-" + suffix


class KeyConcurrencyLimiter:
    """Concurrency limits per API Key; 0 = unlimited."""

    def __init__(self):
        self._condition = asyncio.Condition()
        self._active: defaultdict[str, int] = defaultdict(int)

    async def acquire(self, api_key_hash: str | None, limit: int):
        if not api_key_hash or limit <= 0:
            return
        async with self._condition:
            while self._active[api_key_hash] >= limit:
                await self._condition.wait()
            self._active[api_key_hash] += 1

    async def release(self, api_key_hash: str | None):
        if not api_key_hash:
            return
        async with self._condition:
            if self._active[api_key_hash] > 0:
                self._active[api_key_hash] -= 1
            if self._active[api_key_hash] == 0:
                self._active.pop(api_key_hash, None)
            self._condition.notify_all()



key_limiter = KeyConcurrencyLimiter()


# ===== Authentication =====


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _anonymous_client() -> dict:
    return {
        "api_key_hash": None,
        "api_key_name": "Anonymous",
        "daily_limit": 0,
        "concurrency_limit": 0,
        "allowed_durations": list(SUPPORTED_DURATIONS),
        "owner_id": None,
    }


def _env_client(key: str) -> dict:
    return {
        "api_key_hash": _hash_key(key),
        "api_key_name": f"Env Key ({key[:8]}…)",
        "daily_limit": 0,
        "concurrency_limit": 0,
        "allowed_durations": list(SUPPORTED_DURATIONS),
        "owner_id": None,
    }


def _signed_studio_owner(owner_id: str | None, signature: str | None) -> str | None:
    """Accept an owner scope only when it is signed by the Studio server."""
    if not owner_id or not signature:
        return None
    normalized_owner = _normalize_owner_id(owner_id)
    message = ("dola-studio-owner:" + normalized_owner).encode("utf-8")
    secrets = [config.ADMIN_KEY, *config.API_KEYS, config.TASK_OWNER_SECRET]
    for secret in dict.fromkeys(str(value or "").strip() for value in secrets):
        if not secret:
            continue
        expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, str(signature).strip().lower()):
            return normalized_owner
    return None


def _auth(authorization, owner_header=None, internal_signature=None):
    """Returns client policy; signed Studio requests remain separate from user keys."""
    internal_owner = _signed_studio_owner(owner_header, internal_signature)
    if internal_owner:
        return {
            "api_key_hash": _hash_key("studio:" + internal_owner),
            "api_key_name": "MaiVideo Studio",
            "daily_limit": 0,
            "concurrency_limit": 0,
            "allowed_durations": list(SUPPORTED_DURATIONS),
            "owner_id": internal_owner,
        }

    if not config.API_KEYS and not store.has_enabled_keys() and not store.has_user_keys():
        return _anonymous_client()
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    key = authorization[7:].strip()
    if not key:
        raise HTTPException(401, "missing bearer token")
    if key in config.API_KEYS:
        client = _env_client(key)
    else:
        record = store.get_key(key)
        if not record or not store.is_key_valid(key):
            raise HTTPException(401, "invalid api key")
        store.touch_key(key)
        client = {
            "api_key_hash": _hash_key(key),
            "api_key_name": record["name"] or "Unnamed Client",
            "daily_limit": record["daily_limit"],
            "concurrency_limit": record["concurrency_limit"],
            "allowed_durations": record["allowed_durations"],
            "owner_id": _normalize_owner_id(record.get("owner_id")),
            "owner_email": _normalize_owner_email(record.get("owner_email")),
        }

    bound_owner = client.get("owner_id")
    if bound_owner and owner_header:
        requested_owner = _normalize_owner_id(owner_header)
        if requested_owner != bound_owner:
            raise HTTPException(403, "API key không thuộc task owner được yêu cầu")
    return client


def _admin_auth(x_admin_key: str | None):
    if not config.ADMIN_KEY:
        return
    if x_admin_key != config.ADMIN_KEY:
        raise HTTPException(401, "invalid admin key")


def _user_key_admin_auth(x_admin_key: str | None):
    """Never expose user-key management through an unprotected Gateway."""
    if not config.ADMIN_KEY:
        raise HTTPException(503, "Cần cấu hình DOLA_ADMIN_KEY để quản lý API key người dùng")
    _admin_auth(x_admin_key)


def _resolve_profile_names(values: list[str]) -> list[str]:
    """Resolve admin supplied profile names/emails to canonical pool names."""
    aliases = {}
    for item in render_pool.list_accounts():
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aliases[name.casefold()] = name
        email = str(item.get("email") or "").strip()
        if email:
            aliases[email.casefold()] = name

    resolved = []
    for value in values:
        alias = str(value or "").strip().casefold()
        canonical = aliases.get(alias)
        if not canonical:
            raise HTTPException(404, f"Không tìm thấy profile: {value}")
        resolved.append(canonical)
    return resolved


def _normalize_allowed_durations(values) -> list[int]:
    if values is None:
        return list(SUPPORTED_DURATIONS)
    try:
        normalized = sorted({int(value) for value in values})
    except (TypeError, ValueError):
        raise HTTPException(422, "allowed_durations must be an array of 5, 10, or 15")
    if not normalized or any(value not in SUPPORTED_DURATIONS for value in normalized):
        raise HTTPException(422, "allowed_durations must contain at least one of 5, 10, or 15")
    return normalized


# ===== Client API =====


REFERENCE_IMAGES_FIELD_DESCRIPTION = (
    "Public HTTP(S) image URLs, data:image/jpeg|png|webp;base64,... data URIs, "
    "or raw Base64 for JPEG/PNG/WEBP. Maximum 25 MiB per image and 100 MiB "
    "total decoded inline data per request."
)


class VideoGenRequest(BaseModel):
    model: str = "seedance-2.5"
    prompt: str = Field(..., min_length=1)
    chat_mode: str | None = Field(
        default="Fast",
        pattern="^(Fast|Pro)$",
        description="Dola video chat mode. Defaults to Fast when omitted.",
    )
    # Admin-only profile pin used for controlled profile smoke tests.
    account: str | None = Field(default=None, min_length=1, max_length=128)
    size: str | None = None
    ratio: str | None = None
    duration: int | None = Field(
        None,
        ge=5,
        le=15,
        description="Only 5, 10, or 15 seconds are accepted.",
        json_schema_extra={"enum": [5, 10, 15]},
    )
    reference_images: list[str] = Field(
        default_factory=list, description=REFERENCE_IMAGES_FIELD_DESCRIPTION
    )
    # Optional original browser filenames, kept in the same order as the
    # reference_images manifest so retries and extension uploads are stable.
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = "none"

    model_config = {
        "json_schema_extra": {
            "examples": [{
                "model": "seedance-2.5",
                "prompt": "A cinematic shot of a small red boat crossing a misty lake at sunrise.",
                "chat_mode": "Fast",
                "duration": 10,
                "ratio": "16:9",
                "reference_images": [],
            }]
        }
    }


class VideoBatchRequest(BaseModel):
    model: str = "seedance-2.5"
    prompts: list[str] = Field(..., min_length=1, max_length=100)
    chat_mode: str | None = Field(
        default="Fast",
        pattern="^(Fast|Pro)$",
        description="Dola video chat mode. Defaults to Fast when omitted.",
    )
    # Admin-only, one canonical profile/email per prompt. This remains
    # optional so existing clients continue to use normal pool scheduling.
    accounts: list[str] | None = Field(default=None, max_length=100)
    size: str | None = None
    ratio: str | None = None
    duration: int | None = Field(
        None,
        ge=5,
        le=15,
        description="Only 5, 10, or 15 seconds are accepted.",
        json_schema_extra={"enum": [5, 10, 15]},
    )
    reference_images: list[str] = Field(
        default_factory=list, description=REFERENCE_IMAGES_FIELD_DESCRIPTION
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = "none"

    model_config = {
        "json_schema_extra": {
            "examples": [{
                "model": "seedance-2.5",
                "chat_mode": "Fast",
                "prompts": [
                    "A cinematic shot of a red boat crossing a misty lake.",
                    "A close-up of a lighthouse beam cutting through fog.",
                ],
                "duration": 10,
                "ratio": "16:9",
            }]
        }
    }


class MuseBatchRequest(BaseModel):
    media_type: str = Field(..., pattern="^(image|video)$")
    prompts: list[str] = Field(..., min_length=1, max_length=100)
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    duration: int | None = Field(
        default=None,
        ge=5,
        le=30,
        description="Muse video duration in seconds: 5 to 30. Defaults to 10.",
    )
    ratio: str = Field(
        default="9:16",
        pattern="^(9:16|16:9|1:1|4:3|3:4)$",
        description="Requested aspect ratio. Gateway places this before the prompt sent to Muse.",
    )
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = Field(default="none", pattern="^(none|sketch)$")
    character_color_description: str = Field(default="", max_length=800)
    billing_reservation_id: str | None = Field(default=None, max_length=160)
    billing_job_id: str | None = Field(default=None, max_length=160)
    billing_quantity: int = Field(default=0, ge=0, le=100)
    billing_chargeable: bool = True


class MuseGenerationRequest(BaseModel):
    media_type: str = Field(..., pattern="^(image|video)$")
    prompt: str = Field(..., min_length=1, max_length=config.MAX_PROMPT_CHARS)
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    duration: int | None = Field(
        default=None,
        ge=5,
        le=30,
        description="Muse video duration in seconds: 5 to 30. Defaults to 10.",
    )
    ratio: str = Field(
        default="9:16",
        pattern="^(9:16|16:9|1:1|4:3|3:4)$",
        description="Requested aspect ratio. Gateway places this before the prompt sent to Muse.",
    )
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = Field(default="none", pattern="^(none|sketch)$")
    character_color_description: str = Field(default="", max_length=800)
    billing_reservation_id: str | None = Field(default=None, max_length=160)
    billing_job_id: str | None = Field(default=None, max_length=160)
    billing_quantity: int = Field(default=0, ge=0, le=100)
    billing_chargeable: bool = True


class MuseRetryBillingRequest(BaseModel):
    billing_reservation_id: str = Field(..., min_length=1, max_length=160)
    billing_job_id: str = Field(..., min_length=1, max_length=160)
    billing_quantity: int = Field(default=1, ge=1, le=100)
    billing_chargeable: bool = True


class MuseCreditSettlementRequest(BaseModel):
    billing_job_id: str = Field(..., min_length=1, max_length=160)
    status: Literal["committed", "released"]
    media_type: Literal["image", "video"] = "image"


class MuseApiGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=config.MAX_PROMPT_CHARS)
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    duration: int | None = Field(
        default=None,
        ge=5,
        le=30,
        description="Muse video duration in seconds: 5 to 30. Defaults to 10.",
    )
    ratio: str = Field(
        default="9:16",
        pattern="^(9:16|16:9|1:1|4:3|3:4)$",
        description="Requested aspect ratio. Gateway places this before the prompt sent to Muse.",
    )
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = Field(default="none", pattern="^(none|sketch)$")
    character_color_description: str = Field(default="", max_length=800)

    model_config = {
        "json_schema_extra": {
            "examples": [{
                "prompt": "A glass greenhouse in a misty forest at sunrise.",
                "ratio": "1:1",
                "reference_images": ["https://example.com/greenhouse-reference.png"],
            }]
        }
    }


class MuseApiBatchRequest(BaseModel):
    prompts: list[str] = Field(..., min_length=1, max_length=100)
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    duration: int | None = Field(
        default=None,
        ge=5,
        le=30,
        description="Muse video duration in seconds: 5 to 30. Defaults to 10.",
    )
    ratio: str = Field(
        default="9:16",
        pattern="^(9:16|16:9|1:1|4:3|3:4)$",
        description="Requested aspect ratio. Gateway places this before each prompt sent to Muse.",
    )
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)
    reference_image_mode: str = Field(default="none", pattern="^(none|sketch)$")
    character_color_description: str = Field(default="", max_length=800)

    model_config = {
        "json_schema_extra": {
            "examples": [{
                "prompts": [
                    "A glass greenhouse in a misty forest at sunrise.",
                    "A ceramic tea set on a quiet lakeside table.",
                ],
                "ratio": "1:1",
            }]
        }
    }


class MuseJobsBulkDelete(BaseModel):
    media_type: str = Field(..., pattern="^(image|video)$")
    task_ids: list[str] = Field(..., min_length=1, max_length=200)


class FlowVideoBulkDelete(BaseModel):
    ids: list[str] = Field(..., min_length=1, max_length=200)


class MuseProfileOpenRequest(BaseModel):
    account_email: str = Field(default=MUSE_DEFAULT_PROFILE_EMAIL, min_length=3, max_length=320)
    target: str = Field(default="muse", pattern="^(muse|gmail)$")


class FlowProfileInspectRequest(BaseModel):
    account_email: str = Field(..., min_length=3, max_length=320)
    project_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{20,40}$")


class PublicFlowImageGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=config.MAX_PROMPT_CHARS)
    model: Literal[
        "flow-nano-banana-3",
        "flow-nano-banana-2-1",
        "flow-nano-banana-2-lite",
    ] = "flow-nano-banana-3"
    ratio: str = Field(default="16:9", pattern="^(9:16|16:9|1:1|4:3|3:4)$")
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=30)


class FlowImageGenerationRequest(PublicFlowImageGenerationRequest):
    billing_reservation_id: str | None = Field(default=None, max_length=160)
    billing_job_id: str | None = Field(default=None, max_length=160)
    billing_quantity: int = Field(default=0, ge=0, le=100)
    billing_chargeable: bool = True


class PublicFlowVideoGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=config.MAX_PROMPT_CHARS)
    model: Literal["flow-omni-1.2-flash"] = FLOW_VIDEO_MODEL
    duration: int = Field(default=8, ge=5, le=15)
    resolution: Literal["720p"] = FLOW_VIDEO_RESOLUTION
    ratio: str = Field(default="16:9", pattern="^(9:16|16:9|1:1|4:3|3:4)$")
    account_email: str | None = Field(default=None, min_length=3, max_length=320)
    reference_images: list[str] = Field(
        default_factory=list,
        max_length=10,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] = Field(default_factory=list, max_length=10)
    reference_mode: Literal["ingredients", "frames"] = "ingredients"


class FlowVideoGenerationRequest(PublicFlowVideoGenerationRequest):
    billing_reservation_id: str | None = Field(default=None, max_length=160)
    billing_job_id: str | None = Field(default=None, max_length=160)
    billing_quantity: int = Field(default=0, ge=0, le=100)
    billing_chargeable: bool = True


class FlowVideoCreditSettlementRequest(BaseModel):
    status: Literal["committed", "released"]


class FlowImageCreditSettlementRequest(BaseModel):
    status: Literal["committed", "released"]


class MuseBulkLoginRequest(BaseModel):
    names: list[str] = Field(..., min_length=1, max_length=MAX_TEST_ITEMS)
    pickup_urls: dict[str, str] = Field(default_factory=dict)


class TaskRetryRequest(BaseModel):
    # Admin retries may pin a logical task to the profile selected by the
    # operator. The public client retry path remains pool-managed.
    account: str | None = Field(default=None, min_length=1, max_length=128)
    # Admin retries can exclude profiles already used by the same logical job.
    excluded_accounts: list[str] | None = Field(default=None, max_length=100)
    # The Studio may repair a legacy sketch task by sending the same images
    # with fresh MaiVideo session-bearing URLs from its media library.
    reference_images: list[str] | None = Field(
        default=None,
        max_length=30,
        description=REFERENCE_IMAGES_FIELD_DESCRIPTION,
    )
    reference_image_names: list[str] | None = Field(default=None, max_length=30)
    reference_image_mode: str | None = None
    # A retry can reuse only the exact reference snapshot already persisted
    # for this task when the original MaiVideo library files were removed.
    use_cached_reference_snapshot: bool = False


class AdminNoVideoRetryRequest(BaseModel):
    # The operator copies the final assistant response observed in the Dola
    # conversation. The route accepts only a generic no-video response and
    # keeps policy refusals on their separate handling path.
    response: str = Field(min_length=1, max_length=5000)


class TaskResponse(BaseModel):
    id: str
    status: str
    model: str | None = None
    duration: int | None = None
    prompt: str | None = None
    # Logical Chromium/Dola profile that accepted the composer input. This is
    # intentionally exposed to the dashboard so an operator can inspect the
    # exact profile used by a task.
    account: str | None = None
    chat_url: str | None = None
    video_url: str | None = None
    error: str | None = None
    failure_code: str | None = None
    video_metadata: dict | None = None
    timings: dict | None = None
    reference_image_names: list[str] = Field(default_factory=list)
    reference_image_mode: str = "none"
    retry_of: str | None = None
    retry_count: int = 0


def _resolve_ratio(size, ratio):
    if size and size in SIZE_TO_RATIO:
        return SIZE_TO_RATIO[size]
    return ratio


def _truncate_prompt(prompt) -> str:
    """Normalize one prompt and remove content beyond Dola's input limit."""
    return video_prompt(prompt, config.MAX_PROMPT_CHARS)


def _normalize_reference_image_mode(value, prompt="") -> str:
    """Keep the reference-mode state explicit, including legacy sketch rows."""
    raw = str(value or "").strip().lower()
    if raw == "sketch":
        return "sketch"
    if SKETCH_COLOR_RESTORATION_MARKER.lower() in str(prompt or "").lower():
        return "sketch"
    return "none"


def _validate_video_config(client: dict, model, prompt, duration, size=None, ratio=None):
    """Validate and normalize one generation config for all client endpoints."""
    prompt_value = _truncate_prompt(prompt)
    if not prompt_value:
        raise HTTPException(422, "prompt must not be empty")

    duration_value = int(duration or 15)
    if duration_value not in SUPPORTED_DURATIONS:
        raise HTTPException(422, "Currently supports durations of 5s, 10s, and 15s")

    model_value = str(model or "seedance-2.0").strip()
    model_key = model_value.lower().replace("-", "_")
    if model_key not in ENABLED_MODEL_KEYS:
        raise HTTPException(422, "Chỉ hỗ trợ Seedance 2.0 hoặc Seedance 2.5")
    if duration_value not in client["allowed_durations"]:
        raise HTTPException(422, f"Current API Key is not allowed to generate {duration_value}s videos")

    resolved_ratio = _resolve_ratio(size, ratio)
    if resolved_ratio and resolved_ratio not in {"9:16", "16:9", "1:1", "4:3", "3:4"}:
        raise HTTPException(422, "Invalid aspect ratio")
    resolved_ratio = resolved_ratio or "16:9"
    clean_prompt = strip_generated_video_envelope(prompt_value) or prompt_value
    prompt_value = video_prompt(clean_prompt, config.MAX_PROMPT_CHARS)
    return model_value, prompt_value, resolved_ratio, duration_value


def _encode_video_metadata(result: dict) -> str | None:
    metadata = result.get("video_metadata") if isinstance(result, dict) else None
    if not isinstance(metadata, dict) or not metadata:
        return None
    return json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))


def _decode_video_metadata(raw) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _encode_task_timings(timings: dict) -> str | None:
    if not isinstance(timings, dict) or not timings:
        return None
    return json.dumps(timings, ensure_ascii=False, separators=(",", ":"))


def _decode_task_timings(raw) -> dict | None:
    value = _decode_video_metadata(raw)
    return value if isinstance(value, dict) else None


def _dola_chat_url(conversation_id) -> str | None:
    value = str(conversation_id or "").strip()
    if not re.fullmatch(r"\d{6,80}", value):
        return None
    return f"https://www.dola.com/chat/{value}"


async def _open_queue_job_page(account_name: str, provider: str, task_id: str, destination: str) -> dict:
    """Open one job URL in a dedicated tab inside the profile that created it."""
    page_key = f"{provider}:{task_id}"
    worker_session = None
    worker_page = None
    if provider == "flow":
        async with OPEN_PROFILE_GUARD:
            candidate = FLOW_ACTIVE_PROFILE_SESSIONS.get(account_name)
            if candidate is not None and not candidate.get("closing"):
                worker_session = candidate
                worker_session["keep_open_for_inspection"] = True
                pages_by_job = worker_session.setdefault("queue_job_pages", {})
                worker_page = pages_by_job.get(page_key)
                if worker_page is None or worker_page.is_closed():
                    worker_page = await worker_session["context"].new_page()
                    pages_by_job[page_key] = worker_page

    if worker_session is not None and worker_page is not None:
        await worker_page.goto(destination, wait_until="domcontentloaded", timeout=90000)
        await worker_page.wait_for_timeout(800)
        try:
            await _restore_visible_window(worker_session["context"], page=worker_page)
        except Exception:
            pass
        await worker_page.bring_to_front()
        return {
            "ok": True,
            "provider": provider,
            "profile": account_name,
            "url": str(worker_page.url or destination),
            "already_open": True,
            "shared_worker_window": True,
        }

    await _open_account_profile(account_name, allow_job_id=task_id, target=provider)
    session = OPEN_PROFILE_SESSIONS.get(account_name)
    if session is None or session.get("cleaned"):
        raise RuntimeError("Không giữ được profile Chromium đang mở")

    context = session["context"]
    pages_by_job = session.setdefault("queue_job_pages", {})
    page = pages_by_job.get(page_key)
    if page is None or page.is_closed():
        page = await context.new_page()
        pages_by_job[page_key] = page
    await page.goto(destination, wait_until="domcontentloaded", timeout=90000)
    await page.wait_for_timeout(800)
    try:
        await _restore_visible_window(context, page=page)
    except Exception:
        pass
    await page.bring_to_front()
    return {
        "ok": True,
        "provider": provider,
        "profile": account_name,
        "url": str(page.url or destination),
        "already_open": False,
    }


@app.post("/api/admin/render-queue/{provider}/{task_id}/open-chat")
async def admin_open_render_queue_job_chat(
    provider: str,
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Open a job's saved provider URL in the persistent profile used for that job."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    provider = str(provider or "").strip().lower()
    task_id = str(task_id or "").strip()
    if provider not in {"dola", "flow", "muse"} or not task_id or len(task_id) > 180:
        raise HTTPException(422, "Luồng hoặc mã job không hợp lệ")

    if provider == "muse":
        row = muse_batch_store.get(task_id)
        if not row or (owner_id and str(row.get("owner_id") or "") != owner_id):
            raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
        conversation_url = str(row.get("conversation_url") or "").strip()
        if not _is_muse_thread_url(conversation_url):
            raise HTTPException(409, "Job chưa lưu URL hội thoại Muse hợp lệ.")
        account_name = str(row.get("account") or "").strip()
        account_email = str(row.get("account_email") or "").strip()
        profile = next(
            (item for item in pool.list_accounts() if str(item.get("name") or "") == account_name),
            None,
        )
        if not account_name or profile is None:
            raise HTTPException(404, "Profile đã tạo job này không còn trong Gateway.")
        profile_emails = [
            str(profile.get(key) or "").strip()
            for key in ("google_email", "email")
            if str(profile.get(key) or "").strip()
        ]
        if account_email and profile_emails and not any(
            google_emails_match(account_email, candidate) for candidate in profile_emails
        ):
            raise HTTPException(409, "Email profile hiện tại không khớp profile đã tạo job này.")
        try:
            result = await _muse_open_profile_page(
                account_name,
                account_email or str(profile.get("google_email") or profile.get("email") or account_name),
                "muse",
                thread_url=conversation_url,
                thread_key=task_id,
            )
            return {"ok": True, "provider": provider, "profile": account_name, "url": conversation_url, **result}
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            message = str(exc)
            if "account profile is busy" in message:
                message = (
                    f"Profile {account_name} đang bận tác vụ khác; vui lòng chờ tác vụ hiện tại "
                    "hoàn tất hoặc copy link chat để kiểm tra sau."
                )
            raise HTTPException(409, message) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(503, f"Không mở được hội thoại Muse đúng profile: {str(exc)[:240]}") from exc

    if provider == "flow":
        row = (
            flow_batch_store.get_for_owner(task_id, owner_id)
            if owner_id
            else flow_batch_store.get(task_id)
        )
        if not row or row.get("media_type") != "video":
            raise HTTPException(404, "Không tìm thấy video Flow.")
        account_name = str(row.get("account") or "").strip()
        account_email = str(row.get("account_email") or "").strip()
        if not account_name and not account_email:
            raise HTTPException(409, "Job Flow chưa lưu thông tin profile đã tạo video.")
        accounts = pool.list_accounts()
        profile = next(
            (
                item for item in accounts
                if account_name and str(item.get("name") or "").strip() == account_name
            ),
            None,
        )
        if profile is None and account_email:
            profile = next(
                (
                    item for item in accounts
                    if any(
                        str(item.get(key) or "").strip().casefold() == account_email.casefold()
                        for key in ("google_email", "email", "name")
                    )
                ),
                None,
            )
        if profile is None:
            raise HTTPException(404, f"Không tìm thấy profile đã tạo video Flow cho {account_email or account_name}.")
        resolved_profile_name = str(profile.get("name") or account_name).strip()
        project_id = str(row.get("project_id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,100}", project_id):
            raise HTTPException(409, "Job Flow chưa lưu mã project hợp lệ.")
        project_url = f"https://flow.google.com/project/{project_id}"
        try:
            return await _open_queue_job_page(
                resolved_profile_name, "flow", task_id, project_url
            )
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            message = str(exc)
            if "account profile is busy" in message:
                message = (
                    f"Profile {resolved_profile_name} đang bận tác vụ khác; vui lòng chờ tác vụ hiện tại "
                    "hoàn tất hoặc copy link chat để kiểm tra sau."
                )
            raise HTTPException(409, message) from exc
        except Exception as exc:
            raise HTTPException(503, f"Không mở được project Flow trong profile đã tạo job: {str(exc)[:240]}") from exc

    row = store.get(task_id)
    if not row or (owner_id and str(row.get("owner_id") or "") != owner_id):
        raise HTTPException(404, "Không tìm thấy job Dola.")
    chat_url = _dola_chat_url(row.get("conversation_id"))
    if not chat_url:
        raise HTTPException(409, "Job chưa lưu mã hội thoại Dola hợp lệ.")
    account_name = str(row.get("account") or "").strip()
    if not account_name or not any(str(item.get("name") or "") == account_name for item in pool.list_accounts()):
        raise HTTPException(404, "Profile đã tạo job này không còn trong Gateway.")
    try:
        return await _open_queue_job_page(account_name, "dola", task_id, chat_url)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        message = str(exc)
        if "account profile is busy" in message:
            message = (
                f"Profile {account_name} đang bận tác vụ khác; vui lòng chờ tác vụ hiện tại "
                "hoàn tất hoặc copy link chat để kiểm tra sau."
            )
        raise HTTPException(409, message) from exc
    except Exception as exc:
        raise HTTPException(503, f"Không mở được chat Dola trong profile đã tạo job: {str(exc)[:240]}") from exc


def _task_response(row: dict) -> TaskResponse:
    return TaskResponse(
        id=row["id"], status=row["status"], model=row["model"],
        duration=row.get("duration"), prompt=row["prompt"],
        account=row.get("account"),
        chat_url=_dola_chat_url(row.get("conversation_id")),
        video_url=row.get("video_url"), error=row.get("error"),
        failure_code=row.get("failure_code"),
        video_metadata=_decode_video_metadata(row.get("video_metadata")),
        timings=_decode_task_timings(row.get("timings_json")),
        reference_image_names=_task_reference_image_names(row.get("reference_image_names")),
        reference_image_mode=_normalize_reference_image_mode(
            row.get("reference_image_mode"), row.get("prompt")
        ),
        retry_of=row.get("retry_of"),
        retry_count=max(0, int(row.get("retry_count") or 0)),
    )


def _task_status_response(row: dict) -> dict:
    """Small payload for queue polling; prompts and references are sent once on list load."""
    return {
        "id": row["id"],
        "status": row["status"],
        "model": row.get("model"),
        "duration": row.get("duration"),
        "account": row.get("account"),
        "chat_url": _dola_chat_url(row.get("conversation_id")),
        "video_url": row.get("video_url"),
        "error": row.get("error"),
        "failure_code": row.get("failure_code"),
        "video_metadata": _decode_video_metadata(row.get("video_metadata")),
        "timings": _decode_task_timings(row.get("timings_json")),
    }


def _track_video_task(task_id: str, coroutine):
    """Create and retain a cancellable task worker for one logical video."""
    VIDEO_CANCELLED_TASKS.discard(task_id)
    task = asyncio.create_task(coroutine)
    VIDEO_WORKER_TASKS[task_id] = task

    def cleanup(done):
        if VIDEO_WORKER_TASKS.get(task_id) is done:
            VIDEO_WORKER_TASKS.pop(task_id, None)

    task.add_done_callback(cleanup)
    return task


def _clear_task_reference_cache(task_id: str):
    cached = TASK_REFERENCE_IMAGE_CACHE.pop(task_id, None)
    if cached and cached.get("root"):
        shutil.rmtree(cached["root"], ignore_errors=True)
    # Reference snapshots live next to the durable task database so a failed
    # or completed Muse job can be inspected or retried after a Gateway
    # restart. Call this only when the owning job is explicitly deleted.
    shutil.rmtree(_task_reference_cache_directory(task_id), ignore_errors=True)


def _task_reference_cache_directory(task_id: str) -> Path:
    task_key = hashlib.sha256(str(task_id or "").encode("utf-8")).hexdigest()
    database_path = Path(config.DB_PATH).expanduser().resolve()
    return database_path.parent / ".dola-reference-cache" / task_key


def _reference_manifest_digest(manifest) -> str:
    raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_task_reference_cache(task_id: str, manifest):
    cached = TASK_REFERENCE_IMAGE_CACHE.get(task_id)
    if cached and cached.get("manifest") == manifest:
        root = Path(cached.get("root") or "")
        paths = list(cached.get("paths") or [])
        if root.is_dir() and len(paths) == len(manifest[0]) and all(
            Path(path).is_file() for path in paths
        ):
            return cached

    digest = _reference_manifest_digest(manifest)
    task_directory = _task_reference_cache_directory(task_id)
    root = task_directory / digest
    metadata_path = task_directory / f"{digest}.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        filenames = metadata.get("filenames") if isinstance(metadata, dict) else None
        if (
            not isinstance(metadata, dict)
            or metadata.get("manifest_digest") != digest
            or not isinstance(filenames, list)
            or len(filenames) != len(manifest[0])
        ):
            return None
        paths = []
        for filename in filenames:
            name = str(filename or "")
            if not name or Path(name).name != name:
                return None
            path = root / name
            if not path.is_file():
                return None
            paths.append(str(path))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None

    cached = {"manifest": manifest, "root": root, "paths": tuple(paths)}
    TASK_REFERENCE_IMAGE_CACHE[task_id] = cached
    return cached


def _persist_task_reference_cache(task_id: str, manifest, root, paths):
    source_root = Path(root)
    task_directory = _task_reference_cache_directory(task_id)
    digest = _reference_manifest_digest(manifest)
    destination = task_directory / digest
    metadata_path = task_directory / f"{digest}.json"
    task_directory.mkdir(parents=True, exist_ok=True)
    filenames = [Path(path).name for path in paths]

    if source_root.resolve() != destination.resolve():
        shutil.rmtree(destination, ignore_errors=True)
        try:
            shutil.move(str(source_root), str(destination))
        except OSError:
            # Keep this attempt usable even if persistent storage is full or
            # temporarily unavailable. The in-memory cache is still retained.
            return {
                "manifest": manifest,
                "root": source_root,
                "paths": tuple(str(path) for path in paths),
            }

    try:
        metadata_path.write_text(
            json.dumps({"manifest_digest": digest, "filenames": filenames}),
            encoding="utf-8",
        )
    except OSError:
        # The downloaded files remain available to the current process even
        # if restart recovery metadata cannot be written.
        pass

    persisted_paths = tuple(str(destination / filename) for filename in filenames)
    return {"manifest": manifest, "root": destination, "paths": persisted_paths}


def _clone_task_reference_cache(source_task_id: str, destination_task_id: str, manifest):
    """Copy a failed Muse task's durable references for its new retry task."""
    cached = _load_task_reference_cache(source_task_id, manifest)
    if not cached:
        return None

    source_paths = [Path(path) for path in cached.get("paths") or []]
    if len(source_paths) != len(manifest[0]) or not all(path.is_file() for path in source_paths):
        return None

    filenames = [path.name for path in source_paths]
    if any(not name or Path(name).name != name for name in filenames):
        return None

    task_directory = _task_reference_cache_directory(destination_task_id)
    digest = _reference_manifest_digest(manifest)
    destination = task_directory / digest
    metadata_path = task_directory / f"{digest}.json"
    task_directory.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".reference-clone-", dir=task_directory))
    try:
        for source, filename in zip(source_paths, filenames):
            shutil.copy2(source, stage / filename)
        if not all((stage / filename).is_file() for filename in filenames):
            raise OSError("reference cache clone is incomplete")

        shutil.rmtree(destination, ignore_errors=True)
        stage.rename(destination)
        try:
            metadata_path.write_text(
                json.dumps({"manifest_digest": digest, "filenames": filenames}),
                encoding="utf-8",
            )
        except OSError:
            # Keep the cloned inputs usable in this process even if restart
            # metadata cannot be written.
            pass
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
        return None

    cloned = {
        "manifest": manifest,
        "root": destination,
        "paths": tuple(str(destination / filename) for filename in filenames),
    }
    TASK_REFERENCE_IMAGE_CACHE[destination_task_id] = cloned
    return cloned


def _cleanup_reference_cache_after_attempt(task_id: str):
    current_task = asyncio.current_task()
    replacement = VIDEO_WORKER_TASKS.get(task_id)
    retry_is_running = bool(
        task_id not in VIDEO_CANCELLED_TASKS
        and replacement
        and replacement is not current_task
        and not replacement.done()
    )
    if retry_is_running:
        return
    row = store.get(task_id)
    if row is None or row.get("status") == "completed":
        _clear_task_reference_cache(task_id)


def _schedule_video_poll(task_id: str, delay_sec: int | None = None):
    """Schedules one follow-up poll for an accepted conversation."""
    if task_id in VIDEO_CANCELLED_TASKS:
        return False
    existing = VIDEO_POLL_TASKS.get(task_id)
    current_task = asyncio.current_task()
    if existing and existing is not current_task and not existing.done():
        return True
    if existing is current_task:
        # The current poll window is handing off to the next one. Replace its
        # entry before creating the delayed task so the scheduler does not
        # mistake the current coroutine for an already queued follow-up.
        VIDEO_POLL_TASKS.pop(task_id, None)

    async def run_follow_up():
        try:
            delay = config.VIDEO_POLL_RETRY_DELAY_SEC
            if delay_sec is not None:
                delay = max(delay, int(delay_sec))
            await asyncio.sleep(delay)
            row = store.get(task_id)
            if not row or row.get("status") not in {"submitting", "processing"}:
                return
            if not row.get("account") or not row.get("conversation_id"):
                return
            await _resume_task(row)
        except asyncio.CancelledError:
            row = store.get(task_id)
            if row and row.get("account"):
                render_pool.release_poll_reservation(row["account"])
            raise
        except Exception as exc:
            row = store.get(task_id)
            if row and row.get("status") in {"submitting", "processing"}:
                store.update(task_id, status="failed", error=str(exc)[:500],
                             failure_code="POLL_FAILED", finished_at=time.time())
                render_pool.release_poll_reservation(row.get("account"))
        finally:
            if VIDEO_POLL_TASKS.get(task_id) is asyncio.current_task():
                VIDEO_POLL_TASKS.pop(task_id, None)

    VIDEO_POLL_TASKS[task_id] = asyncio.create_task(run_follow_up())
    return True


def _record_video_poll_success(task_id: str, now: float):
    """Persist poll activity and clear a streak of unexpected poll failures."""
    row = store.get(task_id)
    if not row:
        return
    timings = _decode_task_timings(row.get("timings_json")) or {}
    if timings.get("consecutive_unexpected_poll_errors"):
        timings["consecutive_unexpected_poll_errors"] = 0
        store.update(
            task_id,
            last_poll_at=now,
            timings_json=_encode_task_timings(timings),
        )
    else:
        store.update(task_id, last_poll_at=now)


def _continue_video_polling(
    task_id: str, detail: str = "", *, unexpected_error: bool = False,
    recoverable_error: bool = False, retry_delay_sec: int | None = None,
) -> bool:
    """Keep polling an accepted conversation, with a cap for unknown failures."""
    if task_id in VIDEO_CANCELLED_TASKS:
        return False
    row = store.get(task_id)
    if not row or row.get("status") not in {"submitting", "processing"}:
        return False
    if not row.get("account") or not row.get("conversation_id"):
        return False

    timings = _decode_task_timings(row.get("timings_json")) or {}
    if unexpected_error:
        try:
            error_streak = max(
                0, int(timings.get("consecutive_unexpected_poll_errors") or 0)
            ) + 1
        except (TypeError, ValueError):
            error_streak = 1
        timings["consecutive_unexpected_poll_errors"] = error_streak
        if error_streak >= max(
            1, int(getattr(config, "VIDEO_POLL_UNEXPECTED_ERROR_RETRIES", 3))
        ):
            store.update(task_id, timings_json=_encode_task_timings(timings))
            return False
    elif recoverable_error and timings.get("consecutive_unexpected_poll_errors"):
        # A transient dependency failure (for example ProxyFB's health-check
        # backoff) breaks a streak of unexpected worker exceptions. It should
        # not consume the small terminal-error budget for this conversation.
        timings["consecutive_unexpected_poll_errors"] = 0

    now = time.time()
    deadline = float(row.get("deadline_at") or 0)
    if not deadline:
        deadline = now + config.VIDEO_MAX_WAIT_SEC
        timings["conversation_poll_max_wait_sec"] = config.VIDEO_MAX_WAIT_SEC
        store.update(
            task_id,
            deadline_at=deadline,
            timings_json=_encode_task_timings(timings),
        )
    if deadline <= now:
        return False

    render_pool.reserve_for_poll(row["account"])
    try:
        max_wait = max(
            1,
            int(timings.get("conversation_poll_max_wait_sec") or config.VIDEO_MAX_WAIT_SEC),
        )
    except (TypeError, ValueError):
        max_wait = config.VIDEO_MAX_WAIT_SEC
    remaining_sec = max(0, int(deadline - now))
    message = (
        "Dola vẫn đang tạo video; cửa sổ poll vừa kết thúc, chưa hết hạn chờ tổng "
        f"(còn khoảng {remaining_sec}s/{max_wait}s). Gateway sẽ tiếp tục poll tự động."
    )
    if detail:
        message += f" {detail[:300]}"
    store.update(task_id, status="processing", error=message,
                 failure_code=None, last_poll_at=now,
                 **({"timings_json": _encode_task_timings(timings)}
                    if unexpected_error or recoverable_error else {}))
    if retry_delay_sec is not None:
        retry_delay_sec = min(
            max(config.VIDEO_POLL_RETRY_DELAY_SEC, int(retry_delay_sec)),
            max(config.VIDEO_POLL_RETRY_DELAY_SEC, int(deadline - now)),
        )
    scheduled = _schedule_video_poll(task_id, retry_delay_sec)
    if not scheduled:
        render_pool.release_poll_reservation(row["account"])
    return scheduled


def _render_timeout_error(task_id: str, poll_detail: str) -> str:
    """Explain the total provider deadline separately from the last poll window."""
    row = store.get(task_id) or {}
    timings = _decode_task_timings(row.get("timings_json")) or {}
    try:
        max_wait = max(
            1,
            int(timings.get("conversation_poll_max_wait_sec") or config.VIDEO_MAX_WAIT_SEC),
        )
    except (TypeError, ValueError):
        max_wait = config.VIDEO_MAX_WAIT_SEC

    deadline = float(row.get("deadline_at") or 0)
    if deadline:
        wait_started_at = deadline - max_wait
    else:
        wait_started_at = float(row.get("started_at") or row.get("created_at") or time.time())
    elapsed = max(0, int(time.time() - wait_started_at))
    detail = str(poll_detail or "").strip()
    suffix = f" Cửa sổ poll cuối: {detail[:200]}" if detail else ""
    return (
        f"Dola vẫn đang tạo video sau tổng {elapsed}s; "
        f"giới hạn tổng {max_wait}s.{suffix}"
    )


def _record_timeout_failure(task_id: str, error) -> bool:
    """Classify exhausted wait errors only as render timeouts after Dola ACKs.

    Browser setup can raise ``TimeoutError`` before Dola has accepted a prompt
    (for example, when a profile has no visible prompt editor). That is a
    submission failure; the render deadline starts only after a conversation
    id has been persisted.
    """
    row = store.get(task_id) or {}
    if row.get("status") not in {"submitting", "processing"}:
        return False

    conversation_id = str(row.get("conversation_id") or "").strip()
    if conversation_id:
        failure_code = "RENDER_TIMEOUT"
        message = _render_timeout_error(task_id, str(error))
    else:
        failure_code = "SUBMIT_FAILED"
        detail = str(error or "").strip()
        message = (
            "Gateway chưa nhận được conversation_id từ Dola; chưa thể xác nhận "
            "video đã bắt đầu render."
        )
        if detail:
            message += f" Chi tiết: {detail[:300]}"

    store.update(
        task_id,
        status="failed",
        error=message[:500],
        failure_code=failure_code,
        finished_at=time.time(),
    )
    return True


def _proxy_poll_retry_delay(error: str) -> int:
    """Respect ProxyFB's cached backoff instead of retrying the dead check."""
    match = re.search(
        r"backoff\s+thêm\s+khoảng\s+(\d+)s", str(error or ""), re.IGNORECASE
    )
    if not match:
        return config.VIDEO_POLL_RETRY_DELAY_SEC
    return max(config.VIDEO_POLL_RETRY_DELAY_SEC, int(match.group(1)))


def _is_recoverable_poll_dependency_error(error: Exception) -> bool:
    """Recognize temporary proxy and network failures while reopening a chat."""
    if isinstance(error, ProxyFBError):
        return True
    message = str(error or "").lower()
    return any(
        marker in message
        for marker in (
            "net::err_timed_out",
            "net::err_connection_reset",
            "net::err_connection_closed",
            "net::err_proxy_connection_failed",
            "net::err_tunnel_connection_failed",
            "net::err_network_changed",
            "proxy checker hết thời gian phản hồi",
            "proxyfb đang backoff",
            "failed to fetch",
            "poll failed to return a readable response",
            "poll returned no readable data",
        )
    )


def _schedule_fast_credit_retry_in_pro(row: dict, detail: str = "") -> bool:
    """Retry Seedance 2.5 once in Pro after Fast is explicitly out of credit."""
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    account = str(current.get("account") or "").strip()
    if not account:
        return False
    timings = _decode_task_timings(current.get("timings_json")) or {}
    current_mode = str(timings.get("chat_mode_override") or "Pro").strip().title()
    selected_mode = str(
        timings.get("user_selected_chat_mode") or "Fast"
    ).strip().title()
    raw_tried = timings.get("fast_credit_pro_fallback_accounts")
    tried_accounts = [
        str(name).strip() for name in raw_tried if str(name).strip()
    ] if isinstance(raw_tried, (list, tuple, set)) else []
    if (
        current_mode != "Fast"
        or selected_mode != "Fast"
        or account in tried_accounts
    ):
        return False

    tried_accounts.append(account)
    timings["fast_credit_pro_fallback_accounts"] = tried_accounts
    timings["auto_pro_mode_credit_fallback_count"] = len(tried_accounts)
    timings["credit_mode_fallback_from"] = "Fast"
    timings["credit_mode_fallback_to"] = "Pro"
    timings["mode_fallback_profile"] = account
    timings["mode_fallback_from"] = "Fast"
    timings["mode_fallback_to"] = "Pro"
    timings["chat_mode_override"] = "Pro"
    timings["last_auto_retry_reason"] = "fast_credit_pro_mode_fallback"
    timings["last_auto_retry_at"] = time.time()
    try:
        retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    except (TypeError, ValueError):
        retry_count = 1

    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        error="Dola báo thiếu credit ở Fast; đang thử lại một lần bằng Pro trên cùng profile.",
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            current.get("prompt") or "",
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            preferred_account=account,
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
        ),
    )
    print(
        f"[pool] task={task_id} Fast credit rejection; retrying once in Pro "
        f"on the same profile {account}: {str(detail)[:180]}",
        flush=True,
    )
    return True


def _task_has_mode_fallback_for_bound_profile(task_id: str) -> bool:
    current = store.get(task_id) or {}
    account = str(current.get("account") or "").strip()
    if not account:
        return False
    timings = _decode_task_timings(current.get("timings_json")) or {}
    return str(timings.get("mode_fallback_profile") or "").strip() == account


def _post_submit_credit_failure_message(row: dict, detail: str = "") -> str:
    timings = _decode_task_timings(row.get("timings_json")) or {}
    try:
        used_pro_fallback = int(
            timings.get("auto_pro_mode_credit_fallback_count") or 0
        ) > 0
    except (TypeError, ValueError):
        used_pro_fallback = False
    if used_pro_fallback:
        prefix = (
            "Dola báo hết credit ở Fast; lần thử bằng Pro cũng không thành công và "
            "không còn profile khác khả dụng. Job đã dừng."
        )
    else:
        mode = str(timings.get("chat_mode_override") or "Pro").strip().title()
        prefix = (
            f"Dola báo hết credit ở {mode}; không còn profile khác khả dụng, "
            "job đã dừng."
        )
    suffix = str(detail or "").strip()
    return (prefix + (" Phản hồi: " + suffix if suffix else ""))[:500]


def _schedule_post_submit_credit_retry(row: dict, detail: str = "") -> bool:
    """Start one fresh logical attempt after an accepted conversation runs out of credit.

    The old provider conversation is deliberately discarded. The account pool
    has already marked its profile as quota-blocked, so the new run can select
    another eligible profile without creating a second task row.
    """
    if "2.5" in str(row.get("model") or "").lower():
        if _schedule_fast_credit_retry_in_pro(row, detail):
            return True
        return _schedule_alternate_profile_retry(
            row,
            detail,
            tried_key="credit_tried_accounts",
            reason="credit_mode_fallback_profile_rotation",
            retry_message="Dola báo không đủ credit ở mode hiện tại; đang chuyển sang profile khác.",
        )

    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    # Prevent two recovery workers from scheduling duplicate fresh chats for
    # the same accepted conversation.
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        error="Dola báo profile hiện tại hết credit; đang chuyển sang profile khác.",
        failure_code=None,
        finished_at=None,
    )
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            current.get("prompt") or "",
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
        ),
    )
    print(
        f"[pool] task={task_id} post-submit credit error; scheduled a fresh "
        f"profile attempt: {str(detail)[:180]}",
        flush=True,
    )
    return True


def _schedule_alternate_profile_retry(
    row: dict,
    detail: str = "",
    *,
    tried_key: str,
    reason: str,
    retry_message: str,
) -> bool:
    """Retry a failed mode attempt on a profile not already tried by this job."""
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    account = str(current.get("account") or "").strip()
    if not account:
        return False
    timings = _decode_task_timings(current.get("timings_json")) or {}
    raw_specific_tried = timings.get(tried_key)
    specific_tried = [
        str(name).strip()
        for name in raw_specific_tried
        if str(name).strip()
    ] if isinstance(raw_specific_tried, (list, tuple, set)) else []
    if account not in specific_tried:
        specific_tried.append(account)
    timings[tried_key] = specific_tried

    tried_accounts = []
    for key in (
        "content_policy_tried_accounts",
        "credit_tried_accounts",
        "mode_fallback_failed_accounts",
        "provider_busy_tried_accounts",
        "daily_limit_tried_accounts",
        "rate_limit_tried_accounts",
        "cannot_answer_tried_accounts",
        "manual_retry_excluded_accounts",
    ):
        values = timings.get(key)
        if isinstance(values, (list, tuple, set)):
            tried_accounts.extend(str(name).strip() for name in values if str(name).strip())
    tried_accounts = list(dict.fromkeys(tried_accounts))
    available_names = {
        str(profile.get("name") or "").strip()
        for profile in render_pool.list_accounts()
    }
    if not any(name and name not in tried_accounts for name in available_names):
        timings[f"{tried_key}_stop_reason"] = "no_untried_profiles"
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False

    try:
        retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    except (TypeError, ValueError):
        retry_count = 1
    selected_mode = str(
        timings.get("user_selected_chat_mode")
        or "Fast"
    ).strip().title()
    if selected_mode not in {"Fast", "Pro"}:
        selected_mode = "Fast"
    timings["user_selected_chat_mode"] = selected_mode
    timings["chat_mode_override"] = selected_mode
    timings["mode_fallback_profile"] = None
    timings["last_auto_retry_reason"] = reason
    timings["last_auto_retry_at"] = time.time()
    timings[f"{tried_key}_stop_reason"] = None

    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        error=(retry_message + (f" Phản hồi: {str(detail)[:180]}" if detail else ""))[:500],
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            current.get("prompt") or "",
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
            excluded_accounts=tried_accounts,
        ),
    )
    print(
        f"[pool] task={task_id} {reason}; switched from profile {account} "
        f"to another profile (excluded={len(tried_accounts)}): {str(detail)[:180]}",
        flush=True,
    )
    return True


def _schedule_post_submit_account_limit_retry(row: dict, detail: str = "") -> bool:
    """Retry an accepted task on another profile after an explicit Dola limit.

    Dola's account-limit response confirms that the accepted conversation
    cannot produce a video. The profile is already marked rate-limited by the
    pool; discard that conversation and continue the same logical task on an
    untried profile. Persist the tried set so a Gateway restart cannot send
    this task back to a profile that already returned the limit.
    """
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    limited_account = str(current.get("account") or "").strip()
    if not limited_account:
        return False

    timings = _decode_task_timings(current.get("timings_json")) or {}
    daily_tried = timings.get("daily_limit_tried_accounts")
    daily_tried = [
        str(name).strip()
        for name in daily_tried
        if str(name).strip()
    ] if isinstance(daily_tried, (list, tuple, set)) else []
    if limited_account not in daily_tried:
        daily_tried.append(limited_account)

    provider_tried = timings.get("provider_busy_tried_accounts")
    provider_tried = [
        str(name).strip()
        for name in provider_tried
        if str(name).strip()
    ] if isinstance(provider_tried, (list, tuple, set)) else []
    rate_limit_tried = timings.get("rate_limit_tried_accounts")
    rate_limit_tried = [
        str(name).strip()
        for name in rate_limit_tried
        if str(name).strip()
    ] if isinstance(rate_limit_tried, (list, tuple, set)) else []
    prior_tried = []
    for key in ("credit_tried_accounts", "mode_fallback_failed_accounts"):
        values = timings.get(key)
        if isinstance(values, (list, tuple, set)):
            prior_tried.extend(str(name).strip() for name in values if str(name).strip())
    excluded_accounts = list(dict.fromkeys(
        prior_tried + provider_tried + daily_tried + rate_limit_tried
    ))
    available_names = {
        str(account.get("name") or "").strip()
        for account in render_pool.list_accounts()
    }
    if not any(name and name not in excluded_accounts for name in available_names):
        timings["daily_limit_tried_accounts"] = daily_tried
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False

    try:
        retry_count = max(0, int(timings.get("auto_daily_limit_retry_count") or 0))
    except (TypeError, ValueError):
        retry_count = 0
    timings["daily_limit_tried_accounts"] = daily_tried
    timings["auto_daily_limit_retry_count"] = retry_count + 1
    timings["last_auto_retry_reason"] = "provider_daily_limit_profile_rotation"
    timings["last_auto_retry_at"] = time.time()
    if str(timings.get("mode_fallback_profile") or "").strip() == limited_account:
        selected_mode = str(timings.get("user_selected_chat_mode") or "").strip().title()
        if selected_mode in {"Fast", "Pro"}:
            timings["chat_mode_override"] = selected_mode
        timings["mode_fallback_profile"] = None

    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        error="Dola báo profile hiện tại hết lượt; đang chuyển sang profile khác.",
        failure_code=None,
        finished_at=None,
        timings_json=_encode_task_timings(timings),
    )
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            current.get("prompt") or "",
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
            excluded_accounts=excluded_accounts,
        ),
    )
    print(
        f"[pool] task={task_id} account daily limit; scheduled another profile "
        f"attempt ({len(daily_tried)} profile(s) limited): {str(detail)[:180]}",
        flush=True,
    )
    return True


def _schedule_fast_mode_fallback(row: dict, detail: str = "") -> bool:
    """Retry a 7-day Pro limit once in Fast on the same profile and task."""
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    account = str(current.get("account") or "").strip()
    if not account:
        return False

    timings = _decode_task_timings(current.get("timings_json")) or {}
    try:
        fallback_count = max(
            0, int(timings.get("auto_fast_mode_fallback_count") or 0)
        )
    except (TypeError, ValueError):
        fallback_count = 0
    current_model = str(current.get("model") or "seedance-2.5")
    fast_mode_already_used = (
        str(timings.get("chat_mode_override") or "").strip().casefold() == "fast"
    )
    try:
        pro_credit_fallback_already_used = int(
            timings.get("auto_pro_mode_credit_fallback_count") or 0
        ) > 0
    except (TypeError, ValueError):
        pro_credit_fallback_already_used = False
    if fallback_count >= 1 or fast_mode_already_used or pro_credit_fallback_already_used:
        timings["fast_mode_fallback_stop_reason"] = (
            "credit_fallback_already_used"
            if pro_credit_fallback_already_used
            else "already_fast" if fast_mode_already_used else "retry_limit"
        )
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False

    fallback_count += 1
    timings["auto_fast_mode_fallback_count"] = fallback_count
    timings["requested_model_before_fast_mode_fallback"] = current_model
    timings["fast_mode_fallback_account"] = account
    timings.setdefault("user_selected_chat_mode", "Pro")
    timings["mode_fallback_profile"] = account
    timings["mode_fallback_from"] = "Pro"
    timings["mode_fallback_to"] = "Fast"
    timings["chat_mode_override"] = "Fast"
    timings["last_auto_retry_reason"] = "pro_seven_day_limit_fast_mode"
    timings["last_auto_retry_at"] = time.time()
    try:
        total_retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    except (TypeError, ValueError):
        total_retry_count = 1

    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    prompt = current.get("prompt") or ""
    references = _task_reference_images(current.get("reference_images"))
    reference_names = _task_reference_image_names(
        current.get("reference_image_names")
    )
    client = _task_client(current)
    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        error="Dola đạt giới hạn 7 ngày ở Pro; đang chuyển sang Fast và gửi lại cùng prompt.",
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=total_retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current_model,
            prompt,
            ratio,
            current.get("duration"),
            references,
            client,
            preferred_account=account,
            reference_image_names=reference_names,
        ),
    )
    print(
        f"[pool] task={task_id} Pro 7-day free limit; retrying once in Fast "
        f"on the same profile {account}: {str(detail)[:180]}",
        flush=True,
    )
    return True


def _mark_fast_mode_fallback_failed(row: dict, detail: str = "") -> None:
    """Fail only the source attempt if its one Fast fallback cannot be queued."""
    task_id = str(row.get("id") or "").strip()
    current = store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"submitting", "processing"}
        or current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return
    message = (
        "Dola yêu cầu chuyển sang Fast sau khi hết giới hạn Pro 7 ngày, "
        "nhưng không thể thử lại trên profile hiện tại. "
        f"{str(detail)[:260]}"
    )
    store.update(
        task_id,
        status="failed",
        error=message[:500],
        failure_code="FAST_MODE_FALLBACK_FAILED",
        finished_at=time.time(),
    )


def _schedule_cannot_answer_retry(
    row: dict, detail: str = "", *, safety_rewrite: bool = False
) -> bool:
    """Start one bounded fresh attempt after Dola says it cannot answer.

    The provider response contains no video, so the accepted conversation is
    safe to discard. Keep the same durable task id, clear its provider
    conversation, and let the pool select a fresh profile/chat. A dedicated
    counter in timings_json is used instead of retry_count because the latter
    also includes explicit user retries; an old task must still receive its
    one automatic recovery opportunity.
    """
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    # The task may have been completed/requeued by another worker between the
    # provider exception and this cleanup. Never clear a newer conversation.
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    timings = _decode_task_timings(current.get("timings_json")) or {}
    counter_key = (
        "auto_content_policy_retry_count"
        if safety_rewrite else "auto_cannot_answer_retry_count"
    )
    stop_reason_key = (
        "content_policy_retry_stop_reason"
        if safety_rewrite else "cannot_answer_retry_stop_reason"
    )
    try:
        retry_count = max(0, int(timings.get(counter_key) or 0))
    except (TypeError, ValueError):
        retry_count = 0
    retry_limit = max(0, int(getattr(config, "AUTO_CANNOT_ANSWER_RETRIES", 1)))
    if retry_count >= retry_limit:
        timings[stop_reason_key] = "retry_limit_reached"
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False

    # A generic no-video response is not evidence that the prompt violates
    # policy. Discard that conversation and make the bounded recovery on a
    # different profile, preserving the tried set across a Gateway restart.
    excluded_accounts = []
    if not safety_rewrite:
        tried_accounts = []
        for key in (
            "content_policy_tried_accounts",
            "cannot_answer_tried_accounts",
            "provider_busy_tried_accounts",
            "daily_limit_tried_accounts",
            "rate_limit_tried_accounts",
            "manual_retry_excluded_accounts",
        ):
            values = timings.get(key)
            if isinstance(values, (list, tuple, set)):
                tried_accounts.extend(
                    str(name).strip() for name in values if str(name).strip()
                )
        failed_account = str(current.get("account") or "").strip()
        if failed_account and failed_account not in tried_accounts:
            tried_accounts.append(failed_account)
        tried_accounts = list(dict.fromkeys(tried_accounts))
        excluded_accounts = tried_accounts
        other_profile_exists = any(
            str(profile.get("name") or "").strip()
            and str(profile.get("name") or "").strip() not in excluded_accounts
            for profile in render_pool.list_accounts()
        )
        if not other_profile_exists:
            timings["cannot_answer_tried_accounts"] = tried_accounts
            timings["cannot_answer_retry_stop_reason"] = "no_untried_profiles"
            store.update(task_id, timings_json=_encode_task_timings(timings))
            return False
        # Do not pre-check every alternate profile's current health here.
        # The shared pool selects an eligible profile and waits if its profile
        # locks are temporarily busy; a transient busy state must not turn the
        # automatic retry into a failed task.
        timings["cannot_answer_tried_accounts"] = tried_accounts
        timings["cannot_answer_retry_stop_reason"] = None

    retry_count += 1
    timings[counter_key] = retry_count
    timings["last_auto_retry_reason"] = (
        "content_policy_safe_rewrite"
        if safety_rewrite else "provider_cannot_answer"
    )
    timings["last_auto_retry_at"] = time.time()
    # Older tasks may have been admitted before the safety rewrite knew about
    # restraint/asphyxia/survival wording. Rewrite before the fresh chat so a
    # provider content refusal never causes the same unsafe prompt to be sent
    # again. New tasks are already normalized at API admission; this also
    # repairs legacy rows and explicit retries in one place.
    safe_prompt = _truncate_prompt(current.get("prompt") or "")
    if safety_rewrite:
        safe_prompt = _truncate_prompt(
            rewrite_sensitive_prompt(
                safe_prompt, provider_refused=True
            ).text
        )
    if not safe_prompt:
        return False
    # A policy response without any supported risky wording cannot be safely
    # improved by this deterministic rewrite. Do not resend the same prompt
    # merely to evade the provider's decision.
    if safety_rewrite and safe_prompt == str(current.get("prompt") or ""):
        return False
    if safety_rewrite:
        tried_accounts = []
        for key in (
            "content_policy_tried_accounts",
            "cannot_answer_tried_accounts",
            "provider_busy_tried_accounts",
            "daily_limit_tried_accounts",
            "rate_limit_tried_accounts",
            "credit_tried_accounts",
            "mode_fallback_failed_accounts",
            "manual_retry_excluded_accounts",
        ):
            values = timings.get(key)
            if isinstance(values, (list, tuple, set)):
                tried_accounts.extend(
                    str(name).strip() for name in values if str(name).strip()
                )
        failed_account = str(current.get("account") or "").strip()
        if failed_account and failed_account not in tried_accounts:
            tried_accounts.append(failed_account)
        tried_accounts = list(dict.fromkeys(tried_accounts))
        other_profile_exists = any(
            str(profile.get("name") or "").strip()
            and str(profile.get("name") or "").strip() not in tried_accounts
            for profile in render_pool.list_accounts()
        )
        timings["content_policy_tried_accounts"] = tried_accounts
        if not other_profile_exists:
            timings[stop_reason_key] = "no_untried_profiles"
            store.update(task_id, timings_json=_encode_task_timings(timings))
            return False
        timings[stop_reason_key] = None
        excluded_accounts = tried_accounts
    if safe_prompt != str(current.get("prompt") or ""):
        timings["prompt_safety_rewritten_on_retry"] = True
    total_retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    retry_message = (
        "Dola từ chối nội dung; đã viết lại prompt theo hướng an toàn và "
        f"đang tạo lại bằng profile khác ({retry_count}/{retry_limit})."
        if safety_rewrite else
        "Dola chưa tạo được video; đang tạo lại yêu cầu "
        f"bằng chat/profile mới ({retry_count}/{retry_limit})."
    )
    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        prompt=safe_prompt,
        error=retry_message,
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=total_retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            safe_prompt,
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
            excluded_accounts=excluded_accounts,
        ),
    )
    print(
        f"[pool] task={task_id} provider "
        f"{'content-policy' if safety_rewrite else 'cannot-answer'} response; scheduled fresh "
        f"chat attempt {retry_count}/{retry_limit}: {str(detail)[:180]}",
        flush=True,
    )
    return True


def _cannot_answer_retry_failure_message(row: dict) -> str:
    timings = _decode_task_timings(row.get("timings_json")) or {}
    if timings.get("cannot_answer_retry_stop_reason") == "no_untried_profiles":
        return (
            "Dola không tạo được video trên profile hiện tại; trong Gateway "
            "không có profile khác để tự động thử."
        )
    if timings.get("cannot_answer_retry_stop_reason") == "retry_limit_reached":
        return "Dola không tạo được video sau số lần retry tự động đã giới hạn."
    return "Dola chưa tạo được video sau lần thử tự động; đã hết số lần tạo lại an toàn."


def _content_policy_retry_failure_message(row: dict) -> str:
    timings = _decode_task_timings(row.get("timings_json")) or {}
    if timings.get("content_policy_retry_stop_reason") == "no_untried_profiles":
        return (
            "Dola từ chối nội dung; prompt an toàn đã được chuẩn bị nhưng Gateway "
            "không còn profile khác để thử."
        )
    if timings.get("content_policy_retry_stop_reason") == "retry_limit_reached":
        return "Dola vẫn từ chối nội dung sau số lần thử an toàn đã giới hạn."
    return CONTENT_POLICY_FINAL_MESSAGE


def _fail_final_content_policy_refusal(row: dict, detail: str = "") -> bool:
    """Stop an accepted conversation when Dola explicitly forbids retrying it."""
    task_id = str((row or {}).get("id") or "").strip()
    current = store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"submitting", "processing"}
        or current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False
    store.update(
        task_id,
        status="failed",
        error=(
            f"{CONTENT_POLICY_NO_RETRY_MESSAGE} {str(detail)[:240]}"
        )[:500],
        failure_code="CONTENT_POLICY_REJECTED",
        finished_at=time.time(),
    )
    return True


def _schedule_provider_busy_retry(
    row: dict, detail: str = "", *, rate_limited: bool = False
) -> bool:
    """Retry a provider-limited task on a profile not tried for this task.

    Dola has acknowledged the first conversation but returned an explicit
    overload/no-video response. The conversation is safe to discard. Keep the
    durable task id, track every profile that received this task, and cap the
    number of alternate profiles independently from cannot-answer recovery.
    """
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    # Pause the source profile even if this task has exhausted its retry budget
    # or no alternate profile is currently available. Rate limits and generic
    # provider-demand responses rotate profiles; only Dola's explicit Fast
    # mode suggestion uses the same-profile mode fallback path.
    account = str(current.get("account") or "").strip()
    if account:
        if rate_limited:
            render_pool._mark_rate_limited(account, detail)
        else:
            render_pool._mark_provider_busy(account, detail)

    timings = _decode_task_timings(current.get("timings_json")) or {}
    tried_key = (
        "rate_limit_tried_accounts" if rate_limited
        else "provider_busy_tried_accounts"
    )
    retry_count_key = (
        "auto_rate_limit_retry_count" if rate_limited
        else "auto_provider_busy_retry_count"
    )
    stop_reason_key = (
        "rate_limit_retry_stop_reason" if rate_limited
        else "provider_busy_retry_stop_reason"
    )
    raw_tried = timings.get(tried_key)
    profile_tried = [
        str(name).strip()
        for name in raw_tried
        if str(name).strip()
    ] if isinstance(raw_tried, (list, tuple, set)) else []
    if account and account not in profile_tried:
        profile_tried.append(account)
    all_tried_accounts = list(profile_tried)
    for key in (
        "content_policy_tried_accounts",
        "credit_tried_accounts",
        "mode_fallback_failed_accounts",
        "provider_busy_tried_accounts",
        "daily_limit_tried_accounts",
        "rate_limit_tried_accounts",
        "cannot_answer_tried_accounts",
        "manual_retry_excluded_accounts",
    ):
        values = timings.get(key)
        if isinstance(values, (list, tuple, set)):
            all_tried_accounts.extend(
                str(name).strip() for name in values if str(name).strip()
            )
    tried_accounts = list(dict.fromkeys(all_tried_accounts))

    try:
        retry_count = max(0, int(timings.get(retry_count_key) or 0))
    except (TypeError, ValueError):
        retry_count = 0
    retry_limit = max(
        0,
        int(getattr(
            config,
            "AUTO_RATE_LIMIT_RETRIES" if rate_limited else "AUTO_PROVIDER_BUSY_RETRIES",
            5,
        )),
    )
    untried_profiles = [
        item for item in render_pool.list_accounts()
        if str(item.get("name") or "").strip() not in tried_accounts
        and render_pool._schedulable(item)
    ]
    timings[tried_key] = profile_tried
    timings["last_auto_retry_reason"] = (
        "provider_rate_limit_profile_rotation"
        if rate_limited else "provider_busy_profile_rotation"
    )
    timings[stop_reason_key] = None
    if retry_count >= retry_limit:
        timings[stop_reason_key] = "retry_limit"
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False
    if not untried_profiles:
        timings[stop_reason_key] = "no_untried_profiles"
        store.update(task_id, timings_json=_encode_task_timings(timings))
        return False

    # A mode-specific fallback is allowed only on its original profile. Once
    # that profile is rotated out, resume with the mode the user selected.
    if str(timings.get("mode_fallback_profile") or "").strip() == account:
        selected_mode = str(timings.get("user_selected_chat_mode") or "").strip().title()
        if selected_mode in {"Fast", "Pro"}:
            timings["chat_mode_override"] = selected_mode
        timings["mode_fallback_profile"] = None

    retry_count += 1
    timings[retry_count_key] = retry_count
    timings["last_auto_retry_at"] = time.time()
    total_retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        error=(
            (
                "Dola giới hạn tần suất trên profile hiện tại; đang chuyển sang profile chưa thử "
                if rate_limited else
                "Dola đang quá tải; đang chuyển sang profile chưa thử "
            )
            + f"({retry_count}/{retry_limit}, đã tránh {len(tried_accounts)} profile)."
        ),
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=total_retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            current.get("prompt") or "",
            ratio,
            current.get("duration"),
            _task_reference_images(current.get("reference_images")),
            _task_client(current),
            reference_image_names=_task_reference_image_names(
                current.get("reference_image_names")
            ),
            excluded_accounts=tried_accounts,
        ),
    )
    print(
        f"[pool] task={task_id} {'provider rate limit' if rate_limited else 'provider overload'}; "
        "rotating to an untried profile "
        f"({retry_count}/{retry_limit}, tried={len(tried_accounts)}): {str(detail)[:180]}",
        flush=True,
    )
    return True


def _provider_busy_failure_message(
    detail: str, timings_json, *, rate_limited: bool = False
) -> str:
    timings = _decode_task_timings(timings_json) or {}
    tried_profiles = timings.get(
        "rate_limit_tried_accounts" if rate_limited
        else "provider_busy_tried_accounts"
    )
    tried_count = (
        len(tried_profiles)
        if isinstance(tried_profiles, (list, tuple, set))
        else 0
    )
    stop_reason_key = (
        "rate_limit_retry_stop_reason" if rate_limited
        else "provider_busy_retry_stop_reason"
    )
    if timings.get(stop_reason_key) == "no_untried_profiles":
        stop_detail = "không còn profile khả dụng chưa thử"
    else:
        stop_detail = "đã đạt giới hạn retry an toàn"
    return (
        f"{str(detail or '')[:340]} Đã thử {tried_count} profile; {stop_detail}."
    )[:500]


async def _schedule_sketch_reference_retry(row: dict, detail: str = "") -> bool:
    """Retry once with generated graphite references after an image refusal.

    This is deliberately a separate, bounded path from profile rotation. It
    only applies when the task still uses original references; a task that was
    already submitted in sketch mode is never transformed or resubmitted by
    this helper. If MaiVideo cannot prepare every reference, the task is
    failed immediately with the sketch-preparation error instead of falling
    through to another video retry or sending a partial manifest.
    """
    task_id = str(row.get("id") or "").strip()
    if not task_id or task_id in VIDEO_CANCELLED_TASKS:
        return False
    current = store.get(task_id)
    if not current or current.get("status") not in {"submitting", "processing"}:
        return False
    if (
        current.get("account") != row.get("account")
        or current.get("conversation_id") != row.get("conversation_id")
    ):
        return False

    current_mode = _normalize_reference_image_mode(
        current.get("reference_image_mode"), current.get("prompt")
    )
    source_references = _task_reference_images(current.get("reference_images"))
    if current_mode == "sketch" or not source_references:
        return False

    timings = _decode_task_timings(current.get("timings_json")) or {}
    try:
        sketch_retry_count = max(0, int(timings.get("auto_sketch_retry_count") or 0))
    except (TypeError, ValueError):
        sketch_retry_count = 0
    retry_limit = max(0, int(getattr(config, "AUTO_SKETCH_RETRY_LIMIT", 1)))
    if not getattr(config, "AUTO_SKETCH_RETRY_ENABLED", True) or sketch_retry_count >= retry_limit:
        return False

    sketch_attempt_count = sketch_retry_count + 1

    def fail_sketch_retry(reason: str) -> bool:
        """Stop at the fallback stage and persist its actionable failure."""
        reason_text = str(reason or "MaiVideo không tạo được ảnh chì.").strip()[:300]
        timings["auto_sketch_retry_count"] = sketch_attempt_count
        timings["auto_sketch_retry_attempted"] = True
        timings["auto_sketch_retry_error"] = reason_text[:240]
        timings["last_auto_retry_reason"] = "sketch_reference_generation_failed"
        timings["last_auto_retry_at"] = time.time()
        error = (
            "Không thể tạo ảnh chì tham chiếu để thử lại video: "
            f"{reason_text}"
        )[:500]
        store.update(
            task_id,
            status="failed",
            error=error,
            failure_code="SKETCH_REFERENCE_GENERATION_FAILED",
            finished_at=time.time(),
            timings_json=_encode_task_timings(timings),
        )
        print(
            f"[pool] task={task_id} dừng ngay tại bước tạo ảnh chì: "
            f"{reason_text[:180]}",
            flush=True,
        )
        return True

    try:
        sketch_references = await create_pencil_sketches(source_references)
    except SketchFallbackError as exc:
        return fail_sketch_retry(str(exc))
    except Exception as exc:
        return fail_sketch_retry(
            "Lỗi không mong đợi khi chuẩn bị ảnh chì: " + str(exc)
        )

    if len(sketch_references) != len(source_references):
        return fail_sketch_retry(
            f"MaiVideo trả về thiếu ảnh chì ({len(sketch_references)}/{len(source_references)})"
        )

    safe_prompt = _truncate_prompt(current.get("prompt") or "")
    if not safe_prompt:
        return False
    sketch_prompt = ensure_sketch_color_restoration(
        safe_prompt, config.MAX_PROMPT_CHARS
    )
    timings["auto_sketch_retry_count"] = sketch_retry_count + 1
    timings["auto_sketch_source_reference_count"] = len(source_references)
    timings["auto_sketch_reference_count"] = len(sketch_references)
    timings["last_auto_retry_reason"] = "provider_image_or_prompt_refusal_sketch"
    timings["last_auto_retry_at"] = time.time()
    total_retry_count = max(0, int(current.get("retry_count") or 0)) + 1
    ratio = current.get("ratio")
    if ratio == "default":
        ratio = None
    reference_names = _task_reference_image_names(
        current.get("reference_image_names")
    )[:len(sketch_references)]
    reference_names.extend([""] * (len(sketch_references) - len(reference_names)))
    retry_message = (
        "Dola từ chối prompt hoặc ảnh tham chiếu; đã chuyển sang ảnh chì đen trắng "
        "và đang tạo lại một lần bằng chat/profile mới."
    )
    store.update(
        task_id,
        status="submitting",
        account=None,
        conversation_id=None,
        deadline_at=None,
        last_poll_at=0,
        video_url=None,
        video_metadata=None,
        reference_images=json.dumps(sketch_references, ensure_ascii=False),
        reference_image_names=json.dumps(reference_names, ensure_ascii=False),
        reference_image_mode="sketch",
        prompt=sketch_prompt,
        error=retry_message,
        failure_code=None,
        started_at=None,
        finished_at=None,
        retry_count=total_retry_count,
        last_retry_at=time.time(),
        timings_json=_encode_task_timings(timings),
    )
    _track_video_task(
        task_id,
        _run_task(
            task_id,
            current.get("model") or "seedance-2.5",
            sketch_prompt,
            ratio,
            current.get("duration"),
            sketch_references,
            _task_client(current),
            reference_image_names=reference_names,
        ),
    )
    print(
        f"[pool] task={task_id} provider refusal; prepared "
        f"{len(sketch_references)} graphite reference(s) and scheduled the bounded "
        f"sketch retry: {str(detail)[:160]}",
        flush=True,
    )
    return True


async def _run_task(
    task_id,
    model,
    prompt,
    ratio,
    duration,
    reference_images,
    client,
    preferred_account=None,
    reference_image_names=None,
    excluded_accounts=None,
):
    # Freeze the task's reference manifest before any asynchronous work starts.
    # Batch requests share the input list between workers; keeping a private
    # tuple prevents a later retry or UI update from changing this task's
    # expected count while its browser is uploading.
    raw_reference_images = reference_images if isinstance(reference_images, (list, tuple)) else []
    raw_reference_names = (
        reference_image_names
        if isinstance(reference_image_names, (list, tuple))
        else []
    )
    normalized_reference_images = []
    normalized_reference_names = []
    seen_reference_images = set()
    for index, value in enumerate(raw_reference_images):
        if value is None:
            continue
        text = str(value).strip()
        if not text or text in seen_reference_images:
            continue
        seen_reference_images.add(text)
        normalized_reference_images.append(text)
        normalized_reference_names.append(
            str(raw_reference_names[index] or "").strip()
            if index < len(raw_reference_names) else ""
        )
    reference_images = tuple(normalized_reference_images)
    normalized_reference_names.extend(
        [""] * (len(reference_images) - len(normalized_reference_names))
    )
    reference_image_names = tuple(normalized_reference_names)
    api_key_hash = client.get("api_key_hash")
    acquired = False
    keep_polling = False
    reference_root = None
    task_started = time.monotonic()
    existing_row = store.get(task_id)
    reference_manifest = (reference_images, reference_image_names)
    timings = _decode_task_timings(
        existing_row.get("timings_json") if existing_row else None
    ) or {}
    default_chat_mode = "Fast"
    chat_mode_override = str(
        timings.get("chat_mode_override") or default_chat_mode
    ).strip().title()
    if chat_mode_override not in {"Fast", "Pro"}:
        chat_mode_override = default_chat_mode
    timings["chat_mode_override"] = chat_mode_override
    selected_mode_fallback_count = timings.get("auto_pro_mode_credit_fallback_count") or 0
    try:
        selected_mode_fallback_count = int(selected_mode_fallback_count)
    except (TypeError, ValueError):
        selected_mode_fallback_count = 0
    selected_chat_mode = str(timings.get("user_selected_chat_mode") or "").strip().title()
    if selected_chat_mode not in {"Fast", "Pro"}:
        selected_chat_mode = (
            "Fast" if selected_mode_fallback_count > 0 else chat_mode_override
        )
    timings["user_selected_chat_mode"] = selected_chat_mode
    try:
        pro_credit_fallback_attempted = (
            chat_mode_override == "Pro"
            and int(timings.get("auto_pro_mode_credit_fallback_count") or 0) > 0
        )
    except (TypeError, ValueError):
        pro_credit_fallback_attempted = False
    store.update(task_id, timings_json=_encode_task_timings(timings))
    stored_exclusions = []
    for key in (
        "content_policy_tried_accounts",
        "provider_busy_tried_accounts",
        "daily_limit_tried_accounts",
        "rate_limit_tried_accounts",
        "credit_tried_accounts",
        "mode_fallback_failed_accounts",
        "cannot_answer_tried_accounts",
        "manual_retry_excluded_accounts",
    ):
        values = timings.get(key)
        if isinstance(values, (list, tuple, set)):
            stored_exclusions.extend(
                str(name).strip() for name in values if str(name).strip()
            )
    explicit_exclusions = (
        [str(name).strip() for name in excluded_accounts if str(name).strip()]
        if isinstance(excluded_accounts, (list, tuple, set))
        else []
    )
    excluded_accounts = list(dict.fromkeys(explicit_exclusions + stored_exclusions))
    cannot_answer_retry_row = None
    cannot_answer_retry_detail = None
    cannot_answer_retry_failure_code = "PROVIDER_NO_VIDEO"
    cannot_answer_retry_sketch = False
    content_policy_retry_row = None
    content_policy_retry_detail = None
    content_policy_final_row = None
    content_policy_final_detail = None
    provider_rejection_retry_row = None
    provider_rejection_retry_detail = None
    provider_busy_retry_row = None
    provider_busy_retry_detail = None
    fast_mode_fallback_row = None
    fast_mode_fallback_detail = None
    post_submit_account_limit_retry_row = None
    post_submit_account_limit_retry_detail = None
    post_submit_rate_limit_retry_row = None
    post_submit_rate_limit_retry_detail = None
    post_submit_credit_retry_row = None
    post_submit_credit_retry_detail = None
    mode_fallback_error_row = None
    mode_fallback_error_detail = None
    mode_fallback_failure_code = "PROVIDER_MODE_FALLBACK_FAILED"
    bound_account = {"value": existing_row.get("account") if existing_row else None}
    if existing_row and existing_row.get("created_at"):
        timings["queue_wait_ms"] = round(
            max(0.0, time.time() - float(existing_row["created_at"])) * 1000
        )
    try:
        # Keep a durable pre-conversation state. If the process stops before
        # Dola returns a conversation id, startup can safely pick this task up
        # instead of leaving it permanently stuck in processing.
        store.update(task_id, status="submitting", started_at=time.time())

        def on_conversation_id(account, conversation_id, deadline_at):
            bound_account["value"] = account
            conversation_row = store.get(task_id) or {}
            conversation_timings = _decode_task_timings(
                conversation_row.get("timings_json")
            ) or {}
            conversation_timings["conversation_poll_max_wait_sec"] = (
                config.VIDEO_MAX_WAIT_SEC
            )
            store.update(task_id, status="processing", account=account,
                         conversation_id=conversation_id, deadline_at=deadline_at,
                         last_poll_at=time.time(), error=None,
                         failure_code=None, finished_at=None,
                         timings_json=_encode_task_timings(conversation_timings))
            # Reserve the profile at the moment Dola accepts a conversation.
            # The initial browser poll window releases its account lock before
            # the task worker can schedule the next poll; without this early
            # reservation, another queued task can win that small gap and start
            # a second chat in the same profile while the first is still being
            # polled.
            render_pool.reserve_for_poll(account)

        def on_account_rotation(account, reason):
            """Release a profile before a safe retry on another account."""
            reason_text = str(reason or "")
            reason_key = reason_text.casefold()
            if "credit" in reason_key or "quota" in reason_key:
                waiting_message = (
                    "Dola báo profile hiện tại hết credit; đang chuyển sang profile khác."
                )
            elif "browser" in reason_key or "closed" in reason_key:
                waiting_message = (
                    "Trình duyệt profile đã đóng trước khi Dola xác nhận yêu cầu; "
                    "đang chuyển sang profile khác."
                )
            elif "710022002" in reason_key or "rate limit" in reason_key or "rate-limit" in reason_key:
                waiting_message = (
                    "Dola báo profile bị giới hạn tần suất; đang chuyển sang profile khác."
                )
            elif "risk" in reason_key or "captcha" in reason_key:
                waiting_message = (
                    "Dola yêu cầu kiểm tra profile; đang chuyển sang profile khác."
                )
            else:
                waiting_message = "Profile gặp lỗi trước khi Dola xác nhận yêu cầu; đang đổi profile."
            bound_account["value"] = None
            if account and account not in excluded_accounts:
                excluded_accounts.append(account)
            store.update(
                task_id,
                status="submitting",
                account=None,
                conversation_id=None,
                deadline_at=None,
                last_poll_at=0,
                error=waiting_message,
                failure_code=None,
                finished_at=None,
            )

        def on_profile_bound(account):
            bound_account["value"] = account
            # Persist the profile as soon as reference/prompt input has been
            # accepted by the composer. If the browser fails before exposing a
            # conversation id, recovery keeps the profile binding. The explicit
            # post-submit credit path above is the only exception and clears
            # the old conversation before switching profiles.
            # Clear the last profile's retry/wait message once a new profile
            # has actually taken the task; otherwise the UI can keep showing
            # "Dola đang quá tải" while this profile is already submitting.
            store.update(
                task_id,
                status="submitting",
                account=account,
                error=None,
                failure_code=None,
                finished_at=None,
            )

        def on_waiting():
            # Once the pool has released the failed/rotated profile, no browser
            # is actively submitting this task. Clear any stale account binding
            # (including one persisted when references were attached) so the UI
            # reports a queue wait instead of a render that is no longer running.
            current = store.get(task_id)
            if (
                current
                and current.get("status") == "submitting"
                and not current.get("conversation_id")
            ):
                store.update(
                    task_id,
                    status="queued",
                    account=None,
                    error="Đang chờ profile khả dụng; hệ thống sẽ tự thử lại.",
                    failure_code=None,
                    finished_at=None,
                )

        def on_poll(now):
            _record_video_poll_success(task_id, now)

        def on_timing(name, value):
            timings[str(name)] = value
            store.update(task_id, timings_json=_encode_task_timings(timings))

        timings["reference_requested_count"] = len(reference_images)
        store.update(task_id, timings_json=_encode_task_timings(timings))
        cached_references = _load_task_reference_cache(task_id, reference_manifest)
        cached_paths = list(cached_references.get("paths") or []) if cached_references else []
        cached_root = cached_references.get("root") if cached_references else None
        can_reuse_references = bool(
            cached_root
            and Path(cached_root).is_dir()
            and len(cached_paths) == len(reference_images)
            and all(Path(path).is_file() for path in cached_paths)
        )
        if can_reuse_references:
            reference_root = Path(cached_root)
            reference_paths = cached_paths
            timings["reference_download_reused"] = True
            timings["reference_download_ms"] = 0
        else:
            if cached_references:
                _clear_task_reference_cache(task_id)
            reference_started = time.monotonic()
            reference_root, reference_paths = await download_reference_images(
                reference_images or [], task_id, list(reference_image_names)
            )
            timings["reference_download_reused"] = False
            timings["reference_download_ms"] = round(
                (time.monotonic() - reference_started) * 1000
            )
            if reference_root and reference_paths:
                cached_references = _persist_task_reference_cache(
                    task_id, reference_manifest, reference_root, reference_paths
                )
                TASK_REFERENCE_IMAGE_CACHE[task_id] = cached_references
                reference_root = Path(cached_references["root"])
                reference_paths = list(cached_references["paths"])
        timings["reference_downloaded_count"] = len(reference_paths)
        store.update(task_id, timings_json=_encode_task_timings(timings))
        if len(reference_paths) != len(reference_images):
            raise RuntimeError(
                "Reference image manifest mismatch before Dola upload "
                f"(requested={len(reference_images)}, downloaded={len(reference_paths)})"
            )
        # Snapshot signed reference URLs before waiting for the API-key render
        # slot. A queued job may otherwise wait until those URLs expire and
        # fail with HTTP 403 despite its task record still listing the images.
        await key_limiter.acquire(api_key_hash, client.get("concurrency_limit", 0))
        acquired = True
        generation_started = time.monotonic()
        preferred_generation_account = (
            preferred_account
            or (
                existing_row.get("account")
                if (
                    existing_row
                    and existing_row.get("status") in {"submitting", "processing"}
                    and not existing_row.get("conversation_id")
                )
                else None
            )
        )
        result = await render_pool.generate_video(
            prompt, ratio, duration, model,
            on_conversation_id=on_conversation_id, on_poll=on_poll,
            reference_image_paths=reference_paths, on_timing=on_timing,
            task_id=task_id, on_profile_bound=on_profile_bound,
            on_account_rotation=on_account_rotation,
            on_waiting=on_waiting,
            preferred_account=preferred_generation_account,
            excluded_accounts=excluded_accounts,
            chat_mode=chat_mode_override)
        timings["generation_and_poll_ms"] = round(
            (time.monotonic() - generation_started) * 1000
        )
        public_url = f"{config.PUBLIC_BASE}/videos/{Path(result['local_path']).name}"
        store.update(task_id, status="completed", video_url=public_url,
                     account=result.get("account"), last_poll_at=time.time(),
                     video_metadata=_encode_video_metadata(result),
                     error=None, failure_code=None, finished_at=time.time(),
                     reference_images="[]", reference_image_names="[]")
    except RenderStillProcessingError as e:
        keep_polling = _continue_video_polling(task_id, str(e))
        if not keep_polling:
            _record_timeout_failure(task_id, e)
    except (AllAccountsLimitedError, AllAccountsQuotaBlockedError) as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="429", finished_at=time.time())
    except AccountLimitedError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="DAILY_LIMIT", finished_at=time.time())
    except CreditInsufficientError as e:
        post_submit_credit_retry_row = store.get(task_id)
        post_submit_credit_retry_detail = str(e)
    except VideoDownloadError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="VIDEO_DOWNLOAD_FAILED", finished_at=time.time())
    except VideoValidationError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="OUTPUT_INVALID", finished_at=time.time())
    except PostSubmitRateLimitError as e:
        post_submit_rate_limit_retry_row = store.get(task_id)
        post_submit_rate_limit_retry_detail = str(e)
    except RateLimitError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="RATE_LIMIT", finished_at=time.time())
    except RiskControlError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="RISK_CONTROL", finished_at=time.time())
    except SessionExpiredError as e:
        keep_polling = _continue_video_polling(
            task_id,
            "Dola session đã hết; Gateway sẽ đăng nhập lại bằng Gmail trong profile "
            "và tiếp tục conversation cũ.",
        )
        if not keep_polling:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="AUTH_EXPIRED", finished_at=time.time())
    except ContentPolicyFinalRefusalError as e:
        # Dola explicitly forbade another attempt at this content. Stop the
        # task unless this is already a mode-fallback attempt. Then make one
        # bounded alternate-profile attempt with the prompt unchanged.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "CONTENT_POLICY_REJECTED"
        else:
            content_policy_final_row = store.get(task_id)
            content_policy_final_detail = str(e)
    except ContentPolicyRejectedError as e:
        # Dola returned a policy refusal after accepting the conversation.
        # Defer the safe fresh-chat transition until the current browser
        # reservation and API-key slot are released.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "CONTENT_POLICY_REJECTED"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="CONTENT_POLICY_REJECTED", finished_at=time.time())
        else:
            content_policy_retry_row = store.get(task_id)
            content_policy_retry_detail = str(e)
    except ImageLikenessRejectedError as e:
        # An image-specific refusal can be retried once with the explicit
        # graphite-reference mode when the original task used raw images.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "IMAGE_LIKENESS_REJECTED"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="IMAGE_LIKENESS_REJECTED", finished_at=time.time())
        else:
            provider_rejection_retry_row = store.get(task_id)
            provider_rejection_retry_detail = str(e)
    except FastModeFallbackError as e:
        # Dola explicitly offered Fast after exhausting the Pro allowance.
        # Defer the same-profile resubmit until this browser reservation and
        # API-key slot have been released.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "PROVIDER_MODE_LIMIT"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="PROVIDER_MODE_LIMIT", finished_at=time.time())
        else:
            fast_mode_fallback_row = store.get(task_id)
            fast_mode_fallback_detail = str(e)
    except ProviderBusyError as e:
        # Provider overload is task-local and recoverable. Do not let it enter
        # the global risk-control cooldown path used for actual bot/risk walls.
        provider_busy_retry_row = store.get(task_id)
        provider_busy_retry_detail = str(e)
    except (
        CannotAnswerQuestionError,
        NoVideoCreationError,
        ProviderTaskIdEmptyError,
        SomethingWentWrongError,
    ) as e:
        # Dola returned a no-video assistant answer. Defer the fresh-chat
        # transition until finally, after the current browser reservation and
        # API-key slot are released; this prevents two profiles from racing.
        # Technical no-video responses (including an empty task id) receive
        # the same bounded one-time retry in a fresh chat.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = getattr(e, "failure_code", "PROVIDER_NO_VIDEO")
        elif pro_credit_fallback_attempted:
            store.update(
                task_id,
                status="failed",
                error=str(e)[:500],
                failure_code=getattr(e, "failure_code", "PROVIDER_NO_VIDEO"),
                finished_at=time.time(),
            )
        else:
            cannot_answer_retry_row = store.get(task_id)
            cannot_answer_retry_detail = str(e)
            cannot_answer_retry_failure_code = getattr(e, "failure_code", "PROVIDER_NO_VIDEO")
            cannot_answer_retry_sketch = isinstance(
                e, (CannotAnswerQuestionError, NoVideoCreationError)
            ) and not isinstance(e, ProfileRotationRetryError)
    except ProviderGenerationRejectedError as e:
        # Keep duration/transient fresh-chat errors terminal. Other provider
        # refusals may be image/prompt related and get the one-time sketch
        # fallback below when this task still has original references.
        if isinstance(e, FreshChatRetryError):
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code=getattr(e, "failure_code", "PROVIDER_REJECTED"), finished_at=time.time())
        elif _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = getattr(e, "failure_code", "PROVIDER_REJECTED")
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code=getattr(e, "failure_code", "PROVIDER_REJECTED"), finished_at=time.time())
        else:
            provider_rejection_retry_row = store.get(task_id)
            provider_rejection_retry_detail = str(e)
    except PostSubmitCreditError as e:
        post_submit_credit_retry_row = store.get(task_id)
        post_submit_credit_retry_detail = str(e)
    except PostSubmitAccountLimitError as e:
        # The provider explicitly rejected this account's quota after ACK.
        # Defer profile rotation until the current browser/key reservations are
        # released so the same conversation cannot race with a fresh attempt.
        post_submit_account_limit_retry_row = store.get(task_id)
        post_submit_account_limit_retry_detail = str(e)
    except ReferenceImageUploadTimeoutError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="REFERENCE_UPLOAD_TIMEOUT", finished_at=time.time())
    except ReferenceImageSizeError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="REFERENCE_IMAGE_TOO_LARGE", finished_at=time.time())
    except TimeoutError as e:
        keep_polling = _continue_video_polling(task_id, "Poll bị timeout; sẽ kiểm tra lại conversation cũ.")
        if not keep_polling:
            _record_timeout_failure(task_id, e)
    except Exception as e:
        # A headed Chromium context can take a few seconds to release its
        # persistent-profile lock after a poll window closes. Retry transient
        # failures, but stop after a short consecutive streak so a terminal
        # worker error cannot leave the task processing until its 30-minute
        # deadline.
        transient_poll_dependency_error = _is_recoverable_poll_dependency_error(e)
        if (
            _task_has_mode_fallback_for_bound_profile(task_id)
            and not transient_poll_dependency_error
        ):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "PROVIDER_MODE_FALLBACK_FAILED"
        elif _continue_video_polling(
            task_id,
            "Chưa đọc được kết quả; Gateway sẽ poll lại conversation cũ. " + str(e)[:160],
            unexpected_error=not transient_poll_dependency_error,
            recoverable_error=transient_poll_dependency_error,
            retry_delay_sec=(
                _proxy_poll_retry_delay(str(e)) if transient_poll_dependency_error else None
            ),
        ):
            keep_polling = True
        else:
            current_row = store.get(task_id)
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="POLL_FAILED" if current_row and current_row.get("conversation_id")
                         else "SUBMIT_FAILED",
                         finished_at=time.time())
    finally:
        latest_row = store.get(task_id)
        latest_timings = (
            _decode_task_timings(latest_row.get("timings_json")) if latest_row else {}
        ) or {}
        persisted_poll_error_streak = latest_timings.get(
            "consecutive_unexpected_poll_errors"
        )
        latest_timings.update(timings)
        if persisted_poll_error_streak is not None:
            latest_timings["consecutive_unexpected_poll_errors"] = persisted_poll_error_streak
        latest_timings["worker_total_ms"] = round(
            (time.monotonic() - task_started) * 1000
        )
        store.update(task_id, timings_json=_encode_task_timings(latest_timings))
        if not keep_polling:
            row = store.get(task_id)
            if row and row.get("account"):
                render_pool.release_poll_reservation(row["account"])
        if acquired:
            await key_limiter.release(api_key_hash)
        if (
            content_policy_final_detail
            and content_policy_final_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            _fail_final_content_policy_refusal(
                content_policy_final_row, content_policy_final_detail
            )
        if (
            fast_mode_fallback_detail
            and fast_mode_fallback_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_fast_mode_fallback(
                fast_mode_fallback_row, fast_mode_fallback_detail
            ):
                _mark_fast_mode_fallback_failed(
                    fast_mode_fallback_row, fast_mode_fallback_detail
                )
        if (
            mode_fallback_error_detail
            and mode_fallback_error_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_alternate_profile_retry(
                mode_fallback_error_row,
                mode_fallback_error_detail,
                tried_key="mode_fallback_failed_accounts",
                reason="mode_fallback_error_profile_rotation",
                retry_message="Chế độ dự phòng của Dola cũng lỗi; đang chuyển sang profile khác.",
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == mode_fallback_error_row.get("account")
                    and current.get("conversation_id")
                    == mode_fallback_error_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=(
                            "Chế độ dự phòng của Dola không tạo được video và "
                            "không còn profile khác khả dụng. "
                            f"{str(mode_fallback_error_detail)[:300]}"
                        )[:500],
                        failure_code=mode_fallback_failure_code,
                        finished_at=time.time(),
                    )
        if (
            post_submit_account_limit_retry_detail
            and post_submit_account_limit_retry_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_post_submit_account_limit_retry(
                post_submit_account_limit_retry_row,
                post_submit_account_limit_retry_detail,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account")
                    == post_submit_account_limit_retry_row.get("account")
                    and current.get("conversation_id")
                    == post_submit_account_limit_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=post_submit_account_limit_retry_detail[:500],
                        failure_code="DAILY_LIMIT_DURING_RENDER",
                        finished_at=time.time(),
                    )
        if (
            post_submit_rate_limit_retry_detail
            and post_submit_rate_limit_retry_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_provider_busy_retry(
                post_submit_rate_limit_retry_row,
                post_submit_rate_limit_retry_detail,
                rate_limited=True,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account")
                    == post_submit_rate_limit_retry_row.get("account")
                    and current.get("conversation_id")
                    == post_submit_rate_limit_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_provider_busy_failure_message(
                            post_submit_rate_limit_retry_detail,
                            current.get("timings_json"),
                            rate_limited=True,
                        ),
                        failure_code="RATE_LIMIT_DURING_RENDER",
                        finished_at=time.time(),
                    )
        if (
            content_policy_retry_detail
            and content_policy_retry_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_cannot_answer_retry(
                content_policy_retry_row,
                content_policy_retry_detail,
                safety_rewrite=True,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == content_policy_retry_row.get("account")
                    and current.get("conversation_id") == content_policy_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=(
                            f"{_content_policy_retry_failure_message(current)} "
                            f"{content_policy_retry_detail[:260]}"
                        )[:500],
                        failure_code="CONTENT_POLICY_REJECTED",
                        finished_at=time.time(),
                    )
        if (
            provider_rejection_retry_detail
            and provider_rejection_retry_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not await _schedule_sketch_reference_retry(
                provider_rejection_retry_row, provider_rejection_retry_detail
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == provider_rejection_retry_row.get("account")
                    and current.get("conversation_id") == provider_rejection_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=str(provider_rejection_retry_detail)[:500],
                        failure_code="PROVIDER_REJECTED",
                        finished_at=time.time(),
                    )
        if cannot_answer_retry_detail and cannot_answer_retry_row and task_id not in VIDEO_CANCELLED_TASKS:
            sketch_scheduled = False
            if cannot_answer_retry_sketch:
                sketch_scheduled = await _schedule_sketch_reference_retry(
                    cannot_answer_retry_row, cannot_answer_retry_detail
                )
            if not sketch_scheduled and not _schedule_cannot_answer_retry(
                cannot_answer_retry_row, cannot_answer_retry_detail
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == cannot_answer_retry_row.get("account")
                    and current.get("conversation_id") == cannot_answer_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_cannot_answer_retry_failure_message(current)[:500],
                        failure_code=cannot_answer_retry_failure_code,
                        finished_at=time.time(),
                    )
        if provider_busy_retry_detail and provider_busy_retry_row and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_provider_busy_retry(
                provider_busy_retry_row, provider_busy_retry_detail
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == provider_busy_retry_row.get("account")
                    and current.get("conversation_id") == provider_busy_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_provider_busy_failure_message(
                            provider_busy_retry_detail,
                            current.get("timings_json"),
                        ),
                        failure_code="PROVIDER_BUSY",
                        finished_at=time.time(),
                    )
        if (
            post_submit_credit_retry_detail
            and post_submit_credit_retry_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_post_submit_credit_retry(
                post_submit_credit_retry_row,
                post_submit_credit_retry_detail,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == post_submit_credit_retry_row.get("account")
                    and current.get("conversation_id") == post_submit_credit_retry_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_post_submit_credit_failure_message(
                            current, post_submit_credit_retry_detail
                        ),
                        failure_code="CREDIT_LIMIT",
                        finished_at=time.time(),
                    )
        _cleanup_reference_cache_after_attempt(task_id)


async def _resume_task(row: dict):
    task_id = row["id"]
    if task_id in VIDEO_CANCELLED_TASKS:
        return
    task_timings = _decode_task_timings(row.get("timings_json")) or {}
    confirm_duration_now = bool(task_timings.get("duration_confirmation_pending"))
    try:
        pro_credit_fallback_attempted = int(
            task_timings.get("auto_pro_mode_credit_fallback_count") or 0
        ) > 0
    except (TypeError, ValueError):
        pro_credit_fallback_attempted = False
    if confirm_duration_now and task_timings.pop("consecutive_unexpected_poll_errors", None) is not None:
        # Earlier failures may have come from the confirmation attempt itself.
        # Give the corrected same-chat reply a fresh transient-error budget.
        store.update(task_id, timings_json=_encode_task_timings(task_timings))
    poll_started = time.monotonic()
    deadline = float(row.get("deadline_at") or 0)
    if not deadline:
        deadline = time.time() + config.VIDEO_MAX_WAIT_SEC
        store.update(task_id, deadline_at=deadline)
    api_key_hash = row.get("api_key_hash")
    acquired = False
    keep_polling = False
    post_submit_credit_detail = None
    post_submit_account_limit_detail = None
    post_submit_rate_limit_detail = None
    mode_fallback_error_row = None
    mode_fallback_error_detail = None
    mode_fallback_failure_code = "PROVIDER_MODE_FALLBACK_FAILED"
    cannot_answer_detail = None
    cannot_answer_failure_code = "PROVIDER_NO_VIDEO"
    cannot_answer_sketch = False
    provider_busy_detail = None
    fast_mode_fallback_detail = None
    content_policy_detail = None
    content_policy_final_detail = None
    provider_rejection_row = None
    provider_rejection_detail = None
    try:
        remaining = max(0.0, deadline - time.time())
        if remaining <= 0:
            raise TimeoutError("Tổng thời gian chờ render đã hết trước khi bắt đầu poll.")
        await asyncio.wait_for(
            key_limiter.acquire(
                api_key_hash, int(row.get("client_concurrency_limit") or 0)
            ),
            timeout=remaining,
        )
        acquired = True
        remaining = max(0.0, deadline - time.time())
        if remaining <= 0:
            raise TimeoutError("Tổng thời gian chờ render đã hết trước khi mở poll.")
        poll_window = min(
            config.VIDEO_POLL_WINDOW_SEC,
            max(1, int(remaining)),
        )
        store.update(task_id, status="processing", last_poll_at=time.time(),
                     started_at=row.get("started_at") or time.time())

        def on_poll(now):
            _record_video_poll_success(task_id, now)

        remaining = max(0.0, deadline - time.time())
        if remaining <= 0:
            raise TimeoutError("Tổng thời gian chờ render đã hết trước khi poll conversation.")
        result = await asyncio.wait_for(
            render_pool.resume_video(
                row["account"], row["conversation_id"], poll_window, on_poll=on_poll,
                duration=row.get("duration"),
                model=row.get("model"),
                ratio=None if row.get("ratio") in (None, "default") else row.get("ratio"),
                confirm_duration=confirm_duration_now,
                prompt_text=row.get("prompt"),
                task_id=task_id,
                chat_mode=(
                    task_timings.get("chat_mode_override")
                    or task_timings.get("user_selected_chat_mode")
                    or "Fast"
                )),
            timeout=remaining,
        )
        public_url = f"{config.PUBLIC_BASE}/videos/{Path(result['local_path']).name}"
        store.update(task_id, status="completed", video_url=public_url,
                     account=result.get("account"), last_poll_at=time.time(),
                     video_metadata=_encode_video_metadata(result),
                     error=None, failure_code=None, finished_at=time.time(),
                     reference_images="[]", reference_image_names="[]")
        if confirm_duration_now:
            latest = store.get(task_id) or {}
            timings = _decode_task_timings(latest.get("timings_json")) or {}
            if timings.pop("duration_confirmation_pending", None) is not None:
                store.update(task_id, timings_json=_encode_task_timings(timings))
    except RenderStillProcessingError as e:
        keep_polling = _continue_video_polling(task_id, str(e))
        if not keep_polling:
            _record_timeout_failure(task_id, e)
    except VideoDownloadError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="VIDEO_DOWNLOAD_FAILED", finished_at=time.time())
    except VideoValidationError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="OUTPUT_INVALID", finished_at=time.time())
    except PostSubmitRateLimitError as e:
        post_submit_rate_limit_detail = str(e)
    except RateLimitError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="RATE_LIMIT", finished_at=time.time())
    except RiskControlError as e:
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code="RISK_CONTROL", finished_at=time.time())
    except SessionExpiredError as e:
        keep_polling = _continue_video_polling(
            task_id,
            "Dola session đã hết khi poll; Gateway sẽ đăng nhập lại bằng Gmail trong profile "
            "và tiếp tục conversation cũ.",
        )
        if not keep_polling:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="AUTH_EXPIRED", finished_at=time.time())
    except ContentPolicyFinalRefusalError as e:
        # A final safety denial is terminal unless this is already a mode
        # fallback; then try another profile once with the prompt unchanged.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "CONTENT_POLICY_REJECTED"
        else:
            content_policy_final_detail = str(e)
    except ContentPolicyRejectedError as e:
        # The accepted conversation is a policy refusal. Release this poll
        # reservation, then allow one fresh attempt with a safe prompt rewrite.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "CONTENT_POLICY_REJECTED"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="CONTENT_POLICY_REJECTED", finished_at=time.time())
        else:
            content_policy_detail = str(e)
    except ImageLikenessRejectedError as e:
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "IMAGE_LIKENESS_REJECTED"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="IMAGE_LIKENESS_REJECTED", finished_at=time.time())
        else:
            provider_rejection_row = store.get(task_id)
            provider_rejection_detail = str(e)
    except (
        CannotAnswerQuestionError,
        NoVideoCreationError,
        ProviderTaskIdEmptyError,
        SomethingWentWrongError,
    ) as e:
        # This response proves the old conversation produced no video. Let the
        # cleanup block release the poll reservation before starting one fresh
        # logical attempt with a new conversation. Transient no-video tool
        # errors use the same bounded retry path.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = getattr(e, "failure_code", "PROVIDER_NO_VIDEO")
        elif pro_credit_fallback_attempted:
            store.update(
                task_id,
                status="failed",
                error=str(e)[:500],
                failure_code=getattr(e, "failure_code", "PROVIDER_NO_VIDEO"),
                finished_at=time.time(),
            )
        else:
            cannot_answer_detail = str(e)
            cannot_answer_failure_code = getattr(e, "failure_code", "PROVIDER_NO_VIDEO")
            cannot_answer_sketch = isinstance(
                e, (CannotAnswerQuestionError, NoVideoCreationError)
            ) and not isinstance(e, ProfileRotationRetryError)
    except ProviderBusyError as e:
        # Dola's explicit overload/no-video response is safe to resubmit, but
        # the next fresh chat must use a profile not already tried for this task.
        provider_busy_detail = str(e)
    except FastModeFallbackError as e:
        # Dola offered Fast after this conversation reached the Pro free limit.
        # Let the cleanup block release its poll reservation before retrying.
        if _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "PROVIDER_MODE_LIMIT"
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="PROVIDER_MODE_LIMIT", finished_at=time.time())
        else:
            fast_mode_fallback_detail = str(e)
    except FreshChatRetryError as e:
        # A resumed poll can see the same provider response after a Gateway
        # restart. Supported requests stay within the native 5/10/15s range;
        # never submit a second conversation as a duration fallback.
        store.update(task_id, status="failed", error=str(e)[:500],
                     failure_code=getattr(e, "failure_code", "PROVIDER_REJECTED"),
                     finished_at=time.time())
    except ProviderGenerationRejectedError as e:
        if isinstance(e, FreshChatRetryError):
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code=getattr(e, "failure_code", "PROVIDER_REJECTED"), finished_at=time.time())
        elif _task_has_mode_fallback_for_bound_profile(task_id):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = getattr(e, "failure_code", "PROVIDER_REJECTED")
        elif pro_credit_fallback_attempted:
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code=getattr(e, "failure_code", "PROVIDER_REJECTED"), finished_at=time.time())
        else:
            provider_rejection_row = store.get(task_id)
            provider_rejection_detail = str(e)
    except PostSubmitCreditError as e:
        # Fast credit may switch once to Pro on this profile. If that fallback
        # is also out of credit, rotate to another profile and restore the
        # user's originally selected mode.
        post_submit_credit_detail = str(e)
    except PostSubmitAccountLimitError as e:
        # resume_video marks the limited profile before raising. After the old
        # poll reservation is released, start a fresh attempt on another one.
        post_submit_account_limit_detail = str(e)
    except TimeoutError as e:
        keep_polling = _continue_video_polling(task_id, "Poll bị timeout; sẽ kiểm tra lại conversation cũ.")
        if not keep_polling:
            _record_timeout_failure(task_id, e)
    except Exception as e:
        # A headed Chromium context can take a few seconds to release its
        # persistent-profile lock after a poll window closes. Retry transient
        # failures, but stop after a short consecutive streak so a terminal
        # worker error cannot leave the task processing until its 30-minute
        # deadline.
        transient_poll_dependency_error = _is_recoverable_poll_dependency_error(e)
        if (
            _task_has_mode_fallback_for_bound_profile(task_id)
            and not transient_poll_dependency_error
        ):
            mode_fallback_error_row = store.get(task_id)
            mode_fallback_error_detail = str(e)
            mode_fallback_failure_code = "PROVIDER_MODE_FALLBACK_FAILED"
        elif _continue_video_polling(
            task_id,
            "Chưa đọc được kết quả; Gateway sẽ poll lại conversation cũ. " + str(e)[:160],
            unexpected_error=not transient_poll_dependency_error,
            recoverable_error=transient_poll_dependency_error,
            retry_delay_sec=(
                _proxy_poll_retry_delay(str(e)) if transient_poll_dependency_error else None
            ),
        ):
            keep_polling = True
        else:
            current_row = store.get(task_id)
            store.update(task_id, status="failed", error=str(e)[:500],
                         failure_code="POLL_FAILED" if current_row and current_row.get("conversation_id")
                         else "SUBMIT_FAILED",
                         finished_at=time.time())
    finally:
        current = store.get(task_id)
        timings = _decode_task_timings(current.get("timings_json")) if current else {}
        timings = timings or {}
        timings["poll_window_ms"] = round((time.monotonic() - poll_started) * 1000)
        timings["poll_window_count"] = int(timings.get("poll_window_count") or 0) + 1
        store.update(task_id, timings_json=_encode_task_timings(timings))
        if not keep_polling:
            render_pool.release_poll_reservation(row.get("account"))
        if acquired:
            await key_limiter.release(api_key_hash)
        if content_policy_final_detail and task_id not in VIDEO_CANCELLED_TASKS:
            _fail_final_content_policy_refusal(row, content_policy_final_detail)
        if fast_mode_fallback_detail and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_fast_mode_fallback(row, fast_mode_fallback_detail):
                _mark_fast_mode_fallback_failed(row, fast_mode_fallback_detail)
        if (
            mode_fallback_error_detail
            and mode_fallback_error_row
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_alternate_profile_retry(
                mode_fallback_error_row,
                mode_fallback_error_detail,
                tried_key="mode_fallback_failed_accounts",
                reason="mode_fallback_error_profile_rotation",
                retry_message="Chế độ dự phòng của Dola cũng lỗi; đang chuyển sang profile khác.",
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == mode_fallback_error_row.get("account")
                    and current.get("conversation_id")
                    == mode_fallback_error_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=(
                            "Chế độ dự phòng của Dola không tạo được video và "
                            "không còn profile khác khả dụng. "
                            f"{str(mode_fallback_error_detail)[:300]}"
                        )[:500],
                        failure_code=mode_fallback_failure_code,
                        finished_at=time.time(),
                    )
        if (
            post_submit_account_limit_detail
            and task_id not in VIDEO_CANCELLED_TASKS
        ):
            if not _schedule_post_submit_account_limit_retry(
                row, post_submit_account_limit_detail
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == row.get("account")
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=post_submit_account_limit_detail[:500],
                        failure_code="DAILY_LIMIT_DURING_RENDER",
                        finished_at=time.time(),
                    )
        if post_submit_rate_limit_detail and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_provider_busy_retry(
                row, post_submit_rate_limit_detail, rate_limited=True
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == row.get("account")
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_provider_busy_failure_message(
                            post_submit_rate_limit_detail,
                            current.get("timings_json"),
                            rate_limited=True,
                        ),
                        failure_code="RATE_LIMIT_DURING_RENDER",
                        finished_at=time.time(),
                    )
        if post_submit_credit_detail and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_post_submit_credit_retry(row, post_submit_credit_detail):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_post_submit_credit_failure_message(
                            current, post_submit_credit_detail
                        ),
                        failure_code="CREDIT_LIMIT",
                        finished_at=time.time(),
                    )
        if content_policy_detail and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_cannot_answer_retry(
                row,
                content_policy_detail,
                safety_rewrite=True,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == row.get("account")
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=(
                            f"{CONTENT_POLICY_FINAL_MESSAGE} "
                            f"{content_policy_detail[:260]}"
                        )[:500],
                        failure_code="CONTENT_POLICY_REJECTED",
                        finished_at=time.time(),
                    )
        if provider_rejection_detail and provider_rejection_row and task_id not in VIDEO_CANCELLED_TASKS:
            if not await _schedule_sketch_reference_retry(
                provider_rejection_row,
                provider_rejection_detail,
            ):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == provider_rejection_row.get("account")
                    and current.get("conversation_id") == provider_rejection_row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=str(provider_rejection_detail)[:500],
                        failure_code="PROVIDER_REJECTED",
                        finished_at=time.time(),
                    )
        if cannot_answer_detail and task_id not in VIDEO_CANCELLED_TASKS:
            sketch_scheduled = False
            if cannot_answer_sketch:
                sketch_scheduled = await _schedule_sketch_reference_retry(
                    row,
                    cannot_answer_detail,
                )
            if not sketch_scheduled and not _schedule_cannot_answer_retry(row, cannot_answer_detail):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == row.get("account")
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_cannot_answer_retry_failure_message(current)[:500],
                        failure_code=cannot_answer_failure_code,
                        finished_at=time.time(),
                    )
        if provider_busy_detail and task_id not in VIDEO_CANCELLED_TASKS:
            if not _schedule_provider_busy_retry(row, provider_busy_detail):
                current = store.get(task_id)
                if (
                    current
                    and current.get("status") in {"submitting", "processing"}
                    and current.get("account") == row.get("account")
                    and current.get("conversation_id") == row.get("conversation_id")
                ):
                    store.update(
                        task_id,
                        status="failed",
                        error=_provider_busy_failure_message(
                            provider_busy_detail,
                            current.get("timings_json"),
                        ),
                        failure_code="PROVIDER_BUSY",
                        finished_at=time.time(),
                    )
        _cleanup_reference_cache_after_attempt(task_id)


async def _cancel_video_runtime(task_id: str):
    """Stop all local workers/poll windows for a task and release reservations."""
    VIDEO_CANCELLED_TASKS.add(task_id)
    running = []
    for registry in (VIDEO_WORKER_TASKS, VIDEO_POLL_TASKS):
        task = registry.get(task_id)
        if task and not task.done() and task not in running:
            task.cancel()
            running.append(task)

    if running:
        gathered = asyncio.gather(*running, return_exceptions=True)
        try:
            await asyncio.wait_for(gathered, timeout=5)
        except asyncio.TimeoutError:
            # A provider/browser call that is stuck in native code cannot be
            # awaited forever. Its task remains cancelled and its profile
            # reservation is kept until its own finally block runs.
            pass

    remaining = [
        registry[task_id]
        for registry in (VIDEO_WORKER_TASKS, VIDEO_POLL_TASKS)
        if task_id in registry and not registry[task_id].done()
    ]
    row = store.get(task_id)
    if row and row.get("account") and not remaining:
        render_pool.release_poll_reservation(row["account"])
    if not remaining:
        if row is None or row.get("status") == "completed":
            _clear_task_reference_cache(task_id)
        VIDEO_CANCELLED_TASKS.discard(task_id)


def _task_client(row: dict) -> dict:
    """Restores client context from task snapshot."""
    return {
        "api_key_hash": row.get("api_key_hash"),
        "api_key_name": row.get("api_key_name") or "Historical Task",
        "daily_limit": 0,
        "concurrency_limit": int(row.get("client_concurrency_limit") or 0),
        "allowed_durations": list(SUPPORTED_DURATIONS),
    }


def _task_reference_images(raw) -> list[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(values, list):
        return []
    # Legacy rows can contain the same public URL more than once. Preserve
    # order but make the durable task manifest one-image-per-URL before any
    # download or browser upload is started.
    normalized = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            normalized.append(text)
    return list(dict.fromkeys(normalized))


def _task_reference_image_names(raw) -> list[str]:
    """Decode the media-title manifest without shifting names between images."""
    try:
        values = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(values, list):
        return []
    return [str(value or "").strip() for value in values[:30]]


def _reference_image_names_for_urls(raw_urls, raw_names, normalized_urls) -> list[str]:
    """Align client media titles with Gateway's de-duplicated URL manifest."""
    urls = list(raw_urls) if isinstance(raw_urls, (list, tuple)) else []
    names = list(raw_names) if isinstance(raw_names, (list, tuple)) else []
    seen = set()
    aligned = []
    for index, raw_url in enumerate(urls):
        url = str(raw_url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        aligned.append(str(names[index] or "").strip() if index < len(names) else "")
    return (aligned + [""] * max(0, len(normalized_urls) - len(aligned)))[:len(normalized_urls)]


async def _start_recovered_tasks(recovery_items: list[tuple[str, dict]]):
    """Start durable task recovery after the HTTP server is ready.

    A previous process can leave many ``submitting`` rows without an account
    or conversation. They are safe to retry, but launching all Chromium
    contexts from the startup callback makes the readiness probe compete with
    recovery. Staggering only this initial hand-off preserves the normal
    configured ``MAX_CONCURRENCY`` limit once the process is running.
    """
    async def start_one(kind: str, original: dict):
        row = store.get(original["id"])
        if not row or row.get("status") not in {"queued", "submitting", "processing"}:
            return None
        if kind == "resume":
            if not row.get("account") or not row.get("conversation_id"):
                return None
            return _track_video_task(row["id"], _resume_task(row))
        ratio = row.get("ratio")
        if ratio == "default":
            ratio = None
        return _track_video_task(row["id"], _run_task(
            row["id"], row["model"], row["prompt"], ratio, row["duration"],
            _task_reference_images(row.get("reference_images")), _task_client(row),
            reference_image_names=_task_reference_image_names(
                row.get("reference_image_names")
            ),
        ))

    running: set[asyncio.Task] = set()
    try:
        await asyncio.sleep(config.STARTUP_RECOVERY_DELAY_SEC)
        waiting = list(recovery_items)
        while waiting or running:
            while waiting and len(running) < config.STARTUP_RECOVERY_CONCURRENCY:
                kind, original = waiting.pop(0)
                task = await start_one(kind, original)
                if task is not None:
                    running.add(task)
                if config.STARTUP_RECOVERY_STAGGER_SEC > 0:
                    await asyncio.sleep(config.STARTUP_RECOVERY_STAGGER_SEC)
            if running:
                done, running = await asyncio.wait(
                    running, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    # _run_task/_resume_task persist their own failure state;
                    # consuming the exception here prevents an unhandled-task
                    # warning from hiding the next recovery item.
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        print(
                            f"[startup-recovery] task worker failed: {str(exc)[:240]}",
                            flush=True,
                        )
    except asyncio.CancelledError:
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        raise


@app.on_event("startup")
async def resume_incomplete_tasks():
    """Recover accepted sessions and pending tasks after startup readiness."""
    global RISK_RECOVERY_TASK, PROXY_ROTATION_TASK, IMAGE_RETENTION_TASK, STARTUP_RECOVERY_TASK
    global GATEWAY_DRAIN_LOOP
    GATEWAY_DRAIN_LOOP = asyncio.get_running_loop()
    recovered_failed_ids = set()
    recovery_items: list[tuple[str, dict]] = []
    migrated_deadlines = store.migrate_video_poll_deadlines(
        config.VIDEO_LEGACY_MAX_WAIT_SEC,
        config.VIDEO_MAX_WAIT_SEC,
    )
    if migrated_deadlines:
        print(
            f"[startup-recovery] Extended accepted-conversation deadlines for "
            f"{len(migrated_deadlines)} task(s) to the configured "
            f"{config.VIDEO_MAX_WAIT_SEC}s total wait.",
            flush=True,
        )
    for row in store.recoverable_failed_poll_tasks():
        # The task reached the provider boundary before the local browser
        # failed. Reopen it as a poll-only task; never submit its prompt again.
        store.update(
            row["id"],
            status="processing",
            error="Gateway đang khôi phục poll conversation đã được Dola chấp nhận.",
            failure_code=None,
            finished_at=None,
        )
        render_pool.reserve_for_poll(row.get("account"))
        recovery_items.append(("resume", row))
        recovered_failed_ids.add(row["id"])
    for row in store.recoverable_tasks():
        if row["id"] in recovered_failed_ids:
            continue
        render_pool.reserve_for_poll(row.get("account"))
        recovery_items.append(("resume", row))
    # Old Seedance results remain readable, but no new submissions are dispatched.
    for row in store.recoverable_queued_tasks():
        store.update(row["id"], status="failed", failure_code="PROVIDER_RETIRED",
                     error="Đã ngừng tạo video Seedance Dola.", finished_at=time.time())
    if recovery_items:
        STARTUP_RECOVERY_TASK = asyncio.create_task(
            _start_recovered_tasks(recovery_items)
        )
    recovered_muse = muse_batch_store.recover_after_restart()
    if config.MUSE_JOB_INTAKE_PAUSED or GATEWAY_DRAINING:
        print(
            "[gateway-drain] Intake paused: new generation jobs will be rejected; accepted jobs continue.",
            flush=True,
        )
    recovered_flow = flow_batch_store.recover_after_restart()
    rebalanced_batches = _rebalance_queued_muse_jobs()
    if recovered_muse["queued"] or recovered_muse["polling"]:
        print(
            "[muse-batch] Recovered after restart: "
            f"{recovered_muse['queued']} safe-to-submit task(s) queued, "
            f"{recovered_muse['polling']} task(s) resumed in poll-only mode.",
            flush=True,
        )
    if rebalanced_batches:
        print(
            f"[muse-batch] Rebalanced {len(rebalanced_batches)} batch(es) of "
            "unsent automatic jobs across available profiles.",
            flush=True,
        )
    for batch_id in dict.fromkeys([
        *muse_batch_store.pending_batch_ids(),
        *sorted(rebalanced_batches),
    ]):
        _schedule_muse_batch(batch_id)
    if recovered_flow["polling"] or recovered_flow["failed"] or recovered_flow["queued"]:
        print(
            f"[flow-batch] Recovered after restart: {recovered_flow['queued']} queued, "
            f"{recovered_flow['polling']} video task(s) resumed in poll-only mode, "
            f"{recovered_flow['failed']} uncertain task(s) stopped without resending.",
            flush=True,
        )
    flow_accounts_to_schedule = dict.fromkeys([
        *(str(account.get("name") or "").strip() for account in pool.list_accounts()),
        *flow_batch_store.pending_accounts(),
    ])
    for account_name in flow_accounts_to_schedule:
        if account_name and flow_batch_store.has_pending_for_account(account_name):
            _schedule_flow_profile(account_name)
    if PROXY_ROTATION_TASK is None or PROXY_ROTATION_TASK.done():
        PROXY_ROTATION_TASK = asyncio.create_task(_proxy_rotation_loop())
    if config.IMAGE_RETENTION_DAYS > 0 and (IMAGE_RETENTION_TASK is None or IMAGE_RETENTION_TASK.done()):
        IMAGE_RETENTION_TASK = asyncio.create_task(_image_retention_loop())
    if GATEWAY_DRAINING:
        _ensure_gateway_drain_monitor()


async def create_video(
    req: VideoGenRequest,
    authorization: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner", include_in_schema=False),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature", include_in_schema=False),
    x_admin_key: str | None = Header(default=None, include_in_schema=False),
    x_dola_admin_request: str | None = Header(default=None, alias="X-Dola-Admin-Request", include_in_schema=False),
):
    _ensure_gateway_job_intake_open()
    client = _auth(authorization, x_dola_owner, x_dola_internal_signature)
    owner_id = client.get("owner_id")
    preferred_account = None
    if req.account:
        if str(x_dola_admin_request or "").strip() != "1":
            raise HTTPException(403, "Chỉ admin mới có thể chỉ định profile tạo video")
        _user_key_admin_auth(x_admin_key)
        preferred_account = _resolve_profile_names([req.account])[0]
    model, prompt, ratio, duration = _validate_video_config(
        client, req.model, req.prompt, req.duration, req.size, req.ratio
    )
    chat_mode = req.chat_mode or "Fast"
    try:
        reference_images = await validate_reference_urls(req.reference_images)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    reference_image_names = _reference_image_names_for_urls(
        req.reference_images, req.reference_image_names, reference_images
    )
    reference_image_mode = _normalize_reference_image_mode(req.reference_image_mode, prompt)
    # Queue task when accounts are busy; reject only when pool is fully exhausted.
    if not render_pool.available and render_pool.all_accounts_limited:
        raise HTTPException(429, "Rate limited: All accounts reached Dola daily video limit, please try again tomorrow")
    if not render_pool.available and render_pool.all_accounts_quota_blocked:
        raise HTTPException(429, "Insufficient credits: All accounts lack points, waiting for refresh")
    if not render_pool.accounts:
        raise HTTPException(503, "no account in pool")
    task_id = "video_" + uuid.uuid4().hex
    _ensure_gateway_job_intake_open()
    try:
        store.create(
            task_id,
            model,
            prompt,
            ratio or "default",
            duration,
            account=preferred_account,
            reference_images=json.dumps(reference_images, ensure_ascii=False),
            reference_image_names=json.dumps(reference_image_names, ensure_ascii=False),
            reference_image_mode=reference_image_mode,
            api_key_hash=client["api_key_hash"],
            api_key_name=client["api_key_name"],
            daily_limit=client["daily_limit"],
            concurrency_limit=client["concurrency_limit"],
            max_pending=config.MAX_PENDING_TASKS,
            owner_id=owner_id,
        )
        store.update(
            task_id,
            timings_json=_encode_task_timings({
                "chat_mode_override": chat_mode,
                "user_selected_chat_mode": chat_mode,
            }),
        )
    except TaskQuotaExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    except PendingTaskLimitExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    _track_video_task(task_id, _run_task(
        task_id, model, prompt, ratio, duration, reference_images, client,
        preferred_account=preferred_account,
        reference_image_names=reference_image_names,
    ))
    return TaskResponse(
        id=task_id,
        status="queued",
        model=model,
        duration=duration,
        prompt=prompt,
        account=preferred_account,
        reference_image_names=reference_image_names,
        reference_image_mode=reference_image_mode,
    )


async def create_video_batch(
    req: VideoBatchRequest,
    authorization: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner", include_in_schema=False),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature", include_in_schema=False),
    x_admin_key: str | None = Header(default=None, include_in_schema=False),
    x_dola_admin_request: str | None = Header(default=None, alias="X-Dola-Admin-Request", include_in_schema=False),
):
    """Admit an entire prompt batch atomically and start its workers.

    This avoids one HTTP round-trip per prompt. The provider work remains
    bounded by BrowserPool, while SQLite receives one transaction for the
    batch so pending/API-key quotas cannot be over-admitted by a race.
    """
    _ensure_gateway_job_intake_open()
    client = _auth(authorization, x_dola_owner, x_dola_internal_signature)
    owner_id = client.get("owner_id")
    prompts = [_truncate_prompt(value) for value in req.prompts]
    if not prompts or any(not value for value in prompts):
        raise HTTPException(422, "prompts không được chứa dòng trống")

    preferred_accounts = None
    if req.accounts is not None:
        if str(x_dola_admin_request or "").strip() != "1":
            raise HTTPException(403, "Chỉ admin mới có thể chỉ định profile cho batch")
        _user_key_admin_auth(x_admin_key)
        if len(req.accounts) != len(prompts):
            raise HTTPException(422, "accounts phải có đúng một profile cho mỗi prompt")
        preferred_accounts = _resolve_profile_names(req.accounts)
        if len({name.casefold() for name in preferred_accounts}) != len(preferred_accounts):
            raise HTTPException(422, "Mỗi prompt trong batch phải dùng một profile khác nhau")

    model, _, ratio, duration = _validate_video_config(
        client, req.model, prompts[0], req.duration, req.size, req.ratio
    )
    chat_mode = req.chat_mode or "Fast"
    try:
        reference_images = await validate_reference_urls(req.reference_images)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    reference_image_names = _reference_image_names_for_urls(
        req.reference_images, req.reference_image_names, reference_images
    )
    reference_image_mode = _normalize_reference_image_mode(req.reference_image_mode, prompts[0])

    # Queue while profiles are busy; reject only a genuinely exhausted pool.
    if not render_pool.available and render_pool.all_accounts_limited:
        raise HTTPException(
            429,
            "Rate limited: All accounts reached Dola daily video limit, please try again tomorrow",
        )
    if not render_pool.available and render_pool.all_accounts_quota_blocked:
        raise HTTPException(
            429,
            "Insufficient credits: All accounts lack points, waiting for refresh",
        )
    if not render_pool.accounts:
        raise HTTPException(503, "no account in pool")

    batch_id = "batch_" + uuid.uuid4().hex[:16]
    task_rows = []
    for index, prompt in enumerate(prompts):
        preferred_account = preferred_accounts[index] if preferred_accounts else None
        task_rows.append({
            "id": "video_" + uuid.uuid4().hex,
            "model": model,
            "prompt": prompt,
            "ratio": ratio or "default",
            "duration": duration,
            "account": preferred_account,
            "reference_images": json.dumps(reference_images, ensure_ascii=False),
            "reference_image_names": json.dumps(reference_image_names, ensure_ascii=False),
            "reference_image_mode": reference_image_mode,
            "api_key_hash": client["api_key_hash"],
            "api_key_name": client["api_key_name"],
            "client_concurrency_limit": client["concurrency_limit"],
            "owner_id": owner_id,
        })
    _ensure_gateway_job_intake_open()
    try:
        store.create_many(
            task_rows,
            max_pending=config.MAX_PENDING_TASKS,
            daily_limit=client["daily_limit"],
            api_key_hash=client["api_key_hash"],
            owner_id=owner_id,
        )
    except TaskQuotaExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    except PendingTaskLimitExceeded as exc:
        raise HTTPException(429, str(exc)) from exc

    for row in task_rows:
        store.update(
            row["id"],
            timings_json=_encode_task_timings({
                "chat_mode_override": chat_mode,
                "user_selected_chat_mode": chat_mode,
            }),
        )
        _track_video_task(row["id"], _run_task(
            row["id"], row["model"], row["prompt"],
            None if row["ratio"] == "default" else row["ratio"],
            row["duration"], reference_images, client,
            preferred_account=row.get("account"),
            reference_image_names=reference_image_names,
        ))

    jobs = [TaskResponse(
        id=row["id"], status="queued", model=row["model"],
        duration=row["duration"], prompt=row["prompt"],
        account=row.get("account"),
        reference_image_names=reference_image_names,
        reference_image_mode=reference_image_mode,
    ).model_dump() for row in task_rows]
    return {
        "batch_id": batch_id,
        "status": "queued",
        "summary": {"total": len(jobs), "accepted": len(jobs), "failed": 0},
        "jobs": jobs,
    }


@app.get("/v1/videos/status", tags=["Video"])
async def get_video_statuses(
    ids: str = "",
    authorization: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner", include_in_schema=False),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature", include_in_schema=False),
):
    """Return many task states in one authorized request for queue monitors."""
    client = _auth(authorization, x_dola_owner, x_dola_internal_signature)
    owner_id = client.get("owner_id")
    task_ids = []
    seen = set()
    for raw_id in str(ids or "").split(","):
        task_id = raw_id.strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        task_ids.append(task_id)
    if not task_ids:
        raise HTTPException(422, "ids must contain at least one task id")
    if len(task_ids) > 100:
        raise HTTPException(422, "A maximum of 100 task ids can be queried at once")
    rows = []
    for task_id in task_ids:
        row = store.get_for_client(task_id, client["api_key_hash"], owner_id=owner_id)
        if row:
            rows.append(_task_status_response(row))
    return {"tasks": rows}


async def confirm_task_duration(task_id: str, x_admin_key: str | None = Header(default=None)):
    """Resume the same rejected conversation for one duration clarification."""
    _admin_auth(x_admin_key)
    row = store.get(task_id)
    if not row:
        raise HTTPException(404, "task not found")
    timings = _decode_task_timings(row.get("timings_json")) or {}
    if (
        row.get("status") != "failed"
        or not row.get("conversation_id")
        or not row.get("account")
        or row.get("duration") not in SUPPORTED_DURATIONS
        or not (
            row.get("failure_code") == DurationCapabilityMismatchError.failure_code
            or _is_duration_capability_error(row.get("error"))
            or timings.get("duration_confirmation_pending") is True
        )
    ):
        raise HTTPException(409, "Task không phải chat bị Dola yêu cầu xác nhận thời lượng")
    if render_pool.account_is_busy(row["account"]):
        raise HTTPException(409, "Profile đang được sử dụng; thử lại sau")
    timings["duration_confirmation_pending"] = True
    timings.pop("consecutive_unexpected_poll_errors", None)
    store.update(task_id, status="processing", error=None, failure_code=None,
                 finished_at=None, deadline_at=time.time() + config.VIDEO_MAX_WAIT_SEC,
                 timings_json=_encode_task_timings(timings))
    render_pool.reserve_for_poll(row["account"])
    _track_video_task(task_id, _resume_task(store.get(task_id)))
    return {"id": task_id, "status": "processing", "conversation_id": row["conversation_id"]}


async def retry_video(
    task_id: str,
    req: TaskRetryRequest | None = None,
    authorization: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner", include_in_schema=False),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature", include_in_schema=False),
    x_admin_key: str | None = Header(default=None, include_in_schema=False),
    x_dola_admin_request: str | None = Header(default=None, alias="X-Dola-Admin-Request", include_in_schema=False),
):
    """Retry a failed logical task while keeping its durable task id."""
    _ensure_gateway_job_intake_open()
    admin_request = str(x_dola_admin_request or "").strip() == "1"
    if admin_request:
        _admin_auth(x_admin_key)
        source = store.get(task_id)
        client = _task_client(source) if source else _anonymous_client()
        owner_id = None
    else:
        client = _auth(authorization, x_dola_owner, x_dola_internal_signature)
        owner_id = client.get("owner_id")
        source = store.get_for_client(task_id, client["api_key_hash"], owner_id=owner_id)
    if not source:
        raise HTTPException(404, "task not found")
    if source.get("status") != "failed":
        raise HTTPException(409, "Only failed tasks can be retried")
    if (source.get("account") and source.get("conversation_id")
            and not source.get("video_url")
            and source.get("failure_code") in (
                None, "POLL_FAILED", "RENDER_TIMEOUT", "AUTH_EXPIRED",
                "VIDEO_DOWNLOAD_FAILED",
            )):
        # Poll the accepted conversation before any new-generation validation,
        # quota checks, reference downloads, or destructive requeue operation.
        resumed = store.resume_failed_poll(
            task_id, source["account"], source["conversation_id"],
            max(float(source.get("deadline_at") or 0), time.time() + config.VIDEO_MAX_WAIT_SEC),
        )
        if not resumed:
            raise HTTPException(409, "Task đã đổi trạng thái; hãy tải lại")
        timings = _decode_task_timings(resumed.get("timings_json")) or {}
        timings["conversation_poll_max_wait_sec"] = config.VIDEO_MAX_WAIT_SEC
        store.update(task_id, timings_json=_encode_task_timings(timings))
        resumed["timings_json"] = _encode_task_timings(timings)
        render_pool.reserve_for_poll(resumed["account"])
        _track_video_task(task_id, _resume_task(resumed))
        return _task_response(resumed)
    # This is an explicit user retry, not an automatic rejection loop.
    # PROVIDER_REJECTED also includes duration responses and generic errors;
    # it does not establish that a portrait policy was involved.

    model = str(source.get("model") or "seedance-2.5")
    duration = int(source.get("duration") or 10)
    model_key = model.lower().replace("-", "_")
    if duration not in SUPPORTED_DURATIONS:
        raise HTTPException(422, "Currently supports durations of 5s, 10s, and 15s")
    if model_key not in ENABLED_MODEL_KEYS:
        raise HTTPException(422, "Chỉ hỗ trợ Seedance 2.0 hoặc Seedance 2.5")
    if duration not in client["allowed_durations"]:
        raise HTTPException(422, f"Current API Key is not allowed to generate {duration}s videos")

    requested_reference_images = (
        list(req.reference_images)
        if req is not None and req.reference_images is not None
        else _task_reference_images(source.get("reference_images"))
    )
    requested_reference_names = (
        list(req.reference_image_names)
        if req is not None and req.reference_image_names is not None
        else _task_reference_image_names(source.get("reference_image_names"))
    )
    use_cached_reference_snapshot = bool(
        req is not None and req.use_cached_reference_snapshot
    )
    if use_cached_reference_snapshot:
        if (req.reference_images is not None or req.reference_image_names is not None):
            raise HTTPException(
                422,
                "Snapshot retry must use the original task reference manifest",
            )
        requested_reference_images = _task_reference_images(source.get("reference_images"))
        requested_reference_names = _task_reference_image_names(
            source.get("reference_image_names")
        )
        if not requested_reference_images:
            raise HTTPException(409, "Task không còn manifest ảnh tham chiếu để khôi phục")
        reference_images = requested_reference_images
        reference_image_names = _reference_image_names_for_urls(
            requested_reference_images,
            requested_reference_names,
            reference_images,
        )
        reference_manifest = (tuple(reference_images), tuple(reference_image_names))
        if not _load_task_reference_cache(task_id, reference_manifest):
            raise HTTPException(
                410,
                "Gateway không còn snapshot ảnh tham chiếu của task này. "
                "Khôi phục ảnh trong thư viện MaiVideo hoặc chọn ảnh thay thế rồi retry.",
            )
    else:
        try:
            reference_images = await validate_reference_urls(requested_reference_images)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        reference_image_names = _reference_image_names_for_urls(
            requested_reference_images,
            requested_reference_names,
            reference_images,
        )
    if not render_pool.available and render_pool.all_accounts_limited:
        raise HTTPException(429, "Rate limited: All accounts reached Dola daily video limit, please try again tomorrow")
    if not render_pool.available and render_pool.all_accounts_quota_blocked:
        raise HTTPException(429, "Insufficient credits: All accounts lack points, waiting for refresh")
    if not render_pool.accounts:
        raise HTTPException(503, "no account in pool")

    retry_source_prompt = _truncate_prompt(source.get("prompt") or "")
    if not retry_source_prompt:
        raise HTTPException(422, "prompt must not be empty")

    preferred_account = None
    retry_exclusions = []
    source_timings = _decode_task_timings(source.get("timings_json")) or {}
    for key in (
        "content_policy_tried_accounts",
        "provider_busy_tried_accounts",
        "daily_limit_tried_accounts",
        "rate_limit_tried_accounts",
        "cannot_answer_tried_accounts",
        "manual_retry_excluded_accounts",
    ):
        values = source_timings.get(key)
        if isinstance(values, (list, tuple, set)):
            retry_exclusions.extend(
                str(name).strip() for name in values if str(name).strip()
            )
    requested_exclusions = req.excluded_accounts if req else None
    if requested_exclusions:
        if not admin_request:
            raise HTTPException(403, "Chỉ admin mới có thể loại trừ profile khi retry")
        accounts_by_alias = {}
        for item in render_pool.list_accounts():
            name = str(item.get("name") or "").strip()
            if name:
                accounts_by_alias[name.casefold()] = name
            email = str(item.get("email") or "").strip()
            if email:
                accounts_by_alias[email.casefold()] = name
        for value in requested_exclusions:
            alias = str(value or "").strip().casefold()
            canonical = accounts_by_alias.get(alias)
            if not canonical:
                raise HTTPException(404, f"Không tìm thấy profile cần loại trừ: {value}")
            retry_exclusions.append(canonical)
    retry_exclusions = list(dict.fromkeys(retry_exclusions))
    retry_timings = (
        {"manual_retry_excluded_accounts": retry_exclusions}
        if retry_exclusions else {}
    )
    source_chat_mode = str(source_timings.get("chat_mode_override") or "").strip().title()
    if source_chat_mode in {"Fast", "Pro"}:
        retry_timings["chat_mode_override"] = source_chat_mode

    requested_account = str((req.account if req else "") or "").strip().casefold()
    if requested_account:
        if not admin_request:
            raise HTTPException(403, "Chỉ admin mới có thể chỉ định profile retry")
        account_matches = [
            item
            for item in render_pool.list_accounts()
            if requested_account in {
                str(item.get("name") or "").strip().casefold(),
                str(item.get("email") or "").strip().casefold(),
            }
        ]
        if not account_matches:
            raise HTTPException(404, f"Không tìm thấy profile: {req.account}")
        preferred_account = account_matches[0]["name"]
        retry_exclusions = [
            name for name in retry_exclusions
            if name.casefold() != str(preferred_account).strip().casefold()
        ]

    ratio = source.get("ratio") or "default"
    retry_ratio = "16:9" if ratio == "default" else ratio
    # Historical tasks may already contain the generated Pro envelope. Build
    # one canonical envelope before persisting the retry so the queue row,
    # retry response, and next browser submission all use the same prompt.
    retry_clean_prompt = strip_generated_video_envelope(retry_source_prompt) or retry_source_prompt
    retry_prompt = video_prompt(
        retry_clean_prompt,
        config.MAX_PROMPT_CHARS,
    )
    reference_image_mode = _normalize_reference_image_mode(
        req.reference_image_mode if req is not None and req.reference_image_mode is not None
        else source.get("reference_image_mode"),
        retry_source_prompt,
    )
    try:
        retried = store.requeue_failed(
            task_id,
            client["api_key_hash"],
            daily_limit=client["daily_limit"],
            max_pending=config.MAX_PENDING_TASKS,
            owner_id=owner_id,
        )
        if not retried:
            raise HTTPException(404, "task not found")
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except TaskQuotaExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    except PendingTaskLimitExceeded as exc:
        raise HTTPException(429, str(exc)) from exc

    # Older failed tasks may predate the automatic single-video instruction.
    # Persist the normalized prompt so the task/API response and the browser
    # payload remain identical on retry.
    store.update(
        task_id,
        prompt=retry_prompt,
        reference_images=json.dumps(reference_images, ensure_ascii=False),
        reference_image_names=json.dumps(reference_image_names, ensure_ascii=False),
        reference_image_mode=reference_image_mode,
        timings_json=_encode_task_timings(retry_timings),
    )

    # The failed provider conversation is never reused. Requeueing only
    # resets this logical task row; the worker below starts a new conversation.
    _track_video_task(task_id, _run_task(
        task_id,
        model,
        retry_prompt,
        None if ratio == "default" else ratio,
        duration,
        reference_images,
        client,
        preferred_account=preferred_account,
        reference_image_names=reference_image_names,
        excluded_accounts=retry_exclusions,
    ))
    retry_count = max(0, int(retried.get("retry_count") or 0))
    return TaskResponse(
        id=task_id,
        status="queued",
        model=model,
        duration=duration,
        prompt=retry_prompt,
        reference_image_names=reference_image_names,
        reference_image_mode=reference_image_mode,
        retry_of=retried.get("retry_of"),
        retry_count=retry_count,
    )


@app.get("/v1/videos/{task_id}", response_model=TaskResponse, tags=["Video"])
async def get_video(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner", include_in_schema=False),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature", include_in_schema=False),
):
    client = _auth(authorization, x_dola_owner, x_dola_internal_signature)
    owner_id = client.get("owner_id")
    row = store.get_for_client(task_id, client["api_key_hash"], owner_id=owner_id)
    if not row:
        raise HTTPException(404, "task not found")
    return _task_response(row)


@app.get("/health/live", tags=["System"])
async def health_live():
    """Cheap liveness probe that never scans accounts or task state."""
    return {"ok": True}


@app.get("/health/ready")
async def health_ready():
    """Launcher probe kept independent from the heavy admin health payload."""
    def ready_snapshot():
        counts = _pending_task_counts()
        counts["account_count"] = len(pool.list_account_names())
        return counts

    now = time.monotonic()
    cached_counts = _HEALTH_READY_CACHE.get("counts")
    cached_at = float(_HEALTH_READY_CACHE.get("at") or 0.0)
    if cached_counts is not None and (now - cached_at) < _HEALTH_READY_CACHE_TTL_SEC:
        pending_counts = dict(cached_counts)
    else:
        try:
            pending_counts = await asyncio.wait_for(
                _run_fast(ready_snapshot),
                timeout=4.0,
            )
            _HEALTH_READY_CACHE["counts"] = dict(pending_counts)
            _HEALTH_READY_CACHE["at"] = time.monotonic()
        except asyncio.TimeoutError as exc:
            if (
                cached_counts is not None
                and (time.monotonic() - cached_at) < _HEALTH_READY_STALE_MAX_SEC
            ):
                pending_counts = dict(cached_counts)
            else:
                raise HTTPException(503, "task store đang bận") from exc
    return {
        "ok": True,
        "render_backend": config.RENDER_BACKEND,
        "studio_url": config.STUDIO_URL,
        "drain_supported": True,
        "draining": GATEWAY_DRAINING,
        **pending_counts,
        "max_pending_tasks": config.MAX_PENDING_TASKS,
    }


def _pending_task_counts() -> dict[str, int]:
    pending_muse_tasks = muse_batch_store.pending_task_count()
    pending_flow_tasks = flow_batch_store.pending_task_count()
    return {
        "pending_tasks": store.pending_task_count() + pending_muse_tasks + pending_flow_tasks,
        "pending_muse_tasks": pending_muse_tasks,
        "pending_flow_tasks": pending_flow_tasks,
    }


def _health_details():
    snapshot = render_pool.health_snapshot()
    return {
        "ok": True,
        "render_backend": config.RENDER_BACKEND,
        "studio_url": config.STUDIO_URL,
        "accounts": snapshot["accounts"],
        "available": snapshot["available"],
        **_pending_task_counts(),
        "max_pending_tasks": config.MAX_PENDING_TASKS,
    }


@app.get("/health")
async def health():
    # The dashboard health payload includes synchronous filesystem/SQLite
    # work for every profile. Keep it off the Uvicorn event loop so a status
    # refresh cannot block batch admission or task polling.
    return await _run_fast(_health_details)


# ===== Admin Dashboard API =====


class AdminLogin(BaseModel):
    key: str


class AccountPatch(BaseModel):
    scheduling: bool | None = None
    muse_enabled: bool | None = None
    flow_enabled: bool | None = None
    flow_image_enabled: bool | None = None
    flow_video_enabled: bool | None = None
    muse_video_enabled: bool | None = None
    note: str | None = None
    email: str | None = None
    proxy_id: str | None = None


class AccountMuseBulk(BaseModel):
    names: list[str] = Field(..., min_length=1, max_length=MAX_TEST_ITEMS)
    enabled: bool


class ProxyBulkImport(BaseModel):
    text: str = ""
    protocol: str = "HTTP"
    mode: str = "rotating"
    name_prefix: str = "Proxy"


class ProxyCreateUpdate(BaseModel):
    name: str = "Proxy"
    protocol: str = "HTTP"
    mode: str = "rotating"
    host: str
    port: int
    username: str = ""
    password: str | None = None


class ProxyRename(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


class ProxyBulkAction(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=MAX_TEST_ITEMS)
    all: bool = False


class ProxyFBCreate(BaseModel):
    name: str = "ProxyFB rotating"
    api_key: str
    location_id: str = ""
    force_change: bool = False


class ProxyFBBulkImport(BaseModel):
    text: str = ""
    location_id: str = ""
    name_prefix: str = "ProxyFB"


class AccountBulkProxy(BaseModel):
    names: list[str] = Field(default_factory=list, min_length=1, max_length=100)
    proxy_id: str | None = None


class AccountProxyDistribution(BaseModel):
    """Evenly assign enabled proxies to selected or all local profiles."""

    names: list[str] = Field(default_factory=list)
    proxy_ids: list[str] = Field(default_factory=list)
    active_only: bool = False
    unauthenticated_only: bool = False
    exclude_flow_muse: bool = False
    muse_only: bool = False
    flow_only: bool = False


class AccountAdd(BaseModel):
    name: str | None = None
    email: str
    password: str
    totp: str = ""


class AccountManualProfile(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=255)
    purpose: Literal["muse", "flow"] = "muse"


class AccountRelogin(BaseModel):
    email: str | None = None
    password: str | None = None
    totp: str = ""


class AccountBulkDelete(BaseModel):
    names: list[str] = Field(default_factory=list, min_length=1, max_length=100)


class AccountBulkRelogin(BaseModel):
    names: list[str] = Field(default_factory=list, min_length=1, max_length=50)
    mode: str = "saved-credentials"


class AccountBulkLoginItem(BaseModel):
    email: str
    password: str
    totp: str = ""


class AccountBulkLogin(BaseModel):
    accounts: list[AccountBulkLoginItem] = Field(default_factory=list, min_length=1, max_length=50)


class TaskBulkDelete(BaseModel):
    ids: list[str] = Field(default_factory=list, min_length=1, max_length=500)


class KeyCreate(BaseModel):
    name: str = ""
    daily_limit: int = Field(0, ge=0, le=1_000_000)
    concurrency_limit: int = Field(0, ge=0, le=1_000)
    allowed_durations: list[int] = Field(default_factory=lambda: list(SUPPORTED_DURATIONS))
    expires_at: float | None = Field(None, ge=0)


class KeyPatch(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    daily_limit: int | None = Field(None, ge=0, le=1_000_000)
    concurrency_limit: int | None = Field(None, ge=0, le=1_000)
    allowed_durations: list[int] | None = None
    expires_at: float | None = Field(None, ge=0)


class UserApiKeyCreate(BaseModel):
    name: str = Field("Muse & Flow API", min_length=1, max_length=64)


@app.get("/api/tasks")
async def client_tasks(
    limit: int = 100,
    offset: int = 0,
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
):
    """Return only tasks owned by the authenticated MaiVideo user."""
    owner_id = _normalize_owner_id(x_dola_owner, required=True)
    page_limit = min(max(limit, 1), 500)
    page_offset = max(offset, 0)
    tasks = [
        {**row, "chat_url": _dola_chat_url(row.get("conversation_id"))}
        for row in store.recent_queue_tasks(page_limit, owner_id=owner_id, offset=page_offset)
    ]
    total = store.count_tasks(owner_id=owner_id)
    return {
        "tasks": tasks,
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
        "has_more": page_offset + len(tasks) < total,
    }


@app.post("/api/admin/login")
async def admin_login(body: AdminLogin):
    if not config.ADMIN_KEY:
        return {"ok": True, "auth_required": False}
    if body.key == config.ADMIN_KEY:
        return {"ok": True, "auth_required": True}
    raise HTTPException(401, "wrong admin key")


def _open_profiles_snapshot() -> dict[str, dict]:
    return {
        name: {
            "opened_at": session["opened_at"],
            "extension_loaded": session["extension_loaded"],
        }
        for name, session in OPEN_PROFILE_SESSIONS.items()
        if not session.get("cleaned")
    }


@app.get("/api/admin/accounts")
async def admin_accounts(
    include_jobs: bool = False,
    x_admin_key: str | None = Header(default=None),
):
    _admin_auth(x_admin_key)

    def account_snapshot():
        accounts = pool.list_accounts()
        saved_creds = credential_store.saved_names()
        for account in accounts:
            account["credentials_saved"] = account["name"] in saved_creds
        return {"accounts": accounts}

    # list_accounts reads profile identity files and SQLite metadata for every
    # Chromium profile. Keep this dashboard endpoint off Uvicorn's event loop
    # so account refreshes cannot stall Muse workers, health checks, or polls.
    payload = await _run_fast(account_snapshot)
    if include_jobs:
        payload["jobs"] = JOBS
        payload["open_profiles"] = _open_profiles_snapshot()
    return payload


@app.post("/api/admin/accounts/manual", status_code=201)
async def admin_account_create_manual_profile(
    body: AccountManualProfile,
    x_admin_key: str | None = Header(default=None),
):
    """Create an empty persistent profile for the user to log in manually."""
    _admin_auth(x_admin_key)
    identifier = str(body.identifier or "").strip()
    email = ""
    if "@" in identifier:
        if not re.match(r"^\S+@\S+\.\S+$", identifier):
            raise HTTPException(422, "Email không hợp lệ.")
        email = identifier
        name = _generated_profile_name(email)
        accounts_list = await _run_fast(pool.list_accounts)
        duplicate = next(
            (
                account for account in accounts_list
                if str(account.get("email") or "").strip().lower() == email.lower()
            ),
            None,
        )
        if duplicate:
            raise HTTPException(409, "Email này đã có profile trong Gateway.")
    else:
        name = identifier

    if not NAME_RE.fullmatch(name):
        raise HTTPException(
            422,
            "Tên profile chỉ được dùng chữ cái không dấu, số, dấu gạch ngang hoặc gạch dưới (tối đa 32 ký tự).",
        )
    try:
        await _run_fast(
            pool.create_manual_profile,
            name,
            email,
            dola_enabled=False,
            muse_enabled=body.purpose == "muse",
            flow_enabled=body.purpose == "flow",
        )
    except FileExistsError as exc:
        raise HTTPException(409, "Profile này đã tồn tại.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, f"Không tạo được profile thủ công: {str(exc)[:220]}") from exc
    return {
        "ok": True,
        "name": name,
        "email": email,
        "login_mode": "manual",
        "purpose": body.purpose,
        "message": "Profile trống đã tạo; người dùng có thể tự đăng nhập trong Chromium.",
    }


@app.get("/api/admin/proxies")
async def admin_proxies(x_admin_key: str | None = Header(default=None)):
    """Return managed proxy metadata without exposing credentials."""
    _admin_auth(x_admin_key)
    proxies, summary = await _run_fast(pool.proxy_manager.list_public_with_summary)
    return {"proxies": proxies, "summary": summary}


@app.post("/api/admin/proxies/bulk")
async def admin_proxies_bulk(body: ProxyBulkImport,
                             x_admin_key: str | None = Header(default=None)):
    """Import/update up to 1000 proxy endpoints in one request."""
    _admin_auth(x_admin_key)
    try:
        result = pool.proxy_manager.bulk_upsert(
            body.text,
            protocol=body.protocol,
            mode=body.mode,
            name_prefix=body.name_prefix,
        )
    except ProxyValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, **result}


@app.post("/api/admin/proxies/proxyfb")
async def admin_proxyfb_create(body: ProxyFBCreate,
                                x_admin_key: str | None = Header(default=None)):
    """Create one managed proxy from a ProxyFB API key and location."""
    _admin_auth(x_admin_key)
    try:
        action, proxy = await _run_slow_io(
            pool.proxy_manager.create_proxyfb,
            name=body.name,
            api_key=body.api_key,
            location_id=body.location_id,
            force_change=body.force_change,
        )
    except (ProxyFBError, ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "action": action, "proxy": proxy}


@app.post("/api/admin/proxies/proxyfb/bulk")
async def admin_proxies_proxyfb_bulk(body: ProxyFBBulkImport,
                                     x_admin_key: str | None = Header(default=None)):
    """Create/update up to the safe ProxyFB key batch limit sequentially."""
    _admin_auth(x_admin_key)
    try:
        result = await pool.proxy_manager.bulk_create_proxyfb(
            body.text,
            default_location=body.location_id,
            name_prefix=body.name_prefix,
        )
    except (ProxyFBError, ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "max_lines": MAX_PROXYFB_LINES, **result}


@app.post("/api/admin/proxies")
async def admin_proxy_create(body: ProxyCreateUpdate,
                             x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    try:
        proxy = pool.proxy_manager.create_or_update(
            body.model_dump(exclude={"password"}),
            password=body.password,
        )
    except (ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "proxy": proxy}


@app.post("/api/admin/proxies/bulk-test")
async def admin_proxies_bulk_test(body: ProxyBulkAction,
                                  x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    try:
        result = await pool.proxy_manager.test_many(body.ids, all_enabled=body.all)
    except ProxyValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return result


@app.post("/api/admin/proxies/bulk-rotate")
async def admin_proxies_bulk_rotate(body: ProxyBulkAction,
                                    x_admin_key: str | None = Header(default=None)):
    """Request new IPs for selected or all enabled ProxyFB API profiles."""
    _admin_auth(x_admin_key)
    try:
        result = await _run_slow_io(
            pool.proxy_manager.rotate_proxyfb_many,
            body.ids,
            all_enabled=body.all,
        )
    except ProxyValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, **result}


@app.post("/api/admin/proxies/bulk-delete")
async def admin_proxies_bulk_delete(body: ProxyBulkAction,
                                    x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    ids = body.ids
    if body.all:
        ids = [item["id"] for item in pool.proxy_manager.list_public()]
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một proxy để xóa.")
    return {"ok": True, "deleted": pool.proxy_manager.delete_many(ids)}


@app.post("/api/admin/proxies/{proxy_id}/test")
async def admin_proxy_test(proxy_id: str,
                           x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    try:
        return (await pool.proxy_manager.test_many([proxy_id]))
    except ProxyValidationError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/admin/proxies/{proxy_id}/rotate")
async def admin_proxy_rotate(proxy_id: str,
                             x_admin_key: str | None = Header(default=None)):
    """Ask ProxyFB for a new IP for one API-backed profile."""
    _admin_auth(x_admin_key)
    try:
        proxy = await _run_slow_io(pool.proxy_manager.rotate_proxyfb, proxy_id)
    except (ProxyFBError, ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "proxy": proxy}


@app.patch("/api/admin/proxies/{proxy_id}/name")
async def admin_proxy_rename(proxy_id: str, body: ProxyRename,
                             x_admin_key: str | None = Header(default=None)):
    """Rename a managed proxy while preserving its endpoint and credentials."""
    _admin_auth(x_admin_key)
    try:
        proxy = pool.proxy_manager.rename(proxy_id, body.name)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ProxyValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "proxy": proxy}


@app.patch("/api/admin/proxies/{proxy_id}")
async def admin_proxy_update(proxy_id: str, body: ProxyCreateUpdate,
                             x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not any(item["id"] == proxy_id for item in pool.proxy_manager.list_public()):
        raise HTTPException(404, "Không tìm thấy proxy profile.")
    try:
        proxy = pool.proxy_manager.create_or_update(
            body.model_dump(exclude={"password"}),
            password=body.password,
            proxy_id=proxy_id,
        )
    except (ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "proxy": proxy}


@app.delete("/api/admin/proxies/{proxy_id}")
async def admin_proxy_delete(proxy_id: str,
                             x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not pool.proxy_manager.delete(proxy_id):
        raise HTTPException(404, "Không tìm thấy proxy profile.")
    return {"ok": True}


@app.post("/api/admin/accounts/bulk-proxy")
async def admin_accounts_bulk_proxy(body: AccountBulkProxy,
                                     x_admin_key: str | None = Header(default=None)):
    """Assign one proxy (or clear it) for several selected local profiles."""
    _admin_auth(x_admin_key)
    names = list(dict.fromkeys(str(name).strip() for name in body.names if str(name).strip()))
    if not names:
        raise HTTPException(422, "Hãy chọn ít nhất một profile.")

    def apply_bulk_proxy():
        existing = set(pool.list_account_names())
        results = []
        for name in names:
            if name not in existing:
                results.append({"name": name, "ok": False, "error": "Không tìm thấy profile."})
                continue
            try:
                results.append({"name": name, "ok": True, **pool.set_proxy(name, body.proxy_id)})
            except (KeyError, ValueError) as exc:
                results.append({"name": name, "ok": False, "error": str(exc)})
        return results

    results = await _run_fast(apply_bulk_proxy)
    return {
        "ok": any(item["ok"] for item in results),
        "results": results,
        "updated": sum(1 for item in results if item["ok"]),
        "failed": sum(1 for item in results if not item["ok"]),
    }


@app.post("/api/admin/accounts/distribute-proxy")
async def admin_accounts_distribute_proxy(body: AccountProxyDistribution,
                                             x_admin_key: str | None = Header(default=None)):
    """Assign enabled proxies round-robin across selected or all local profiles.

    With ``active_only``, only logged-in profiles currently eligible for
    dispatch are included. With ``unauthenticated_only``, only profiles
    without a confirmed Dola login are included. With ``exclude_flow_muse``,
    profiles enabled for either provider are omitted. Filtering is done against a
    fresh Gateway snapshot so stale UI account state cannot select another
    group of profiles.
    """
    _admin_auth(x_admin_key)
    if (body.muse_only or body.flow_only) and sum((
        body.muse_only, body.flow_only, body.active_only, body.unauthenticated_only, body.exclude_flow_muse,
    )) > 1:
        raise HTTPException(422, "Chỉ chọn một nhóm profile để chia proxy.")
    if body.active_only and body.unauthenticated_only:
        raise HTTPException(422, "Chỉ chọn một nhóm profile để chia proxy.")
    accounts = [
        item for item in await _run_fast(pool.list_accounts)
        if str(item.get("name") or "").strip()
    ]
    all_names = [str(item["name"]) for item in accounts]
    names = list(dict.fromkeys(
        str(name).strip() for name in body.names if str(name).strip()
    )) or all_names
    known_names = set(all_names)
    missing_names = [name for name in names if name not in known_names]
    if missing_names:
        raise HTTPException(
            422,
            "Không tìm thấy profile: " + ", ".join(missing_names[:5])
            + ("..." if len(missing_names) > 5 else ""),
        )

    requested_count = len(names)
    if body.muse_only or body.flow_only:
        provider = "Muse" if body.muse_only else "Flow"
        eligible = {
            item["name"] for item in accounts
            if (item.get("muse_enabled") if body.muse_only else item.get("flow_enabled")) is True
            and not item.get("busy") and item["name"] not in OPEN_PROFILE_SESSIONS
            and not _login_job_is_active(item["name"])
        }
        names = [name for name in names if name in eligible]
        if not names:
            raise HTTPException(422, f"Không có profile {provider} đang rảnh để chia proxy.")
    if body.active_only:
        active_names = {
            str(item["name"])
            for item in accounts
            if item.get("login_ok") == 1
            and item.get("cooldown_reason") != "risk_control"
            and item.get("dispatch_eligible") is True
            and item.get("busy") is not True
            and not _login_job_is_active(str(item["name"]))
        }
        names = [name for name in names if name in active_names]
        if not names:
            raise HTTPException(
                422,
                "Không có profile đang hoạt động, đủ điều kiện nhận job để chia proxy.",
            )
    elif body.unauthenticated_only:
        unauthenticated_names = {
            str(item["name"])
            for item in accounts
            if item.get("login_ok") != 1
            and item.get("busy") is not True
            and not _login_job_is_active(str(item["name"]))
        }
        names = [name for name in names if name in unauthenticated_names]
        if not names:
            raise HTTPException(
                422,
                "Không có profile chưa đăng nhập và đang rảnh để chia proxy.",
            )
    if body.exclude_flow_muse:
        no_flow_muse_names = {
            str(item["name"])
            for item in accounts
            if item.get("flow_enabled") is not True
            and item.get("muse_enabled") is not True
        }
        names = [name for name in names if name in no_flow_muse_names]
        if not names:
            raise HTTPException(422, "Không có profile nào đang tắt cả Flow và Muse để chia proxy.")
    try:
        result = await _run_fast(pool.proxy_manager.assign_evenly, names, body.proxy_ids)
        result.update({
            "requested_accounts": requested_count,
            "skipped_profiles": requested_count - len(names),
            "skipped_inactive": requested_count - len(names),
            "skipped_unauthenticated": requested_count - len(names),
            "active_only": body.active_only,
            "unauthenticated_only": body.unauthenticated_only,
            "exclude_flow_muse": body.exclude_flow_muse,
            "muse_only": body.muse_only,
            "flow_only": body.flow_only,
        })
        return result
    except (KeyError, ProxyValidationError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/admin/accounts/bulk-delete")
async def admin_accounts_bulk_delete(body: AccountBulkDelete,
                                     x_admin_key: str | None = Header(default=None)):
    """Delete several profiles while leaving busy login/render sessions intact."""
    _admin_auth(x_admin_key)

    names = []
    seen = set()
    for raw_name in body.names:
        name = str(raw_name).strip()
        if name and name not in seen:
            names.append(name)
            seen.add(name)
    if not names:
        raise HTTPException(422, "Hãy chọn ít nhất một tài khoản")

    existing_accounts = {account["name"]: account for account in await _run_fast(pool.list_accounts)}
    existing = set(existing_accounts)
    deleted = []
    failed = []
    for name in names:
        if not NAME_RE.match(name):
            failed.append({"name": name, "error": "invalid account name"})
            continue
        if name not in existing:
            failed.append({"name": name, "error": "account not found"})
            continue
        add_job = JOBS.get(name, {})
        if add_job.get("status") in {"queued", "running"}:
            failed.append({"name": name, "email": existing_accounts[name].get("email", ""), "error": "account login is queued or running"})
            continue
        if name in OPEN_PROFILE_SESSIONS:
            failed.append({"name": name, "email": existing_accounts[name].get("email", ""), "error": "profile Chromium đang mở; hãy đóng profile trước"})
            continue
        try:
            # Remove the encrypted credential before deleting the profile so
            # a failed profile removal can never leave a reusable secret
            # behind for an account that is no longer visible.
            await _run_slow_io(credential_store.delete, name)
            await _run_slow_io(pool.delete_account, name)
            JOBS.pop(name, None)
            deleted.append(name)
        except CredentialStoreError:
            failed.append({"name": name, "email": existing_accounts[name].get("email", ""), "error": "Không thể xoá thông tin đăng nhập đã mã hoá"})
        except RuntimeError as exc:
            failed.append({"name": name, "email": existing_accounts[name].get("email", ""), "error": str(exc)})

    return {
        "ok": True,
        "deleted": deleted,
        "failed": failed,
        "summary": {"requested": len(names), "deleted": len(deleted), "failed": len(failed)},
    }


async def admin_accounts_bulk_login(body: AccountBulkLogin,
                                    x_admin_key: str | None = Header(default=None)):
    """Adds/relogs profiles and saves their credentials in the encrypted vault.

    Existing profiles are authenticated in a temporary staging profile and are
    replaced only after OAuth succeeds. Passwords and TOTP values are never
    returned to the dashboard; they are encrypted at rest for later relogin.
    """
    _admin_auth(x_admin_key)

    existing_accounts = {account["name"]: account for account in await _run_fast(pool.list_accounts)}
    existing_by_email = {
        account["email"].strip().lower(): account
        for account in existing_accounts.values()
        if account.get("email", "").strip()
    }
    results = []
    seen_emails = set()
    pending_entries = []

    for item in body.accounts:
        email = item.email.strip()
        identity = email.lower()
        password = item.password
        totp_secret = item.totp.strip()
        error = ""
        if identity in seen_emails:
            error = "Tài khoản bị lặp trong danh sách"
        else:
            seen_emails.add(identity)
        if not error and not re.match(r"^\S+@\S+\.\S+$", email):
            error = "invalid Google email"
        elif not error and not password:
            error = "Google password is required"

        current = existing_by_email.get(identity)
        if current is None and email:
            current = existing_accounts.get(_generated_profile_name(email))
        name = current["name"] if current else (_generated_profile_name(email) if email else "")
        credentials_only = False

        if not error and current is not None:
            await _cancel_profile_sync_for_login(name)
            current_job = JOBS.get(name, {})
            if current_job.get("status") in {"queued", "running"}:
                error = "account login is queued or running"
            elif name in OPEN_PROFILE_SESSIONS:
                error = "profile Chromium đang mở; hãy đóng profile trước"
            elif current.get("login_ok") == 1:
                # An already healthy profile does not need a second OAuth
                # window just to remember its credentials. Save-only keeps
                # the current session untouched and enables future relogin.
                credentials_only = True
            elif current.get("busy"):
                error = "account is generating video, please relogin later"
        elif not error:
            current_job = JOBS.get(name, {})
            if current_job.get("status") in {"queued", "running"}:
                error = "account login is queued or running"

        if error:
            results.append({"name": name, "email": email, "status": "failed", "error": error})
            continue

        pending_entries.append({
            "name": name,
            "email": email,
            "password": password,
            "totp": totp_secret,
            "current": current,
            "credentials_only": credentials_only,
        })

    bulk_saved = False
    if pending_entries:
        try:
            await _run_slow_io(
                credential_store.save_many,
                [(e["name"], e["email"], e["password"], e["totp"]) for e in pending_entries],
            )
            bulk_saved = True
        except Exception:
            bulk_saved = False

    for entry in pending_entries:
        name = entry["name"]
        email = entry["email"]
        password = entry["password"]
        totp_secret = entry["totp"]
        current = entry["current"]
        credentials_only = entry["credentials_only"]
        staged_profile_dir = None
        try:
            if not bulk_saved:
                await _run_slow_io(credential_store.save, name, email, password, totp_secret)
            if credentials_only:
                results.append({
                    "name": name,
                    "email": email,
                    "status": "accepted",
                    "job": "saved",
                    "mode": "credentials-only",
                    "credentials_saved": True,
                })
                continue
            if current is not None:
                # Keep the existing session recoverable until the new OAuth
                # flow completes successfully.
                def prepare_relogin_stage(profile_name=name):
                    pool.accounts_dir.mkdir(parents=True, exist_ok=True)
                    stage = Path(tempfile.mkdtemp(
                        prefix=f".relogin-{profile_name}-", dir=pool.accounts_dir
                    ))
                    pool.set_scheduling(profile_name, False)
                    return stage

                staged_profile_dir = await _run_fast(prepare_relogin_stage)

            job_kind = "relogin" if current is not None else "add"
            login_job = _new_login_job(job_kind)
            JOBS[name] = login_job
            _start_login_job(name, _run_add_job(
                name,
                email,
                password,
                totp_secret,
                staged_profile_dir=staged_profile_dir,
            ), job_id=login_job["id"])
            print(
                f"[admin] Login queued name={name} email={email} kind={job_kind}",
                flush=True,
            )
            results.append({
                "name": name,
                "email": email,
                "status": "accepted",
                "job": "queued",
                "mode": "relogin" if current is not None else "add",
            })
        except Exception as exc:
            if staged_profile_dir is not None and staged_profile_dir.exists():
                await _run_slow_io(shutil.rmtree, staged_profile_dir, True)
            results.append({
                "name": name,
                "email": email,
                "status": "failed",
                "error": str(exc)[:300],
            })

    accepted = sum(1 for result in results if result["status"] == "accepted")
    return {
        "ok": True,
        "summary": {
            "total": len(body.accounts),
            "accepted": accepted,
            "failed": len(body.accounts) - accepted,
        },
        "results": results,
        "login_concurrency": config.LOGIN_CONCURRENCY,
        "login_interval_sec": config.LOGIN_INTERVAL_SEC,
    }


async def admin_accounts_bulk_relogin(body: AccountBulkRelogin,
                                      x_admin_key: str | None = Header(default=None)):
    """Queues relogin jobs for selected inactive profiles.

    Prefer the encrypted credentials saved when the profile was added. Legacy
    profiles without saved credentials keep the previous session-based flow so
    they remain usable without forcing a destructive migration. The explicit
    ``gmail-session`` mode always uses the existing persistent profile and its
    already signed-in Google session.
    """
    _admin_auth(x_admin_key)

    relogin_mode = str(body.mode or "saved-credentials").strip().lower()
    if relogin_mode not in {"saved-credentials", "gmail-session"}:
        raise HTTPException(422, "mode phải là saved-credentials hoặc gmail-session")

    existing_accounts = {account["name"]: account for account in await _run_fast(pool.list_accounts)}
    results = []
    seen_names = set()
    names = []
    for raw_name in body.names:
        name = str(raw_name).strip()
        if name not in seen_names:
            seen_names.add(name)
            names.append(name)

    credentials_by_name = {}
    if relogin_mode == "saved-credentials":
        def load_credentials():
            loaded = {}
            for profile_name in names:
                if profile_name not in existing_accounts:
                    loaded[profile_name] = (None, None)
                    continue
                try:
                    loaded[profile_name] = (credential_store.get(profile_name), None)
                except CredentialStoreError as exc:
                    loaded[profile_name] = (None, exc)
            return loaded

        credentials_by_name = await _run_fast(load_credentials)

    for name in names:
        current = existing_accounts.get(name)
        credentials = None
        if relogin_mode == "saved-credentials":
            credentials, cred_error = credentials_by_name.get(name, (None, None))
            if cred_error is not None:
                results.append({
                    "name": name,
                    "email": (current or {}).get("email", ""),
                    "status": "failed",
                    "error": "Không thể đọc thông tin đăng nhập đã mã hoá",
                })
                continue

        has_saved_credentials = credentials is not None
        email = (credentials or {}).get("email") or (current or {}).get("email", "")
        error = ""

        if not name or not NAME_RE.match(name):
            error = "invalid account name"
        elif name not in existing_accounts:
            error = "account not found"

        if not error and current is not None:
            await _cancel_profile_sync_for_login(name)
            current_job = JOBS.get(name, {})
            risk_control = current.get("cooldown_reason") == "risk_control"
            if current_job.get("status") in {"queued", "running"}:
                error = "account login is queued or running"
            elif name in OPEN_PROFILE_SESSIONS:
                error = "profile Chromium đang mở; hãy đóng profile trước"
            elif current.get("login_ok") == 1 and not (relogin_mode == "gmail-session" and risk_control):
                error = "account is active; verify it before relogin"
            elif current.get("busy"):
                error = "account is generating video, please relogin later"

        if error:
            results.append({
                "name": name,
                "email": email,
                "status": "failed",
                "credentials_saved": has_saved_credentials,
                "error": error,
            })
            continue

        staged_profile_dir = None
        try:
            pool.set_scheduling(name, False)
            if has_saved_credentials and relogin_mode == "saved-credentials":
                # Keep the old browser session until the fresh credential
                # login succeeds, matching the safe replacement path used by
                # bulk-login.
                pool.accounts_dir.mkdir(parents=True, exist_ok=True)
                staged_profile_dir = Path(tempfile.mkdtemp(
                    prefix=f".relogin-{name}-", dir=pool.accounts_dir
                ))
                login_job = _new_login_job("relogin")
                JOBS[name] = login_job
                _start_login_job(name, _run_add_job(
                    name,
                    credentials["email"],
                    credentials["password"],
                    credentials.get("totp", ""),
                    staged_profile_dir=staged_profile_dir,
                ), job_id=login_job["id"])
                mode = "saved-credentials"
            else:
                login_job = _new_login_job("relogin-existing")
                JOBS[name] = login_job
                _start_login_job(
                    name,
                    _run_existing_relogin_job(name, email),
                    job_id=login_job["id"],
                )
                mode = "gmail-session" if relogin_mode == "gmail-session" else "saved-session"
            print(
                f"[admin] Login queued name={name} email={email} kind={login_job['kind']} mode={mode}",
                flush=True,
            )
            results.append({
                "name": name,
                "email": email,
                "status": "accepted",
                "job": "queued",
                "mode": mode,
                "credentials_saved": has_saved_credentials,
            })
        except Exception as exc:
            if staged_profile_dir is not None and staged_profile_dir.exists():
                shutil.rmtree(staged_profile_dir, ignore_errors=True)
            results.append({
                "name": name,
                "email": email,
                "status": "failed",
                "credentials_saved": has_saved_credentials,
                "error": str(exc)[:300],
            })

    accepted = sum(1 for item in results if item["status"] == "accepted")
    return {
        "ok": True,
        "summary": {"total": len(names), "accepted": accepted, "failed": len(names) - accepted},
        "results": results,
        "login_concurrency": config.LOGIN_CONCURRENCY,
        "login_interval_sec": config.LOGIN_INTERVAL_SEC,
    }


@app.patch("/api/admin/accounts/muse")
async def admin_accounts_muse_bulk(
    body: AccountMuseBulk,
    x_admin_key: str | None = Header(default=None),
):
    """Enable or disable Muse batch use for several existing profiles."""
    _admin_auth(x_admin_key)
    names = list(dict.fromkeys(str(name or "").strip() for name in body.names if str(name or "").strip()))
    if not names:
        raise HTTPException(422, "Hãy chọn ít nhất một profile")
    existing = set(await _run_fast(pool.list_account_names))
    missing = [name for name in names if name not in existing]
    if missing:
        raise HTTPException(404, "Không tìm thấy profile: " + ", ".join(missing[:5]))
    if not body.enabled:
        await _run_fast(pool.set_muse_enabled_many, names, False)
        return {"ok": True, "updated": len(names), "enabled": False}

    results = []
    for name in names:
        job = JOBS.get(name, {})
        if job.get("status") in {"queued", "running"} or name in OPEN_PROFILE_SESSIONS or pool.account_is_busy(name):
            results.append({"name": name, "status": "failed", "error": "Profile đang bận hoặc đang mở."})
            continue
        try:
            async with ACCOUNT_LOGIN_SEMAPHORE:
                logged_in = await _verify_muse_profile_session(name)
            if not logged_in:
                results.append({"name": name, "status": "failed", "error": "Muse chưa đăng nhập trong profile."})
                continue
            pool.set_muse_enabled(name, True)
            results.append({"name": name, "status": "success"})
        except Exception as exc:
            results.append({"name": name, "status": "failed", "error": str(exc)[:240]})
    updated = sum(1 for result in results if result["status"] == "success")
    return {
        "ok": updated == len(names),
        "updated": updated,
        "enabled": True,
        "results": results,
    }


@app.patch("/api/admin/accounts/{name}")
async def admin_account_patch(name: str, body: AccountPatch,
                              x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not pool.has_account(name):
        raise HTTPException(404, "account not found")
    add_job = JOBS.get(name, {})
    if add_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "account login is queued or running")
    if body.scheduling is True:
        raise HTTPException(410, "Đã ngừng điều phối Seedance Dola.")
    enabling_muse = body.muse_enabled is True
    enabling_flow = body.flow_enabled is True
    if (enabling_muse or enabling_flow) and name in OPEN_PROFILE_SESSIONS:
        raise HTTPException(409, "Profile đang mở; hãy đóng profile trước khi xác minh hoặc đổi dịch vụ")
    if (enabling_muse or enabling_flow) and pool.account_is_busy(name):
        raise HTTPException(409, "Profile đang bận; hãy thử lại sau")
    if enabling_muse:
        async with ACCOUNT_LOGIN_SEMAPHORE:
            muse_ok = await _verify_muse_profile_session(name)
        if not muse_ok:
            raise HTTPException(409, "Chưa bật Muse: session Muse chưa hợp lệ. Hãy đăng nhập Muse trong profile rồi thử lại.")
    if enabling_flow:
        try:
            async with ACCOUNT_LOGIN_SEMAPHORE:
                flow_ok = await _verify_flow_profile_session(name)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except PlaywrightTimeoutError as exc:
            raise HTTPException(504, "Google Flow tải quá lâu. Hãy kiểm tra mạng hoặc proxy của profile.") from exc
        if not flow_ok:
            raise HTTPException(409, "Chưa bật Flow: session Google Flow chưa hợp lệ. Hãy mở profile, đăng nhập Flow rồi đóng profile để thử lại.")
    if body.flow_enabled is not None:
        if body.flow_enabled is False:
            # Serialize disabling Flow with queued-job claims so no worker can
            # claim an unsent job against a profile after it is switched off.
            async with FLOW_BATCH_SELECTION_LOCK:
                await _run_fast(pool.set_flow_enabled, name, False)
                await _run_fast(
                    _reject_queued_flow_jobs_for_ineligible_profile,
                    name,
                )
        else:
            async with FLOW_BATCH_SELECTION_LOCK:
                await _run_fast(pool.set_flow_enabled, name, True)
    if body.flow_image_enabled is not None or body.flow_video_enabled is not None:
        async with FLOW_BATCH_SELECTION_LOCK:
            if body.flow_image_enabled is not None:
                await _run_fast(
                    pool.set_flow_image_enabled,
                    name,
                    body.flow_image_enabled,
                    "" if body.flow_image_enabled else "Tắt tạo ảnh Flow theo cấu hình quản trị.",
                )
            if body.flow_video_enabled is not None:
                await _run_fast(
                    pool.set_flow_video_enabled,
                    name,
                    body.flow_video_enabled,
                    "" if body.flow_video_enabled else "Tắt tạo video Flow theo cấu hình quản trị.",
                )
            if body.flow_image_enabled is False or body.flow_video_enabled is False:
                await _run_fast(_reject_queued_flow_jobs_for_ineligible_profile, name)

    if body.muse_enabled is True:
        current_account = await _run_fast(pool.get_account, name)
        if current_account and current_account.get("muse_login_ok") is False:
            raise HTTPException(
                409,
                "Profile chưa đăng nhập Muse; hãy đăng nhập Muse trước khi bật điều phối.",
            )

    def apply_remaining_patches():
        if body.scheduling is not None:
            pool.set_scheduling(name, body.scheduling, manual=True)
        if body.muse_enabled is not None:
            pool.set_muse_enabled(name, body.muse_enabled)
        if body.muse_video_enabled is not None:
            pool.set_muse_video_enabled(
                name,
                body.muse_video_enabled,
                reason="" if body.muse_video_enabled else "Tắt tạo video cho profile này theo cấu hình quản trị.",
            )
        if body.note is not None:
            pool.set_note(name, body.note)
        if body.email is not None:
            pool.set_email(name, body.email)
        if body.proxy_id is not None:
            proxy_id = str(body.proxy_id or "").strip() or None
            pool.set_proxy(name, proxy_id)

    try:
        await _run_fast(apply_remaining_patches)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True}


@app.delete("/api/admin/accounts/{name}")
async def admin_account_delete(name: str, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not pool.has_account(name):
        raise HTTPException(404, "account not found")
    add_job = JOBS.get(name, {})
    if add_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "account login is queued or running")
    if name in OPEN_PROFILE_SESSIONS:
        raise HTTPException(409, "profile Chromium đang mở; hãy đóng profile trước")
    try:
        await _run_slow_io(credential_store.delete, name)
        await _run_slow_io(pool.delete_account, name)
        JOBS.pop(name, None)
    except CredentialStoreError as exc:
        raise HTTPException(503, "Không thể xoá thông tin đăng nhập đã mã hoá") from exc
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


async def admin_account_verify(name: str, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    add_job = JOBS.get(name, {})
    if add_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "account login is queued or running")
    if name in OPEN_PROFILE_SESSIONS:
        raise HTTPException(409, "profile Chromium đang mở; hãy đóng profile trước khi kiểm tra")
    try:
        ok = await pool.verify_account(name)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    if add_job.get("kind") == "profile-sync" and add_job.get("status") == "paused" and JOBS.get(name) is add_job:
        JOBS.pop(name, None)
    return {"ok": ok}


@app.post("/api/admin/accounts/{name}/open-profile")
async def admin_account_open_profile(name: str, x_admin_key: str | None = Header(default=None)):
    """Opens a persistent account profile for an admin to inspect manually."""
    _admin_auth(x_admin_key)
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid account name")
    if not pool.has_account(name):
        raise HTTPException(404, "account not found")
    try:
        result = await _open_account_profile(name)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        raise HTTPException(503, f"Không mở được profile Chromium: {str(exc)[:240]}")
    return {
        "ok": True,
        "name": name,
        "message": "Profile Chromium đã mở trên máy chạy Gateway",
        **result,
    }


def _resolve_flow_profile(account_email: str) -> tuple[str, dict, str]:
    email = str(account_email or "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Email profile Google không hợp lệ")
    matches = [
        item for item in pool.list_accounts()
        if any(
            str(value or "").strip().casefold() == email.casefold()
            for value in (item.get("email"), item.get("google_email"), item.get("name"))
        )
    ]
    if not matches:
        raise HTTPException(404, "Không tìm thấy profile cho tài khoản Google này")
    selected = matches[0]
    return (
        str(selected.get("name") or ""),
        selected,
        str(selected.get("google_email") or selected.get("email") or email),
    )


def _flow_requires_sign_in(page_url: str, body_text: str) -> bool:
    host = str(urlparse(str(page_url or "")).hostname or "").casefold()
    if host == "accounts.google.com" or host.endswith(".accounts.google.com"):
        return True
    text = " ".join(str(body_text or "").casefold().split())
    return (
        ("create with google flow" in text or "try google flow" in text)
        and ("sign in" in text or "log in" in text)
    ) or "sign in to continue" in text


class FlowCreditExhaustedError(RuntimeError):
    """Google Flow explicitly rejected a generation for insufficient credits."""

    failure_code = "FLOW_CREDIT_EXHAUSTED"

    def __init__(self):
        super().__init__(
            "Google Flow báo profile đã hết credit; Gateway sẽ tắt điều phối Flow cho profile này."
        )


class FlowGenerationFailureError(RuntimeError):
    """Google Flow reported a blocked, rate-limited, or refused generation."""

    def __init__(self, failure_code: str, provider_message: str):
        self.failure_code = str(failure_code or "FLOW_GENERATION_REFUSED")
        self.provider_message = " ".join(str(provider_message or "").split())[:360]
        super().__init__(self.provider_message or self.failure_code)


def _classify_flow_exception_code(exc: Exception) -> str:
    explicit = str(getattr(exc, "failure_code", "") or "").strip()
    if explicit:
        return explicit
    msg = str(exc or "").casefold()
    if "chưa đăng nhập flow" in msg or "sign in" in msg:
        return "FLOW_AUTH_REQUIRED"
    if any(marker in msg for marker in (
        "err_timed_out",
        "err_tunnel_connection_failed",
        "err_connection_",
        "err_name_not_resolved",
        "err_proxy_",
        "err_aborted",
        "net::err_",
    )):
        return "FLOW_NETWORK_ERROR"
    return ""


_FLOW_GENERATION_BLOCKED_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\b(?:violat(?:es?|ed|ing)|against)\s+(?:our\s+)?(?:content\s+|safety\s+|usage\s+)?polic(?:y|ies)\b",
    r"\b(?:safety|content)\s+(?:policy|policies|filter|filters|check|checks|guidelines?|restrictions?)\b.{0,80}\b(?:block(?:ed)?|trigger(?:ed)?|prevent(?:ed)?|refus(?:ed)?|fail(?:ed)?)\b",
    r"\b(?:blocked|flagged|prevented|rejected)\s+(?:by|for|due to)\s+(?:safety|policy|policies|content|guidelines?|restricted)\b",
    r"\b(?:unable|can't|cannot|could(?:n't| not))\s+(?:to\s+)?(?:generate|create|show|make)\s+(?:this|that|the requested|an?|any)?\s*(?:image|images|video|videos|clip|content|media|output)\b.{0,80}\b(?:policy|polic|safety|blocked|restricted|unsafe|public figure|minor|child)\b",
    r"\b(?:public\s+figures?|prominent\s+people|child\s+safety|sexual|graphic\s+violence|self[- ]harm|hate\s+speech|harmful\s+content|unsafe\s+content)\b",
    r"\b(?:vi phạm|trái với)\s+(?:chính sách|quy tắc|nguyên tắc|hướng dẫn)\b",
    r"\b(?:bị\s+chặn|đã\s+chặn|không\s+thể\s+tạo)\b.{0,80}\b(?:an\s+toàn|chính\s+sách|nội\s+dung\s+không\s+phù\s+hợp|bộ\s+lọc|hạn\s+chế|người\s+nổi\s+tiếng|trẻ\s+em|nhạy\s+cảm)\b",
    r"\bnội\s+dung\s+(?:không\s+phù\s+hợp|bị\s+chặn|bị\s+hạn\s+chế|vi\s+phạm)\b",
))

_FLOW_RATE_LIMITED_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\btoo\s+many\s+requests\b",
    r"\brate\s+limit(?:ed|s)?\b",
    r"\bquota\s+(?:exceeded|reached|limit)\b",
    r"\b(?:service|model|server|flow)\s+(?:is\s+)?temporarily\s+unavailable\b",
    r"\b(?:try|please\s+try)\s+again\s+(?:later|in\s+a\s+(?:few|moment|minute|while))\b",
    r"\b(?:high\s+demand|at\s+capacity|overloaded)\b",
    r"\bquá\s+nhiều\s+yêu\s+cầu\b",
    r"\bgiới\s+hạn\s+(?:tốc\s+độ|yêu\s+cầu|lượt\s+tạo)\b",
    r"\btạm\s+thời\s+không\s+khả\s+dụng\b",
    r"\bvui\s+lòng\s+thử\s+lại\s+sau\b",
    r"\b(?:đang\s+quá\s+tải|hệ\s+thống\s+đang\s+bận|nhu\s+cầu\s+cao)\b",
    r"\bvui\s+lòng\s+thử\s+lại\s+(?:trong\s+giây\s+lát|sau\s+ít\s+phút)\b",
))

_FLOW_VIDEO_GENERATION_FAILURE_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\b(?:video|image|generation)\s+(?:was\s+)?(?:not successful|unsuccessful|failed|failure)\b",
    r"\b(?:failed|unable)\s+to\s+(?:generate|create)\s+(?:a\s+|the\s+)?(?:video|clip|image|images)\b",
    r"\b(?:could(?:n't| not)|cannot|can't)\s+(?:generate|create)\s+(?:a\s+|the\s+)?(?:video|clip|image|images)\b",
    r"\b(?:video|clip|image)\s+(?:could(?:n't| not)|cannot|can't)\s+be\s+(?:generated|created)\b",
    r"\b(?:could(?:n't| not)|cannot|can't)\s+complete\s+(?:the\s+)?(?:video\s+|image\s+)?generation\b",
    r"\b(?:video|image|generation)\s+did(?:n't| not)\s+(?:complete|succeed)\b",
    r"\b(?:tạo video|video|tạo ảnh|hình ảnh)\s+(?:không thành công|thất bại|bị lỗi)\b",
    # Flow's Vietnamese failed-result card uses the standalone heading
    # "Không thành công" without mentioning video in the same text node.
    r"\bkhông thành công\b",
    r"\bkhông\s+(?:thể|tạo được)\s+(?:video|ảnh|hình ảnh)\b",
    r"\b(?:video|tạo video|ảnh|tạo ảnh).{0,60}(?:không thành công|thất bại)\b",
    r"\b(?:not successful|unsuccessful)\b",
    r"\bsomething\s+went\s+wrong\b",
    r"\b(?:đã\s+)?(?:xảy\s+ra\s+lỗi|có\s+lỗi\s+xảy\s+ra|xảy\s+ra\s+sự\s+cố)\b",
    r"\bkhông\s+thể\s+(?:tạo|hoàn\s+tất|xử\s+lý)\s+(?:được\s+)?(?:ảnh|hình\s+ảnh|video|yêu\s+cầu|nội\s+dung)\b",
    r"\blỗi\s+(?:tạo|khi\s+tạo)\s+(?:ảnh|hình\s+ảnh|video)\b",
    r"\btry\s+a\s+different\s+(?:prompt|image|photo|description|idea)\b",
    r"\bthử\s+(?:một\s+)?(?:câu\s+lệnh|prompt|ảnh|mô\s+tả)\s+khác\b",
))


def _flow_failure_text_cleaned(body_text: str, prompt: str = "") -> str:
    text = " ".join(str(body_text or "").split())
    prompt_text = " ".join(str(prompt or "").split())
    if prompt_text:
        text = re.sub(re.escape(prompt_text), " ", text, flags=re.I)
        text = " ".join(text.split())
    return text


def _flow_video_failure_match_counts(body_text: str, prompt: str = "") -> tuple[str, list[int]]:
    text = _flow_failure_text_cleaned(body_text, prompt)
    all_patterns = (
        *_FLOW_VIDEO_GENERATION_FAILURE_PATTERNS,
        *_FLOW_GENERATION_BLOCKED_PATTERNS,
        *_FLOW_RATE_LIMITED_PATTERNS,
    )
    return text, [len(pattern.findall(text)) for pattern in all_patterns]


async def _flow_read_failure_surface_text(page) -> str:
    chunks: list[str] = []
    try:
        chunks.append(str(await page.locator("body").inner_text(timeout=5000) or ""))
    except Exception:
        pass
    try:
        alert_texts = await page.locator(
            '[role="alert"], [role="alertdialog"], [aria-live="assertive"], '
            'mat-snack-bar-container, simple-snack-bar'
        ).evaluate_all(
            "elements => elements.map(element => element.innerText || element.textContent || '')"
        )
        if isinstance(alert_texts, list):
            chunks.extend(str(item or "") for item in alert_texts)
    except Exception:
        pass
    return " ".join(part for part in chunks if part)


async def _flow_video_failure_snapshot(page, prompt: str = "") -> list[int]:
    body_text = await _flow_read_failure_surface_text(page)
    _text, counts = _flow_video_failure_match_counts(body_text, prompt)
    return counts


def _flow_classify_failure_excerpt(excerpt: str, default_code: str = "FLOW_GENERATION_REFUSED") -> str:
    cleaned = " ".join(str(excerpt or "").split())
    if not cleaned:
        return default_code
    if any(pattern.search(cleaned) for pattern in _FLOW_GENERATION_BLOCKED_PATTERNS):
        return "FLOW_GENERATION_BLOCKED"
    if any(pattern.search(cleaned) for pattern in _FLOW_RATE_LIMITED_PATTERNS):
        return "FLOW_RATE_LIMITED"
    return default_code


async def _flow_new_generation_failure_classified(
    page,
    prompt: str,
    before_counts: list[int] | None,
) -> tuple[str, str]:
    body_text = await _flow_read_failure_surface_text(page)
    if not body_text:
        return "", ""
    text = _flow_failure_text_cleaned(body_text, prompt)
    baseline = before_counts if isinstance(before_counts, list) else []
    offset_video = 0
    offset_blocked = len(_FLOW_VIDEO_GENERATION_FAILURE_PATTERNS)
    offset_rate = offset_blocked + len(_FLOW_GENERATION_BLOCKED_PATTERNS)

    best_match = None
    best_code = ""
    for code, patterns, base_offset in (
        ("FLOW_GENERATION_BLOCKED", _FLOW_GENERATION_BLOCKED_PATTERNS, offset_blocked),
        ("FLOW_RATE_LIMITED", _FLOW_RATE_LIMITED_PATTERNS, offset_rate),
        ("FLOW_GENERATION_REFUSED", _FLOW_VIDEO_GENERATION_FAILURE_PATTERNS, offset_video),
    ):
        for local_idx, pattern in enumerate(patterns):
            idx = base_offset + local_idx
            previous_count = int(baseline[idx] or 0) if idx < len(baseline) else 0
            matches = list(pattern.finditer(text))
            if len(matches) <= previous_count:
                continue
            match = matches[previous_count]
            if (
                best_match is None
                or match.start() < best_match.start()
                or (
                    match.start() == best_match.start()
                    and code == "FLOW_GENERATION_BLOCKED"
                    and best_code != "FLOW_GENERATION_BLOCKED"
                )
            ):
                best_match = match
                best_code = code
    if best_match is None:
        return "", ""
    context = text[best_match.start():min(len(text), best_match.end() + 240)]
    cleaned = re.sub(
        r"^(?:warning|error|info|report)\s+",
        "",
        " ".join(context.split()),
        flags=re.I,
    )
    excerpt = cleaned[:360] or best_match.group(0)
    resolved_code = _flow_classify_failure_excerpt(excerpt, default_code=best_code)
    return resolved_code, excerpt


async def _flow_new_video_generation_failure(
    page,
    prompt: str,
    before_counts: list[int] | None,
) -> str:
    _code, excerpt = await _flow_new_generation_failure_classified(page, prompt, before_counts)
    return excerpt


def _flow_credit_exhausted_text(value: str, prompt: str = "") -> bool:
    text = re.sub(r"\s+", " ", str(value or "")).strip().casefold()
    text = text.replace("’", "'").replace("‘", "'")
    prompt_text = re.sub(r"\s+", " ", str(prompt or "")).strip().casefold()
    if prompt_text:
        text = text.replace(prompt_text, " ")
    return any(re.search(pattern, text) for pattern in (
        r"\b(?:not enough|insufficient)\s+(?:(?:ai|video|image)\s+)?credits?\b",
        r"\b(?:you|this account)\s+(?:do not|don't|does not|doesn't)\s+have\s+enough\s+(?:(?:ai|video|image)\s+)?credits?\b",
        r"\b(?:you|this account)\s+(?:do not|don't|does not|doesn't)\s+have\s+(?:any\s+)?(?:(?:ai|video|image)\s+)?credits?\b",
        r"\b(?:out of|ran out of|run out of)\s+(?:(?:ai|video|image)\s+)?credits?\b",
        r"\bno\s+(?:(?:ai|video|image)\s+)?credits?\s+(?:left|remaining|available)\b",
        r"\bthere\s+(?:are|is)\s+no\s+(?:(?:ai|video|image)\s+)?credits?\s+(?:left|remaining|available)\b",
        r"\b(?:you|this account)\s+(?:have|has)\s+no\s+(?:(?:ai|video|image)\s+)?credits?\s+(?:left|remaining|available)\b",
        r"\b(?:zero|0)\s+(?:(?:ai|video|image)\s+)?credits?\s+(?:left|remaining|available)\b",
        r"\bcredits?\s+(?:are\s+)?(?:exhausted|depleted|used up)\b",
        r"\b(?:all|your)\s+(?:(?:ai|video|image)\s+)?credits?\s+(?:have\s+been\s+)?(?:used|used up|exhausted)\b",
        r"\bcredit\s+limit\s+(?:has\s+been\s+)?reached\b",
        r"\b(?:hết|không còn|không đủ|thiếu)\s+(?:(?:ai|video|image)\s+)?credits?\b",
        r"\b(?:đã\s+)?hết\s+(?:(?:ai|video|image)\s+)?credits?\b",
        r"\bcredits?\s+(?:đã\s+)?(?:hết|cạn|không đủ)\b",
    ))


async def _flow_raise_if_credit_exhausted(page, prompt: str = ""):
    # Flow can replace the normal submit button with this warning control when
    # the active profile has no credits. Check the prompt box directly before
    # falling back to its localized warning text.
    try:
        if await page.locator(
            'xpath=//flow-base-prompt-box//flow-credit-warning-button'
        ).count():
            raise FlowCreditExhaustedError()
    except FlowCreditExhaustedError:
        raise
    except Exception:
        pass

    chunks = []
    try:
        chunks.append(await page.locator("body").inner_text(timeout=10000))
    except Exception:
        pass
    try:
        chunks.extend(await page.locator(
            '[role="alert"], [role="alertdialog"], [role="dialog"], '
            '[aria-live="assertive"], [aria-live="polite"], mat-snack-bar-container'
        ).evaluate_all("elements => elements.map(element => element.innerText || element.textContent || '')"))
    except Exception:
        pass
    if _flow_credit_exhausted_text(" ".join(str(chunk or "") for chunk in chunks), prompt):
        raise FlowCreditExhaustedError()


def _flow_page_is_authenticated(page_url: str, body_text: str) -> bool:
    host = str(urlparse(str(page_url or "")).hostname or "").casefold()
    if host != "flow.google.com" or _flow_requires_sign_in(page_url, body_text):
        return False
    text = " ".join(str(body_text or "").casefold().split())
    return any(
        marker in text
        for marker in (
            "new project",
            "my projects",
            "untitled project",
            "create project",
            "dự án mới",
            "dự án của tôi",
            "dự án chưa đặt tên",
            "tạo dự án",
        )
    ) or bool(_flow_project_id_from_url(page_url))


async def _flow_session_is_authenticated(page, body_text: str) -> bool:
    url = str(page.url or "")
    if _flow_page_is_authenticated(url, body_text):
        return True
    if urlparse(url).hostname != "flow.google.com" or _flow_requires_sign_in(url, body_text):
        return False
    # The new home screen can show a creation prompt without a project list.
    account = page.get_by_role("button", name=re.compile(r"^(Google Account|Tài khoản Google):", re.I))
    return await account.first.is_visible() and await page.get_by_role("textbox").first.is_visible()


@app.post("/api/admin/flow/profile/inspect")
async def admin_flow_profile_inspect(
    body: FlowProfileInspectRequest,
    x_admin_key: str | None = Header(default=None),
):
    """Open Flow in the selected stored Chromium profile and inspect its UI."""
    _admin_auth(x_admin_key)
    account_name, _account, email = _resolve_flow_profile(body.account_email)
    try:
        await _open_account_profile(account_name, target="flow")
        profile_session = OPEN_PROFILE_SESSIONS.get(account_name)
        if profile_session is None or profile_session.get("cleaned"):
            raise RuntimeError("Không giữ được profile Chromium đang mở")

        context = profile_session["context"]
        pages = [page for page in context.pages if not page.is_closed()]
        flow_page = next(
            (page for page in reversed(pages) if str(urlparse(str(page.url or "")).hostname or "").casefold() == "flow.google.com"),
            None,
        )
        if flow_page is None:
            flow_page = pages[-1] if pages else await context.new_page()
        flow_target_url = (
            f"https://flow.google.com/project/{body.project_id}"
            if body.project_id
            else "https://flow.google.com/"
        )
        if str(flow_page.url or "").rstrip("/") != flow_target_url.rstrip("/"):
            await flow_page.goto(flow_target_url, wait_until="domcontentloaded", timeout=60000)
            await flow_page.wait_for_timeout(2000)

        if urlparse(str(flow_page.url or "")).path.rstrip("/") == "/about":
            create_button = flow_page.get_by_role(
                "button",
                name=re.compile(r"^(Create with Google Flow|Try Google Flow)$", re.IGNORECASE),
            ).first
            if await create_button.count() and await create_button.is_visible():
                await create_button.click(timeout=10000)
                await flow_page.wait_for_timeout(1000)

        await flow_page.bring_to_front()
        body_text = await flow_page.locator("body").inner_text(timeout=10000)
        flow_title = await flow_page.title()
        flow_login_ok = await _flow_session_is_authenticated(flow_page, body_text)
        if _flow_requires_sign_in(str(flow_page.url or ""), body_text):
            pool.set_flow_login_status(account_name, False)
        elif flow_login_ok:
            pool.set_flow_login_status(account_name, True)
        controls = await flow_page.locator(
            "button, [role='button'], textarea, input, [contenteditable='true']"
        ).evaluate_all(
            "elements => elements.filter(element => {"
            "const style = getComputedStyle(element);"
            "const rect = element.getBoundingClientRect();"
            "return style.visibility !== 'hidden' && style.display !== 'none' "
            "&& rect.width > 0 && rect.height > 0;"
            "}).slice(0, 100).map(element => ({"
            "tag: element.tagName.toLowerCase(),"
            "role: element.getAttribute('role') || '',"
            "text: (element.innerText || element.getAttribute('aria-label') || '').trim().slice(0, 120),"
            "placeholder: element.getAttribute('placeholder') || ''"
            "}))"
        )
        return {
            "ok": True,
            "account_email": email,
            "profile": account_name,
            "flow_url": str(flow_page.url or ""),
            "flow_title": flow_title,
            "flow_login_ok": flow_login_ok,
            "identity_confirmed": any(
                email.casefold() in str(item.get("text") or "").casefold()
                for item in controls
            ),
            "flow_text": body_text[:6000],
            "flow_controls": controls,
        }
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, "Không thể mở hoặc đọc giao diện Google Flow trong profile đã chọn.") from exc


_OWNER_EMAIL_MAP_CACHE: dict[str, object] = {"expires_at": 0.0, "data": {}}
_OWNER_EMAIL_MAP_TTL_SEC = 30.0


def _cached_owner_email_map() -> dict[str, str]:
    now = time.monotonic()
    if now < float(_OWNER_EMAIL_MAP_CACHE.get("expires_at") or 0.0):
        data = _OWNER_EMAIL_MAP_CACHE.get("data")
        if isinstance(data, dict):
            return data
    fresh = store.owner_email_map()
    _OWNER_EMAIL_MAP_CACHE["data"] = fresh
    _OWNER_EMAIL_MAP_CACHE["expires_at"] = now + _OWNER_EMAIL_MAP_TTL_SEC
    return fresh


def _compact_prompt_preview(prompt: object, limit: int = 240) -> tuple[str, bool]:
    text = str(prompt or "")
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "…", True


def _flow_job_response(
    row: dict,
    *,
    include_billing: bool = False,
    include_owner: bool = False,
    owner_email_map: dict[str, str] | None = None,
    compact: bool = False,
) -> dict:
    project_id = str(row.get("project_id") or "")
    project_url = (
        f"https://flow.google.com/project/{project_id}"
        if project_id
        else "https://flow.google.com/"
    )
    ref_images = list(row.get("reference_images") or [])
    ref_names = list(row.get("reference_image_names") or [])
    if compact:
        prompt_value, prompt_truncated = _compact_prompt_preview(row.get("prompt"))
    else:
        prompt_value, prompt_truncated = row.get("prompt"), False
    response = {
        "id": row.get("id"),
        "batch_id": row.get("batch_id"),
        "status": row.get("status"),
        "media_type": row.get("media_type") or "image",
        "prompt": prompt_value,
        "prompt_truncated": prompt_truncated,
        "model": row.get("model"),
        "ratio": row.get("ratio") or "16:9",
        "duration": row.get("duration"),
        "resolution": row.get("resolution") or "720p",
        "download_resolution": row.get("download_resolution") or "",
        "reference_mode": row.get("reference_mode") or "ingredients",
        "reference_count": len(ref_images),
        "reference_images": [] if compact else ref_images,
        "reference_image_names": [] if compact else ref_names,
        "submission_state": row.get("submission_state") or "",
        "can_poll": FlowBatchStore.can_resume_poll_only(row),
        "account_email": row.get("account_email") or row.get("account"),
        "project_id": project_id,
        "project_url": project_url,
        "chat_url": project_url,
        "result_url": row.get("result_url") or "",
        "error": row.get("error") or "",
        "failure_code": row.get("failure_code") or "",
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }
    if include_owner:
        owner_id = str(row.get("owner_id") or "")
        resolved_email = _normalize_owner_email(row.get("owner_email")) or (
            (owner_email_map or {}).get(owner_id.lower(), "") if owner_id else ""
        )
        response["owner_id"] = owner_id
        response["owner_email"] = resolved_email
    if include_billing and False:
        response["billing"] = _flow_job_billing_response(row)
    return response


def _flow_job_billing_response(row: dict) -> dict:
    return {
        "owner_id": row.get("owner_id") or "",
        "reservation_id": row.get("billing_reservation_id") or "",
        "job_id": row.get("billing_job_id") or "",
        "quantity": max(0, int(row.get("billing_quantity") or 0)),
        "chargeable": bool(row.get("billing_chargeable", 1)),
        "status": row.get("billing_status") or "",
    }


def _resolve_enabled_flow_profile(
    account_email: str,
    *,
    media_type: str = "image",
) -> tuple[str, dict, str]:
    email = str(account_email or "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Email profile Google không hợp lệ")
    matches = [
        item for item in pool.list_accounts()
        if any(
            str(value or "").strip().casefold() == email.casefold()
            for value in (item.get("email"), item.get("google_email"), item.get("name"))
        )
    ]
    if not matches:
        raise HTTPException(404, f"Không tìm thấy profile cho {email}")
    selected = matches[0]
    if selected.get("flow_enabled") is not True:
        reason = str(selected.get("flow_disabled_reason") or "").strip()
        if reason:
            raise HTTPException(409, f"Điều phối Flow của profile {email} đã tắt: {reason}")
        raise HTTPException(409, f"Profile {email} chưa bật điều phối Flow tại Tài khoản Muse và Flow")
    if selected.get("flow_login_ok") is not True:
        raise HTTPException(
            409,
            f"Profile {email} chưa xác minh đăng nhập Google Flow. Mở profile, đăng nhập Flow rồi đóng profile để Gateway kiểm tra session.",
        )
    if media_type == "image" and selected.get("flow_image_enabled") is False:
        reason = str(selected.get("flow_image_disabled_reason") or "").strip()
        if reason:
            raise HTTPException(409, f"Tạo ảnh Flow của profile {email} đã tắt: {reason}")
        raise HTTPException(409, f"Profile {email} đang tắt tạo ảnh Flow.")
    if media_type == "video" and selected.get("flow_video_enabled") is False:
        reason = str(selected.get("flow_video_disabled_reason") or "").strip()
        if reason:
            raise HTTPException(409, f"Tạo video Flow của profile {email} đã tắt: {reason}")
        raise HTTPException(409, f"Profile {email} đang tắt tạo video Flow (hết credit video).")
    return (
        str(selected.get("name") or ""),
        selected,
        str(selected.get("google_email") or selected.get("email") or email),
    )


def _flow_profile_eligibility_error(
    account: dict | None,
    *,
    media_type: str = "image",
) -> tuple[str, str] | None:
    """Return the reason a profile cannot accept a new Flow job."""
    if not account:
        return (
            "FLOW_PROFILE_NOT_FOUND",
            "Prompt chưa được gửi vì không còn tìm thấy profile Google Flow đã chọn.",
        )
    if account.get("flow_enabled") is not True:
        return (
            "FLOW_PROFILE_DISABLED",
            "Prompt chưa được gửi vì profile này không còn được bật cho Google Flow.",
        )
    if account.get("flow_login_ok") is not True:
        return (
            "FLOW_LOGIN_UNVERIFIED",
            "Prompt chưa được gửi vì đăng nhập Google Flow của profile chưa được xác minh.",
        )
    if media_type == "image" and account.get("flow_image_enabled") is False:
        return (
            "FLOW_IMAGE_DISABLED",
            "Prompt chưa được gửi vì tạo ảnh Flow của profile này đang tắt.",
        )
    if media_type == "video" and account.get("flow_video_enabled") is False:
        return (
            "FLOW_VIDEO_DISABLED",
            "Prompt chưa được gửi vì tạo video Flow của profile này đang tắt (hết credit video).",
        )
    return None


def _reject_queued_flow_jobs_for_ineligible_profile(account_name: str):
    """Fail unsent jobs instead of opening or submitting through an ineligible profile."""
    name = str(account_name or "").strip()
    account = next(
        (
            item for item in pool.list_accounts()
            if str(item.get("name") or "").strip() == name
        ),
        None,
    )
    image_failure = _flow_profile_eligibility_error(account, media_type="image")
    video_failure = _flow_profile_eligibility_error(account, media_type="video")
    if image_failure is None and video_failure is None:
        return None

    queued = flow_batch_store.queued_for_account(
        name,
        limit=None,
    )
    failed = []
    last_failure_code = None
    for row in queued:
        row_media = str(row.get("media_type") or "image")
        row_failure = video_failure if row_media == "video" else image_failure
        if row_failure is None:
            continue
        failure_code, message = row_failure
        task_id = str(row.get("id") or "").strip()
        if task_id and flow_batch_store.fail_queued(
            task_id,
            name,
            message,
            failure_code,
        ):
            failed.append(task_id)
            last_failure_code = failure_code
    if failed:
        print(
            f"[flow] rejected {len(failed)} unsent job(s) for ineligible profile={name} "
            f"failure={last_failure_code}",
            flush=True,
        )
    return image_failure


def _select_flow_assignments(
    count: int,
    account_email: str | None = None,
    *,
    exclude_profile_names: set[str] | None = None,
    media_type: str = "image",
) -> list[tuple[str, str]]:
    projected: dict[str, int] = {}
    accounts = pool.list_accounts()
    enabled_count = sum(1 for item in accounts if item.get("flow_enabled") is True)
    ready_count = sum(
        1 for item in accounts
        if item.get("flow_enabled") is True and item.get("flow_login_ok") is True
    )
    flow_loads = flow_batch_store.active_counts_by_account()
    muse_usage = muse_batch_store.profile_usage()
    excluded = {str(name or "").strip() for name in (exclude_profile_names or set()) if str(name or "").strip()}
    pinned_name = None
    pinned_email = None
    if account_email:
        pinned_name, _profile, pinned_email = _resolve_enabled_flow_profile(
            account_email,
            media_type=media_type,
        )

    assignments = []
    for _ in range(count):
        eligible = []
        for account in accounts:
            name = str(account.get("name") or "").strip()
            if (
                not name
                or name in excluded
                or _flow_profile_eligibility_error(account, media_type=media_type) is not None
            ):
                continue
            if pinned_name and name != pinned_name:
                continue
            # Keep manually opened Chromium profiles out of the queue. Muse
            # tasks count toward the same load balance; workers serialize on
            # the shared account lock when both providers have pending work.
            if name in OPEN_PROFILE_SESSIONS:
                continue
            active_flow = int(flow_loads.get(name, 0))
            projected_flow = int(projected.get(name, 0))
            is_full = (active_flow + projected_flow) >= FLOW_MAX_ACTIVE_PER_PROFILE
            is_busy_other = bool(pool.account_is_busy(name) and active_flow == 0)
            active_total = (
                active_flow
                + int(muse_usage.get(name, {}).get("active_tasks", 0))
                + projected_flow
            )
            email = str(account.get("google_email") or account.get("email") or name)
            eligible.append((is_full, is_busy_other, active_total, name.casefold(), name, email))
        if not eligible:
            if pinned_name:
                raise HTTPException(
                    409,
                    f"Profile {pinned_email or account_email} đang mở thủ công để thao tác; hãy đóng profile trước khi gửi job Flow.",
                )
            if not enabled_count:
                paused_reasons = list(dict.fromkeys(
                    str(item.get("flow_disabled_reason") or "").strip()
                    for item in accounts
                    if item.get("flow_disabled_reason")
                ))
                if paused_reasons:
                    raise HTTPException(
                        409,
                        "Không còn profile Flow được điều phối. " + " ".join(paused_reasons[:3]),
                    )
                raise HTTPException(
                    409,
                    "Chưa có profile bật Flow. Bật điều phối Flow tại /tai-khoan-seedance rồi thử lại.",
                )
            if not ready_count:
                raise HTTPException(
                    409,
                    "Chưa có profile Flow đăng nhập và xác minh. Mở profile Flow, đăng nhập Google Flow rồi đóng profile để Gateway kiểm tra session.",
                )
            has_unexcluded_ready = any(
                str(item.get("name") or "").strip() not in excluded
                and _flow_profile_eligibility_error(item, media_type=media_type) is None
                for item in accounts
            )
            if not has_unexcluded_ready:
                if media_type == "image" and any(
                    item.get("flow_enabled") is True
                    and item.get("flow_login_ok") is True
                    and item.get("flow_image_enabled") is False
                    for item in accounts
                ):
                    raise HTTPException(
                        409,
                        "Không còn profile Flow khả dụng cho tạo ảnh (các profile đang tắt tạo ảnh Flow).",
                    )
                if media_type == "video" and any(
                    item.get("flow_enabled") is True
                    and item.get("flow_login_ok") is True
                    and item.get("flow_video_enabled") is False
                    for item in accounts
                ):
                    raise HTTPException(
                        409,
                        "Không còn profile Flow khả dụng cho tạo video (các profile đã hết credit video hoặc tắt video Flow).",
                    )
                raise HTTPException(
                    409,
                    "Không còn profile Flow khả dụng khác để chuyển job.",
                )
            raise HTTPException(
                409,
                "Các profile Flow đang bật hiện đang mở thủ công. Hãy đóng cửa sổ profile trước khi gửi job Flow.",
            )
        _, _, _, _, name, email = min(eligible)
        assignments.append((name, email))
        projected[name] = projected.get(name, 0) + 1
    return assignments


async def _flow_read_control_label(control) -> str:
    text = " ".join((await control.inner_text(timeout=800)).split())
    aria = " ".join(str(await control.get_attribute("aria-label") or "").split())
    title = " ".join(str(await control.get_attribute("title") or "").split())
    return " ".join(value for value in (text, aria, title) if value)


async def _flow_find_settings_button(page):
    summary = page.locator(
        'xpath=//flow-base-prompt-box//span[@class="settings-summary"]'
    ).first
    try:
        if await summary.is_visible():
            button = summary.locator("xpath=ancestor::button[1]")
            if await button.count() and await button.is_visible():
                return button, await _flow_read_control_label(button)
    except Exception:
        pass

    for explicit_selector in (
        "flow-base-prompt-box button.settings-trigger-button",
        "flow-base-prompt-box button[aria-label*='cài đặt' i], "
        "flow-base-prompt-box button[aria-label*='settings' i]",
    ):
        triggers = page.locator(explicit_selector)
        try:
            trigger_count = await triggers.count()
        except Exception:
            trigger_count = 0
        for index in range(trigger_count):
            trigger = triggers.nth(index)
            try:
                if await trigger.is_visible() and await trigger.is_enabled():
                    return trigger, await _flow_read_control_label(trigger)
            except Exception:
                continue

    # Flow's composer has used this direct button layout when the summary span
    # is absent. Keep this fallback scoped to the prompt box while skipping the
    # add-component trigger button.
    fallbacks = page.locator("xpath=//flow-base-prompt-box/div/div[2]/div/button")
    try:
        fallback_count = await fallbacks.count()
    except Exception:
        fallback_count = 0
    for index in range(fallback_count):
        fallback = fallbacks.nth(index)
        try:
            if not await fallback.is_visible() or not await fallback.is_enabled():
                continue
            class_name = str(await fallback.get_attribute("class") or "").casefold()
            label = await _flow_read_control_label(fallback)
            normalized_label = label.casefold()
            if "add-menu-trigger" in class_name or any(
                marker in normalized_label
                for marker in ("thêm thành phần", "add component")
            ) or normalized_label == "add":
                continue
            return fallback, label
        except Exception:
            continue

    # Retain a class-token fallback for Flow variants that add other classes.
    summaries = page.locator(".settings-summary")
    for index in range(await summaries.count()):
        summary = summaries.nth(index)
        try:
            if not await summary.is_visible():
                continue
            button = summary.locator("xpath=ancestor::button[1]")
            if not await button.count():
                button = summary.locator("xpath=ancestor::*[@role='button'][1]")
            if await button.count() and await button.is_visible():
                return button, await _flow_read_control_label(button)
        except Exception:
            continue

    buttons = page.locator("button, [role='button'], [role='combobox']")
    for index in range(await buttons.count()):
        candidate = buttons.nth(index)
        try:
            if not await candidate.is_visible():
                continue
            label = await _flow_read_control_label(candidate)
        except Exception:
            continue
        normalized = label.casefold()
        if any(marker in normalized for marker in (
            "điều kiện kích hoạt cài đặt",
            "generation settings",
            "open generation settings",
        )):
            return candidate, label
        has_flow_model = any(value in normalized for value in (
            "nano banana", "omni 1.1 flash", "omni 1.2 flash", "omni flash 1.2", "veo"
        ))
        has_generation_settings = "crop_" in normalized or any(
            ratio in normalized for ratio in FLOW_ALLOWED_RATIOS
        ) or re.search(
            r"\b(?:360p|720p|1080p|4k|(?:[3-9]|1[0-5])\s*(?:s|sec(?:ond)?s?|giây))\b",
            normalized,
        )
        if has_flow_model and (
            has_generation_settings
            or "omni 1.1 flash" in normalized
            or "omni 1.2 flash" in normalized
            or "omni flash 1.2" in normalized
        ):
            return candidate, label
        has_media_category = any(value in normalized for value in ("video", "image", "hình ảnh"))
        if has_media_category and has_generation_settings:
            return candidate, label
    return None, ""


async def _flow_wait_for_settings_button(page, timeout_ms: int = FLOW_ACTION_TIMEOUT_MS):
    deadline = time.monotonic() + max(0, timeout_ms) / 1000
    while True:
        button, current_text = await _flow_find_settings_button(page)
        if button is not None or time.monotonic() >= deadline:
            return button, current_text
        await page.wait_for_timeout(250)


async def _flow_select_menu_option(
    page,
    target: str,
    *,
    ratio: bool = False,
    exact: bool = False,
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> bool:
    target_lower = target.casefold()
    target_ratio_code = "crop_" + target_lower.replace(":", "_") if ratio else ""
    options = page.locator(
        "button, [role='button'], [role='option'], [role='menuitem'], [role='menuitemradio'], [role='radio'], "
        "mat-button-toggle, mat-radio-button"
    )
    timeout_seconds = max(0, int(timeout_ms)) / 1000
    deadline = time.monotonic() + timeout_seconds
    last_ratio_labels = []

    while True:
        try:
            option_count = await options.count()
        except Exception:
            option_count = 0

        for index in range(option_count):
            option = options.nth(index)
            try:
                if not await option.is_visible():
                    continue
                raw_text = str(await option.inner_text(timeout=800) or "")
                text = " ".join(raw_text.split()).casefold()
                text_lines = {
                    " ".join(line.split()).casefold()
                    for line in raw_text.splitlines()
                    if line.strip()
                }
                aria_label = " ".join(str(await option.get_attribute("aria-label") or "").split()).casefold()
                title = " ".join(str(await option.get_attribute("title") or "").split()).casefold()
                value = " ".join(str(await option.get_attribute("value") or "").split()).casefold()
                data_value = " ".join(str(await option.get_attribute("data-value") or "").split()).casefold()
            except Exception:
                continue

            labels = {text, *text_lines, aria_label, title, value, data_value}
            searchable_label = " ".join(label for label in labels if label)
            if not searchable_label or ("nano banana" in text and "crop_" in text):
                continue
            if ratio:
                ratio_parts = target_lower.split(":", 1)
                ratio_pattern = (
                    re.compile(rf"(?<!\d){re.escape(ratio_parts[0])}\s*[:/]\s*{re.escape(ratio_parts[1])}(?!\d)")
                    if len(ratio_parts) == 2 else None
                )
                ratio_aliases = {
                    "1:1": ("crop_square", "crop_1_1", "vuông", "square"),
                    "16:9": ("crop_16_9", "crop_landscape", "landscape", "ngang"),
                    "9:16": ("crop_9_16", "crop_portrait", "portrait", "dọc"),
                    "4:3": ("crop_4_3",),
                    "3:4": ("crop_3_4",),
                }.get(target_lower, ())
                matches = bool(
                    target_ratio_code in searchable_label
                    or (ratio_pattern and ratio_pattern.search(searchable_label))
                    or any(alias in searchable_label for alias in ratio_aliases)
                )
            else:
                matches = (
                    target_lower in labels
                    if exact
                    else target_lower in labels or (target_lower in text and "crop_" not in text)
                )
            if ratio and (
                "crop_" in searchable_label
                or re.search(r"(?<!\d)\d+\s*[:/]\s*\d+(?!\d)", searchable_label)
            ) and len(last_ratio_labels) < 20:
                last_ratio_labels.append(searchable_label[:140])
                last_ratio_labels = list(dict.fromkeys(last_ratio_labels))
            if not matches:
                continue

            try:
                selected = any(
                    str(await option.get_attribute(attribute) or "").casefold() in {"true", "checked", "selected"}
                    for attribute in ("aria-checked", "aria-pressed", "checked", "data-state")
                )
                if selected:
                    return True
            except Exception:
                pass
            try:
                await option.click(timeout=FLOW_ACTION_TIMEOUT_MS)
            except Exception:
                # Flow's Material radio buttons can still be animating after
                # the settings panel or model picker opens. Retry once after
                # the transition; force only the already matched visible option.
                await page.wait_for_timeout(500)
                try:
                    if not await option.is_visible() or not await option.is_enabled():
                        return False
                    await option.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                except Exception as exc:
                    role = str(await option.get_attribute("role") or "").casefold()
                    raise RuntimeError(
                        f"Google Flow không thể chọn '{target}' "
                        f"(radio={role == 'radio'}, option='{text[:100]}')"
                    ) from exc
            return True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if ratio:
                print(
                    f"[flow] ratio option not found target={target!r} "
                    f"visible_ratio_labels={json.dumps(last_ratio_labels, ensure_ascii=False)[:1600]}",
                    flush=True,
                )
            return False
        await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))


async def _flow_select_video_option(
    page,
    *,
    setting_name: str,
    target_pattern: re.Pattern,
    current_pattern: re.Pattern,
    required: bool,
) -> bool:
    selects = page.locator("select")
    for index in range(await selects.count()):
        select = selects.nth(index)
        try:
            if not await select.is_visible():
                continue
            options = await select.locator("option").evaluate_all(
                "elements => elements.map(option => ({value: option.value, label: option.label, text: option.textContent || ''}))"
            )
            target = next((option for option in options if target_pattern.search(
                " ".join(str(option.get(key) or "") for key in ("label", "text", "value"))
            )), None)
            if target is None:
                continue
            current_value = str(await select.input_value())
            if target_pattern.search(current_value):
                return True
            await select.select_option(value=str(target.get("value") or ""), timeout=10000)
            return True
        except Exception:
            continue

    controls = page.locator("button, [role='button'], [role='option'], [role='menuitem'], [role='combobox']")
    control_count = await controls.count()
    labelled_controls = []
    for index in range(control_count):
        candidate = controls.nth(index)
        try:
            if not await candidate.is_visible() or not await candidate.is_enabled():
                continue
            label = " ".join((
                str(await candidate.get_attribute("aria-label") or ""),
                str(await candidate.get_attribute("title") or ""),
                str(await candidate.inner_text(timeout=800) or ""),
            )).strip()
            role = str(await candidate.get_attribute("role") or "").casefold()
            labelled_controls.append((candidate, label, role))
        except Exception:
            continue

    current_match_count = sum(1 for _, label, _ in labelled_controls if current_pattern.search(label))
    for candidate, label, role in labelled_controls:
        if not target_pattern.search(label):
            continue
        if role in {"option", "menuitem"}:
            await candidate.click(timeout=10000)
            return True
        if role != "combobox":
            pressed = str(await candidate.get_attribute("aria-pressed") or "").casefold()
            selected = str(await candidate.get_attribute("aria-selected") or "").casefold()
            checked = str(await candidate.get_attribute("aria-checked") or "").casefold()
            state = str(await candidate.get_attribute("data-state") or "").casefold()
            is_selected = pressed == "true" or selected == "true" or checked == "true" or state == "selected"
            is_unselected = pressed == "false" or selected == "false" or checked == "false" or state == "unselected"
            if is_selected:
                return True
            if is_unselected or current_match_count > 1:
                await candidate.click(timeout=10000)
                return True
            if current_pattern.search(label):
                return True
            await candidate.click(timeout=10000)
            return True

    selector = next((
        candidate for candidate, label, role in labelled_controls
        if current_pattern.search(label) and role not in {"option", "menuitem"}
    ), None)
    if selector is not None:
        current_label = " ".join((
            str(await selector.get_attribute("aria-label") or ""),
            str(await selector.get_attribute("title") or ""),
            str(await selector.inner_text(timeout=800) or ""),
        )).strip()
        if target_pattern.search(current_label):
            return True
        await selector.click(timeout=10000)
        await page.wait_for_timeout(500)
        options = page.locator("button, [role='button'], [role='option'], [role='menuitem']")
        for index in range(await options.count()):
            option = options.nth(index)
            try:
                if not await option.is_visible() or not await option.is_enabled():
                    continue
                label = " ".join((
                    str(await option.get_attribute("aria-label") or ""),
                    str(await option.get_attribute("title") or ""),
                    str(await option.inner_text(timeout=800) or ""),
                )).strip()
                role = str(await option.get_attribute("role") or "").casefold()
            except Exception:
                continue
            if target_pattern.search(label) and (role in {"option", "menuitem"} or current_pattern.search(label)):
                await option.click(timeout=10000)
                return True

    if not required:
        return False
    raise RuntimeError(f"Google Flow không hiển thị lựa chọn {setting_name} {target_pattern.pattern}")


async def _flow_select_image_ratio(page, ratio: str) -> bool:
    """Select an aspect ratio in Flow's image settings (supports dropdown and direct buttons)."""
    ratio_norm = str(ratio or "").strip().casefold()
    ratio_code = "crop_" + ratio_norm.replace(":", "_")
    ratio_aliases = {
        "1:1": ("crop_square", "crop_1_1", "vuông", "square"),
        "16:9": ("crop_16_9", "crop_landscape", "landscape", "ngang"),
        "9:16": ("crop_9_16", "crop_portrait", "portrait", "dọc"),
        "4:3": ("crop_4_3",),
        "3:4": ("crop_3_4",),
    }.get(ratio_norm, ())
    ratio_parts = ratio_norm.split(":", 1)
    ratio_pattern = (
        re.compile(rf"(?<!\d){re.escape(ratio_parts[0])}\s*[:/]\s*{re.escape(ratio_parts[1])}(?!\d)")
        if len(ratio_parts) == 2 else None
    )
    dropdown = page.locator(
        "flow-prompt-box-settings button[aria-label*='Tỷ lệ khung hình' i], "
        "flow-prompt-box-settings button[aria-label*='Aspect ratio' i]"
    ).first
    has_dropdown = False
    dd_deadline = time.monotonic() + 2.0
    while time.monotonic() < dd_deadline:
        try:
            if await dropdown.count() and await dropdown.is_visible():
                has_dropdown = True
                break
        except Exception:
            break
        await page.wait_for_timeout(150)
    if has_dropdown:
        current_label = await _flow_read_control_label(dropdown)
        current_cf = current_label.casefold()
        if (
            ratio_code in current_cf
            or (ratio_pattern and ratio_pattern.search(current_cf))
            or any(alias in current_cf for alias in ratio_aliases)
        ):
            return True
        try:
            await dropdown.click(timeout=FLOW_ACTION_TIMEOUT_MS)
        except Exception:
            await dropdown.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
        await page.wait_for_timeout(400)
    return await _flow_select_menu_option(page, ratio, ratio=True)


async def _flow_configure_generation(page, model: str, ratio: str):
    model_label = FLOW_ALLOWED_MODELS.get(model) or FLOW_ALLOWED_MODELS["flow-nano-banana-3"]
    button, current_text = await _flow_wait_for_settings_button(page, timeout_ms=3000)
    if button is None:
        await _flow_activate_direct_command(page, "image")
        button, current_text = await _flow_wait_for_settings_button(page)
    if button is None:
        try:
            controls = await page.locator(
                "button, [role='button'], [role='combobox']"
            ).evaluate_all(
                "elements => elements.filter(element => {"
                "const style = getComputedStyle(element);"
                "const rect = element.getBoundingClientRect();"
                "return style.visibility !== 'hidden' && style.display !== 'none' "
                "&& rect.width > 0 && rect.height > 0;"
                "}).slice(0, 60).map(element => ({"
                "text: (element.innerText || '').trim().slice(0, 100),"
                "aria: element.getAttribute('aria-label') || '',"
                "title: element.getAttribute('title') || '',"
                "className: typeof element.className === 'string' ? element.className.slice(0, 100) : ''"
                "}))"
            )
            print(
                "[flow] generation settings control missing "
                f"url={str(page.url or '')[:180]} "
                f"prompt_boxes={await page.locator('flow-base-prompt-box').count()} "
                f"summaries={await page.locator('flow-base-prompt-box .settings-summary').count()} "
                f"fallback_buttons={await page.locator('xpath=//flow-base-prompt-box/div/div[2]/div/button').count()} "
                f"visible_controls={json.dumps(controls, ensure_ascii=False)[:5000]}",
                flush=True,
            )
        except Exception as exc:
            print(f"[flow] unable to collect settings diagnostics: {str(exc)[:180]}", flush=True)
        raise RuntimeError("Không tìm thấy nút chọn model và tỷ lệ trong Google Flow")

    # The current Flow composer opens a settings panel with accessible radio
    # controls and a model-group dropdown instead of the older summary menu.
    normalized_settings = current_text.casefold()
    if (
        "điều kiện kích hoạt cài đặt" in normalized_settings
        or "generation settings" in normalized_settings
        or "settings trigger" in normalized_settings
    ):
        if not await _flow_click_settings_button(page, button):
            raise RuntimeError("Không mở được phần cấu hình ảnh trong Google Flow")
        await page.wait_for_timeout(600)
        if not await _flow_select_settings_category(page, "image"):
            await page.keyboard.press("Escape")
            raise RuntimeError("Google Flow không hiển thị chế độ Hình ảnh")
        if not await _flow_select_image_model(page, model_label):
            await page.keyboard.press("Escape")
            raise RuntimeError(f"Google Flow không hiển thị model {model_label}")
        await page.wait_for_timeout(600)
        if not await _flow_video_settings_controls_visible(page):
            reopen_btn, _ = await _flow_find_settings_button(page)
            if reopen_btn is not None:
                await _flow_click_settings_button(page, reopen_btn)
                await page.wait_for_timeout(400)
                await _flow_select_settings_category(page, "image")
        if not await _flow_select_image_ratio(page, ratio):
            await page.keyboard.press("Escape")
            raise RuntimeError(f"Google Flow không hiển thị tỷ lệ {ratio}")
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(500)
        return

    if model_label.casefold() not in current_text.casefold():
        if not await _flow_click_settings_button(page, button):
            raise RuntimeError("Không mở được phần cấu hình ảnh trong Google Flow")
        await page.wait_for_timeout(600)
        if not await _flow_select_settings_category(page, "image"):
            await page.keyboard.press("Escape")
            raise RuntimeError("Google Flow không hiển thị chế độ Hình ảnh")
        if not await _flow_select_image_model(page, model_label):
            await page.keyboard.press("Escape")
            raise RuntimeError(f"Google Flow không hiển thị model {model_label}")
        await page.wait_for_timeout(600)

    button, current_text = await _flow_find_settings_button(page)
    ratio_code = "crop_" + ratio.replace(":", "_")
    if button is None:
        raise RuntimeError("Không đọc được lựa chọn model trong Google Flow")
    if ratio_code.casefold() not in current_text.casefold() and ratio.casefold() not in current_text.casefold():
        if not await _flow_click_settings_button(page, button):
            raise RuntimeError(f"Không mở được lựa chọn tỷ lệ {ratio} trong Google Flow")
        await page.wait_for_timeout(400)
        if not await _flow_select_image_ratio(page, ratio):
            await page.keyboard.press("Escape")
            raise RuntimeError(f"Google Flow không hiển thị tỷ lệ {ratio}")
        await page.wait_for_timeout(500)
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(500)


async def _flow_select_image_model(page, model_label: str) -> bool:
    def _normalize_model_text(raw: str) -> str:
        text = " ".join(str(raw or "").split())
        text = re.sub(r"\barrow_drop_down\b", "", text, flags=re.I).strip()
        text = re.sub(r"\b(?:new|mới|beta|preview)\b$", "", text, flags=re.I).strip()
        return re.sub(r"^[^\w]+|[^\w]+$", "", text).strip()

    target_norm = _normalize_model_text(model_label).casefold()
    target_word_re = re.compile(rf"(?:^|[^\w\.]){re.escape(target_norm)}(?:$|[^\w\.])", re.I)
    aria_model_picker = page.locator(
        "flow-prompt-box-settings button[aria-label*='Chọn nhóm mô hình' i], "
        "flow-prompt-box-settings button[aria-label*='Select model group' i], "
        "flow-prompt-box-settings button[aria-label*='Select model family' i], "
        "flow-prompt-box-settings button[aria-label*='Choose model group' i]"
    ).first
    selected_label = page.locator(
        "xpath=//flow-prompt-box-settings/div/button/span[2]/span"
    ).first
    fallback_model_picker = page.locator("xpath=//flow-prompt-box-settings/div/button").first

    try:
        use_aria_picker = bool(await aria_model_picker.count() and await aria_model_picker.is_visible())
    except Exception:
        use_aria_picker = False
    model_picker = aria_model_picker if use_aria_picker else fallback_model_picker

    async def selected_model_matches() -> bool:
        candidates = (
            (aria_model_picker, selected_label, fallback_model_picker)
            if use_aria_picker
            else (selected_label, fallback_model_picker)
        )
        for candidate in candidates:
            try:
                if await candidate.count() and await candidate.is_visible():
                    current = _normalize_model_text(
                        await candidate.inner_text(timeout=800)
                    ).casefold()
                    if current == target_norm or (
                        current and target_word_re.search(current) and len(current) <= len(target_norm) + 12
                    ):
                        return True
            except Exception:
                continue
        return False

    if await selected_model_matches():
        return True

    has_picker = False
    try:
        if (
            await model_picker.count()
            and await model_picker.is_visible()
            and await model_picker.is_enabled()
        ):
            try:
                await model_picker.click(timeout=FLOW_ACTION_TIMEOUT_MS)
            except Exception:
                await model_picker.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
            has_picker = True
            await page.wait_for_timeout(400)
    except Exception:
        has_picker = False

    if not has_picker:
        if await _flow_select_menu_option(page, model_label, timeout_ms=2000):
            return True
        controls = page.locator("button, [role='button'], [role='combobox']")
        for index in range(await controls.count()):
            candidate = controls.nth(index)
            try:
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                label = " ".join(" ".join((
                    str(await candidate.get_attribute("aria-label") or ""),
                    str(await candidate.get_attribute("title") or ""),
                    str(await candidate.inner_text(timeout=800) or ""),
                )).split()).casefold()
            except Exception:
                continue
            if not any(marker in label for marker in (
                "chọn nhóm mô hình", "select model group", "choose model group",
            )):
                continue
            try:
                await candidate.click(timeout=FLOW_ACTION_TIMEOUT_MS)
            except Exception:
                await candidate.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
            await page.wait_for_timeout(500)
            break

    clicked = False
    overlay_option = await _flow_labeled_control_in_active_overlay(
        page,
        re.compile(rf"(?:^|\b){re.escape(model_label)}(?:\b|$)", re.I),
    )
    if overlay_option is not None:
        try:
            await overlay_option.click(timeout=FLOW_ACTION_TIMEOUT_MS)
            clicked = True
        except Exception:
            try:
                if await overlay_option.is_visible() and await overlay_option.is_enabled():
                    await overlay_option.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                    clicked = True
            except Exception:
                clicked = False

    if not clicked:
        clicked = await _flow_select_menu_option(
            page, model_label, exact=True, timeout_ms=3000
        )
    if not clicked:
        clicked = await _flow_select_menu_option(page, model_label, timeout_ms=3000)
    if not clicked:
        return False

    if not has_picker:
        return True
    try:
        label_count = await selected_label.count()
    except Exception:
        label_count = 0
    if not label_count:
        return True

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if await selected_model_matches():
            return True
        await page.wait_for_timeout(200)
    return False


def _flow_summary_indicates_image_mode(text: str) -> bool:
    """Return True when Flow's settings summary button clearly shows Image mode."""
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return False
    if re.search(r"\b(?:video|omni|veo)\b", normalized, re.I):
        return False
    return bool(re.search(r"\b(?:image|images|nano\s*banana|imagen)\b|hình\s*ảnh", normalized, re.I))


async def _flow_select_settings_category(page, category: str) -> bool:
    category_key = str(category or "").strip().casefold()
    category_config = {
        "video": ("videocam", ("Video", "Video generation")),
        "image": ("image", ("Hình ảnh", "Image", "Images")),
    }
    config = category_config.get(category_key)
    if config is None:
        return False
    icon_text, labels = config

    # Scope mode selection inside flow-prompt-box-settings so we never click
    # stray sidebar icons, and check toggle state before clicking so an
    # already-active category toggle is never toggled off/reset.
    if category_key in {"video", "image"}:
        toggles = page.locator("flow-prompt-box-settings mat-button-toggle")

        async def toggle_info(toggle) -> tuple[bool, str]:
            controls = [toggle]
            button = toggle.locator("button").first
            try:
                if await button.count():
                    controls.append(button)
            except Exception:
                pass
            details = []
            selected = False
            for control in controls:
                try:
                    values = [
                        str(await control.get_attribute(attribute) or "").casefold()
                        for attribute in ("aria-checked", "aria-pressed", "checked", "data-state")
                    ]
                    class_name = str(await control.get_attribute("class") or "").casefold()
                    checked = any(value in {"true", "checked", "selected"} for value in values) or (
                        "mat-button-toggle-checked" in class_name
                    )
                    selected = selected or checked
                    details.append({"class": class_name, "state": values, "checked": checked})
                except Exception:
                    continue
            return selected, json.dumps(details, ensure_ascii=False)

        deadline = time.monotonic() + 6
        while True:
            video_toggle = None
            image_toggle = None
            for index in range(await toggles.count()):
                toggle = toggles.nth(index)
                try:
                    if not await toggle.is_visible():
                        continue
                    icon = toggle.locator("mat-icon").first
                    toggle_icon = (
                        " ".join((await icon.inner_text(timeout=500)).split()).casefold()
                        if await icon.count()
                        else ""
                    )
                    toggle_text = " ".join((await toggle.inner_text(timeout=800)).split())
                    if toggle_icon == "videocam" or re.search(r"\bVideo\b", toggle_text, re.I):
                        video_toggle = toggle
                    elif toggle_icon == "image" or re.search(r"\b(?:Image|Images|Hình ảnh)\b", toggle_text, re.I):
                        image_toggle = toggle
                except Exception:
                    continue

            target_toggle = video_toggle if category_key == "video" else image_toggle
            other_toggle = image_toggle if category_key == "video" else video_toggle
            if target_toggle is not None:
                target_selected, target_state = await toggle_info(target_toggle)
                other_state = "unavailable"
                other_selected = False
                if other_toggle is not None:
                    other_selected, other_state = await toggle_info(other_toggle)

                if target_selected and not other_selected:
                    await page.wait_for_timeout(400)
                    return True

                button = target_toggle.locator("button").first
                targets = [button]
                for label in labels:
                    targets.append(
                        target_toggle.locator(f'xpath=.//span[normalize-space(.)="{label}"]').first
                    )
                for target in targets:
                    try:
                        if not await target.count() or not await target.is_visible() or not await target.is_enabled():
                            continue
                        await target.click(timeout=FLOW_ACTION_TIMEOUT_MS)
                    except Exception:
                        try:
                            if await target.count() and await target.is_visible() and await target.is_enabled():
                                await target.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                        except Exception:
                            continue

                    selection_deadline = time.monotonic() + 2
                    while time.monotonic() < selection_deadline:
                        target_selected, target_state = await toggle_info(target_toggle)
                        other_selected = False
                        other_state = "unavailable"
                        if other_toggle is not None:
                            other_selected, other_state = await toggle_info(other_toggle)
                        if target_selected and not other_selected:
                            await page.wait_for_timeout(400)
                            return True
                        await page.wait_for_timeout(200)

                print(
                    f"[flow] {category_key} category was not selected: "
                    f"target={target_state} other={other_state}",
                    flush=True,
                )
                return False

            if video_toggle is None and image_toggle is None:
                # Direct slash-command mode (/image or /video) replaces the
                # Image/Video mat-button-toggle switcher while keeping other
                # toggles (such as x1/x2/x3/x4 or resolution) inside settings.
                try:
                    settings_btn, summary_text = await _flow_find_settings_button(page)
                except Exception:
                    settings_btn, summary_text = None, ""
                box_text = ""
                try:
                    prompt_box = page.locator("flow-base-prompt-box").first
                    if await prompt_box.count() and await prompt_box.is_visible():
                        box_text = " ".join(str(await prompt_box.inner_text(timeout=800) or "").split())
                except Exception:
                    box_text = ""
                combined_cf = f"{summary_text} {box_text}".casefold()
                if category_key == "image" and (
                    _flow_summary_indicates_image_mode(summary_text)
                    or (
                        bool(re.search(r"\b(?:hình ảnh|image)\b", box_text, re.I))
                        and not bool(re.search(r"\b(?:video|videocam|omni|veo)\b", summary_text, re.I))
                    )
                ):
                    return True
                if category_key == "video" and (
                    not _flow_summary_indicates_image_mode(summary_text)
                    and (
                        bool(re.search(r"\b(?:video|omni|veo)\b", summary_text, re.I))
                        or bool(re.search(r"\b(?:video|videocam)\b", combined_cf, re.I))
                    )
                ):
                    return True
                if await toggles.count() == 0:
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))

    # Legacy Flow settings layouts without mat-button-toggle: check scoped icons first.
    scoped_icon = page.locator(f'flow-prompt-box-settings mat-icon:text-is("{icon_text}")').first
    try:
        if await scoped_icon.count() and await scoped_icon.is_visible():
            await scoped_icon.click(timeout=10000)
            await page.wait_for_timeout(500)
            return True
    except Exception:
        pass

    icon = page.locator(f'xpath=//mat-icon[text()="{icon_text}"]').first
    try:
        if await icon.is_visible():
            await icon.click(timeout=10000)
            await page.wait_for_timeout(500)
            return True
    except Exception:
        pass

    # Localized workspaces also expose the category as a plain span label.
    for label in labels:
        candidate = page.locator(f'xpath=//span[text()="{label}"]').first
        try:
            if await candidate.is_visible():
                await candidate.click(timeout=10000)
                await page.wait_for_timeout(500)
                return True
        except Exception:
            continue
        if await _flow_select_menu_option(page, label, exact=True):
            await page.wait_for_timeout(500)
            return True
    return False


async def _flow_select_flow_video_model(page) -> bool:
    aria_model_picker = page.locator(
        "flow-prompt-box-settings button[aria-label*='Chọn nhóm mô hình' i], "
        "flow-prompt-box-settings button[aria-label*='Select model group' i], "
        "flow-prompt-box-settings button[aria-label*='Select model family' i], "
        "flow-prompt-box-settings button[aria-label*='Choose model group' i]"
    ).first
    selected_label = page.locator(
        'xpath=//flow-prompt-box-settings/div/button/span[2]/span'
    ).first
    fallback_model_picker = page.locator(
        "xpath=//flow-prompt-box-settings/div/button"
    ).first
    try:
        use_aria_picker = bool(await aria_model_picker.count() and await aria_model_picker.is_visible())
    except Exception:
        use_aria_picker = False
    model_picker = aria_model_picker if use_aria_picker else fallback_model_picker
    expected_labels = {
        " ".join(label.split()).casefold()
        for label in FLOW_VIDEO_MODEL_LABEL_ALIASES
    }

    async def selected_model_matches() -> bool:
        # This is the current-model label in Flow's video settings. Check it
        # before opening the picker; the menu can omit the already-selected item.
        candidates = (aria_model_picker, selected_label) if use_aria_picker else (selected_label,)
        for candidate in candidates:
            try:
                if await candidate.count() and await candidate.is_visible():
                    current = " ".join((await candidate.inner_text(timeout=800)).split())
                    current = re.sub(r"\barrow_drop_down\b", "", current, flags=re.I).strip()
                    current = re.sub(r"^[^\w]+|[^\w]+$", "", current).strip()
                    if current.casefold() in expected_labels:
                        return True
            except Exception:
                pass
        return False

    if await selected_model_matches():
        return True

    # The prior implementation only searched for an Omni 1.2 option. When
    # Flow showed Omni 1.1 as the current selection, its menu was still closed,
    # so the desired option did not exist in the visible DOM to click.
    try:
        if await model_picker.count() and await model_picker.is_visible() and await model_picker.is_enabled():
            await model_picker.click(timeout=10000)
            await page.wait_for_timeout(350)
    except Exception:
        pass

    # Prefer the current Flow menu layout supplied for Omni 1.2 Flash, then
    # fall back to the label-based picker for other localized DOM variants.
    exact_option = page.locator(
        'xpath=//flow-menu-item[1]/button/span/span/span[2]/span[text()="Omni 1.2 Flash"]'
    ).first
    clicked = False
    try:
        if await exact_option.count() and await exact_option.is_visible():
            await exact_option.click(timeout=10000)
            clicked = True
    except Exception:
        try:
            if await exact_option.count() and await exact_option.is_visible():
                await exact_option.click(timeout=10000, force=True)
                clicked = True
        except Exception:
            pass

    if not clicked:
        for model_label in FLOW_VIDEO_MODEL_LABEL_ALIASES:
            clicked = await _flow_select_menu_option(
                page,
                model_label,
                exact=True,
                timeout_ms=3000,
            )
            if clicked:
                break
    if not clicked:
        return False

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if await selected_model_matches():
            return True
        await page.wait_for_timeout(200)
    return False


async def _flow_toggle_controls_checked(controls) -> bool:
    """Return True if any control in the toggle pair reports checked/selected."""
    for control in controls:
        try:
            state_values = [
                str(await control.get_attribute(attribute) or "").casefold()
                for attribute in ("aria-checked", "aria-pressed", "checked", "data-state")
            ]
            class_name = str(await control.get_attribute("class") or "").casefold()
            if any(value in {"true", "checked", "selected"} for value in state_values) or (
                "mat-button-toggle-checked" in class_name
            ):
                return True
        except Exception:
            continue
    return False


async def _flow_select_settings_toggle(
    page,
    matcher,
    *,
    legacy_selectors: tuple[str, ...] = (),
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> bool:
    """Select a Flow settings mat-button-toggle by semantic icon/text, never dynamic IDs."""
    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000
    while True:
        toggles = page.locator("flow-prompt-box-settings mat-button-toggle")
        try:
            toggle_count = await toggles.count()
        except Exception:
            toggle_count = 0

        for index in range(toggle_count):
            toggle = toggles.nth(index)
            try:
                if not await toggle.is_visible():
                    continue
                icon = toggle.locator("mat-icon").first
                icon_text = (
                    " ".join((await icon.inner_text(timeout=500)).split()).casefold()
                    if await icon.count()
                    else ""
                )
                toggle_text = " ".join((await toggle.inner_text(timeout=800)).split())
                # Never click Image/Video mode category toggles inside ratio/count pickers.
                plain_label = re.sub(r"^(?:image|videocam)\s+", "", toggle_text, flags=re.I).strip()
                if icon_text in {"image", "videocam"} or re.fullmatch(
                    r"(?:image|images|hình\s*ảnh|video|video\s+generation)",
                    plain_label,
                    re.I,
                ):
                    continue
                if not matcher(icon_text, toggle_text):
                    continue

                inner_button = toggle.locator("button").first
                has_button = bool(await inner_button.count() and await inner_button.is_visible())
                control = inner_button if has_button else toggle
                state_controls = [control, toggle] if control is not toggle else [toggle]
                if await _flow_toggle_controls_checked(state_controls):
                    return True
                if not await control.is_enabled():
                    continue
                try:
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS)
                except Exception:
                    await page.wait_for_timeout(250)
                    if not await control.is_visible() or not await control.is_enabled():
                        continue
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                await page.wait_for_timeout(200)
                return True
            except Exception:
                continue

        for selector in legacy_selectors:
            locator = page.locator(selector).first
            try:
                if not await locator.count() or not await locator.is_visible():
                    continue
                button = locator.locator("xpath=ancestor::button[1]")
                control = button if await button.count() and await button.is_visible() else locator
                toggle = control.locator("xpath=ancestor::mat-button-toggle[1]")
                state_controls = [control]
                if await toggle.count():
                    state_controls.append(toggle)
                if await _flow_toggle_controls_checked(state_controls):
                    return True
                if not await control.is_enabled():
                    continue
                try:
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS)
                except Exception:
                    await page.wait_for_timeout(250)
                    if not await control.is_visible() or not await control.is_enabled():
                        continue
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                await page.wait_for_timeout(200)
                return True
            except Exception:
                continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))


async def _flow_select_video_ratio(page, ratio: str, *, timeout_ms: int = FLOW_ACTION_TIMEOUT_MS) -> bool:
    normalized_ratio = str(ratio or "").strip()
    ratio_specs = {
        "16:9": (
            "crop_16_9",
            re.compile(r"(?<!\d)16\s*:\s*9(?!\d)"),
            ('xpath=//flow-prompt-box-settings//mat-icon[text()="crop_16_9"]',),
        ),
        "9:16": (
            "crop_9_16",
            re.compile(r"(?<!\d)9\s*:\s*16(?!\d)"),
            ('xpath=//flow-prompt-box-settings//mat-icon[text()="crop_9_16"]',),
        ),
    }
    spec = ratio_specs.get(normalized_ratio)
    if spec is None:
        return False
    expected_icon, text_pattern, legacy_selectors = spec
    return await _flow_select_settings_toggle(
        page,
        lambda icon_text, toggle_text: icon_text == expected_icon or bool(text_pattern.search(toggle_text)),
        legacy_selectors=legacy_selectors,
        timeout_ms=timeout_ms,
    )


_FLOW_DURATION_CONTEXT_RE = re.compile(
    r"duration|length|time|độ dài|thời lượng|giây|seconds?",
    re.I,
)
_FLOW_DURATION_OPTION_RE = re.compile(
    r"(?<!\d)(?:[3-9]|1[0-5])\s*(?:s|sec(?:ond)?s?|giây)\b",
    re.I,
)
_FLOW_DISPLAYED_DURATION_RE = re.compile(
    r"(?:duration|length|độ dài|thời lượng)\s*:?\s*(\d+)\s*(?:s|sec(?:ond)?s?|giây)\b",
    re.I,
)


def _parse_flow_int(raw, default: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, str) and not raw.strip():
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


async def _flow_read_slider_state(slider) -> dict:
    details = await slider.evaluate(
        """element => {
            const firstNonEmpty = (...values) => {
                for (const value of values) {
                    if (value !== null && value !== undefined && String(value).trim() !== '') {
                        return String(value);
                    }
                }
                return '';
            };
            return {
                tag: element.tagName.toLowerCase(),
                type: (element.getAttribute('type') || element.type || '').toLowerCase(),
                label: element.getAttribute('aria-label') || element.getAttribute('title') || '',
                valueText: element.getAttribute('aria-valuetext') || '',
                ariaValuenow: element.getAttribute('aria-valuenow') ?? '',
                domValue: element.value !== undefined && element.value !== null ? String(element.value) : '',
                min: firstNonEmpty(element.getAttribute('aria-valuemin'), element.min),
                max: firstNonEmpty(element.getAttribute('aria-valuemax'), element.max),
                step: element.getAttribute('step') || '1',
                inSettings: !!element.closest('flow-prompt-box-settings'),
                context: [
                    element.parentElement?.innerText,
                    element.parentElement?.parentElement?.innerText,
                    element.parentElement?.parentElement?.parentElement?.innerText,
                ].filter(Boolean).join(' ')
            };
        }"""
    )
    tag = str(details.get("tag") or "").lower()
    slider_type = str(details.get("type") or "").lower()
    dom_value = str(details.get("domValue") or "")
    aria_valuenow = str(details.get("ariaValuenow") or "")
    value_text = str(details.get("valueText") or "")
    if tag == "input" and dom_value != "":
        raw_live = dom_value
    elif aria_valuenow != "":
        raw_live = aria_valuenow
    elif dom_value != "":
        raw_live = dom_value
    else:
        numeric_text = re.search(r"-?\d+(?:\.\d+)?", value_text)
        raw_live = numeric_text.group(0) if numeric_text else ""
    live_value = _parse_flow_int(raw_live, 0)
    combined_context = " ".join(
        (str(details.get("label") or ""), value_text, str(details.get("context") or ""))
    )
    displayed_match = _FLOW_DISPLAYED_DURATION_RE.search(combined_context)
    displayed_seconds = int(displayed_match.group(1)) if displayed_match else None
    minimum = _parse_flow_int(details.get("min"), 3)
    maximum = _parse_flow_int(details.get("max"), 15)
    step = max(1, _parse_flow_int(details.get("step"), 1))
    return {
        "tag": tag,
        "type": slider_type,
        "label": str(details.get("label") or ""),
        "value_text": value_text,
        "aria_valuenow": aria_valuenow,
        "dom_value": dom_value,
        "live_value": live_value,
        "min": minimum,
        "max": maximum,
        "step": step,
        "in_settings": bool(details.get("inSettings")),
        "context": str(details.get("context") or ""),
        "combined_context": combined_context,
        "displayed_seconds": displayed_seconds,
    }


def _flow_slider_matches(state: dict, slider_target: int, target_seconds: int) -> bool:
    if state["live_value"] != slider_target:
        return False
    displayed = state.get("displayed_seconds")
    return displayed is None or displayed == target_seconds


async def _flow_try_slider_duration(page, target: int) -> tuple[bool, list[dict]]:
    scoped = page.locator(
        "flow-prompt-box-settings input[type='range'], flow-prompt-box-settings [role='slider']"
    )
    visible_sliders = []
    for index in range(await scoped.count()):
        candidate = scoped.nth(index)
        try:
            if await candidate.is_visible():
                visible_sliders.append(candidate)
        except Exception:
            continue
    if not visible_sliders:
        global_sliders = page.locator("input[type='range'], [role='slider']")
        for index in range(await global_sliders.count()):
            candidate = global_sliders.nth(index)
            try:
                if await candidate.is_visible():
                    visible_sliders.append(candidate)
            except Exception:
                continue

    slider_diagnostics: list[dict] = []
    for slider in visible_sliders:
        try:
            state = await _flow_read_slider_state(slider)
            has_duration_context = bool(
                _FLOW_DURATION_CONTEXT_RE.search(state["combined_context"])
            )
            minimum = state["min"]
            maximum = state["max"]
            step = state["step"]
            if state["displayed_seconds"] is not None:
                slider_offset = state["displayed_seconds"] - state["live_value"]
            elif minimum == 0 and maximum == 12:
                slider_offset = 3
            else:
                slider_offset = 0
            slider_target = target - slider_offset
            diagnostic = {
                "tag": state["tag"],
                "type": state["type"],
                "value": state["live_value"],
                "domValue": state["dom_value"],
                "ariaValuenow": state["aria_valuenow"],
                "valueText": state["value_text"],
                "min": minimum,
                "max": maximum,
                "displayedDuration": state["displayed_seconds"],
                "sliderOffset": slider_offset,
                "sliderTarget": slider_target,
                "context": state["context"][:180],
            }
            slider_diagnostics.append(diagnostic)
            if not has_duration_context and not (
                state["in_settings"] and len(visible_sliders) == 1
            ):
                continue
            if (
                slider_target < minimum
                or slider_target > maximum
                or (slider_target - minimum) % step
            ):
                continue
            if _flow_slider_matches(state, slider_target, target):
                return True, slider_diagnostics

            # Strategy 1: relative keyboard stepping from current position (never Home).
            await slider.focus()
            max_iterations = min(24, ((maximum - minimum) // step) + 4)
            for _ in range(max_iterations):
                if _flow_slider_matches(state, slider_target, target):
                    return True, slider_diagnostics
                delta = slider_target - state["live_value"]
                if delta == 0:
                    await page.wait_for_timeout(150)
                    state = await _flow_read_slider_state(slider)
                    if _flow_slider_matches(state, slider_target, target):
                        return True, slider_diagnostics
                    break
                key = "ArrowRight" if delta > 0 else "ArrowLeft"
                press_count = max(1, abs(delta) // step)
                prev_live = state["live_value"]
                for _ in range(press_count):
                    await slider.press(key, timeout=FLOW_ACTION_TIMEOUT_MS)
                await page.wait_for_timeout(150)
                state = await _flow_read_slider_state(slider)
                if _flow_slider_matches(state, slider_target, target):
                    return True, slider_diagnostics
                if (
                    state["live_value"] == prev_live
                    or abs(slider_target - state["live_value"]) >= abs(slider_target - prev_live)
                ):
                    break

            # Strategy 2 & 3: native fill() and JS value setter for <input type="range">.
            if state["tag"] == "input" and state["type"] == "range":
                try:
                    await slider.fill(str(slider_target), timeout=FLOW_ACTION_TIMEOUT_MS)
                    await page.wait_for_timeout(200)
                    state = await _flow_read_slider_state(slider)
                    if _flow_slider_matches(state, slider_target, target):
                        return True, slider_diagnostics
                except Exception:
                    pass

                await slider.evaluate(
                    """(element, value) => {
                        const setter = Object.getOwnPropertyDescriptor(
                            HTMLInputElement.prototype, 'value'
                        )?.set;
                        if (setter) {
                            setter.call(element, String(value));
                        } else {
                            element.value = String(value);
                        }
                        element.dispatchEvent(new Event('input', { bubbles: true }));
                        element.dispatchEvent(new Event('change', { bubbles: true }));
                    }""",
                    slider_target,
                )
                await page.wait_for_timeout(200)
                state = await _flow_read_slider_state(slider)
                if _flow_slider_matches(state, slider_target, target):
                    return True, slider_diagnostics

            # Strategy 4: pointer track click + arrow fine-tune.
            if maximum > minimum:
                box = await slider.bounding_box()
                if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                    ratio = max(0.0, min(1.0, (slider_target - minimum) / (maximum - minimum)))
                    click_x = box["x"] + box["width"] * ratio
                    click_y = box["y"] + box["height"] / 2
                    await page.mouse.click(click_x, click_y)
                    await page.wait_for_timeout(200)
                    state = await _flow_read_slider_state(slider)
                    if _flow_slider_matches(state, slider_target, target):
                        return True, slider_diagnostics
                    if abs(slider_target - state["live_value"]) <= 3:
                        for _ in range(4):
                            delta = slider_target - state["live_value"]
                            if delta == 0:
                                break
                            key = "ArrowRight" if delta > 0 else "ArrowLeft"
                            await slider.press(key, timeout=FLOW_ACTION_TIMEOUT_MS)
                            await page.wait_for_timeout(150)
                            state = await _flow_read_slider_state(slider)
                            if _flow_slider_matches(state, slider_target, target):
                                return True, slider_diagnostics

            diagnostic.update({
                "value": state["live_value"],
                "domValue": state["dom_value"],
                "ariaValuenow": state["aria_valuenow"],
                "valueText": state["value_text"],
                "displayedDuration": state["displayed_seconds"],
            })
        except Exception:
            continue
    return False, slider_diagnostics


async def _flow_select_discrete_video_duration(
    page,
    target_pattern: re.Pattern,
    bare_target_pattern: re.Pattern,
) -> bool:
    selector_groups = (
        "flow-prompt-box-settings button, flow-prompt-box-settings mat-button-toggle, "
        "flow-prompt-box-settings mat-radio-button, flow-prompt-box-settings span, "
        ".cdk-overlay-pane button, .cdk-overlay-pane [role='button'], "
        ".cdk-overlay-pane [role='option'], .cdk-overlay-pane [role='radio'], "
        ".cdk-overlay-pane [role='menuitem']",
        "button, [role='button'], [role='option'], [role='radio'], [role='menuitem'], [role='combobox']",
    )
    for selector in selector_groups:
        controls = page.locator(selector)
        for index in range(await controls.count()):
            locator = controls.nth(index)
            try:
                if not await locator.is_visible():
                    continue
                tag_name = str(await locator.evaluate("element => element.tagName.toLowerCase()"))
                label_parts = [
                    str(await locator.get_attribute("aria-label") or ""),
                    str(await locator.get_attribute("title") or ""),
                    str(await locator.get_attribute("aria-valuetext") or ""),
                    str(await locator.get_attribute("data-value") or ""),
                    str(await locator.inner_text(timeout=800) or ""),
                ]
                label = " ".join(label_parts).strip()
                context = await locator.evaluate(
                    "element => ({"
                    "inSettings: !!element.closest('flow-prompt-box-settings'),"
                    "text: [element.parentElement, element.parentElement?.parentElement, "
                    "element.parentElement?.parentElement?.parentElement]"
                    ".map(node => (node?.innerText || '').replace(/\\s+/g, ' ').trim())"
                    ".filter(Boolean).join(' ')"
                    "})"
                )
                context_text = str(context.get("text") or "")
                in_settings = bool(context.get("inSettings"))
                has_duration_context = bool(_FLOW_DURATION_CONTEXT_RE.search(context_text))
                has_duration_options = len(_FLOW_DURATION_OPTION_RE.findall(context_text)) > 1
                bare_target = any(
                    bare_target_pattern.fullmatch(part.strip())
                    for part in label_parts
                    if part.strip()
                )
                if not target_pattern.search(label) and not (
                    bare_target and (has_duration_context or has_duration_options)
                ):
                    continue
                # Flow sometimes renders duration choices in a Material/CDK
                # overlay outside flow-prompt-box-settings. Only accept those
                # global matches when their surrounding group identifies time.
                if not in_settings and not (has_duration_context or has_duration_options):
                    continue

                control = locator
                if tag_name == "span":
                    button = locator.locator("xpath=ancestor::button[1]")
                    if await button.count() and await button.is_visible():
                        control = button
                    else:
                        toggle = locator.locator("xpath=ancestor::mat-button-toggle[1]")
                        if not await toggle.count() or not await toggle.is_visible():
                            continue
                        control = toggle

                state_controls = [control]
                toggle = control.locator("xpath=ancestor::mat-button-toggle[1]")
                if await toggle.count():
                    state_controls.append(toggle)
                selected = False
                for state_control in state_controls:
                    state_values = [
                        str(await state_control.get_attribute(attribute) or "").casefold()
                        for attribute in (
                            "aria-checked",
                            "aria-pressed",
                            "aria-selected",
                            "checked",
                            "data-state",
                        )
                    ]
                    class_name = str(await state_control.get_attribute("class") or "").casefold()
                    if any(
                        value in {"true", "checked", "selected"} for value in state_values
                    ) or ("mat-button-toggle-checked" in class_name):
                        selected = True
                        break
                if selected:
                    return True
                if not await control.is_enabled():
                    continue

                try:
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS)
                except Exception:
                    await page.wait_for_timeout(250)
                    if not await control.is_visible() or not await control.is_enabled():
                        continue
                    await control.click(timeout=FLOW_ACTION_TIMEOUT_MS, force=True)
                await page.wait_for_timeout(250)
                return True
            except Exception:
                continue
    return False


async def _flow_select_video_duration(
    page,
    duration: int,
    *,
    task_id: str = "",
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> bool:
    target = int(duration or 0)
    if target not in FLOW_VIDEO_DURATIONS:
        return False

    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000
    target_pattern = re.compile(
        rf"(?<!\d){target}\s*(?:s|sec(?:ond)?s?|giây)\b",
        re.I,
    )
    bare_target_pattern = re.compile(
        rf"^\s*(?:(?:duration|length|time|độ dài|thời lượng)\s*)?{target}"
        rf"(?:\s*(?:s|sec(?:ond)?s?|giây))?\s*$",
        re.I,
    )
    while True:
        matched_slider, slider_diagnostics = await _flow_try_slider_duration(page, target)
        if matched_slider:
            return True

        if await _flow_select_discrete_video_duration(
            page, target_pattern, bare_target_pattern
        ):
            return True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                visible_controls = await page.locator(
                    "flow-prompt-box-settings button, flow-prompt-box-settings mat-button-toggle, "
                    "flow-prompt-box-settings mat-radio-button, flow-prompt-box-settings span"
                ).evaluate_all(
                    "elements => elements.map(element => {"
                    "const style = getComputedStyle(element);"
                    "const rect = element.getBoundingClientRect();"
                    "return {tag: element.tagName.toLowerCase(), id: element.id || '', "
                    "aria: element.getAttribute('aria-label') || '', "
                    "className: element.getAttribute('class') || '', "
                    "ariaChecked: element.getAttribute('aria-checked') || '', "
                    "ariaPressed: element.getAttribute('aria-pressed') || '', "
                    "text: (element.innerText || '').trim().slice(0, 50), "
                    "visible: style.display !== 'none' && style.visibility !== 'hidden' "
                    "&& rect.width > 0 && rect.height > 0};"
                    "}).filter(item => item.visible).slice(0, 30)"
                )
            except Exception:
                visible_controls = []
            print(
                f"[flow] duration option timed out task={task_id or 'unknown'} "
                f"target={duration}s visible_settings_controls="
                f"{json.dumps(visible_controls, ensure_ascii=False)[:1800]} "
                f"visible_sliders={json.dumps(slider_diagnostics, ensure_ascii=False)[:1200]}",
                flush=True,
            )
            return False
        await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))


async def _flow_select_video_output_count(
    page,
    *,
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> bool:
    return await _flow_select_settings_toggle(
        page,
        lambda icon_text, toggle_text: bool(re.fullmatch(r"x\s*1", toggle_text, re.I)),
        legacy_selectors=('xpath=//flow-prompt-box-settings//span[normalize-space(.)="x1"]',),
        timeout_ms=timeout_ms,
    )


async def _flow_video_settings_controls_visible(page) -> bool:
    controls = page.locator(
        "flow-prompt-box-settings button, flow-prompt-box-settings mat-button-toggle, "
        "flow-prompt-box-settings mat-radio-button, flow-prompt-box-settings span"
    )
    try:
        for index in range(await controls.count()):
            if await controls.nth(index).is_visible():
                return True
    except Exception:
        return False
    return False


async def _flow_keep_window_minimized(context_or_page) -> None:
    if not config.HIDE_RENDER_WINDOWS or context_or_page is None:
        return
    context = (
        context_or_page
        if callable(getattr(context_or_page, "new_cdp_session", None))
        else getattr(context_or_page, "context", None)
    )
    if context is None or not callable(getattr(context, "new_cdp_session", None)):
        return
    try:
        await _minimize_render_window(context, reset_bounds=False)
    except Exception:
        pass


async def _flow_bring_page_to_front(page, *, force: bool = False) -> None:
    if config.HIDE_RENDER_WINDOWS and not force:
        return
    bring_to_front = getattr(page, "bring_to_front", None)
    if callable(bring_to_front):
        try:
            await bring_to_front()
        except Exception:
            pass


async def _flow_video_step_pause(
    page,
    *,
    min_ms: int | None = None,
    max_ms: int | None = None,
) -> int:
    low = FLOW_VIDEO_STEP_DELAY_MIN_MS if min_ms is None else max(0, int(min_ms))
    high = FLOW_VIDEO_STEP_DELAY_MAX_MS if max_ms is None else max(low, int(max_ms))
    if high <= 0:
        return 0
    delay_ms = random.randint(low, high) if high > low else low
    if delay_ms > 0:
        await page.wait_for_timeout(delay_ms)
    return delay_ms


async def _flow_click_settings_button(page, button) -> bool:
    if button is None:
        return False
    await _flow_bring_page_to_front(page)
    try:
        await button.click(timeout=FLOW_ACTION_TIMEOUT_MS)
        return True
    except Exception:
        if await _flow_video_settings_controls_visible(page):
            return True
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(200)
    except Exception:
        pass
    button, _ = await _flow_find_settings_button(page)
    if button is None:
        return await _flow_video_settings_controls_visible(page)
    try:
        await button.click(timeout=5000)
        return True
    except Exception:
        if await _flow_video_settings_controls_visible(page):
            return True
        try:
            if await button.is_visible() and await button.is_enabled():
                await button.click(force=True, timeout=5000)
                return True
        except Exception:
            pass
    return await _flow_video_settings_controls_visible(page)


async def _flow_ensure_video_settings_open(
    page,
    settings_button=None,
    *,
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> bool:
    if await _flow_video_settings_controls_visible(page):
        return await _flow_select_settings_category(page, "video")

    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000
    last_label = ""
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        if await _flow_video_settings_controls_visible(page):
            return await _flow_select_settings_category(page, "video")
        await _flow_bring_page_to_front(page)
        if attempt == 1 and settings_button is not None:
            button = settings_button
        else:
            if attempt > 1:
                try:
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(250)
                except Exception:
                    pass
            button, last_label = await _flow_find_settings_button(page)
        if button is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))
            continue

        clicked = await _flow_click_settings_button(page, button)
        if not clicked and attempt == max_attempts:
            try:
                if await button.is_visible() and await button.is_enabled():
                    await button.evaluate("el => el.click()")
                    clicked = True
            except Exception:
                pass
        if not clicked:
            continue

        wait_until = min(deadline, time.monotonic() + 2.5)
        while True:
            if await _flow_video_settings_controls_visible(page):
                return await _flow_select_settings_category(page, "video")
            remaining_attempt = wait_until - time.monotonic()
            if remaining_attempt <= 0:
                break
            await page.wait_for_timeout(min(200, max(1, int(remaining_attempt * 1000))))

        if attempt == max_attempts:
            try:
                if await button.is_visible() and await button.is_enabled():
                    await button.evaluate("el => el.click()")
                    await page.wait_for_timeout(300)
                    if await _flow_video_settings_controls_visible(page):
                        return await _flow_select_settings_category(page, "video")
            except Exception:
                pass
        if time.monotonic() >= deadline:
            break

    print(
        f"[flow] video settings did not open url={str(getattr(page, 'url', '') or '')[:180]} "
        f"button_label={last_label[:120]!r}",
        flush=True,
    )
    return False


async def _flow_configure_video_generation(
    page,
    ratio: str,
    duration: int,
    resolution: str,
    task_id: str = "",
):
    button, _ = await _flow_wait_for_settings_button(page, timeout_ms=3000)
    if button is None:
        await _flow_activate_direct_command(page, "video")
        button, _ = await _flow_wait_for_settings_button(page)
    if button is None:
        raise RuntimeError("Không tìm thấy nút cấu hình tạo video trong Google Flow")

    if not await _flow_click_settings_button(page, button):
        raise RuntimeError("Không mở được phần cấu hình video trong Google Flow")
    await _flow_video_step_pause(page)
    if not await _flow_select_settings_category(page, "video"):
        if not await _flow_ensure_video_settings_open(page):
            await page.keyboard.press("Escape")
            raise RuntimeError("Google Flow không hiển thị lựa chọn Video")
    model_selected = await _flow_select_flow_video_model(page)
    if not model_selected:
        await page.keyboard.press("Escape")
        raise RuntimeError(
            f"Google Flow chưa chọn hoặc chưa xác nhận được model {FLOW_VIDEO_MODEL_LABEL}"
        )
    await _flow_video_step_pause(page)

    button, current_text = await _flow_wait_for_settings_button(page)
    if button is None:
        raise RuntimeError("Không đọc được lựa chọn model video trong Google Flow")
    if not await _flow_ensure_video_settings_open(page, button):
        await page.keyboard.press("Escape")
        raise RuntimeError("Không mở được phần cấu hình video trong Google Flow")
    if ratio.casefold() not in current_text.casefold() and not await _flow_select_video_ratio(page, ratio):
        await page.keyboard.press("Escape")
        raise RuntimeError(f"Google Flow không hiển thị tỷ lệ {ratio}")
    await _flow_video_step_pause(page)

    if not await _flow_ensure_video_settings_open(page):
        await page.keyboard.press("Escape")
        raise RuntimeError("Không mở được phần cấu hình video trong Google Flow")
    await _flow_select_video_option(
        page,
        setting_name="độ phân giải",
        target_pattern=re.compile(rf"\b{re.escape(resolution[:-1])}\s*p\b", re.I),
        current_pattern=re.compile(r"\b(?:360|720|1080)\s*p\b|\b4k\b", re.I),
        required=False,
    )
    await _flow_video_step_pause(page)
    if not await _flow_ensure_video_settings_open(page):
        await page.keyboard.press("Escape")
        raise RuntimeError("Không mở được phần cấu hình video trong Google Flow")
    if not await _flow_select_video_duration(page, duration, task_id=task_id):
        await page.keyboard.press("Escape")
        raise RuntimeError(f"Google Flow không hiển thị thời lượng {duration}s")
    await _flow_video_step_pause(page)
    if not await _flow_ensure_video_settings_open(page):
        await page.keyboard.press("Escape")
        raise RuntimeError("Không mở được phần cấu hình video trong Google Flow")
    if not await _flow_select_video_output_count(page):
        await page.keyboard.press("Escape")
        raise RuntimeError("Google Flow không hiển thị lựa chọn số lượng video x1")
    if not await _flow_select_settings_category(page, "video"):
        await page.keyboard.press("Escape")
        raise RuntimeError("Google Flow đã chuyển khỏi chế độ Video trong quá trình cấu hình")
    await page.keyboard.press("Escape")
    await _flow_video_step_pause(page)
    _, configured_summary = await _flow_find_settings_button(page)
    if _flow_summary_indicates_image_mode(configured_summary):
        raise RuntimeError(f"Google Flow đang ở chế độ tạo ảnh thay vì Video ({configured_summary[:80]})")


async def _flow_select_video_reference_mode(page, mode: str, *, required: bool = False) -> bool:
    normalized_mode = str(mode or "ingredients").strip().casefold()
    mode_config = {
        "ingredients": ("chrome_extension", "Ingredients/References"),
        "frames": ("crop_free", "Frames"),
    }
    config = mode_config.get(normalized_mode)
    if config is None:
        raise RuntimeError("Kiểu ảnh tham chiếu Flow không hợp lệ")
    icon_text, mode_label = config

    async def click_mode_icon() -> bool:
        icons = page.locator(f'xpath=//mat-icon[text()="{icon_text}"]')
        for index in range(await icons.count()):
            icon = icons.nth(index)
            try:
                if not await icon.is_visible():
                    continue
                button = icon.locator("xpath=ancestor::button[1]")
                target = button if await button.count() and await button.is_visible() and await button.is_enabled() else icon
                await target.click(timeout=10000)
                await page.wait_for_timeout(350)
                return True
            except Exception:
                continue
        return False

    if await click_mode_icon():
        return True

    # On a fresh project the Ingredients/References and Frames selectors can
    # be inside the add-component menu. Open its dedicated add control first.
    add_icon = page.locator('xpath=//flow-add-menu/div/button/mat-icon[text()="add"]').first
    try:
        if await add_icon.is_visible():
            add_button = add_icon.locator("xpath=ancestor::button[1]")
            target = add_button if await add_button.count() and await add_button.is_visible() else add_icon
            await target.click(timeout=10000)
            await page.wait_for_timeout(350)
    except Exception:
        pass
    if await click_mode_icon():
        return True

    if normalized_mode == "ingredients":
        reference_ingredients = page.locator(
            "flow-prompt-box flow-ingredient-bar flow-ingredient-chip.reference-ingredient-chip"
        )
        if await reference_ingredients.count():
            # Current Flow projects can expose selected Ingredients as chips
            # without showing the legacy chrome_extension mode icon.
            return True
        frames_icons = page.locator('xpath=//mat-icon[text()="crop_free"]')
        for index in range(await frames_icons.count()):
            try:
                if await frames_icons.nth(index).is_visible():
                    await page.keyboard.press("Escape")
                    raise RuntimeError(
                        "Google Flow chỉ hiển thị Frames, không chọn được Ingredients/References"
                    )
            except RuntimeError:
                raise
            except Exception:
                continue
        # Some recent Flow projects use Ingredients by default without a
        # visible mode control. Keep that provider default when no alternative
        # selector is exposed.
        await page.keyboard.press("Escape")
        return False

    await page.keyboard.press("Escape")
    if required:
        raise RuntimeError(
            f"Google Flow không hiển thị lựa chọn {mode_label} ({icon_text})"
        )
    return False


async def _flow_image_sources(page, *, include_unloaded: bool = False) -> set[str]:
    try:
        values = await page.locator("img").evaluate_all(
            "elements => elements.map(image => ({"
            "src: image.currentSrc || image.src || image.getAttribute('data-src') || '',"
            "width: image.naturalWidth || 0, height: image.naturalHeight || 0"
            "})).filter(image => image.src && (image.width >= 128 && image.height >= 128 || "
            + ("true" if include_unloaded else "false") + "))"
        )
    except Exception:
        return set()
    return {
        str(item.get("src") or "") for item in values
        if str(item.get("src") or "").startswith(("http://", "https://", "blob:"))
    }


async def _flow_video_sources(page) -> set[str]:
    try:
        values = await page.locator("video, video source, a[href*='.mp4'], a[download]").evaluate_all(
            "elements => elements.flatMap(element => ["
            "element.currentSrc || '', element.src || '', element.getAttribute('src') || '',"
            "element.href || '', element.getAttribute('href') || ''"
            "]).filter(Boolean)"
        )
    except Exception:
        return set()
    return {
        str(value).strip() for value in values
        if str(value).strip().startswith(("http://", "https://", "blob:"))
    }


FLOW_VIDEO_TILE_SELECTOR = (
    "flow-video-tile, flow-video-result, flow-result-card:has(video), "
    "button:has-text('play_circle'), [role='button']:has-text('play_circle')"
)
FLOW_VIDEO_MORE_SELECTOR = (
    "button[aria-label='Tuỳ chọn khác'], button[aria-label='Tùy chọn khác'], "
    "button[aria-label='More options'], button[aria-label='More actions']"
)


async def _flow_video_result_cards(page) -> dict[tuple[str, int], tuple[object, bool]]:
    """Snapshot rendered tiles, including placeholders that are still processing."""
    tiles = page.locator(FLOW_VIDEO_TILE_SELECTOR)
    values = await tiles.evaluate_all(r"""tiles => tiles.flatMap((tile, index) => {
        const legacy = tile.matches('button, [role="button"]');
        if (legacy && tile.closest('flow-video-tile, flow-video-result, flow-result-card:has(video)')) return [];
        if (!legacy && tiles.some(other => other !== tile && tile.contains(other)
            && !other.matches('button, [role="button"]'))) return [];
        const footer = legacy ? tile : tile.querySelector('button.footer-left');
        const hasPlayer = !!tile.querySelector('video, flow-video-hotbar');
        const asset = tile.closest('[data-asset-id], [data-media-id], [data-generation-id]');
        const id = asset?.getAttribute('data-asset-id') || asset?.getAttribute('data-media-id')
            || asset?.getAttribute('data-generation-id') || tile.id;
        const label = (footer?.innerText || footer?.getAttribute('aria-label')
            || tile.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        const visible = tile.getClientRects().length > 0 && getComputedStyle(tile).visibility !== 'hidden';
        if (legacy && (!/\bplay_circle\b/i.test(label) || label.length <= 24)) return [];
        const ready = visible && (hasPlayer || (!!footer && !footer.disabled
            && footer.getAttribute('aria-disabled') !== 'true'));
        return [{index, key: id ? 'id:' + id : 'label:' + label, ready}];
    })""")
    occurrences: dict[str, int] = {}
    cards = {}
    for item in values:
        key = item["key"]
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        cards[(key, occurrence)] = (tiles.nth(item["index"]), item["ready"])
    return cards


async def _find_visible_more_menu(page, card):
    menus = (
        page.locator("flow-video-hotbar").locator(FLOW_VIDEO_MORE_SELECTOR)
        if card is None
        else card.locator(FLOW_VIDEO_MORE_SELECTOR)
    )
    visible = []
    for index in range(await menus.count()):
        menu = menus.nth(index)
        if await menu.is_visible() and await menu.is_enabled():
            visible.append(menu)
    if len(visible) == 1:
        return visible[0]
    if card is not None and not visible:
        # Some Flow versions render the hovered tile's toolbar outside the tile.
        hotbars = page.locator("flow-video-hotbar:visible")
        if await hotbars.count() == 1:
            menus = hotbars.locator(FLOW_VIDEO_MORE_SELECTOR)
            if await menus.count() == 1 and await menus.is_visible() and await menus.is_enabled():
                return menus
    return None


async def _flow_video_card_menu(page, card):
    """Find the menu for this tile after Flow renders its hover toolbar."""
    if card is None:
        return await _find_visible_more_menu(page, None)

    await _flow_hover_tile_safely(page, card)
    menu = await _find_visible_more_menu(page, card)
    if menu is not None:
        return menu

    try:
        await card.evaluate(
            "el => { "
            "el.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true })); "
            "el.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); "
            "}"
        )
        await page.wait_for_timeout(150)
    except Exception:
        return None
    return await _find_visible_more_menu(page, card)


async def _flow_save_video(page, context, source_url: str, task_id: str) -> str:
    source = str(source_url or "").strip()
    try:
        content_type = ""
        if source.startswith("blob:"):
            blob_data = await asyncio.wait_for(page.evaluate(
                """async (url) => {
                    try {
                        const response = await fetch(url);
                        const blob = await response.blob();
                        if (!response.ok || !blob.size || blob.size > 100 * 1024 * 1024) return null;
                        return await new Promise((resolve, reject) => {
                            const reader = new FileReader();
                            reader.onload = () => resolve({
                                data: String(reader.result || "").split(",").pop(),
                                type: blob.type || ""
                            });
                            reader.onerror = reject;
                            reader.readAsDataURL(blob);
                        });
                    } catch { return null; }
                }""",
                source,
            ), timeout=90)
            if not isinstance(blob_data, dict) or not blob_data.get("data"):
                return ""
            content_type = str(blob_data.get("type") or "").casefold()
            body = base64.b64decode(str(blob_data["data"]), validate=True)
        elif source.startswith(("http://", "https://")):
            response = await context.request.get(source, timeout=90_000)
            if not response.ok:
                return ""
            content_type = str(response.headers.get("content-type") or "").casefold()
            body = await response.body()
        else:
            return ""
        is_mp4 = len(body) >= 12 and body[4:8] == b"ftyp"
        if not body or len(body) > 100 * 1024 * 1024 or ("video/" not in content_type and not is_mp4):
            return ""
        extension = ".mp4" if is_mp4 or "video/mp4" in content_type else ".webm" if "webm" in content_type else ".mp4"
        filename = "flow-" + re.sub(r"[^a-zA-Z0-9_-]", "", str(task_id)) + extension
        output_path = Path(config.DOWNLOAD_DIR).expanduser() / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(body)
        return f"{config.PUBLIC_BASE.rstrip('/')}/videos/{filename}"
    except Exception:
        return ""


async def _flow_fetch_image_bytes_in_page(page, source_url: str) -> tuple[bytes, str, str]:
    """Fetch image bytes inside the Flow page context (for blob URLs or credentialed fallback)."""
    try:
        blob_data = await asyncio.wait_for(page.evaluate(
            """async (url) => {
                try {
                    const response = await fetch(url, { credentials: "include" });
                    if (!response.ok) return { error: `http_${response.status}` };
                    const blob = await response.blob();
                    if (!blob.size) return { error: "empty_blob" };
                    if (blob.size > 100 * 1024 * 1024) return { error: "blob_too_large" };
                    return await new Promise((resolve, reject) => {
                        const reader = new FileReader();
                        reader.onload = () => resolve({
                            data: String(reader.result || "").split(",").pop(),
                            type: blob.type || ""
                        });
                        reader.onerror = () => reject(new Error("file_reader_error"));
                        reader.readAsDataURL(blob);
                    });
                } catch (err) {
                    return { error: String(err && err.message || err || "fetch_error") };
                }
            }""",
            source_url,
        ), timeout=90)
    except Exception as exc:
        return b"", "", f"page_fetch_exception:{type(exc).__name__}:{exc}"
    if not isinstance(blob_data, dict):
        return b"", "", "page_fetch_invalid_payload"
    if blob_data.get("error"):
        return b"", "", f"page_fetch:{blob_data.get('error')}"
    encoded = str(blob_data.get("data") or "")
    if not encoded:
        return b"", "", "page_fetch_empty_data"
    try:
        body = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        return b"", "", f"page_fetch_base64:{exc}"
    content_type = str(blob_data.get("type") or "").casefold()
    return body, content_type, ""


async def _flow_save_image(page, context, source_url: str, task_id: str) -> str:
    """Persist a Flow image locally so the result survives signed-URL expiry."""
    source = str(source_url or "").strip()
    if not source.startswith(("blob:", "http://", "https://")):
        print(
            f"[flow-image] save failed task={task_id} source={source[:80]} reason=unsupported_scheme",
            flush=True,
        )
        return ""
    task = re.sub(r"[^a-fA-F0-9]", "", str(task_id))
    if len(task) != 32:
        print(
            f"[flow-image] save failed task={task_id} source={source[:80]} reason=invalid_task_id",
            flush=True,
        )
        return ""

    last_reason = "unknown"
    for attempt in range(2):
        temp_path = None
        try:
            body = b""
            content_type = ""
            if source.startswith("blob:"):
                body, content_type, fetch_reason = await _flow_fetch_image_bytes_in_page(page, source)
                if not body:
                    last_reason = fetch_reason or "blob_empty"
            else:
                req_reason = ""
                try:
                    response = await context.request.get(source, timeout=90_000)
                    if not response.ok:
                        req_reason = f"context_http_{response.status}"
                    else:
                        content_type = str(response.headers.get("content-type") or "").casefold()
                        content_length = int(response.headers.get("content-length") or 0)
                        if content_length > 100 * 1024 * 1024:
                            req_reason = "context_too_large"
                        elif content_type and "image/" not in content_type:
                            req_reason = f"context_content_type:{content_type}"
                        else:
                            body = await response.body()
                            if not body:
                                req_reason = "context_empty_body"
                except Exception as exc:
                    req_reason = f"context_exception:{type(exc).__name__}:{exc}"

                if not body:
                    fallback_body, fallback_type, fallback_reason = await _flow_fetch_image_bytes_in_page(
                        page, source
                    )
                    if fallback_body:
                        body = fallback_body
                        content_type = fallback_type
                    else:
                        last_reason = f"{req_reason}|{fallback_reason}"

            if not body:
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                break
            if len(body) > 100 * 1024 * 1024:
                last_reason = "body_too_large"
                break
            if content_type and "image/" not in content_type:
                last_reason = f"invalid_content_type:{content_type}"
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                break

            output_dir = Path(config.DOWNLOAD_DIR).expanduser()
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"flow-image-{task}.png"
            temp_path = output_dir / f".flow-image-{task}.png.tmp"
            with PILImage.open(BytesIO(body)) as image:
                width, height = image.size
                if width < 128 or height < 128 or width * height > 100_000_000:
                    last_reason = f"invalid_dimensions:{width}x{height}"
                    break
                image.load()
                normalized = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                normalized.save(temp_path, format="PNG", compress_level=3)
            if not temp_path.is_file() or temp_path.stat().st_size <= 0:
                last_reason = "empty_output_file"
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                break
            os.replace(temp_path, output_path)
            temp_path = None
            return f"{config.PUBLIC_BASE.rstrip('/')}/videos/{output_path.name}"
        except Exception as exc:
            last_reason = f"save_exception:{type(exc).__name__}:{exc}"
            if attempt == 0:
                await asyncio.sleep(0.5)
                continue
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    print(
        f"[flow-image] save failed task={task_id} source={source[:80]} reason={last_reason}",
        flush=True,
    )
    return ""


def _flow_video_dimensions(path: Path) -> tuple[int, int]:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    result = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "json",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError("Không đọc được độ phân giải file Flow đã tải.")
    streams = json.loads(result.stdout or "{}").get("streams") or []
    if not streams:
        raise RuntimeError("File Flow tải xuống không có luồng video.")
    width = int(streams[0].get("width") or 0)
    height = int(streams[0].get("height") or 0)
    if width <= 0 or height <= 0:
        raise RuntimeError("Không đọc được kích thước khung hình video Flow.")
    return width, height


class _FlowDownloadResolutionError(RuntimeError):
    """Raised when Flow downloads a video smaller than the required 1080p."""


async def _flow_download_video_1080p(page, task_id: str, more_control, card=None) -> dict:
    if more_control is None and card is None:
        raise RuntimeError("Không tìm thấy menu tải bản 1080p trên thẻ video mới.")

    safe_task_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(task_id)) or uuid.uuid4().hex
    output_path = Path(config.DOWNLOAD_DIR).expanduser() / f"flow-{safe_task_id}-1080p.mp4"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    download_pattern = re.compile(r"^(?:tải xuống|download)(?:\s|$)", re.I)
    quality_pattern = re.compile(r"\b1080p\b", re.I)
    max_attempts = 3
    started_at = time.monotonic()

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            await _flow_dismiss_active_overlays(page)
            try:
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(300)
            except Exception:
                pass
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            await _flow_bring_page_to_front(page)
            active_more = more_control
            if card is not None:
                refreshed_more = await _flow_video_card_menu(page, card)
                if refreshed_more is not None:
                    active_more = refreshed_more
            if active_more is None:
                raise RuntimeError("Không tìm thấy menu tải bản 1080p trên thẻ video mới.")
            if card is None:
                try:
                    await active_more.scroll_into_view_if_needed(timeout=4000)
                except Exception:
                    pass
            try:
                await active_more.click(timeout=5000)
            except Exception:
                if card is not None:
                    await _flow_bring_page_to_front(page)
                    refreshed_more = await _flow_video_card_menu(page, card)
                    if refreshed_more is not None:
                        active_more = refreshed_more
                try:
                    await active_more.click(timeout=5000)
                except Exception:
                    if await active_more.is_visible() and await active_more.is_enabled():
                        await active_more.click(force=True, timeout=5000)
                    elif card is not None and await active_more.count() > 0:
                        await active_more.evaluate("el => el.click()")
                    else:
                        raise

            await _flow_video_step_pause(page)
            download_control = await _flow_labeled_control_in_active_overlay(page, download_pattern)
            if download_control is None:
                raise RuntimeError("Menu video Flow không có lựa chọn Tải xuống.")
            try:
                await download_control.click(timeout=5000)
            except Exception:
                await download_control.hover(timeout=4000)
            await _flow_video_step_pause(page, min_ms=1500, max_ms=2500)

            quality_control = await _flow_labeled_control_in_active_overlay(page, quality_pattern)
            if quality_control is None:
                quality_control = await _flow_labeled_control(page, quality_pattern)
            if quality_control is None:
                try:
                    await download_control.hover(timeout=4000)
                except Exception:
                    pass
                await _flow_video_step_pause(page, min_ms=1500, max_ms=2500)
                quality_control = await _flow_labeled_control_in_active_overlay(page, quality_pattern)
                if quality_control is None:
                    quality_control = await _flow_labeled_control(page, quality_pattern)
            if quality_control is None:
                raise RuntimeError("Google Flow không bật lựa chọn tải 1080p cho profile này.")

            if attempt == 1:
                download_timeout_ms = min(240_000, FLOW_VIDEO_DOWNLOAD_TIMEOUT_MS)
            else:
                elapsed_ms = int((time.monotonic() - started_at) * 1000)
                download_timeout_ms = max(120_000, FLOW_VIDEO_DOWNLOAD_TIMEOUT_MS - elapsed_ms)

            async with page.expect_download(timeout=download_timeout_ms) as download_event:
                try:
                    await quality_control.click(timeout=5000)
                except Exception:
                    if not await quality_control.is_visible() or not await quality_control.is_enabled():
                        raise
                    await quality_control.click(force=True, timeout=5000)
            download = await download_event.value
            await download.save_as(str(output_path))
            if not output_path.is_file() or output_path.stat().st_size <= 0:
                raise RuntimeError("Google Flow không tải được file 1080p.")
            width, height = await asyncio.to_thread(_flow_video_dimensions, output_path)
            if min(width, height) < 1080:
                raise _FlowDownloadResolutionError(
                    f"Flow trả về {width}×{height} thay vì 1080p; không đánh dấu job hoàn tất."
                )
            return {
                "result_url": f"{config.PUBLIC_BASE.rstrip('/')}/videos/{output_path.name}",
                "resolution": FLOW_VIDEO_DOWNLOAD_RESOLUTION,
                "width": width,
                "height": height,
            }
        except _FlowDownloadResolutionError:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except Exception as exc:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt >= max_attempts:
                raise
            print(
                f"[flow-download] retry task={task_id} attempt={attempt} err={str(exc)[:160]}",
                flush=True,
            )


async def _flow_media_sources(page, media_type: str, *, include_unloaded: bool = False) -> set[str]:
    if media_type == "video":
        return await _flow_video_sources(page)
    return await _flow_image_sources(page, include_unloaded=include_unloaded)


async def _flow_generated_image_tile_sources(page) -> list[str]:
    """Find loaded images inside generated Flow result cards, excluding ingredients."""
    tiles = page.locator("flow-image-tile")
    try:
        tile_count = await tiles.count()
    except Exception:
        return []
    result = []
    for index in range(tile_count):
        tile = tiles.nth(index)
        try:
            if not await tile.is_visible():
                continue
            reuse_prompt = tile.locator(
                "button[aria-label='Sử dụng lại câu lệnh'], "
                "button[aria-label='Reuse prompt'], "
                "button[aria-label='Use prompt again']"
            )
            if not await reuse_prompt.count():
                continue
            images = await tile.locator("img").evaluate_all(
                "elements => elements.map(image => ({"
                "src: image.currentSrc || image.src || image.getAttribute('data-src') || '',"
                "width: image.naturalWidth || 0, height: image.naturalHeight || 0"
                "})).filter(image => image.src && image.width >= 128 && image.height >= 128)"
            )
        except Exception:
            continue
        for image in images:
            source = str(image.get("src") or "").strip()
            if source.startswith(("http://", "https://", "blob:")) and source not in result:
                result.append(source)
    return result


def _flow_project_id_from_url(url: str) -> str:
    match = re.search(r"/project/([a-f0-9-]{20,40})(?:[/?#]|$)", str(url or ""), re.I)
    return match.group(1) if match else ""


async def _flow_project_links(page) -> list[str]:
    try:
        hrefs = await page.locator("a[href*='/project/']").evaluate_all(
            "elements => elements.map(element => element.href || element.getAttribute('href') || '')"
        )
    except Exception:
        return []
    result = []
    for href in hrefs:
        project_id = _flow_project_id_from_url(str(href or ""))
        if project_id and project_id not in result:
            result.append(project_id)
    return result


async def _flow_find_create_project_button(page):
    buttons = page.locator("button, [role='button']")
    try:
        candidates = await buttons.evaluate_all(
            """elements => elements.map((element, index) => {
              const style = window.getComputedStyle(element);
              return {
                index,
                visible: Boolean(element.getClientRects().length)
                  && style.visibility !== 'hidden'
                  && style.display !== 'none',
                enabled: !element.disabled
                  && element.getAttribute('aria-disabled') !== 'true',
                label: [element.innerText, element.getAttribute('aria-label'),
                  element.getAttribute('title'), element.getAttribute('data-tooltip')]
                  .filter(Boolean).join(' ').replace(/\\s+/g, ' ').toLowerCase()
              };
            })"""
        )
    except Exception:
        return None
    for candidate_data in candidates:
        if not candidate_data.get("visible") or not candidate_data.get("enabled"):
            continue
        label = str(candidate_data.get("label") or "")
        if re.search(
            r"new project|create (?:a )?project|start (?:a )?project|"
            r"dự án mới|tạo dự án",
            label,
        ):
            return buttons.nth(int(candidate_data["index"]))
    return None


async def _flow_dismiss_walkthrough(page) -> bool:
    """Dismiss Google Flow's walkthrough overlay if it is blocking clicks."""
    try:
        overlay = page.locator(".walkthrough-click-shield, .walkthrough-dialog").first
        if not (await overlay.count() and await overlay.is_visible()):
            return False
    except Exception:
        return False
    for selector in (
        ".walkthrough-dialog button:has-text('Bỏ qua')",
        ".walkthrough-dialog button:has-text('Skip')",
        ".walkthrough-dialog button[aria-label*='Đóng' i]",
        ".walkthrough-dialog button[aria-label*='Close' i]",
    ):
        try:
            btn = page.locator(selector).first
            if await btn.count() and await btn.is_visible():
                await btn.click(timeout=3000)
                await page.wait_for_timeout(400)
                return True
        except Exception:
            continue
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)
    except Exception:
        pass
    return True


async def _flow_activate_direct_command(
    page,
    media_type: str,
    *,
    account_name: str = "",
) -> bool:
    """Activate Flow's /image or /video direct slash command when present."""
    normalized = "video" if str(media_type or "").strip().casefold() == "video" else "image"
    command = "/video" if normalized == "video" else "/image"

    def _matches_mode(summary_text: str, box_text: str) -> bool:
        if normalized == "image":
            return _flow_summary_indicates_image_mode(summary_text) or (
                bool(re.search(r"\b(?:hình ảnh|image)\b", box_text, re.I))
                and not bool(re.search(r"\b(?:video|videocam|omni|veo)\b", summary_text, re.I))
            )
        return (
            not _flow_summary_indicates_image_mode(summary_text)
            and (
                bool(re.search(r"\b(?:video|omni|veo)\b", summary_text, re.I))
                or bool(re.search(r"\b(?:video|videocam)\b", box_text, re.I))
            )
        )

    async def _read_prompt_box_state() -> tuple[bool, str, str]:
        btn = page.locator("flow-base-prompt-box button.settings-trigger-button").first
        try:
            btn_vis = bool(await btn.count() and await btn.is_visible())
            summary_text = await _flow_read_control_label(btn) if btn_vis else ""
        except Exception:
            btn_vis, summary_text = False, ""
        box_text = ""
        try:
            pb = page.locator("flow-base-prompt-box").first
            if await pb.count() and await pb.is_visible():
                box_text = " ".join(str(await pb.inner_text(timeout=800) or "").split())
        except Exception:
            box_text = ""
        return btn_vis, summary_text, box_text

    btn_vis, summary_text, box_text = await _read_prompt_box_state()
    if btn_vis and _matches_mode(summary_text, box_text):
        return True

    # Remove any conflicting direct command chip before activating the target command.
    remove_chip = page.locator(
        "flow-base-prompt-box button[class*='direct-command-chip-remove'], "
        "flow-base-prompt-box button[aria-label*='Xoá lệnh' i], "
        "flow-base-prompt-box button[aria-label*='Remove command' i]"
    ).first
    try:
        if await remove_chip.count() and await remove_chip.is_visible():
            await remove_chip.click(timeout=3000)
            await page.wait_for_timeout(400)
    except Exception:
        pass

    await _flow_dismiss_walkthrough(page)
    tb = page.locator(
        "flow-base-prompt-box [role='textbox'], flow-base-prompt-box [contenteditable='true']"
    ).first
    try:
        if not (await tb.count() and await tb.is_visible()):
            return False
        try:
            await tb.click(timeout=10000)
        except Exception:
            await _flow_dismiss_walkthrough(page)
            try:
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(250)
            except Exception:
                pass
            try:
                await tb.click(timeout=6000, force=True)
            except Exception:
                eval_fn = getattr(tb, "evaluate", None)
                if callable(eval_fn):
                    await eval_fn("el => { el.focus(); el.click(); }")
                else:
                    raise
        try:
            current_tb = str(await tb.inner_text(timeout=800) or "").strip()
        except Exception:
            current_tb = ""
        if current_tb:
            await tb.fill("")
            await page.wait_for_timeout(150)
        await page.keyboard.type(command, delay=40)
    except Exception as exc:
        print(
            f"[flow-cmd] profile={account_name} cmd={command} type_failed={str(exc)[:140]}",
            flush=True,
        )
        return False

    # Never submit a bare command as a chat message on older layouts.
    selected = False
    option_deadline = time.monotonic() + 4.0
    while time.monotonic() < option_deadline:
        try:
            options = page.locator(".cdk-overlay-pane [role='option']")
            opt_count = await options.count()
            if not opt_count:
                options = page.get_by_role("option", name=re.compile(rf"^{re.escape(command)}(?:\s|$)", re.I))
                opt_count = await options.count()
            for idx in range(opt_count):
                opt = options.nth(idx)
                if not await opt.is_visible():
                    continue
                opt_text = " ".join(str(await opt.inner_text(timeout=500) or "").split()).casefold()
                if command in opt_text:
                    await opt.click(timeout=3000)
                    selected = True
                    break
            if selected:
                break
        except Exception:
            pass
        await page.wait_for_timeout(150)

    if not selected:
        await page.keyboard.press("Escape")
        if str(await tb.inner_text(timeout=800) or "").strip() == command:
            await tb.fill("")
        return False

    wait_deadline = time.monotonic() + 5.0
    while time.monotonic() < wait_deadline:
        btn_vis, summary_text, box_text = await _read_prompt_box_state()
        if btn_vis and _matches_mode(summary_text, box_text):
            print(
                f"[flow-cmd] profile={account_name} cmd={command} activated summary={summary_text[:80]!r}",
                flush=True,
            )
            return True
        await page.wait_for_timeout(200)
    return False


async def _flow_disable_agent_mode(page, *, wait_for_chip: bool = False, account_name: str = "") -> bool:
    """Keep Flow in manual mode without toggling an already unchecked chip."""
    button = page.locator("xpath=//flow-agent-mode-toggle-chip/button").first
    active_button = button
    fallback_button = None
    if wait_for_chip:
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        try:
            await button.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError:
            try:
                fallback_button = page.locator(
                    "flow-base-prompt-box button[aria-label*='Tác nhân' i], "
                    "flow-base-prompt-box button[aria-label*='Agent mode' i], "
                    "flow-base-prompt-box button[aria-label*='Agent' i]:not([aria-label*='settings' i]):not([aria-label*='cài đặt' i])"
                ).first
                if await fallback_button.count() == 1 and (await fallback_button.is_visible()) is True:
                    active_button = fallback_button
                else:
                    # Older Flow layouts do not expose the Agent toggle.
                    print(f"[flow-agent] profile={account_name} state=unavailable url={page.url}", flush=True)
                    return False
            except Exception:
                print(f"[flow-agent] profile={account_name} state=unavailable url={page.url}", flush=True)
                return False
    checked = page.locator(
        "xpath=//flow-agent-mode-toggle-chip/button[contains(@class, 'agent-mode-chip-checked') "
        "or @aria-pressed='true' or @aria-checked='true']"
    )
    is_checked = bool(await checked.count())
    use_fallback_checked = False
    if not is_checked and fallback_button is not None and active_button is fallback_button:
        try:
            pressed = str(await active_button.get_attribute("aria-pressed") or "").casefold()
            aria_checked = str(await active_button.get_attribute("aria-checked") or "").casefold()
            cls = str(await active_button.get_attribute("class") or "").casefold()
            if pressed == "true" or aria_checked == "true" or "checked" in cls or "selected" in cls:
                is_checked = True
                use_fallback_checked = True
        except Exception:
            pass
    if not is_checked:
        if wait_for_chip:
            print(f"[flow-agent] profile={account_name} before=off after=off url={page.url}", flush=True)
        return True
    try:
        try:
            await active_button.click(timeout=5000)
        except Exception:
            # Retry once with force click in case a transient tooltip/overlay intercepted the click.
            await active_button.click(timeout=5000, force=True)
        if not use_fallback_checked:
            await checked.wait_for(state="hidden", timeout=5000)
        else:
            await page.wait_for_timeout(400)
            pressed = str(await active_button.get_attribute("aria-pressed") or "").casefold()
            aria_checked = str(await active_button.get_attribute("aria-checked") or "").casefold()
            if pressed == "true" or aria_checked == "true":
                raise RuntimeError("Nút Tác nhân vẫn ở trạng thái bật sau khi click tắt")
        print(f"[flow-agent] profile={account_name} before=on after=off url={page.url}", flush=True)
        return True
    except Exception as exc:
        raise RuntimeError("Không tắt được chế độ Tác nhân/Agent của Google Flow") from exc


async def _flow_wait_for_home_ready(
    page,
    *,
    create_new: bool,
    account_name: str,
    deadline: float,
) -> tuple[list[str], object | None]:
    """Wait for Flow's home UI to render before choosing or creating a project."""
    last_project_links: list[str] = []
    switched_to_projects_tab = False
    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        page_url = str(page.url or "")

        async def read_home_state():
            await _flow_disable_agent_mode(page, account_name=account_name)
            try:
                body_text = await page.locator("body").inner_text(
                    timeout=min(1000, remaining_ms)
                )
            except Exception:
                body_text = ""
            project_links = await _flow_project_links(page)
            create_button = await _flow_find_create_project_button(page)
            return body_text, project_links, create_button

        try:
            body_text, last_project_links, create_button = await asyncio.wait_for(
                read_home_state(),
                timeout=remaining_ms / 1000,
            )
        except asyncio.TimeoutError:
            break

        if _flow_requires_sign_in(page_url, body_text):
            if account_name:
                pool.set_flow_login_status(account_name, False)
            raise RuntimeError("Profile Google chưa đăng nhập Flow")

        current_project_id = _flow_project_id_from_url(page_url)
        if not last_project_links and create_button is None and not current_project_id and not switched_to_projects_tab:
            try:
                tabs = page.locator("[role='tab']")
                for idx in range(await tabs.count()):
                    tab = tabs.nth(idx)
                    if not await tab.is_visible():
                        continue
                    tab_text = " ".join(str(await tab.inner_text(timeout=500) or "").split())
                    if re.search(r"\b(dự án|projects)\b", tab_text, re.I):
                        if str(await tab.get_attribute("aria-selected") or "").casefold() != "true":
                            await tab.click(timeout=3000)
                            switched_to_projects_tab = True
                            await page.wait_for_timeout(800)
                        break
            except Exception:
                pass
            if switched_to_projects_tab:
                continue

        if create_new:
            if create_button is not None:
                return last_project_links, create_button
        elif current_project_id or last_project_links or create_button is not None:
            return last_project_links, create_button

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        await page.wait_for_timeout(min(FLOW_HOME_READY_POLL_INTERVAL_MS, remaining_ms))

    raise RuntimeError(
        f"Không tìm thấy nút tạo dự án Flow mới sau khi chờ Flow tải tối đa {FLOW_HOME_READY_TIMEOUT_MS // 1000} giây"
    )


async def _flow_open_or_create_project(
    page,
    preferred_project_id: str = "",
    account_name: str = "",
    *,
    create_new: bool = False,
) -> str:
    project_id = str(preferred_project_id or "").strip()
    if project_id:
        await page.goto(
            f"https://flow.google.com/project/{project_id}",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await page.wait_for_timeout(1200)
        body_text = await page.locator("body").inner_text(timeout=10000)
        if _flow_requires_sign_in(str(page.url or ""), body_text):
            if account_name:
                pool.set_flow_login_status(account_name, False)
            raise RuntimeError("Profile Google chưa đăng nhập Flow")
        current_project_id = _flow_project_id_from_url(page.url)
        if current_project_id:
            if account_name:
                pool.set_flow_login_status(account_name, True)
            return current_project_id

    flow_home_deadline = time.monotonic() + (FLOW_HOME_READY_TIMEOUT_MS / 1000)
    page_url = str(page.url or "")
    parsed_page_url = urlparse(page_url)
    if (
        str(parsed_page_url.hostname or "").casefold() != "flow.google.com"
        or _flow_project_id_from_url(page_url)
        or str(parsed_page_url.path or "").strip("/")
    ):
        remaining_ms = max(1, int((flow_home_deadline - time.monotonic()) * 1000))
        try:
            await page.goto(
                "https://flow.google.com/",
                wait_until="commit",
                timeout=remaining_ms,
            )
        except Exception as exc:
            if time.monotonic() >= flow_home_deadline:
                raise RuntimeError(
                    f"Google Flow chưa tải xong trong thời gian chờ tối đa {FLOW_HOME_READY_TIMEOUT_MS // 1000} giây"
                ) from exc
            raise
    existing_project_links, create_button = await _flow_wait_for_home_ready(
        page,
        create_new=create_new,
        account_name=account_name,
        deadline=flow_home_deadline,
    )
    existing_projects = set(existing_project_links)
    current_project_id = _flow_project_id_from_url(page.url)
    if current_project_id:
        existing_projects.add(current_project_id)
    if current_project_id and not create_new:
        if account_name:
            pool.set_flow_login_status(account_name, True)
        return current_project_id
    if existing_project_links and not create_new:
        project_id = existing_project_links[0]
        await page.goto(
            f"https://flow.google.com/project/{project_id}",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await page.wait_for_timeout(1200)
        if account_name:
            pool.set_flow_login_status(account_name, True)
        return _flow_project_id_from_url(page.url) or project_id

    if create_button is None:
        raise RuntimeError(
            f"Không tìm thấy nút tạo dự án Flow mới sau khi chờ Flow tải tối đa {FLOW_HOME_READY_TIMEOUT_MS // 1000} giây"
        )

    await _flow_dismiss_walkthrough(page)
    try:
        await create_button.click(timeout=10000)
    except Exception as click_error:
        # The Flow home page can navigate right as the click throws or leave
        # its floating "New project" button covered by an overlay.
        navigated_pid = _flow_project_id_from_url(page.url)
        if not (navigated_pid and navigated_pid not in existing_projects):
            await _flow_dismiss_walkthrough(page)
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            fallback_button = None
            for _attempt in range(3):
                navigated_pid = _flow_project_id_from_url(page.url)
                if navigated_pid and navigated_pid not in existing_projects:
                    break
                fallback_button = await _flow_find_create_project_button(page)
                if fallback_button is not None:
                    break
                await page.wait_for_timeout(500)
            navigated_pid = _flow_project_id_from_url(page.url)
            if not (navigated_pid and navigated_pid not in existing_projects):
                if fallback_button is None:
                    raise RuntimeError("Google Flow không thể chọn nút tạo dự án mới") from click_error
                try:
                    await fallback_button.scroll_into_view_if_needed(timeout=5000)
                    await fallback_button.click(timeout=10000, force=True)
                except Exception as fallback_error:
                    navigated_pid = _flow_project_id_from_url(page.url)
                    if not (navigated_pid and navigated_pid not in existing_projects):
                        eval_fn = getattr(fallback_button, "evaluate", None)
                        if callable(eval_fn):
                            try:
                                await eval_fn("el => el.click()")
                            except Exception:
                                raise RuntimeError(
                                    "Google Flow không thể chọn nút tạo dự án mới sau khi thử lại"
                                ) from fallback_error
                        else:
                            raise RuntimeError(
                                "Google Flow không thể chọn nút tạo dự án mới sau khi thử lại"
                            ) from fallback_error
    for step in range(30):
        await page.wait_for_timeout(500)
        current_project_id = _flow_project_id_from_url(page.url)
        new_project_id = (
            current_project_id
            if current_project_id and current_project_id not in existing_projects
            else ""
        )
        if not new_project_id and step >= 20:
            new_projects = [
                candidate
                for candidate in await _flow_project_links(page)
                if candidate not in existing_projects
            ]
            if new_projects:
                new_project_id = new_projects[0]
        if not new_project_id:
            continue

        project_url = f"https://flow.google.com/project/{new_project_id}"
        if _flow_project_id_from_url(page.url) != new_project_id:
            await page.goto(project_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(1200)
        if _flow_project_id_from_url(page.url) != new_project_id:
            continue
        if account_name:
            pool.set_flow_login_status(account_name, True)
        return new_project_id
    raise RuntimeError("Google Flow chưa mở được dự án sau khi tạo")


async def _flow_image_file_input(page):
    inputs = page.locator("input[type='file']")
    count = await inputs.count()
    for index in reversed(range(count)):
        candidate = inputs.nth(index)
        try:
            accept = str(await candidate.get_attribute("accept") or "").casefold()
            if "image" in accept or (not accept and count == 1):
                return candidate
        except Exception:
            continue
    return None


async def _flow_wait_for_image_file_input(page, timeout_ms: int = FLOW_IMAGE_UPLOAD_TIMEOUT_MS):
    deadline = time.monotonic() + max(0, timeout_ms) / 1000
    while True:
        candidate = await _flow_image_file_input(page)
        if candidate is not None or time.monotonic() >= deadline:
            return candidate
        await page.wait_for_timeout(250)


async def _flow_labeled_control(page, matcher: re.Pattern, *, exact: bool = False):
    controls = page.locator("button, [role='button'], [role='menuitem'], [role='option']")
    for index in range(await controls.count()):
        candidate = controls.nth(index)
        try:
            if not await candidate.is_visible() or not await candidate.is_enabled():
                continue
            label = " ".join((
                str(await candidate.get_attribute("aria-label") or ""),
                str(await candidate.get_attribute("title") or ""),
                str(await candidate.inner_text(timeout=800) or ""),
            )).strip()
        except Exception:
            continue
        if exact:
            if matcher.fullmatch(" ".join(label.split())):
                return candidate
        elif matcher.search(label):
            return candidate
    return None


async def _flow_labeled_control_in_active_overlay(page, matcher: re.Pattern):
    """Find a labeled control inside Flow's currently open CDK menu overlay."""
    overlays = page.locator(".cdk-overlay-container .cdk-overlay-pane")
    for overlay_index in reversed(range(await overlays.count())):
        overlay = overlays.nth(overlay_index)
        try:
            if not await overlay.is_visible():
                continue
        except Exception:
            continue
        controls = overlay.locator("button, [role='button'], [role='menuitem'], [role='option']")
        for index in range(await controls.count()):
            candidate = controls.nth(index)
            try:
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                label = " ".join((
                    str(await candidate.get_attribute("aria-label") or ""),
                    str(await candidate.get_attribute("title") or ""),
                    str(await candidate.inner_text(timeout=800) or ""),
                )).strip()
                if matcher.search(label):
                    return candidate
            except Exception:
                continue
    return None


async def _flow_prompt_reference_count(page) -> int:
    # Direct commands can mount the ingredient bar outside flow-prompt-box.
    for selector in ("flow-prompt-box", "flow-base-prompt-box", "flow-ingredient-bar"):
        try:
            box = page.locator(selector).first
            if not await box.count() or not await box.is_visible():
                continue
            chips = box.locator("flow-ingredient-chip:visible")
            count = await chips.count()
            if count:
                return count
            images = "img:visible" if selector != "flow-base-prompt-box" else "flow-ingredient-bar img:visible"
            count = await box.locator(images).count()
            if count:
                return count
        except Exception:
            continue
    return 0


def _flow_tile_name_pattern(name: str) -> re.Pattern:
    clean = unicodedata.normalize("NFC", Path(str(name or "")).name.strip())
    parsed = Path(clean)
    if parsed.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} and parsed.stem:
        return re.compile(
            re.escape(parsed.stem) + r"(?:\.[A-Za-z0-9]+)?(?![A-Za-z0-9_-])",
            re.I,
        )
    return re.compile(re.escape(clean) + r"(?![A-Za-z0-9_-])", re.I)


async def _flow_tile_image_sources(page) -> set[str]:
    try:
        values = await page.locator("flow-image-tile img").evaluate_all(
            "elements => elements.map(img => img.currentSrc || img.src || img.getAttribute('data-src') || '').filter(Boolean)"
        )
    except Exception:
        return set()
    if not isinstance(values, list):
        return set()
    return {str(item) for item in values if str(item or "").strip()}


async def _flow_tile_state(tile) -> dict | None:
    try:
        if not await tile.is_visible():
            return {"visible": False, "loading": True, "hasImg": False, "imgLoaded": False, "srcs": []}
    except Exception:
        return {"visible": False, "loading": True, "hasImg": False, "imgLoaded": False, "srcs": []}
    try:
        status = await tile.evaluate(
            """el => {
              const busy = Array.from(
                el.querySelectorAll("mat-progress-spinner, mat-progress-bar, [role='progressbar']")
              ).some(node => {
                const style = window.getComputedStyle(node);
                return Boolean(node.getClientRects().length)
                  && style.visibility !== 'hidden'
                  && style.display !== 'none';
              });
              const imgs = Array.from(el.querySelectorAll("img"));
              const srcs = imgs
                .map(img => img.currentSrc || img.src || img.getAttribute('data-src') || '')
                .filter(Boolean);
              return {
                visible: true,
                loading: busy,
                hasImg: imgs.length > 0,
                imgLoaded: imgs.some(img => img.complete && img.naturalWidth > 0),
                srcs
              };
            }"""
        )
    except (AttributeError, TypeError):
        return None
    except Exception:
        return {"visible": True, "loading": True, "hasImg": False, "imgLoaded": False, "srcs": []}
    if not isinstance(status, dict):
        return None
    return status


def _flow_tile_state_has_new_src(state: dict | None, before_tile_srcs: set[str] | None) -> bool:
    if not before_tile_srcs or not isinstance(state, dict):
        return False
    srcs = [str(item) for item in (state.get("srcs") or []) if str(item or "").strip()]
    return any(src not in before_tile_srcs for src in srcs)


async def _flow_tile_is_ready(
    tile,
    *,
    before_tile_srcs: set[str] | None = None,
    require_new: bool = False,
) -> bool:
    status = await _flow_tile_state(tile)
    if status is None:
        return True
    if not status.get("visible", True):
        return False
    if status.get("loading"):
        return False
    if status.get("hasImg") and not status.get("imgLoaded"):
        return False
    if require_new and before_tile_srcs:
        srcs = [str(item) for item in (status.get("srcs") or []) if str(item or "").strip()]
        if srcs and not any(src not in before_tile_srcs for src in srcs):
            return False
    return True


async def _flow_page_has_visible_progress(page) -> bool:
    try:
        progress = page.locator("mat-progress-spinner, mat-progress-bar, [role='progressbar']")
        count = await progress.count()
        for index in range(count):
            if await progress.nth(index).is_visible():
                return True
    except Exception:
        pass
    return False


async def _flow_dismiss_active_overlays(page) -> None:
    try:
        overlays = page.locator(
            ".cdk-overlay-container .cdk-overlay-pane [role='menu'], "
            ".cdk-overlay-container .cdk-overlay-pane [role='listbox']"
        )
        count = await overlays.count()
        for index in range(count):
            if await overlays.nth(index).is_visible():
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(150)
                return
    except Exception:
        pass


async def _flow_scroll_tile_into_clear_view(page, tile) -> None:
    try:
        await tile.evaluate(
            """el => {
              el.scrollIntoView({ block: 'start', inline: 'nearest', behavior: 'instant' });
              const promptBox = document.querySelector('flow-prompt-box');
              if (!promptBox) return;
              const promptRect = promptBox.getBoundingClientRect();
              const tileRect = el.getBoundingClientRect();
              if (promptRect.height > 0 && tileRect.bottom > promptRect.top - 16) {
                const delta = tileRect.bottom - promptRect.top + 32;
                let parent = el.parentElement;
                while (parent && parent !== document.body) {
                  const style = window.getComputedStyle(parent);
                  if ((style.overflowY === 'auto' || style.overflowY === 'scroll') && parent.scrollHeight > parent.clientHeight) {
                    parent.scrollTop += delta;
                    return;
                  }
                  parent = parent.parentElement;
                }
                window.scrollBy(0, delta);
              }
            }"""
        )
        return
    except (AttributeError, TypeError):
        pass
    except Exception:
        pass
    try:
        await tile.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass


async def _flow_hover_tile_safely(page, tile) -> None:
    await _flow_scroll_tile_into_clear_view(page, tile)
    await page.wait_for_timeout(120)
    try:
        bbox_fn = getattr(tile, "bounding_box", None)
        mouse = getattr(page, "mouse", None)
        if callable(bbox_fn) and mouse is not None and callable(getattr(mouse, "move", None)):
            box = await bbox_fn(timeout=1500)
            if isinstance(box, dict) and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                cx = float(box["x"]) + float(box["width"]) / 2
                cy = float(box["y"]) + min(float(box["height"]) * 0.35, 40.0)
                try:
                    prompt_loc = page.locator("flow-prompt-box").first
                    if await prompt_loc.count() and await prompt_loc.is_visible():
                        pbox = await prompt_loc.bounding_box(timeout=1000)
                        if isinstance(pbox, dict) and pbox.get("height", 0) > 0:
                            safe_bottom = float(pbox["y"]) - 10.0
                            if cy > safe_bottom >= float(box["y"]) + 4.0:
                                cy = safe_bottom
                except Exception:
                    pass
                await mouse.move(cx, cy)
    except Exception:
        pass
    try:
        await tile.hover(timeout=3000)
    except Exception:
        try:
            await tile.hover(force=True, timeout=3000)
        except Exception:
            pass


async def _flow_wait_for_reference_assets_status(
    page,
    reference_names: list[str],
    timeout_ms: int = FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
    *,
    before_tile_srcs: set[str] | None = None,
) -> tuple[set[str], list[str]]:
    names = [
        unicodedata.normalize("NFC", Path(str(name or "")).name.strip())
        for name in reference_names
    ]
    names = [name for name in names if name]
    if not names:
        return set(), []
    start_time = time.monotonic()
    total_sec = max(0, timeout_ms) / 1000
    deadline = start_time + total_sec
    grace_sec = min(12.0, total_sec)
    while True:
        ready_names: set[str] = set()
        now = time.monotonic()
        allow_dedup_fallback = False
        if before_tile_srcs and (now - start_time >= grace_sec or now >= deadline):
            if not await _flow_page_has_visible_progress(page):
                allow_dedup_fallback = True
        require_new = bool(before_tile_srcs) and not allow_dedup_fallback

        # In the current Flow UI, filenames briefly appear in the upload
        # progress list before their flow-image-tile cards are ready. Wait for
        # the actual cards (and loaded img without spinner) before attaching.
        tiles = page.locator("flow-image-tile")
        tile_count = await tiles.count()
        if tile_count:
            for name in names:
                try:
                    matches = tiles.filter(has_text=_flow_tile_name_pattern(name))
                    for index in range(await matches.count()):
                        if await _flow_tile_is_ready(
                            matches.nth(index),
                            before_tile_srcs=before_tile_srcs,
                            require_new=require_new,
                        ):
                            ready_names.add(name)
                            break
                except Exception:
                    continue
        missing_names = [name for name in names if name not in ready_names]
        if not missing_names:
            return ready_names, []
        if now >= deadline:
            # Older Flow layouts don't use flow-image-tile. Keep their text
            # marker fallback only when none of the modern asset cards exist;
            # otherwise a progress label can make an unfinished upload look ready.
            if tile_count:
                return ready_names, missing_names
            for name in names:
                try:
                    matches = page.get_by_text(name, exact=True)
                    for index in range(await matches.count()):
                        if await matches.nth(index).is_visible():
                            ready_names.add(name)
                            break
                except Exception:
                    continue
            missing_names = [name for name in names if name not in ready_names]
            return ready_names, missing_names
        await page.wait_for_timeout(300)


async def _flow_wait_for_reference_asset(
    page,
    reference_names: list[str],
    timeout_ms: int = FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
    *,
    before_tile_srcs: set[str] | None = None,
) -> bool:
    names = [
        unicodedata.normalize("NFC", Path(str(name or "")).name.strip())
        for name in reference_names
    ]
    names = [name for name in names if name]
    if not names:
        return False
    _, missing = await _flow_wait_for_reference_assets_status(
        page, names, timeout_ms=timeout_ms, before_tile_srcs=before_tile_srcs
    )
    return not missing


async def _flow_wait_for_prompt_reference_count(
    page,
    minimum: int,
    timeout_ms: int = FLOW_ACTION_TIMEOUT_MS,
) -> int:
    deadline = time.monotonic() + max(0, timeout_ms) / 1000
    attached_count = await _flow_prompt_reference_count(page)
    while attached_count < minimum and time.monotonic() < deadline:
        await page.wait_for_timeout(200)
        attached_count = await _flow_prompt_reference_count(page)
    return attached_count


async def _flow_select_uploaded_reference(
    page,
    reference_names: list[str],
    *,
    before_tile_srcs: set[str] | None = None,
    step_pause: bool = False,
) -> bool:
    names = [
        unicodedata.normalize("NFC", Path(str(name or "")).name.strip())
        for name in reference_names
    ]
    names = [name for name in names if name]
    if not names:
        return True
    target_count = len(names)
    if await _flow_prompt_reference_count(page) >= target_count:
        return True

    add_reference_action = re.compile(
        r"add (?:to prompt|as reference)|use as reference|insert into prompt|"
        r"thêm vào (?:ô nhập câu lệnh|câu lệnh|prompt)|dùng làm ảnh tham chiếu|thêm ảnh tham chiếu",
        re.I,
    )
    has_tile_layout = await page.locator("flow-image-tile").count() > 0
    pending = list(names)

    for pass_index, max_attempts in enumerate((3, 2), start=1):
        next_pending: list[str] = []
        for visible_name in pending:
            attached_count = await _flow_prompt_reference_count(page)
            if attached_count >= target_count:
                return True
            if not await _flow_wait_for_reference_asset(
                page,
                [visible_name],
                timeout_ms=FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
                before_tile_srcs=before_tile_srcs,
            ):
                print(
                    f"[flow-ref] tile not ready pass={pass_index} name={visible_name!r}",
                    flush=True,
                )
                next_pending.append(visible_name)
                continue

            # Flow updates the ingredient chip asynchronously after "Thêm vào câu lệnh".
            # Wait for each chip before moving on so a slow update cannot drop a reference.
            attached_this = False
            for attempt in range(1, max_attempts + 1):
                attached_count = await _flow_prompt_reference_count(page)
                if attached_count >= target_count:
                    return True
                try:
                    await _flow_dismiss_active_overlays(page)
                    if has_tile_layout:
                        tiles = page.locator("flow-image-tile").filter(
                            has_text=_flow_tile_name_pattern(visible_name)
                        )
                        tile_total = await tiles.count()
                        new_indices: list[int] = []
                        other_indices: list[int] = []
                        for idx in range(tile_total):
                            candidate_tile = tiles.nth(idx)
                            tile_state = await _flow_tile_state(candidate_tile)
                            if tile_state is not None:
                                if not tile_state.get("visible", True) or tile_state.get("loading"):
                                    continue
                                if tile_state.get("hasImg") and not tile_state.get("imgLoaded"):
                                    continue
                            if _flow_tile_state_has_new_src(tile_state, before_tile_srcs):
                                new_indices.append(idx)
                            else:
                                other_indices.append(idx)
                        for tile_index in [*new_indices, *other_indices]:
                            tile = tiles.nth(tile_index)
                            await _flow_bring_page_to_front(page)
                            await _flow_hover_tile_safely(page, tile)
                            more_options = tile.locator(
                                "button[aria-label='Tuỳ chọn khác'], "
                                "button[aria-label='Tùy chọn khác'], "
                                "button[aria-label='More options'], button[aria-label='More actions'], "
                                "button[aria-label='More'], "
                                "button:has(mat-icon:text-is('more_vert')), "
                                "button:has(mat-icon:text-is('more_horiz'))"
                            )
                            more_button = None
                            more_deadline = time.monotonic() + 1.2
                            while time.monotonic() <= more_deadline:
                                try:
                                    if await more_options.count():
                                        candidate_more = more_options.last
                                        if (
                                            await candidate_more.is_visible()
                                            and await candidate_more.is_enabled()
                                        ):
                                            more_button = candidate_more
                                            break
                                except Exception:
                                    pass
                                await page.wait_for_timeout(150)
                            if more_button is None:
                                try:
                                    await tile.evaluate(
                                        """el => {
                                          el.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
                                          el.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
                                        }"""
                                    )
                                    await page.wait_for_timeout(150)
                                except Exception:
                                    pass
                                try:
                                    if await more_options.count():
                                        candidate_more = more_options.last
                                        if await candidate_more.is_enabled():
                                            more_button = candidate_more
                                except Exception:
                                    pass
                            context_menu_opened = False
                            if more_button is None:
                                try:
                                    await tile.click(button="right", force=True, timeout=3000)
                                    await page.wait_for_timeout(250)
                                    if (
                                        await _flow_labeled_control_in_active_overlay(
                                            page, add_reference_action
                                        )
                                        is not None
                                    ):
                                        context_menu_opened = True
                                except Exception:
                                    pass
                            if more_button is None and not context_menu_opened:
                                button_labels = []
                                try:
                                    tile_btns = tile.locator("button")
                                    for btn_idx in range(min(await tile_btns.count(), 6)):
                                        btn = tile_btns.nth(btn_idx)
                                        aria = await btn.get_attribute("aria-label") or ""
                                        txt = await btn.inner_text(timeout=400) or ""
                                        button_labels.append(" ".join((aria or txt).split())[:40])
                                except Exception:
                                    pass
                                print(
                                    f"[flow-ref] missing more-options pass={pass_index} "
                                    f"attempt={attempt} name={visible_name!r} tile={tile_index}/{tile_total} "
                                    f"buttons={button_labels}",
                                    flush=True,
                                )
                                continue
                            if not context_menu_opened:
                                try:
                                    await more_button.click(timeout=5000)
                                except Exception:
                                    if not await more_button.is_enabled():
                                        continue
                                    await more_button.click(force=True, timeout=5000)
                                if step_pause:
                                    await page.wait_for_timeout(500)

                            add_action = None
                            action_deadline = time.monotonic() + 1.5
                            while time.monotonic() <= action_deadline:
                                add_action = await _flow_labeled_control_in_active_overlay(
                                    page, add_reference_action
                                )
                                if add_action is not None:
                                    break
                                await page.wait_for_timeout(150)
                            if add_action is None:
                                await page.keyboard.press("Escape")
                                print(
                                    f"[flow-ref] missing add-action overlay pass={pass_index} "
                                    f"attempt={attempt} name={visible_name!r}",
                                    flush=True,
                                )
                                continue
                            try:
                                await add_action.click(timeout=5000)
                            except Exception:
                                if not await add_action.is_visible() or not await add_action.is_enabled():
                                    await page.keyboard.press("Escape")
                                    continue
                                await add_action.click(force=True, timeout=5000)
                            new_count = await _flow_wait_for_prompt_reference_count(
                                page, attached_count + 1, timeout_ms=FLOW_ACTION_TIMEOUT_MS
                            )
                            if new_count > attached_count:
                                attached_this = True
                                break
                            print(
                                f"[flow-ref] chip count unchanged pass={pass_index} "
                                f"attempt={attempt} name={visible_name!r} count={new_count}",
                                flush=True,
                            )
                    else:
                        # Older Flow layouts expose the reference action directly after
                        # selecting an uploaded asset.
                        matches = page.get_by_text(visible_name, exact=True)
                        for index in range(await matches.count()):
                            candidate = matches.nth(index)
                            if not await candidate.is_visible():
                                continue
                            add_action = await _flow_labeled_control_in_active_overlay(
                                page, add_reference_action
                            )
                            if add_action is not None:
                                await add_action.click(timeout=5000)
                                new_count = await _flow_wait_for_prompt_reference_count(
                                    page, attached_count + 1, timeout_ms=FLOW_ACTION_TIMEOUT_MS
                                )
                                if new_count > attached_count:
                                    attached_this = True
                                    break
                    if attached_this or await _flow_prompt_reference_count(page) > attached_count:
                        attached_this = True
                        if step_pause and len(names) > 1:
                            await _flow_video_step_pause(page)
                        break
                except Exception as exc:
                    print(
                        f"[flow-ref] attach exception pass={pass_index} attempt={attempt} "
                        f"name={visible_name!r} err={str(exc)[:120]}",
                        flush=True,
                    )
                    await page.keyboard.press("Escape")
                await page.wait_for_timeout(350)
            if not attached_this:
                next_pending.append(visible_name)
        pending = next_pending
        if not pending or await _flow_prompt_reference_count(page) >= target_count:
            return True
    return await _flow_prompt_reference_count(page) >= target_count


async def _flow_find_add_image_control(page):
    add_image = None
    try:
        trigger = page.get_by_role("button", name=re.compile(
            r"add (?:ingredients|components|media|images?|files?) to (?:the )?prompt|"
            r"thêm (?:thành phần|ảnh|hình ảnh|tệp|nội dung) vào ô nhập", re.I
        )).first
        if await trigger.is_visible() and await trigger.is_enabled():
            return trigger
    except Exception:
        pass
    for selector in (
        'xpath=//flow-add-menu/div/button/mat-icon[text()="add"]',
        'xpath=//flow-base-prompt-box//button[mat-icon[normalize-space(text())="add" or normalize-space(text())="add_photo_alternate" or normalize-space(text())="attach_file" or normalize-space(text())="upload"]]',
        'flow-base-prompt-box flow-add-menu button',
        'flow-base-prompt-box button[aria-label*="add" i]',
        'flow-base-prompt-box button[aria-label*="thêm" i]',
        'flow-base-prompt-box button[aria-label*="đính kèm" i]',
        'flow-base-prompt-box button[aria-label*="attach" i]',
    ):
        try:
            candidate = page.locator(selector).first
            if await candidate.count() and await candidate.is_visible():
                if selector.endswith('mat-icon[text()="add"]'):
                    add_button = candidate.locator("xpath=ancestor::button[1]")
                    if await add_button.count() and await add_button.is_visible():
                        return add_button
                return candidate
        except Exception:
            continue
    if add_image is None:
        add_image = await _flow_labeled_control(
            page,
            re.compile(r"add\s+(?:images?|media|ingredients?)|thêm\s+(?:ảnh|hình ảnh|thành phần|nội dung)|upload|tải\s+lên", re.I),
        )
    if add_image is None:
        add_image = await _flow_labeled_control(
            page,
            re.compile(r"add (?:ingredients|components) to (?:the )?prompt|thêm thành phần vào ô nhập câu lệnh", re.I),
        )
    return add_image


async def _flow_trigger_file_upload(page, paths: list[str]) -> bool:
    if not paths:
        return False

    chooser_events = []

    def on_file_chooser(chooser):
        chooser_events.append(chooser)

    upload_pattern = re.compile(
        r"\bupload\b|tải\s+(?:nội\s+dung\s+)?nghe\s+nhìn\s+lên|tệp\s+tải\s+lên|tải\s+lên",
        re.I,
    )
    page.on("filechooser", on_file_chooser)
    try:
        sidebar_button = page.locator("button.sidebar-upload-btn").last
        try:
            if (
                await sidebar_button.count()
                and await sidebar_button.is_visible()
                and await sidebar_button.is_enabled()
            ):
                try:
                    await sidebar_button.click(timeout=10000)
                except Exception:
                    if not chooser_events and await sidebar_button.is_visible() and await sidebar_button.is_enabled():
                        await sidebar_button.click(force=True, timeout=10000)
                await page.wait_for_timeout(500)
        except Exception:
            pass

        if not chooser_events and await _flow_image_file_input(page) is None:
            upload_action = await _flow_labeled_control_in_active_overlay(page, upload_pattern)
            if upload_action is None:
                add_image = await _flow_find_add_image_control(page)
                if add_image is None:
                    # Wait briefly for prompt toolbar to finish rendering after mode switches.
                    retry_deadline = time.monotonic() + 2.5
                    while add_image is None and time.monotonic() < retry_deadline:
                        await page.wait_for_timeout(300)
                        if await _flow_image_file_input(page) is not None:
                            break
                        add_image = await _flow_find_add_image_control(page)
                if add_image is None and await _flow_image_file_input(page) is None:
                    raise RuntimeError("Không tìm thấy nút thêm ảnh tham chiếu trong Google Flow")
                if add_image is not None:
                    try:
                        await add_image.click(timeout=10000)
                    except Exception:
                        # Some Flow Material overlays report the right menu item as
                        # visible/enabled while the overlay intercepts pointer targeting.
                        # Retry only the explicitly identified add control.
                        if not await add_image.is_visible() or not await add_image.is_enabled():
                            raise
                        await add_image.click(force=True, timeout=10000)
                    await page.wait_for_timeout(500)
                    if not chooser_events and await _flow_image_file_input(page) is None:
                        upload_action = await _flow_labeled_control_in_active_overlay(
                            page, upload_pattern
                        )

            if (
                not chooser_events
                and await _flow_image_file_input(page) is None
                and upload_action is not None
            ):
                try:
                    await upload_action.click(timeout=10000)
                except Exception:
                    if not chooser_events:
                        if not await upload_action.is_visible() or not await upload_action.is_enabled():
                            raise
                        await upload_action.click(force=True, timeout=10000)
                await page.wait_for_timeout(500)

                # The Flow prompt menu's "Tệp tải lên" entry opens the project
                # media panel. Its separate sidebar upload button launches the
                # native file chooser for the actual local image.
                sidebar_deadline = time.monotonic() + 2.5
                while (
                    not chooser_events
                    and await _flow_image_file_input(page) is None
                    and time.monotonic() <= sidebar_deadline
                ):
                    upload_button = page.locator("button.sidebar-upload-btn").last
                    try:
                        if await upload_button.is_visible() and await upload_button.is_enabled():
                            try:
                                await upload_button.click(timeout=10000)
                            except Exception:
                                if not await upload_button.is_visible() or not await upload_button.is_enabled():
                                    raise
                                await upload_button.click(force=True, timeout=10000)
                            await page.wait_for_timeout(400)
                            break
                    except Exception:
                        pass
                    await page.wait_for_timeout(200)

        if chooser_events:
            await chooser_events[-1].set_files(paths, timeout=FLOW_IMAGE_UPLOAD_TIMEOUT_MS)
            return True
        file_input = await _flow_wait_for_image_file_input(page)
        if file_input is not None:
            await file_input.set_input_files(paths, timeout=FLOW_IMAGE_UPLOAD_TIMEOUT_MS)
            return True
        return False
    finally:
        try:
            page.remove_listener("filechooser", on_file_chooser)
        except Exception:
            pass


async def _flow_attach_from_ingredient_picker(page, names: list[str]) -> bool:
    """Flow Agent uploads assets to the library before attaching them individually."""
    selector = ".cdk-overlay-container button.asset-item:visible"
    try:
        trigger = page.locator("flow-base-prompt-box button.add-menu-trigger").first
        if not await trigger.is_visible():
            return False
    except Exception:
        return False
    if await _flow_prompt_reference_count(page):
        return False  # Never guess which file a partially populated composer holds.
    # Immediately after upload the open picker may still show placeholders.
    # Reopen it to load the project library before choosing the first item.
    if await trigger.get_attribute("aria-expanded") == "true":
        try:
            await page.locator(selector).filter(has_text=names[-1]).first.wait_for(
                state="visible", timeout=6000
            )
        except PlaywrightTimeoutError:
            pass
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(400)
    for index, name in enumerate(names):
        items = page.locator(selector)
        # Flow concatenates the filename and localized media badge in textContent.
        filename = re.compile(
            r"^\s*(?:image\s*)?" + re.escape(name) + r"\s*(?:Hình ảnh|Image)?\s*$", re.I
        )
        item = items.filter(has_text=filename)
        for _ in range(2):
            if await trigger.get_attribute("aria-expanded") != "true" and not await items.count():
                await trigger.click(timeout=5000)
            try:
                await item.first.wait_for(state="visible", timeout=12000)
                break
            except PlaywrightTimeoutError:
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(400)
        else:
            if index:
                raise RuntimeError(f"Google Flow chưa hiển thị ảnh tham chiếu thứ {index + 1} trong thư viện.")
            return False
        if await item.count() != 1:
            raise RuntimeError(f"Google Flow có nhiều tệp trùng tên ảnh tham chiếu thứ {index + 1}.")
        await item.click(timeout=5000)
        # The wide picker opens a detail pane. The compact picker attaches
        # immediately and closes, so never confirm a different active asset.
        if await _flow_wait_for_prompt_reference_count(page, index + 1, timeout_ms=800) == index:
            active = page.locator(".cdk-overlay-container button.asset-item-active:visible")
            confirm = page.locator('.cdk-overlay-container button[class*="detail-add-to-"]:visible')
            if await active.filter(has_text=filename).count() == 1 and await confirm.count() == 1:
                await confirm.click(timeout=5000)
        count = await _flow_wait_for_prompt_reference_count(page, index + 1, timeout_ms=5000)
        if count != index + 1:
            raise RuntimeError(f"Google Flow gắn {count}/{len(names)} ảnh, chưa xác nhận đúng thứ tự.")
    return True


async def _flow_attach_reference_images(
    page,
    paths: list[str],
    reference_names: list[str] | None = None,
    *,
    step_pause: bool = False,
) -> set[str]:
    if not paths:
        return set()

    before_sources = await _flow_image_sources(page, include_unloaded=True)
    before_tile_srcs = await _flow_tile_image_sources(page)
    names = (
        [
            unicodedata.normalize("NFC", Path(str(name or "")).name.strip())
            for name in reference_names
        ]
        if reference_names and len(reference_names) == len(paths)
        else [unicodedata.normalize("NFC", Path(path).name) for path in paths]
    )
    names = [
        name or unicodedata.normalize("NFC", Path(paths[index]).name)
        for index, name in enumerate(names)
    ]

    uploaded = await _flow_trigger_file_upload(page, paths)
    if not uploaded:
        if not await _flow_select_uploaded_reference(
            page,
            names,
            before_tile_srcs=before_tile_srcs,
            step_pause=step_pause,
        ):
            raise RuntimeError(
                "Google Flow không mở được trình tải ảnh tham chiếu hoặc không gắn được ảnh vào prompt"
            )
    else:
        if step_pause:
            await _flow_video_step_pause(page)
        # Flow processes local file selections asynchronously before attaching
        # them to the project and prompt. Poll briefly, then ensure every tile
        # is ready (re-uploading any dropped file once) and attach into prompt.
        last_count = -1
        for step in range(8):
            await page.wait_for_timeout(300)
            current_count = await _flow_prompt_reference_count(page)
            if current_count >= len(paths):
                break
            if (step + 1) * 300 >= 1500 and current_count == last_count:
                break
            last_count = current_count

        if await _flow_prompt_reference_count(page) < len(paths):
            if await _flow_attach_from_ingredient_picker(page, names):
                return await _flow_image_sources(page, include_unloaded=True) - before_sources
            _, missing = await _flow_wait_for_reference_assets_status(
                page,
                names,
                timeout_ms=FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
                before_tile_srcs=before_tile_srcs,
            )
            if missing:
                missing_set = set(missing)
                missing_paths = [
                    paths[index]
                    for index, name in enumerate(names)
                    if name in missing_set
                ]
                print(
                    f"[flow-ref] re-uploading {len(missing_paths)} missing asset(s): {missing}",
                    flush=True,
                )
                await _flow_trigger_file_upload(page, missing_paths)
                if step_pause:
                    await _flow_video_step_pause(page)
                if not await _flow_wait_for_reference_asset(
                    page,
                    missing,
                    timeout_ms=FLOW_IMAGE_UPLOAD_TIMEOUT_MS,
                    before_tile_srcs=before_tile_srcs,
                ):
                    raise RuntimeError("Google Flow chưa tải xong đủ ảnh tham chiếu vào dự án")
            await _flow_select_uploaded_reference(
                page,
                names,
                before_tile_srcs=before_tile_srcs,
                step_pause=step_pause,
            )

    attached_count = await _flow_wait_for_prompt_reference_count(page, len(paths), timeout_ms=5000)
    if attached_count < len(paths):
        raise RuntimeError(
            f"Google Flow chỉ gắn {attached_count}/{len(paths)} ảnh tham chiếu vào prompt"
        )
    return await _flow_image_sources(page, include_unloaded=True) - before_sources


_FLOW_SEND_BUTTON_SELECTORS = (
    "flow-base-prompt-box button.generate-icon-button",
    "flow-base-prompt-box button[type='submit'][aria-label*='Bắt đầu tạo' i]",
    "flow-base-prompt-box button[type='submit'][aria-label*='Start generation' i]",
    "button.generate-icon-button[type='submit']",
    "button[type='submit'][aria-label='Bắt đầu tạo']",
    "button[type='submit'][aria-label='Start generation']",
)


def _format_flow_error(exc: Exception, limit: int = 500) -> str:
    msg = (str(exc) or type(exc).__name__).strip()
    if len(msg) <= limit:
        return msg
    if "\nCall log:\n" not in msg:
        return msg[:limit]
    header, call_log = msg.split("\nCall log:\n", 1)
    header = header.strip()
    lines = [line.strip() for line in call_log.splitlines() if line.strip()]
    if not lines:
        return header[:limit]
    prefix = f"{header} | Call log: ... "
    budget = limit - len(prefix)
    if budget <= 40:
        return msg[:limit]
    selected: list[str] = []
    used = 0
    for line in reversed(lines):
        sep = 3 if selected else 0
        if used + sep + len(line) > budget:
            if not selected:
                selected.append(line[-budget:])
            break
        selected.append(line)
        used += sep + len(line)
    tail = " | ".join(reversed(selected))
    return (prefix + tail)[:limit]


async def _flow_button_is_clickable_enabled(button) -> bool:
    if button is None:
        return False
    try:
        if not await button.is_visible() or not await button.is_enabled():
            return False
    except Exception:
        return False
    get_attr = getattr(button, "get_attribute", None)
    if callable(get_attr):
        for attr in ("aria-disabled", "class"):
            try:
                raw = get_attr(attr)
                val = await raw if asyncio.iscoroutine(raw) else raw
            except Exception:
                continue
            if not isinstance(val, str):
                continue
            norm = val.strip().casefold()
            if attr == "aria-disabled" and norm == "true":
                return False
            if attr == "class" and "mat-mdc-button-disabled" in norm:
                return False
    return True


async def _flow_is_submit_candidate(button) -> bool:
    if not await _flow_button_is_clickable_enabled(button):
        return False
    get_attr = getattr(button, "get_attribute", None)
    if not callable(get_attr):
        return False
    for attr, expected in (
        ("type", "submit"),
        ("class", "generate-icon-button"),
        ("aria-label", "bắt đầu tạo"),
        ("aria-label", "start generation"),
    ):
        try:
            raw = get_attr(attr)
            val = await raw if asyncio.iscoroutine(raw) else raw
        except Exception:
            continue
        if isinstance(val, str) and expected in val.casefold():
            return True
    return False


async def _flow_find_send_button(page):
    for selector in _FLOW_SEND_BUTTON_SELECTORS:
        candidates = page.locator(selector)
        try:
            count = await candidates.count()
        except Exception:
            count = 0
        for index in range(count):
            candidate = candidates.nth(index)
            if await _flow_is_submit_candidate(candidate):
                return candidate

    send_button = await _flow_labeled_control(
        page,
        re.compile(r"\bstart generation\b|bắt đầu tạo|^(?:generate|create)$", re.I),
    )
    if send_button is not None:
        return send_button

    send_buttons = page.locator("button, [role='button']")
    try:
        btn_count = await send_buttons.count()
    except Exception:
        btn_count = 0
    for index in reversed(range(btn_count)):
        candidate = send_buttons.nth(index)
        try:
            if not await _flow_button_is_clickable_enabled(candidate):
                continue
            text = " ".join((await candidate.inner_text(timeout=800)).split()).casefold()
            aria = " ".join(str(await candidate.get_attribute("aria-label") or "").split()).casefold()
        except Exception:
            continue
        if "arrow_forward" in text or "arrow_forward" in aria or aria in {"generate", "create", "bắt đầu tạo"}:
            return candidate
    return None


async def _flow_click_send_button(page, send_button, prompt: str = "") -> None:
    async def _scroll_safe(control):
        scroll_fn = getattr(control, "scroll_into_view_if_needed", None)
        if callable(scroll_fn):
            try:
                await scroll_fn(timeout=3000)
            except Exception:
                pass

    await _scroll_safe(send_button)
    try:
        await send_button.click(timeout=10000)
        return
    except Exception:
        await _flow_raise_if_credit_exhausted(page, prompt)
        await _flow_dismiss_walkthrough(page)
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
        except Exception:
            pass
        refreshed = None
        retry_started = time.monotonic()
        deadline = retry_started + 12.0
        nudged_input = False
        while time.monotonic() < deadline:
            refreshed = await _flow_find_send_button(page)
            if refreshed is not None:
                break
            if not nudged_input and prompt and (time.monotonic() - retry_started) >= 4.0:
                nudged_input = True
                page_eval = getattr(page, "evaluate", None)
                if callable(page_eval):
                    try:
                        await page_eval(
                            """() => {
                              const el = document.querySelector("flow-base-prompt-box [role='textbox'], flow-base-prompt-box [contenteditable='true']");
                              if (el) el.dispatchEvent(new Event('input', { bubbles: true }));
                            }"""
                        )
                    except Exception:
                        pass
            try:
                await page.wait_for_timeout(500)
            except Exception:
                break
        target = refreshed or send_button
        await _scroll_safe(target)
        try:
            await target.click(timeout=10000)
            return
        except Exception as second_exc:
            await _flow_raise_if_credit_exhausted(page, prompt)
            if not await _flow_button_is_clickable_enabled(target):
                raise second_exc
            err_text = str(second_exc).casefold()
            if "intercepts pointer events" in err_text or "timeout" in err_text:
                eval_fn = getattr(target, "evaluate", None)
                if callable(eval_fn):
                    await eval_fn("el => el.click()")
                    return
                await target.click(force=True, timeout=5000)
                return
            raise


async def _flow_start_project_chat(page, project_id: str) -> bool:
    """Initialize only an empty Agent chat/project. Do not retry an uncertain send."""
    parsed_path = urlparse(str(page.url)).path.rstrip("/")
    chat_prefix = f"/project/{project_id}/chat/"
    on_new_chat = parsed_path == chat_prefix + "new"
    on_empty_project = parsed_path == f"/project/{project_id}"
    if not on_new_chat and not on_empty_project:
        return False
    box = page.locator("flow-base-prompt-box")
    agent = box.locator("button[aria-label*='Agent settings' i], button[aria-label*='cài đặt tác nhân' i]").first
    has_agent_settings = False
    try:
        has_agent_settings = bool(await agent.is_visible())
    except Exception:
        has_agent_settings = False
    if on_empty_project and not has_agent_settings:
        # Only bootstrap a bare project URL if there is no manual settings trigger yet.
        try:
            settings_btn = box.locator("button.settings-trigger-button").first
            if await settings_btn.is_visible():
                return False
        except Exception:
            pass
    elif not has_agent_settings:
        return False
    editor = box.locator("[role='textbox'], [contenteditable='true']").first
    if not await editor.is_visible() or (await editor.inner_text()).strip():
        return False
    if await _flow_prompt_reference_count(page):
        return False
    await _flow_dismiss_walkthrough(page)
    bootstrap_text = "Reply only OK. Do not generate media."
    try:
        await editor.fill(bootstrap_text, timeout=15000)
    except Exception:
        await _flow_dismiss_walkthrough(page)
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(250)
        except Exception:
            pass
        try:
            await editor.click(timeout=5000, force=True)
        except Exception:
            eval_fn = getattr(editor, "evaluate", None)
            if callable(eval_fn):
                await eval_fn("el => { el.focus(); el.click(); }")
            else:
                raise
        keyboard = getattr(page, "keyboard", None)
        insert_text = getattr(keyboard, "insert_text", None) if keyboard is not None else None
        if callable(insert_text):
            await insert_text(bootstrap_text)
        else:
            raise
    send = await _flow_find_send_button(page)
    if send is None:
        await editor.fill("")
        return False
    try:
        await send.click(timeout=7000)
    except Exception:
        # Dismiss transient Angular backdrop / walkthrough overlays that can intercept pointer events.
        try:
            await _flow_dismiss_walkthrough(page)
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
        except Exception:
            pass
        try:
            await send.click(timeout=7000, force=True)
        except Exception:
            eval_fn = getattr(send, "evaluate", None)
            if callable(eval_fn):
                await eval_fn("el => el.click()")
            else:
                raise
    try:
        await page.wait_for_url(
            re.compile(
                r"^https://flow\.google\.com"
                + re.escape(chat_prefix)
                + r"[a-f0-9-]{20,40}/?(?:[?#].*)?$"
            ),
            timeout=25000,
        )
        await editor.wait_for(state="visible", timeout=10000)
        await page.wait_for_function(
            """() => {
              const box = document.querySelector('flow-base-prompt-box');
              const editor = box?.querySelector('[role=textbox], [contenteditable=true]');
              return editor && !editor.innerText.trim() &&
                !box.querySelector('button[aria-label*="Stop" i], button[aria-label*="Dừng" i]');
            }""", timeout=25000)
    except PlaywrightTimeoutError as exc:
        # On newer Flow layouts, sending a message from /project/{id} may stay on
        # /project/{id} while exposing the Agent toggle chip or manual settings trigger.
        if on_empty_project:
            try:
                chip = page.locator("xpath=//flow-agent-mode-toggle-chip/button").first
                settings_btn = box.locator("button.settings-trigger-button").first
                if await chip.is_visible() or await settings_btn.is_visible():
                    return True
            except Exception:
                pass
        raise RuntimeError("Flow chưa xác nhận mở chat trong dự án, chưa gửi prompt tạo nội dung.") from exc
    return True


async def _flow_prepare_manual_generation(page, project_id, media_type, account_name, has_references):
    """Prefer manual mode, then direct commands on chat-only layouts."""
    for attempt in range(2):
        await _flow_dismiss_walkthrough(page)
        has_toggle = await _flow_disable_agent_mode(
            page, wait_for_chip=True, account_name=account_name
        )
        if has_toggle:
            return
        if not attempt and await _flow_start_project_chat(page, project_id):
            if await _flow_disable_agent_mode(page, wait_for_chip=True, account_name=account_name):
                return
        direct = await _flow_activate_direct_command(page, media_type, account_name=account_name)
        path = urlparse(str(page.url)).path.rstrip("/")
        on_new_chat = path.endswith("/chat/new")
        if attempt or not on_new_chat or _flow_project_id_from_url(page.url) != project_id:
            if not direct and "/chat/" in path:
                raise RuntimeError(
                    f"Flow chưa xác nhận chế độ /{media_type}. Đã dừng trước khi gửi prompt."
                )
            return
        if direct and not has_references:
            return
        if direct:
            # The project grid can provide the upload sidebar even without the chat button.
            if await _flow_find_add_image_control(page) is not None:
                return
            if await page.locator("button.sidebar-upload-btn").last.is_visible():
                return
        await page.goto(f"https://flow.google.com/project/{project_id}",
                        wait_until="domcontentloaded", timeout=60000)
        if _flow_project_id_from_url(page.url) != project_id:
            raise RuntimeError("Không mở lại được đúng dự án Flow để cấu hình tạo trực tiếp.")


async def _flow_submit_job(page, row: dict) -> tuple[object, set[str], str, set[str], set[tuple[str, int]], list[int]]:
    preferred_project_id = str(row.get("project_id") or "").strip()
    project_id = await _flow_open_or_create_project(
        page,
        preferred_project_id,
        str(row.get("account") or ""),
        create_new=not preferred_project_id,
    )
    if project_id != preferred_project_id:
        flow_batch_store.update(str(row.get("id") or ""), project_id=project_id)

    await _flow_raise_if_credit_exhausted(page, str(row.get("prompt") or ""))

    media_type = str(row.get("media_type") or "image")
    is_video = media_type == "video"
    await _flow_prepare_manual_generation(
        page, project_id, media_type, str(row.get("account") or ""), bool(row.get("reference_images"))
    )
    if is_video:
        await _flow_video_step_pause(page)
    reference_mode_selected = False
    requested_reference_mode = str(row.get("reference_mode") or "ingredients")
    if is_video:
        await _flow_configure_video_generation(
            page,
            str(row.get("ratio") or "16:9"),
            int(row.get("duration") or 8),
            str(row.get("resolution") or FLOW_VIDEO_RESOLUTION),
            str(row.get("id") or ""),
        )
        reference_mode_selected = await _flow_select_video_reference_mode(
            page, requested_reference_mode, required=False
        )
        await _flow_video_step_pause(page)
    else:
        await _flow_configure_generation(
            page,
            str(row.get("model") or "flow-nano-banana-3"),
            str(row.get("ratio") or "16:9"),
        )
    reference_root = None
    flow_upload_root = None
    reference_sources = set()
    reference_images = row.get("reference_images") or []
    if reference_images:
        try:
            reference_root, reference_paths = await download_reference_images(
                reference_images,
                str(row.get("id") or uuid.uuid4().hex),
                row.get("reference_image_names") or [],
            )
            if len(reference_paths) != len(reference_images):
                raise RuntimeError("Không tải đủ ảnh tham chiếu cho Google Flow")
            flow_upload_root, flow_upload_paths = await asyncio.to_thread(
                optimize_flow_reference_images,
                reference_paths,
                task_id=str(row.get("id") or ""),
            )
            raw_total_bytes = sum(
                Path(path).stat().st_size for path in reference_paths if Path(path).exists()
            )
            upload_total_bytes = sum(
                Path(path).stat().st_size for path in flow_upload_paths if Path(path).exists()
            )
            print(
                f"[flow-ref] prepared task={row.get('id')} count={len(flow_upload_paths)} "
                f"bytes={raw_total_bytes}->{upload_total_bytes}",
                flush=True,
            )
            if is_video:
                reference_sources = await _flow_attach_reference_images(
                    page,
                    flow_upload_paths,
                    [Path(path).name for path in flow_upload_paths],
                    step_pause=True,
                )
            else:
                reference_sources = await _flow_attach_reference_images(
                    page,
                    flow_upload_paths,
                    [Path(path).name for path in flow_upload_paths],
                )
            if is_video and not reference_mode_selected:
                reference_mode_selected = await _flow_select_video_reference_mode(
                    page,
                    requested_reference_mode,
                    required=requested_reference_mode == "frames",
                )
        except Exception as exc:
            raise RuntimeError(f"Không thể thêm ảnh tham chiếu vào Google Flow: {str(exc)[:360]}") from exc
        finally:
            if flow_upload_root:
                shutil.rmtree(flow_upload_root, ignore_errors=True)
            if reference_root:
                shutil.rmtree(reference_root, ignore_errors=True)
        await page.keyboard.press("Escape")
        if is_video:
            await _flow_video_step_pause(page)
        else:
            await page.wait_for_timeout(200)

    textboxes = page.locator("[role='textbox'], textarea, [contenteditable='true']")
    textbox = None
    for index in reversed(range(await textboxes.count())):
        candidate = textboxes.nth(index)
        try:
            if await candidate.is_visible() and await candidate.is_enabled():
                textbox = candidate
                break
        except Exception:
            continue
    if textbox is None:
        raise RuntimeError("Không tìm thấy ô nhập prompt của Google Flow")
    await textbox.fill(str(row.get("prompt") or ""), timeout=10000)
    await page.wait_for_timeout(200)
    # Settings and add-component menus can remain open after their option is
    # selected, covering Flow's submit control and intercepting the click.
    await page.keyboard.press("Escape")
    if is_video:
        await _flow_video_step_pause(page)
    else:
        await page.wait_for_timeout(250)
    await _flow_raise_if_credit_exhausted(page, str(row.get("prompt") or ""))
    if is_video:
        _, pre_submit_summary = await _flow_find_settings_button(page)
        if _flow_summary_indicates_image_mode(pre_submit_summary):
            await _flow_ensure_video_settings_open(page)
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
            _, pre_submit_summary = await _flow_find_settings_button(page)
            if _flow_summary_indicates_image_mode(pre_submit_summary):
                raise RuntimeError(
                    f"Google Flow bị chuyển sang chế độ tạo ảnh trước khi gửi ({pre_submit_summary[:80]}); "
                    "dừng gửi để không tạo nhầm ảnh."
                )
    before_sources = await _flow_media_sources(page, media_type, include_unloaded=True)
    before_video_cards = set(await _flow_video_result_cards(page)) if media_type == "video" else set()
    before_generation_failures = await _flow_video_failure_snapshot(
        page, str(row.get("prompt") or "")
    )
    send_button = await _flow_find_send_button(page)
    if send_button is None:
        await _flow_raise_if_credit_exhausted(page, str(row.get("prompt") or ""))
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
        except Exception:
            pass
        send_button = await _flow_find_send_button(page)
    if send_button is None:
        await _flow_raise_if_credit_exhausted(page, str(row.get("prompt") or ""))
        raise RuntimeError("Không tìm thấy nút gửi prompt của Google Flow")
    submit_task_id = str(row.get("id") or "").strip()
    if submit_task_id:
        flow_batch_store.update(submit_task_id, submission_state="sending")
    await _flow_click_send_button(page, send_button, str(row.get("prompt") or ""))
    if is_video:
        await _flow_video_step_pause(page)
    else:
        await page.wait_for_timeout(1200)
    await _flow_raise_if_credit_exhausted(page, str(row.get("prompt") or ""))
    immediate_code, immediate_excerpt = await _flow_new_generation_failure_classified(
        page, str(row.get("prompt") or ""), before_generation_failures
    )
    if immediate_code:
        raise FlowGenerationFailureError(immediate_code, immediate_excerpt)
    return (
        page,
        before_sources,
        project_id,
        reference_sources,
        before_video_cards,
        before_generation_failures,
    )


async def _flow_open_poll_only_job(
    page,
    row: dict,
) -> tuple[object, set[str], str, set[str], set[tuple[str, int]], list[int]]:
    """Open an already-submitted Flow project in poll-only mode without sending a prompt."""
    project_id = str(row.get("project_id") or "").strip()
    account_name = str(row.get("account") or "").strip()
    if not project_id:
        raise RuntimeError("Job Flow chưa có project_id để poll lại")
    await page.goto(
        f"https://flow.google.com/project/{project_id}",
        wait_until="domcontentloaded",
        timeout=60000,
    )
    await page.wait_for_timeout(1200)
    body_text = await page.locator("body").inner_text(timeout=10000)
    if _flow_requires_sign_in(str(page.url or ""), body_text):
        if account_name:
            pool.set_flow_login_status(account_name, False)
        raise RuntimeError("Profile Google chưa đăng nhập Flow")
    if account_name:
        pool.set_flow_login_status(account_name, True)
    await _flow_disable_agent_mode(
        page, wait_for_chip=False, account_name=account_name
    )
    before_sources = {
        str(item).strip()
        for item in (row.get("poll_before_sources") or [])
        if str(item or "").strip()
    }
    before_video_cards: set[tuple[str, int]] = set()
    for entry in row.get("poll_before_video_cards") or []:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            try:
                before_video_cards.add((str(entry[0]), int(entry[1])))
            except (TypeError, ValueError):
                continue
    return (
        page,
        before_sources,
        project_id,
        set(),
        before_video_cards,
        [0] * (
            len(_FLOW_VIDEO_GENERATION_FAILURE_PATTERNS)
            + len(_FLOW_GENERATION_BLOCKED_PATTERNS)
            + len(_FLOW_RATE_LIMITED_PATTERNS)
        ),
    )


async def _handle_flow_credit_exhaustion(account_name: str, task_id: str):
    """Disable depleted Flow scope (video-only on video jobs) and rotate active work."""
    account_name = str(account_name or "").strip()
    task_id = str(task_id or "").strip()
    current = flow_batch_store.get(task_id) if task_id else None
    exhausted_media_type = str((current or {}).get("media_type") or "image")
    video_only = exhausted_media_type == "video"
    reason = (
        "Google Flow báo profile đã hết credit tạo video; đã tắt video Flow nhưng vẫn giữ tạo ảnh Flow."
        if video_only
        else "Google Flow báo profile đã hết credit; đã tắt điều phối Flow cho profile này."
    )
    async with FLOW_BATCH_SELECTION_LOCK:
        if video_only:
            pool.set_flow_video_enabled(account_name, False, reason=reason)
        else:
            pool.set_flow_enabled(account_name, False, reason=reason)
    retry_detail = ""
    retry_account = ""
    scheduled_profiles: set[str] = set()
    if current and current.get("status") in {"submitting", "processing"}:
        tried = {
            str(name or "").strip()
            for name in [
                *(current.get("credit_tried_accounts") or []),
                *(current.get("profile_tried_accounts") or []),
            ]
            if str(name or "").strip()
        }
        tried.add(account_name)
        retry_number = max(0, int(current.get("credit_retry_count") or 0)) + 1
        if retry_number > FlowBatchStore.MAX_CREDIT_PROFILE_SWITCHES:
            retry_detail = (
                f"Đã thử tối đa {FlowBatchStore.MAX_CREDIT_PROFILE_SWITCHES} lần chuyển "
                "sang profile Flow khác; job dừng để tránh thử lại profile đã thiếu credit."
            )
        else:
            try:
                async with FLOW_BATCH_SELECTION_LOCK:
                    assignment = _select_flow_assignments(
                        1,
                        exclude_profile_names=tried,
                        media_type=exhausted_media_type,
                    )[0]
                    retry_account, retry_email = assignment
                    previous_email = str(current.get("account_email") or account_name)
                    retried = flow_batch_store.retry_after_credit_exhaustion(
                        task_id,
                        account_name,
                        retry_account,
                        retry_email,
                        f"Google Flow báo profile {previous_email} hết hoặc không đủ credit; "
                        f"đang chuyển sang {retry_email} (lần chuyển {retry_number}).",
                    )
                if retried:
                    print(
                        f"[flow] credit exhausted profile={account_name} media={exhausted_media_type}; "
                        f"retry={retry_number} task={task_id} on profile={retry_account}",
                        flush=True,
                    )
                    scheduled_profiles.add(retry_account)
                else:
                    retry_account = ""
            except HTTPException as exc:
                retry_detail = str(exc.detail or "")
        if not retry_account:
            current = flow_batch_store.get(task_id) or current
            if current and current.get("status") in {"submitting", "processing"}:
                message = reason
                if retry_detail:
                    message += " " + retry_detail
                flow_batch_store.update(
                    task_id,
                    status="failed",
                    error=message[:500],
                    failure_code="FLOW_CREDIT_EXHAUSTED",
                    finished_at=time.time(),
                )

    # Jobs that have not been submitted can be transferred without risking a
    # duplicate render. Keep them moving when another eligible Flow profile exists.
    queued_rows = flow_batch_store.queued_for_account(account_name, limit=None)
    for queued in queued_rows:
        queued_media = str(queued.get("media_type") or "image")
        if video_only and queued_media != "video":
            continue
        queued_id = str(queued.get("id") or "").strip()
        if not queued_id:
            continue
        try:
            async with FLOW_BATCH_SELECTION_LOCK:
                target_name, target_email = _select_flow_assignments(
                    1,
                    exclude_profile_names={account_name},
                    media_type=queued_media,
                )[0]
                moved = flow_batch_store.reassign_queued(
                    queued_id,
                    account_name,
                    target_name,
                    target_email,
                    "Google Flow profile trước hết credit; job chưa gửi đã chuyển sang profile khác.",
                )
            if moved:
                scheduled_profiles.add(target_name)
        except HTTPException as exc:
            detail = str(exc.detail or "Không còn profile Flow khả dụng.")
            flow_batch_store.fail_queued(
                queued_id,
                account_name,
                f"{reason} Không thể chuyển job chưa gửi sang profile khác: {detail}",
                "FLOW_CREDIT_EXHAUSTED",
            )
    for target_name in scheduled_profiles:
        _schedule_flow_profile(target_name)


async def _handle_flow_generation_failure(
    account_name: str,
    task_id: str,
    provider_message: str,
    *,
    failure_code: str = "FLOW_GENERATION_REFUSED",
    media_type: str = "video",
) -> bool:
    """Handle blocked, rate-limited, or refused Flow image/video generation."""
    account_name = str(account_name or "").strip()
    task_id = str(task_id or "").strip()
    normalized_code = str(failure_code or "FLOW_GENERATION_REFUSED").strip().upper()
    media_label = "video" if media_type == "video" else "ảnh"
    current = flow_batch_store.get(task_id) if task_id else None
    if (
        not current
        or str(current.get("status") or "") not in {"submitting", "processing"}
        or str(current.get("result_url") or "")
    ):
        return False

    # Safety / policy blocks are prompt- or media-specific: stop immediately with
    # a clear Vietnamese explanation instead of retrying or waiting until timeout.
    if normalized_code == "FLOW_GENERATION_BLOCKED":
        error_message = (
            f"Google Flow đã chặn quá trình tạo {media_label} do chính sách/an toàn. "
            "Hãy điều chỉnh lại prompt hoặc ảnh tham chiếu rồi thử lại. "
            f"Thông báo từ Flow: {str(provider_message or 'Nội dung bị chặn.')[:260]}"
        )
        flow_batch_store.update(
            task_id,
            status="failed",
            error=error_message[:500],
            failure_code="FLOW_GENERATION_BLOCKED",
            finished_at=time.time(),
        )
        print(
            f"[flow-{media_type}] generation blocked task={task_id}: {error_message[:220]}",
            flush=True,
        )
        return False

    tried = {
        str(name or "").strip()
        for name in [
            *(current.get("profile_tried_accounts") or []),
            *(current.get("credit_tried_accounts") or []),
            account_name,
        ]
        if str(name or "").strip()
    }
    gen_retry_count = int(current.get("generation_retry_count") or 0)
    retry_detail = ""
    retry_account = ""
    retry_email = ""
    if gen_retry_count < 1:
        try:
            async with FLOW_BATCH_SELECTION_LOCK:
                retry_account, retry_email = _select_flow_assignments(
                    1,
                    exclude_profile_names=tried,
                    media_type=media_type,
                )[0]
                retry_reason = (
                    "giới hạn tốc độ/quá tải"
                    if normalized_code == "FLOW_RATE_LIMITED"
                    else f"tạo {media_label} không thành công"
                )
                retry_note = (
                    f"Google Flow báo {retry_reason} trên profile trước; "
                    "đang thử lại một lần trên profile Flow khác."
                )
                retried = flow_batch_store.retry_after_generation_failure(
                    task_id,
                    account_name,
                    retry_account,
                    retry_email,
                    retry_note,
                    media_type=media_type,
                )
            if retried:
                print(
                    f"[flow-{media_type}] code={normalized_code} task={task_id}; "
                    f"retrying once on another profile ({account_name} -> {retry_account}): "
                    f"{str(provider_message or '')[:180]}",
                    flush=True,
                )
                _schedule_flow_profile(retry_account)
                return True
            retry_account = ""
            retry_detail = "Job đã thay đổi trạng thái trước khi chuyển profile."
        except HTTPException as exc:
            retry_detail = str(exc.detail or "Không còn profile Flow khác khả dụng.")
    else:
        retry_detail = "Job đã dùng hết một lần chuyển profile tự động."

    latest = flow_batch_store.get(task_id) or current
    if latest.get("status") not in {"submitting", "processing"}:
        return False
    if normalized_code == "FLOW_RATE_LIMITED":
        prefix = f"Google Flow tạm giới hạn yêu cầu tạo {media_label}"
    else:
        prefix = f"Google Flow từ chối tạo {media_label}"
    if gen_retry_count >= 1:
        error_message = (
            f"{prefix} sau hai lần thử trên hai profile. "
            f"Flow báo: {str(provider_message or f'Tạo {media_label} không thành công.')[:260]}"
        )
    else:
        error_message = (
            f"Google Flow báo tạo {media_label} không thành công. Không thể thử lại trên profile Flow khác. "
            f"{retry_detail or 'Không tìm thấy profile khác phù hợp.'} "
            f"Thông báo từ Flow: {str(provider_message or '')[:180]}"
        )
    flow_batch_store.update(
        task_id,
        status="failed",
        error=error_message[:500],
        failure_code=normalized_code,
        finished_at=time.time(),
    )
    print(
        f"[flow-{media_type}] code={normalized_code} task={task_id}; no further profile retry: "
        f"{error_message[:220]}",
        flush=True,
    )
    return False


async def _handle_flow_video_generation_failure(
    account_name: str,
    task_id: str,
    provider_message: str,
) -> bool:
    """Retry an explicit Flow video failure once on another enabled profile."""
    return await _handle_flow_generation_failure(
        account_name,
        task_id,
        provider_message,
        failure_code="FLOW_GENERATION_REFUSED",
        media_type="video",
    )


async def _handle_flow_pre_submit_error(
    account_name: str,
    task_id: str,
    exc: Exception,
) -> bool:
    """Retry a Flow job on another eligible profile when it fails before send-click."""
    current = flow_batch_store.get(task_id) if task_id else None
    if not current or current.get("status") not in {"queued", "submitting"}:
        return False
    media_type = str(current.get("media_type") or "image")
    formatted_error = _format_flow_error(exc)
    failure_code = _classify_flow_exception_code(exc)
    submission_state = str(current.get("submission_state") or "queued").strip().lower()
    retry_count = max(0, int(current.get("profile_retry_count") or 0))
    max_retries = flow_batch_store.MAX_PRE_SUBMIT_PROFILE_SWITCHES

    if submission_state in {"queued", "submitting"} and retry_count < max_retries:
        tried = {
            str(name or "").strip()
            for name in [
                *(current.get("profile_tried_accounts") or []),
                *(current.get("credit_tried_accounts") or []),
                account_name,
            ]
            if str(name or "").strip()
        }
        try:
            async with FLOW_BATCH_SELECTION_LOCK:
                retry_account, retry_email = _select_flow_assignments(
                    1,
                    exclude_profile_names=tried,
                    media_type=media_type,
                )[0]
                retry_note = (
                    f"Flow lỗi trên profile {account_name} trước khi gửi prompt; "
                    f"đang chuyển sang {retry_account} ({retry_count + 1}/{max_retries}). "
                    f"Lỗi: {formatted_error[:180]}"
                )
                retried = flow_batch_store.retry_after_pre_submit_error(
                    task_id,
                    account_name,
                    retry_account,
                    retry_email,
                    retry_note,
                    max_retries=max_retries,
                )
            if retried:
                print(
                    f"[flow-{media_type}] pre-submit error task={task_id}; "
                    f"retrying on another profile ({account_name} -> {retry_account}): "
                    f"{formatted_error[:180]}",
                    flush=True,
                )
                _schedule_flow_profile(retry_account)
                return True
        except HTTPException:
            pass

    flow_batch_store.update(
        task_id,
        status="failed",
        error=formatted_error,
        failure_code=failure_code,
        finished_at=time.time(),
    )
    return False


def _fail_polling_flow_jobs_for_missing_profile(
    account_name: str, message: str, failure_code: str
) -> None:
    now = time.time()
    while True:
        rows = flow_batch_store.polling_for_account(account_name, limit=5)
        if not rows:
            break
        for row in rows:
            task_id = str(row.get("id") or "").strip()
            if task_id:
                flow_batch_store.update(
                    task_id,
                    status="failed",
                    error=message,
                    failure_code=failure_code,
                    finished_at=now,
                )


async def _run_flow_profile(account_name: str):
    account_name = str(account_name or "").strip()
    if not account_name:
        return
    profile_lock = FLOW_PROFILE_LOCKS.setdefault(account_name, asyncio.Lock())
    async with profile_lock:
        account_lock = pool.account_lock(account_name)
        manager = None
        pool_slot = None
        driver_broken = False
        context = None
        worker_session = None
        acquired_profile_lock = False
        acquired_flow_slot = False
        pages: dict[str, dict] = {}
        project_baselines: dict[tuple[str, str], set[str]] = {}
        claimed_project_results: dict[tuple[str, str], set[str]] = defaultdict(set)
        claimed_project_video_cards: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)
        try:
            async with FLOW_BATCH_SELECTION_LOCK:
                ineligible = await asyncio.to_thread(
                    _reject_queued_flow_jobs_for_ineligible_profile,
                    account_name,
                )
                if ineligible:
                    failure_code, message = ineligible
                    if failure_code == "FLOW_PROFILE_NOT_FOUND":
                        await asyncio.to_thread(
                            _fail_polling_flow_jobs_for_missing_profile,
                            account_name,
                            message,
                            failure_code,
                        )
            if ineligible:
                if (
                    ineligible[0] == "FLOW_PROFILE_NOT_FOUND"
                    or not flow_batch_store.polling_for_account(account_name, limit=1)
                ):
                    return
            wait_started = time.monotonic()
            while (
                account_name in OPEN_PROFILE_SESSIONS
                or account_lock.locked()
                or account_name in pool._polling_accounts
            ):
                if not flow_batch_store.has_pending_for_account(account_name):
                    return
                if time.monotonic() - wait_started > 1800:
                    raise RuntimeError("Profile Flow đang được dùng quá lâu; job đã hết thời gian chờ")
                await asyncio.sleep(1)
            await account_lock.acquire()
            acquired_profile_lock = True
            if not flow_batch_store.has_pending_for_account(account_name):
                return
            async with FLOW_BATCH_SELECTION_LOCK:
                ineligible = await asyncio.to_thread(
                    _reject_queued_flow_jobs_for_ineligible_profile,
                    account_name,
                )
                if ineligible:
                    failure_code, message = ineligible
                    if failure_code == "FLOW_PROFILE_NOT_FOUND":
                        await asyncio.to_thread(
                            _fail_polling_flow_jobs_for_missing_profile,
                            account_name,
                            message,
                            failure_code,
                        )
            if ineligible:
                if (
                    ineligible[0] == "FLOW_PROFILE_NOT_FOUND"
                    or not flow_batch_store.polling_for_account(account_name, limit=1)
                ):
                    return
            await FLOW_GENERATION_SEMAPHORE.acquire()
            acquired_flow_slot = True
            if not flow_batch_store.has_pending_for_account(account_name):
                return
            proxy = await _run_slow_io(pool.proxy_for_account, account_name)
            try:
                proxy_metadata = await _run_fast(pool.proxy_manager.account_public, account_name)
            except Exception:
                proxy_metadata = {}
            pool_slot, manager = await _PLAYWRIGHT_DRIVER_POOL.acquire()
            startup_url = "https://flow.google.com/"
            context = await launch_account_context(
                manager,
                account_name,
                headless=False,
                use_extension=False,
                hide_window=config.HIDE_RENDER_WINDOWS,
                minimize_window=config.HIDE_RENDER_WINDOWS,
                proxy=proxy,
                initial_url=startup_url,
                initial_url_timeout_ms=FLOW_PROFILE_START_TIMEOUT_MS,
            )
            worker_session = {
                "context": context,
                "playwright": manager,
                "lock": account_lock,
                "opened_at": time.time(),
                "proxy_metadata": proxy_metadata,
                "queue_job_pages": {},
                "keep_open_for_inspection": False,
                "closing": False,
            }
            async with OPEN_PROFILE_GUARD:
                FLOW_ACTIVE_PROFILE_SESSIONS[account_name] = worker_session

            def _take_or_create_page_needs_nav():
                used_page_ids = {
                    id(state.get("page")) for state in pages.values()
                    if state.get("page") is not None
                } | {
                    id(inspected) for inspected in worker_session["queue_job_pages"].values()
                    if inspected is not None and not inspected.is_closed()
                }
                available_pages = [
                    candidate for candidate in context.pages
                    if id(candidate) not in used_page_ids and not candidate.is_closed()
                ]
                page = next(
                    (
                        candidate for candidate in reversed(available_pages)
                        if str(urlparse(str(candidate.url or "")).hostname or "")
                        .casefold() == "flow.google.com"
                    ),
                    None,
                )
                if page is None:
                    page = next(
                        (
                            candidate for candidate in reversed(available_pages)
                            if str(candidate.url or "").strip().casefold()
                            not in {"about:blank", "about://blank"}
                        ),
                        available_pages[-1] if available_pages else None,
                    )
                return page

            while True:
                if len(pages) < FLOW_MAX_ACTIVE_PER_PROFILE:
                    polling_rows = flow_batch_store.polling_for_account(
                        account_name,
                        limit=max(1, FLOW_MAX_ACTIVE_PER_PROFILE - len(pages)),
                        exclude_ids=set(pages.keys()),
                    )
                else:
                    polling_rows = []
                for poll_row in polling_rows:
                    task_id = str(poll_row.get("id") or "")
                    if not task_id or task_id in pages:
                        continue
                    page = _take_or_create_page_needs_nav()
                    if page is None:
                        page = await context.new_page()
                        await _flow_keep_window_minimized(context)
                    try:
                        (
                            page,
                            before_sources,
                            project_id,
                            reference_sources,
                            before_video_cards,
                            before_generation_failures,
                        ) = await _flow_open_poll_only_job(page, poll_row)
                        chat_url = f"https://flow.google.com/project/{project_id}"
                        pages[task_id] = {
                            "page": page,
                            "before_sources": before_sources,
                            "project_id": project_id,
                            "chat_url": chat_url,
                            "media_type": "video",
                            "started_at": time.monotonic(),
                            "before_video_cards": before_video_cards,
                            "before_generation_failures": before_generation_failures,
                            "poll_only": True,
                        }
                        flow_batch_store.update(task_id, error="")
                        print(
                            f"[flow-video] resumed poll-only task={task_id} "
                            f"profile={account_name} project={project_id}",
                            flush=True,
                        )
                    except Exception as exc:
                        if "chưa đăng nhập Flow" in str(exc):
                            pool.set_flow_login_status(account_name, False)
                        flow_batch_store.update(
                            task_id,
                            status="failed",
                            error=_format_flow_error(exc),
                            finished_at=time.time(),
                        )
                        try:
                            await page.close()
                        except Exception:
                            pass

                queued = flow_batch_store.queued_for_account(
                    account_name,
                    limit=max(1, FLOW_MAX_ACTIVE_PER_PROFILE - len(pages)),
                ) if len(pages) < FLOW_MAX_ACTIVE_PER_PROFILE else []
                for queue_idx, original in enumerate(queued):
                    if (
                        queue_idx > 0
                        and str(original.get("media_type") or "image") == "video"
                        and FLOW_VIDEO_STEP_DELAY_MAX_MS > 0
                    ):
                        await asyncio.sleep(
                            random.uniform(
                                FLOW_VIDEO_STEP_DELAY_MIN_MS / 1000,
                                FLOW_VIDEO_STEP_DELAY_MAX_MS / 1000,
                            )
                        )
                    task_id = str(original.get("id") or "")
                    if not task_id:
                        continue
                    async with FLOW_BATCH_SELECTION_LOCK:
                        ineligible = await asyncio.to_thread(
                            _reject_queued_flow_jobs_for_ineligible_profile,
                            account_name,
                        )
                        if ineligible:
                            continue
                        current = flow_batch_store.get(task_id)
                        if not current or current.get("status") != "queued":
                            continue
                        claimed = flow_batch_store.update(
                            task_id,
                            status="submitting",
                            submission_state="submitting",
                            started_at=time.time(),
                            error="",
                        )
                    if not claimed or claimed.get("status") != "submitting":
                        continue
                    page = _take_or_create_page_needs_nav()
                    if page is None:
                        page = await context.new_page()
                        await _flow_keep_window_minimized(context)
                        needs_initial_navigation = True
                    else:
                        needs_initial_navigation = False
                    try:
                        if needs_initial_navigation:
                            # A task-specific tab must leave Chromium's startup
                            # about:blank immediately, before project setup or
                            # reference-image preparation begins.
                            await page.goto(
                                startup_url,
                                wait_until="commit",
                                timeout=FLOW_PROFILE_START_TIMEOUT_MS,
                            )
                        (
                            page,
                            before_sources,
                            project_id,
                            reference_sources,
                            before_video_cards,
                            before_generation_failures,
                        ) = await _flow_submit_job(page, current)
                        media_type = str(current.get("media_type") or "image")
                        project_key = (project_id, media_type)
                        baseline = project_baselines.setdefault(project_key, before_sources)
                        chat_url = f"https://flow.google.com/project/{project_id}"
                        updated = flow_batch_store.update(
                            task_id,
                            project_id=project_id,
                            status="processing",
                            submission_state="polling",
                            poll_before_sources=sorted(before_sources),
                            poll_before_video_cards=[
                                [str(key), int(occ)]
                                for key, occ in sorted(before_video_cards)
                            ],
                        )
                        if not updated or updated.get("status") != "processing":
                            try:
                                await page.close()
                            except Exception:
                                pass
                            continue
                        claimed_project_results[project_key].update(reference_sources)
                        pages[task_id] = {
                            "page": page,
                            "before_sources": before_sources if media_type == "video" else baseline,
                            "project_id": project_id,
                            "chat_url": chat_url,
                            "media_type": media_type,
                            "started_at": time.monotonic(),
                            "before_video_cards": before_video_cards,
                            "before_generation_failures": before_generation_failures,
                            "poll_only": False,
                        }
                    except Exception as exc:
                        if "chưa đăng nhập Flow" in str(exc):
                            pool.set_flow_login_status(account_name, False)
                        if isinstance(exc, FlowCreditExhaustedError):
                            await _handle_flow_credit_exhaustion(account_name, task_id)
                        elif isinstance(exc, FlowGenerationFailureError):
                            await _handle_flow_generation_failure(
                                account_name,
                                task_id,
                                exc.provider_message,
                                failure_code=exc.failure_code,
                                media_type=str(current.get("media_type") or "image"),
                            )
                        else:
                            await _handle_flow_pre_submit_error(account_name, task_id, exc)
                        try:
                            await page.close()
                        except Exception:
                            pass

                if not pages:
                    if flow_batch_store.has_pending_for_account(account_name):
                        continue
                    break

                for task_id, state in sorted(
                    list(pages.items()), key=lambda item: float(item[1].get("started_at") or 0)
                ):
                    current = flow_batch_store.get(task_id)
                    if not current or current.get("status") not in {"submitting", "processing", "downloading"}:
                        download_task = state.get("download_task")
                        if download_task is not None and not download_task.done():
                            download_task.cancel()
                            await asyncio.gather(download_task, return_exceptions=True)
                        try:
                            await state["page"].close()
                        except Exception:
                            pass
                        pages.pop(task_id, None)
                        continue
                    try:
                        media_type = str(state.get("media_type") or "image")
                        if current.get("status") == "downloading":
                            download_task = state.get("download_task")
                            if download_task is None:
                                raise RuntimeError("Thiếu tiến trình tải video Flow 1080p.")
                            if not download_task.done():
                                continue
                            try:
                                download_result = download_task.result()
                                updated = flow_batch_store.update(
                                    task_id,
                                    status="completed",
                                    result_url=download_result["result_url"],
                                    download_resolution=download_result["resolution"],
                                    error="",
                                    finished_at=time.time(),
                                )
                                if updated is None:
                                    _unlink_flow_result_file({
                                        "id": task_id,
                                        "media_type": "video",
                                        "result_url": download_result["result_url"],
                                    })
                                elif updated.get("status") == "completed":
                                    print(
                                        f"[flow-video] 1080p download verified task={task_id} "
                                        f"size={download_result['width']}x{download_result['height']}",
                                        flush=True,
                                    )
                            except Exception as download_error:
                                latest_row = flow_batch_store.get(task_id)
                                if (
                                    not latest_row
                                    or latest_row.get("status") not in {"submitting", "processing", "downloading"}
                                ):
                                    await state["page"].close()
                                    pages.pop(task_id, None)
                                    continue
                                result_source = str(state.get("result_source") or "")
                                card = state.get("result_card")
                                if not result_source and card is not None:
                                    card_sources = await _flow_video_sources(card) - state["before_sources"]
                                    if len(card_sources) == 1:
                                        result_source = next(iter(card_sources))
                                fallback_url = await _flow_save_video(
                                    state["page"],
                                    context,
                                    result_source,
                                    task_id,
                                )
                                if not fallback_url and result_source.startswith(("http://", "https://")):
                                    fallback_url = result_source
                                error_message = (
                                    "Không tải được bản 1080p từ Google Flow: "
                                    + (str(download_error) or type(download_error).__name__)[:300]
                                )
                                if fallback_url:
                                    error_message += ". Đã giữ bản gốc 720p để xem hoặc tải."
                                else:
                                    error_message += ". Không lấy được bản gốc 720p dự phòng."
                                updated = flow_batch_store.update(
                                    task_id,
                                    status="failed",
                                    result_url=fallback_url,
                                    download_resolution="720p" if fallback_url else "",
                                    error=error_message[:500],
                                    finished_at=time.time(),
                                )
                                if updated is None and fallback_url:
                                    _unlink_flow_result_file({
                                        "id": task_id,
                                        "media_type": "video",
                                        "result_url": fallback_url,
                                    })
                            await state["page"].close()
                            pages.pop(task_id, None)
                            continue
                        chat_url = str(state.get("chat_url") or "").strip()
                        if (
                            chat_url
                            and _flow_project_id_from_url(state["page"].url)
                            != str(state.get("project_id") or "")
                        ):
                            await state["page"].goto(
                                chat_url,
                                wait_until="domcontentloaded",
                                timeout=60000,
                            )
                            await state["page"].wait_for_timeout(800)
                        sources = await _flow_media_sources(state["page"], media_type)
                        project_id = str(state.get("project_id") or "")
                        project_key = (project_id, media_type)
                        generated = sorted(
                            (sources - state["before_sources"])
                            - claimed_project_results[project_key]
                        )
                        if media_type == "video":
                            page = state["page"]
                            cards = await _flow_video_result_cards(page)
                            claimed_cards = claimed_project_video_cards[project_key]
                            new_cards = [
                                (key, card) for key, (card, ready) in cards.items()
                                if key not in state["before_video_cards"] and key not in claimed_cards and ready
                            ]
                            card_key, card = new_cards[0] if len(new_cards) == 1 else (None, None)
                            if card is not None or (not cards and generated):
                                # The download menu can be available before the
                                # preview player has a source. Keep polling if
                                # the toolbar has not rendered yet.
                                more_control = await _flow_video_card_menu(page, card)
                                card_sources = await _flow_video_sources(card) if card is not None else sources
                                result_sources = (
                                    (card_sources - state["before_sources"])
                                    - claimed_project_results[project_key]
                                )
                                ready_since = state.setdefault("video_ready_since", time.monotonic())
                                preview_available = len(result_sources) == 1 and time.monotonic() - ready_since >= 20
                                if more_control is not None or preview_available:
                                    if len(result_sources) == 1:
                                        result_source = next(iter(result_sources))
                                        state["result_source"] = result_source
                                        claimed_project_results[project_key].add(result_source)
                                    if card_key is not None:
                                        claimed_cards.add(card_key)
                                    state["result_card"] = card
                                    print(
                                        f"[flow-video] result detected task={task_id} "
                                        f"tile={card is not None} menu={more_control is not None}",
                                        flush=True,
                                    )
                                    flow_batch_store.update(
                                        task_id,
                                        status="downloading",
                                        download_resolution=FLOW_VIDEO_DOWNLOAD_RESOLUTION,
                                        error="",
                                    )
                                    state["download_task"] = asyncio.create_task(
                                        asyncio.wait_for(
                                            _flow_download_video_1080p(page, task_id, more_control, card=card),
                                            timeout=(FLOW_VIDEO_DOWNLOAD_TIMEOUT_MS / 1000) + 30,
                                        )
                                    )
                                    continue
                        elif generated:
                            result_url = ""
                            saved_source = ""
                            for candidate_source in generated:
                                result_url = await _flow_save_image(
                                    state["page"],
                                    context,
                                    candidate_source,
                                    task_id,
                                )
                                if result_url:
                                    saved_source = candidate_source
                                    break
                            if not result_url:
                                save_failures = int(state.get("image_save_failures") or 0) + 1
                                state["image_save_failures"] = save_failures
                                if save_failures < 3:
                                    continue
                                raise RuntimeError(
                                    "Google Flow đã tạo ảnh nhưng Gateway không lưu được file kết quả ổn định."
                                )
                            claimed_project_results[project_key].add(saved_source)
                            updated = flow_batch_store.update(
                                task_id,
                                status="completed",
                                result_url=result_url,
                                download_resolution="",
                                error="",
                                finished_at=time.time(),
                            )
                            if updated is None:
                                _unlink_flow_result_file({
                                    "id": task_id,
                                    "media_type": "image",
                                    "result_url": result_url,
                                })
                            await state["page"].close()
                            pages.pop(task_id, None)
                            continue
                        if not state.get("poll_only"):
                            await _flow_raise_if_credit_exhausted(
                                state["page"], str(current.get("prompt") or "")
                            )
                        failure_code, generation_failure = await _flow_new_generation_failure_classified(
                            state["page"],
                            str(current.get("prompt") or ""),
                            state.get("before_generation_failures"),
                        )
                        if generation_failure:
                            resolved_code = failure_code or "FLOW_GENERATION_REFUSED"
                            if state.get("poll_only") or resolved_code == "FLOW_GENERATION_BLOCKED":
                                if resolved_code == "FLOW_GENERATION_BLOCKED":
                                    media_label = "video" if media_type == "video" else "ảnh"
                                    error_msg = (
                                        f"Google Flow đã chặn quá trình tạo {media_label} do chính sách/an toàn. "
                                        "Hãy điều chỉnh lại prompt hoặc ảnh tham chiếu rồi thử lại. "
                                        f"Thông báo từ Flow: {str(generation_failure or '')[:260]}"
                                    )
                                else:
                                    media_label = "video" if media_type == "video" else "ảnh"
                                    error_msg = (
                                        f"Google Flow báo tạo {media_label} không thành công: "
                                        f"{str(generation_failure or '')[:320]}"
                                    )
                                flow_batch_store.update(
                                    task_id,
                                    status="failed",
                                    error=error_msg[:500],
                                    failure_code=resolved_code,
                                    finished_at=time.time(),
                                )
                            else:
                                await _handle_flow_generation_failure(
                                    account_name,
                                    task_id,
                                    generation_failure,
                                    failure_code=resolved_code,
                                    media_type=media_type,
                                )
                            try:
                                await state["page"].close()
                            except Exception:
                                pass
                            pages.pop(task_id, None)
                            continue
                        timeout_seconds = FLOW_VIDEO_POLL_TIMEOUT_SEC if media_type == "video" else 600
                        if time.monotonic() - float(state["started_at"]) > timeout_seconds:
                            flow_batch_store.update(
                                task_id,
                                status="failed",
                                error=(
                                    "Chưa xác định được video mới có thể tải trong Flow sau 10 phút. Mở dự án Flow để kiểm tra trước khi gửi lại."
                                    if media_type == "video"
                                    else "Google Flow chưa tạo ảnh sau 10 phút. Mở dự án để kiểm tra trạng thái trước khi gửi lại."
                                ),
                                finished_at=time.time(),
                            )
                            await state["page"].close()
                            pages.pop(task_id, None)
                    except Exception as exc:
                        if isinstance(exc, FlowCreditExhaustedError) and not state.get("poll_only"):
                            await _handle_flow_credit_exhaustion(account_name, task_id)
                        elif isinstance(exc, FlowGenerationFailureError) and not state.get("poll_only"):
                            await _handle_flow_generation_failure(
                                account_name,
                                task_id,
                                exc.provider_message,
                                failure_code=exc.failure_code,
                                media_type=str(state.get("media_type") or "image"),
                            )
                        else:
                            flow_batch_store.update(
                                task_id,
                                status="failed",
                                error=(str(exc) or "Không thể đọc kết quả Google Flow")[:500],
                                failure_code=_classify_flow_exception_code(exc),
                                finished_at=time.time(),
                            )
                        try:
                            await state["page"].close()
                        except Exception:
                            pass
                        pages.pop(task_id, None)
                if pages:
                    await asyncio.sleep(FLOW_POLL_INTERVAL_SEC)
                elif not flow_batch_store.has_pending_for_account(
                    account_name, exclude_ids=set(pages.keys())
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for row in flow_batch_store.active_for_account(account_name):
                task_id = str(row.get("id") or "")
                row_submission_state = str(row.get("submission_state") or "queued").strip().lower()
                if (
                    row.get("status") in {"queued", "submitting"}
                    and row_submission_state in {"queued", "submitting"}
                ):
                    await _handle_flow_pre_submit_error(account_name, task_id, exc)
                else:
                    flow_batch_store.update(
                        task_id,
                        status="failed",
                        error=(str(exc) or type(exc).__name__)[:500],
                        finished_at=time.time(),
                    )
        finally:
            for state in pages.values():
                download_task = state.get("download_task")
                if download_task is not None and not download_task.done():
                    download_task.cancel()
                    try:
                        await asyncio.gather(download_task, return_exceptions=True)
                    except Exception:
                        pass
            inspected_pages = {}
            async with OPEN_PROFILE_GUARD:
                if worker_session is not None:
                    worker_session["closing"] = True
                    if FLOW_ACTIVE_PROFILE_SESSIONS.get(account_name) is worker_session:
                        FLOW_ACTIVE_PROFILE_SESSIONS.pop(account_name, None)
                    inspected_pages = {
                        key: page
                        for key, page in worker_session["queue_job_pages"].items()
                        if page is not None and not page.is_closed()
                    }
                inspected_page_ids = {id(page) for page in inspected_pages.values()}
                for state in pages.values():
                    page = state.get("page")
                    if page is not None and id(page) not in inspected_page_ids:
                        try:
                            await page.close()
                        except Exception:
                            pass
                if (
                    context is not None
                    and worker_session is not None
                    and worker_session.get("keep_open_for_inspection")
                    and inspected_pages
                    and account_name not in OPEN_PROFILE_SESSIONS
                ):
                    meta = worker_session.get("proxy_metadata") or {}
                    promoted = {
                        "context": context,
                        "playwright": manager,
                        "playwright_pool_slot": pool_slot,
                        "lock": account_lock,
                        "lock_acquired": acquired_profile_lock,
                        "opened_at": worker_session["opened_at"],
                        "extension_loaded": False,
                        "service_target": "flow",
                        "sync_targets": (),
                        "verify_on_close": False,
                        "proxy_id": meta.get("proxy_id"),
                        "proxy_name": meta.get("proxy_name", "Global mặc định"),
                        "proxy_status": meta.get("proxy_status", "default"),
                        "dola_navigation_ok": None,
                        "dola_navigation_error": "",
                        "service_navigation_error": "",
                        "queue_job_pages": inspected_pages,
                    }
                    OPEN_PROFILE_SESSIONS[account_name] = promoted
                    context.on("close", lambda *_args: _schedule_open_profile_cleanup(account_name, promoted))
                    promoted["watch_task"] = asyncio.create_task(_watch_open_profile(account_name, promoted))
                    context = None
                    manager = None
                    pool_slot = None
                    acquired_profile_lock = False
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pool_slot is not None:
                await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot, broken=driver_broken)
                pool_slot = None
                manager = None
            if acquired_flow_slot:
                FLOW_GENERATION_SEMAPHORE.release()
                acquired_flow_slot = False
            if acquired_profile_lock and account_lock.locked():
                account_lock.release()


def _schedule_flow_profile(account_name: str):
    account_name = str(account_name or "").strip()
    if not account_name:
        return None
    existing = FLOW_PROFILE_TASKS.get(account_name)
    if existing is not None and not existing.done():
        return existing
    if not flow_batch_store.has_pending_for_account(account_name):
        return None
    task = asyncio.create_task(_run_flow_profile(account_name))
    FLOW_PROFILE_TASKS[account_name] = task

    def clear(done_task, *, name=account_name):
        if FLOW_PROFILE_TASKS.get(name) is done_task:
            FLOW_PROFILE_TASKS.pop(name, None)
        try:
            done_task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[flow-image] worker crashed profile={name}: {str(exc)[:240]}", flush=True)
        if flow_batch_store.has_pending_for_account(name):
            _schedule_flow_profile(name)

    task.add_done_callback(clear)
    return task


async def _enqueue_flow_image(
    body: FlowImageGenerationRequest,
    owner_id: str | None,
    owner_email: str = "",
):
    _ensure_gateway_job_intake_open()
    prompt = rewrite_sensitive_prompt(str(body.prompt or "").strip()).text.strip()
    if not prompt:
        raise HTTPException(422, "Hãy nhập prompt tạo ảnh Flow")
    if len(prompt) > config.MAX_PROMPT_CHARS:
        raise HTTPException(422, f"Prompt Flow tối đa {config.MAX_PROMPT_CHARS} ký tự")
    if body.ratio not in FLOW_ALLOWED_RATIOS:
        raise HTTPException(422, "Tỷ lệ ảnh Flow không hợp lệ")
    try:
        reference_images = await validate_reference_urls(body.reference_images)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    reference_image_names = _reference_image_names_for_urls(
        body.reference_images,
        body.reference_image_names,
        reference_images,
    )
    if body.account_email:
        _resolve_enabled_flow_profile(body.account_email, media_type="image")
    normalized_owner_email = _normalize_owner_email(owner_email)

    async with FLOW_BATCH_SELECTION_LOCK:
        assignments = _select_flow_assignments(1, body.account_email, media_type="image")
        batch_id = uuid.uuid4().hex
        account_name, account_email = assignments[0]
        rows = [{
            "id": uuid.uuid4().hex,
            "batch_id": batch_id,
            "account": account_name,
            "account_email": account_email,
            "owner_id": owner_id or "",
            "owner_email": normalized_owner_email,
            "prompt": prompt,
            "model": body.model,
            "ratio": body.ratio,
            "project_id": "",
            "reference_images": reference_images,
            "reference_image_names": reference_image_names,
            "billing_reservation_id": "",
            "billing_job_id": "",
            "billing_quantity": 0,
            "billing_chargeable": False,
        }]
        _ensure_gateway_job_intake_open()
        created = flow_batch_store.create_many(rows)
    if owner_id and normalized_owner_email:
        store.set_owner_email(owner_id, normalized_owner_email)
    for account_name in dict.fromkeys(str(row.get("account") or "") for row in created):
        _schedule_flow_profile(account_name)
    jobs = [_flow_job_response(row) for row in created]
    return {
        "batch_id": batch_id,
        "summary": {"total": len(jobs), "accepted": len(jobs), "failed": 0},
        "jobs": jobs,
    }


async def _enqueue_flow_video(
    body: FlowVideoGenerationRequest,
    owner_id: str | None,
    owner_email: str = "",
):
    _ensure_gateway_job_intake_open()
    prompt = rewrite_sensitive_prompt(str(body.prompt or "").strip()).text.strip()
    if not prompt:
        raise HTTPException(422, "Hãy nhập prompt tạo video Flow")
    if len(prompt) > config.MAX_PROMPT_CHARS:
        raise HTTPException(422, f"Prompt Flow tối đa {config.MAX_PROMPT_CHARS} ký tự")
    if body.duration not in FLOW_VIDEO_DURATIONS:
        raise HTTPException(422, "Thời lượng Omni 1.2 Flash chỉ hỗ trợ từ 5s đến 15s")
    if body.resolution != FLOW_VIDEO_RESOLUTION:
        raise HTTPException(422, "Luồng Google Flow hiện chỉ cấu hình 720p")
    if body.ratio not in FLOW_ALLOWED_RATIOS:
        raise HTTPException(422, "Tỷ lệ video Flow không hợp lệ")
    try:
        reference_images = await validate_reference_urls(body.reference_images)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.reference_mode == "frames" and len(reference_images) != 2:
        raise HTTPException(422, "Frames cần đúng 2 ảnh tham chiếu")
    reference_image_names = _reference_image_names_for_urls(
        body.reference_images,
        body.reference_image_names,
        reference_images,
    )
    if body.account_email:
        _resolve_enabled_flow_profile(body.account_email, media_type="video")
    normalized_owner_email = _normalize_owner_email(owner_email)

    async with FLOW_BATCH_SELECTION_LOCK:
        assignments = _select_flow_assignments(1, body.account_email, media_type="video")
        batch_id = uuid.uuid4().hex
        account_name, account_email = assignments[0]
        row = {
            "id": uuid.uuid4().hex,
            "batch_id": batch_id,
            "account": account_name,
            "account_email": account_email,
            "owner_id": owner_id or "",
            "owner_email": normalized_owner_email,
            "prompt": prompt,
            "model": FLOW_VIDEO_MODEL,
            "media_type": "video",
            "ratio": body.ratio,
            "duration": body.duration,
            "resolution": body.resolution,
            "download_resolution": FLOW_VIDEO_DOWNLOAD_RESOLUTION,
            "project_id": "",
            "reference_images": reference_images,
            "reference_image_names": reference_image_names,
            "reference_mode": body.reference_mode,
            "billing_reservation_id": "",
            "billing_job_id": "",
            "billing_quantity": 0,
            "billing_chargeable": False,
        }
        _ensure_gateway_job_intake_open()
        created = flow_batch_store.create_many([row])
    if owner_id and normalized_owner_email:
        store.set_owner_email(owner_id, normalized_owner_email)
    _schedule_flow_profile(account_name)
    jobs = [_flow_job_response(item) for item in created]
    return {
        "batch_id": batch_id,
        "summary": {"total": 1, "accepted": len(jobs), "failed": 0},
        "jobs": jobs,
    }


@app.post("/api/admin/flow/images/generations", status_code=202)
async def admin_flow_create_generations(
    body: FlowImageGenerationRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    return await _enqueue_flow_image(body, owner_id, _normalize_owner_email(x_dola_owner_email))


@app.post("/api/admin/flow/videos/generations", status_code=202)
async def admin_flow_create_video_generation(
    body: FlowVideoGenerationRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    return await _enqueue_flow_video(body, owner_id, _normalize_owner_email(x_dola_owner_email))


@app.post(
    "/v1/flow/images/generations",
    status_code=202,
    tags=["Flow"],
    summary="Tạo một ảnh Google Flow",
    description="Tạo đúng một ảnh từ một prompt. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo.",
)
async def create_flow_image(
    req: PublicFlowImageGenerationRequest,
    authorization: str | None = Header(default=None),
):
    client = _flow_api_client(authorization)
    unbilled_request = FlowImageGenerationRequest(
        **req.model_dump(exclude={"billing_reservation_id", "billing_job_id", "billing_quantity", "billing_chargeable"}),
        billing_reservation_id=None,
        billing_job_id=None,
        billing_quantity=0,
        billing_chargeable=False,
    )
    result = await _enqueue_flow_image(
        unbilled_request,
        client["owner_id"],
        _normalize_owner_email(client.get("owner_email")),
    )
    return result["jobs"][0]


@app.post(
    "/v1/flow/videos/generations",
    status_code=202,
    tags=["Flow"],
    summary="Tạo một video Google Flow",
    description="Tạo đúng một video từ một prompt. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo.",
)
async def create_flow_video(
    req: PublicFlowVideoGenerationRequest,
    authorization: str | None = Header(default=None),
):
    client = _flow_api_client(authorization)
    unbilled_request = FlowVideoGenerationRequest(
        **req.model_dump(exclude={"billing_reservation_id", "billing_job_id", "billing_quantity", "billing_chargeable"}),
        billing_reservation_id=None,
        billing_job_id=None,
        billing_quantity=0,
        billing_chargeable=False,
    )
    result = await _enqueue_flow_video(
        unbilled_request,
        client["owner_id"],
        _normalize_owner_email(client.get("owner_email")),
    )
    return result["jobs"][0]


@app.get(
    "/v1/flow/jobs/{task_id}",
    tags=["Flow"],
    summary="Theo dõi một job Google Flow",
    description="Poll trạng thái job ảnh hoặc video Google Flow đến trạng thái cuối. Chỉ cần API key cá nhân (Authorization: Bearer).",
)
async def get_flow_job(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_maivideo_auth_token: str | None = Header(default=None, alias="X-MaiVideo-Auth-Token", include_in_schema=False),
):
    client = _flow_api_client(authorization)
    row = await asyncio.to_thread(
        flow_batch_store.get_for_owner,
        task_id,
        client["owner_id"],
    )
    if not row:
        raise HTTPException(404, "Flow task not found")
    return _flow_job_response(row)


def _unlink_flow_result_file(row: dict) -> bool:
    """Remove the local Gateway file belonging to a Flow job when present."""
    if not row:
        return False
    media_type = str(row.get("media_type") or "image")
    path = _local_flow_video_path(row) if media_type == "video" else _local_flow_image_path(row)
    if path is None or not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


async def _delete_flow_job_row(
    task_id: str,
    media_type: str,
    owner_id: str,
    fallback_row: dict,
) -> dict:
    """Delete a terminal Flow job record for owner_id and remove its local file when present."""
    removed_rows = await asyncio.to_thread(
        flow_batch_store.delete_terminal, [task_id], media_type, owner_id
    )
    if removed_rows:
        file_deleted = await asyncio.to_thread(_unlink_flow_result_file, removed_rows[0])
        deleted_row = removed_rows[0]
    else:
        latest = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
        if latest is not None:
            return {
                **_flow_job_response(latest),
                "ok": True,
                "cancelled": str(latest.get("status") or "") == "cancelled",
                "deleted": False,
                "provider_deleted": False,
                "file_deleted": False,
                "message": "Đã huỷ job Flow; giữ lại bản ghi chờ quyết toán credit.",
            }
        file_deleted = False
        deleted_row = fallback_row

    final_status = str(deleted_row.get("status") or "cancelled")
    return {
        "ok": True,
        "id": task_id,
        "media_type": media_type,
        "status": final_status,
        "cancelled": final_status == "cancelled",
        "deleted": True,
        "provider_deleted": True,
        "file_deleted": file_deleted,
        "message": "Đã huỷ và xoá job Flow.",
    }


@app.post(
    "/v1/flow/jobs/{task_id}/cancel",
    tags=["Flow"],
    summary="Huỷ một job Google Flow",
    description=(
        "Dừng một job ảnh hoặc video Google Flow đang chờ/đang tạo thuộc tài khoản API key. "
        "Truyền `?delete=true` nếu muốn xoá luôn bản ghi và file kết quả sau khi huỷ."
    ),
)
async def cancel_flow_job(
    task_id: str,
    delete: bool = False,
    authorization: str | None = Header(default=None),
):
    client = _flow_api_client(authorization)
    owner_id = client["owner_id"]
    row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
    if not row:
        raise HTTPException(404, "Flow task not found")

    media_type = str(row.get("media_type") or "image")
    current_status = str(row.get("status") or "").lower()
    if current_status in FlowBatchStore.ACTIVE_STATUSES:
        await asyncio.to_thread(
            flow_batch_store.cancel_active,
            task_id,
            error="Đã huỷ bởi người dùng qua API",
        )
        row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id) or row
    elif current_status != "cancelled" and not delete:
        raise HTTPException(409, "Job Flow đã kết thúc và không thể huỷ.")

    if delete:
        return await _delete_flow_job_row(task_id, media_type, owner_id, row)

    return {
        **_flow_job_response(row),
        "ok": True,
        "cancelled": True,
        "deleted": False,
        "provider_deleted": False,
        "message": "Đã huỷ job Flow.",
    }


@app.delete(
    "/v1/flow/jobs/{task_id}",
    tags=["Flow"],
    summary="Huỷ và xoá một job Google Flow",
    description=(
        "Huỷ job ảnh hoặc video Google Flow nếu đang chờ/đang tạo rồi xoá bản ghi và file cục bộ thuộc tài khoản API key."
    ),
)
async def delete_flow_job(
    task_id: str,
    authorization: str | None = Header(default=None),
):
    client = _flow_api_client(authorization)
    owner_id = client["owner_id"]
    row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
    if not row:
        raise HTTPException(404, "Flow task not found")

    media_type = str(row.get("media_type") or "image")
    current_status = str(row.get("status") or "").lower()
    if current_status in FlowBatchStore.ACTIVE_STATUSES:
        await asyncio.to_thread(
            flow_batch_store.cancel_active,
            task_id,
            error="Đã huỷ bởi người dùng qua API",
        )
        row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id) or row

    return await _delete_flow_job_row(task_id, media_type, owner_id, row)


@app.get("/api/admin/images/history")
async def admin_image_history(
    limit: int = 40,
    offset: int = 0,
    admin_scope: bool = False,
    owner_filter: str | None = None,
    provider: str = "all",
    status: str = "all",
    search: str = "",
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Page combined image history within the trusted Studio's requested scope."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    selected_owner = (owner_filter or "").strip().lower() if admin_scope else owner_id
    if admin_scope and selected_owner and selected_owner != "unassigned" and not re.fullmatch(r"[a-f0-9]{64}", selected_owner):
        raise HTTPException(400, "Người dùng không hợp lệ")
    selected_provider = str(provider or "all").strip().lower()
    if selected_provider not in {"all", "muse", "flow"}:
        raise HTTPException(400, "Nguồn lọc ảnh không hợp lệ")
    selected_status = str(status or "all").strip().lower()
    if selected_status not in {"all", "active", "completed", "failed", "cancelled"}:
        raise HTTPException(400, "Trạng thái lọc ảnh không hợp lệ")
    selected_search = str(search or "").strip()[:200]
    result = await asyncio.to_thread(
        read_image_history,
        flow_batch_store.database_path,
        selected_owner or None,
        limit,
        offset,
        admin_scope,
        provider=selected_provider,
        status=selected_status,
        search=selected_search,
    )
    if admin_scope and isinstance(result, dict):
        result["owner_emails"] = _cached_owner_email_map()
    return result


@app.get("/api/admin/flow/images/jobs")
async def admin_flow_image_jobs(
    limit: int = 100,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    def query_flow_image_jobs():
        email_map = _cached_owner_email_map()
        jobs = flow_batch_store.recent(limit, owner_id=owner_id, media_type="image")
        return {
            "jobs": [
                _flow_job_response(
                    row,
                    include_billing=True,
                    include_owner=True,
                    owner_email_map=email_map,
                )
                for row in jobs
            ],
            "total": len(jobs),
        }

    return await _run_fast(query_flow_image_jobs)


async def _recover_flow_image_preview(row: dict) -> str:
    """Re-download a legacy Flow image from its authenticated project profile."""
    task_id = str(row.get("id") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise RuntimeError("Mã job ảnh Flow không hợp lệ")
    if row.get("media_type") != "image" or row.get("status") != "completed":
        raise RuntimeError("Chỉ khôi phục được ảnh Flow đã hoàn tất")

    source_url = str(row.get("result_url") or "").strip()
    source_parts = urlparse(source_url)
    source_host = str(source_parts.hostname or "").casefold()
    trusted_source = (
        source_parts.scheme == "https"
        and (
            source_host == "flow-content.google"
            or any(
                source_host == domain or source_host.endswith("." + domain)
                for domain in ("googleusercontent.com", "googleapis.com", "google.com")
            )
        )
    )
    if not trusted_source:
        raise RuntimeError("Job không có URL Google Flow hợp lệ để khôi phục")

    profile_email = str(row.get("account_email") or row.get("google_email") or "").strip()
    if profile_email:
        account_name, _account, _email = _resolve_flow_profile(profile_email)
    else:
        profile_ref = str(row.get("account") or "").strip()
        account = next(
            (
                item for item in pool.list_accounts()
                if str(item.get("name") or "").strip().casefold() == profile_ref.casefold()
            ),
            None,
        )
        if account is None:
            raise RuntimeError("Job không lưu tài khoản Google để khôi phục ảnh")
        account_name = str(account.get("name") or "")
    project_id = str(row.get("project_id") or "").strip()
    if not re.fullmatch(r"[a-f0-9-]{20,40}", project_id, re.I):
        raise RuntimeError("Job không lưu mã project Flow để khôi phục ảnh")
    project_url = f"https://flow.google.com/project/{project_id}"

    profile_lock = FLOW_PROFILE_LOCKS.setdefault(account_name, asyncio.Lock())
    try:
        await asyncio.wait_for(profile_lock.acquire(), timeout=120)
    except asyncio.TimeoutError as exc:
        raise RuntimeError("Profile Flow đang xử lý job khác; hãy thử khôi phục lại sau") from exc

    manager = None
    pool_slot = None
    driver_broken = False
    context = None
    page = None
    account_lock = pool.account_lock(account_name)
    acquired_account_lock = False
    opened_context = False
    opened_page = False
    try:
        profile_session = OPEN_PROFILE_SESSIONS.get(account_name)
        if profile_session is not None and not profile_session.get("cleaned"):
            context = profile_session.get("context")
            if context is None:
                raise RuntimeError("Profile Flow đang mở nhưng chưa sẵn sàng")
            page = await context.new_page()
            opened_page = True
        else:
            if account_lock.locked() or account_name in pool._polling_accounts:
                raise RuntimeError("Profile Flow đang được sử dụng; hãy thử khôi phục lại sau")
            await account_lock.acquire()
            acquired_account_lock = True
            proxy = await _run_slow_io(pool.proxy_for_account, account_name)
            pool_slot, manager = await _PLAYWRIGHT_DRIVER_POOL.acquire()
            context = await launch_account_context(
                manager,
                account_name,
                headless=False,
                use_extension=False,
                hide_window=True,
                minimize_window=True,
                proxy=proxy,
                initial_url=project_url,
                initial_url_timeout_ms=FLOW_PROFILE_START_TIMEOUT_MS,
            )
            opened_context = True
            pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            page = next(
                (
                    candidate for candidate in reversed(pages)
                    if _flow_project_id_from_url(str(candidate.url or "")) == project_id
                ),
                pages[-1] if pages else None,
            )
            if page is None:
                page = await context.new_page()
                await _flow_keep_window_minimized(context)
            opened_page = True

        if _flow_project_id_from_url(str(page.url or "")) != project_id:
            await page.goto(project_url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(1800)
        body_text = await page.locator("body").inner_text(timeout=10000)
        if _flow_requires_sign_in(str(page.url or ""), body_text):
            pool.set_flow_login_status(account_name, False)
            raise RuntimeError("Profile Flow cần đăng nhập lại để khôi phục ảnh")

        saved_url = await _flow_save_image(page, context, source_url, task_id)
        if saved_url:
            return saved_url

        target_path = source_parts.path.rstrip("/")
        sources = await _flow_media_sources(page, "image", include_unloaded=True)
        for candidate in sorted(sources):
            candidate_parts = urlparse(candidate)
            if candidate_parts.path.rstrip("/") != target_path:
                continue
            saved_url = await _flow_save_image(page, context, candidate, task_id)
            if saved_url:
                return saved_url
        result_sources = []
        result_deadline = time.monotonic() + 30
        while time.monotonic() < result_deadline:
            result_sources = await _flow_generated_image_tile_sources(page)
            if result_sources:
                break
            await page.wait_for_timeout(500)
        if len(result_sources) > 1:
            raise RuntimeError(
                "Project Flow có nhiều ảnh kết quả nên không thể xác định ảnh job này an toàn"
            )
        if result_sources:
            saved_url = await _flow_save_image(page, context, result_sources[0], task_id)
            if saved_url:
                return saved_url
        raise RuntimeError(
            "Không tìm thấy thẻ ảnh kết quả trong project Flow; URL ảnh có thể đã hết hạn"
        )
    except HTTPException:
        raise
    except RuntimeError:
        raise
    except Exception as exc:
        driver_broken = context is None or _is_playwright_driver_broken_error(exc)
        raise RuntimeError(f"Không thể khôi phục ảnh từ profile Flow: {str(exc)[:240]}") from exc
    finally:
        if opened_page and page is not None:
            try:
                await page.close()
            except Exception:
                pass
        if opened_context and context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if pool_slot is not None:
            await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot, broken=driver_broken)
            pool_slot = None
            manager = None
        if acquired_account_lock and account_lock.locked():
            account_lock.release()
        if profile_lock.locked():
            profile_lock.release()


@app.get("/api/admin/flow/images/jobs/{task_id}/details")
async def admin_flow_image_job_details(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Return the saved Flow image settings and references for its history actions."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise HTTPException(404, "Không tìm thấy ảnh Flow")
    if owner_id:
        row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
    else:
        row = await asyncio.to_thread(flow_batch_store.get, task_id)
    if not row or row.get("media_type") != "image":
        raise HTTPException(404, "Không tìm thấy ảnh Flow")
    result = _flow_job_response(row, include_billing=True)
    result["reference_images"] = row.get("reference_images") or []
    result["reference_image_names"] = row.get("reference_image_names") or []
    result["reference_count"] = len(result["reference_images"])
    return result


@app.post("/api/admin/flow/images/jobs/{task_id}/recover-preview")
async def admin_flow_image_job_recover_preview(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Persist a legacy remote Flow image into Gateway storage for preview."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise HTTPException(404, "Không tìm thấy ảnh Flow")
    if owner_id:
        row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
    else:
        row = await asyncio.to_thread(flow_batch_store.get, task_id)
    if not row or row.get("media_type") != "image":
        raise HTTPException(404, "Không tìm thấy ảnh Flow")

    existing_path = _local_flow_image_path(row)
    if existing_path is not None and existing_path.is_file():
        return {"ok": True, "recovered": False, "result_url": row.get("result_url") or ""}

    try:
        result_url = await _recover_flow_image_preview(row)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    updated = await asyncio.to_thread(
        flow_batch_store.update,
        task_id,
        result_url=result_url,
        error="",
    )
    return {
        "ok": True,
        "recovered": True,
        "result_url": updated.get("result_url") or result_url,
        "job": _flow_job_response(updated, include_billing=True),
    }


@app.get("/api/admin/flow/images/jobs/billing-pending")
async def admin_flow_image_jobs_billing_pending(
    limit: int = 200,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    def query_flow_billing_pending():
        jobs = flow_batch_store.pending_billing(
            owner_id=owner_id, media_type="image", limit=limit
        )
        return {
            "jobs": [_flow_job_response(row, include_billing=True) for row in jobs],
            "total": len(jobs),
        }

    return await _run_fast(query_flow_billing_pending)


@app.post("/api/admin/flow/images/jobs/{task_id}/credit-settlement")
async def admin_flow_image_job_credit_settlement(
    task_id: str,
    body: FlowImageCreditSettlementRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    row = flow_batch_store.get_for_owner(task_id, owner_id) if owner_id else flow_batch_store.get(task_id)
    if not row or row.get("media_type") != "image":
        raise HTTPException(404, "Không tìm thấy ảnh Flow")
    if not row.get("billing_reservation_id"):
        raise HTTPException(409, "Ảnh Flow này không có reservation credit cần quyết toán")
    existing = str(row.get("billing_status") or "")
    if existing in {"committed", "released"}:
        return {"ok": True, "status": existing}
    terminal_status = str(row.get("status") or "")
    if terminal_status == "completed":
        expected = "committed" if row.get("result_url") else "released"
    else:
        expected = "released" if terminal_status in {"failed", "cancelled"} else ""
    if not expected:
        raise HTTPException(409, "Job Flow chưa có kết quả cuối cùng để quyết toán credit")
    if body.status != expected:
        raise HTTPException(409, "Trạng thái quyết toán credit không khớp kết quả ảnh Flow")
    updated = await asyncio.to_thread(flow_batch_store.set_billing_status, task_id, body.status)
    return {"ok": True, "status": updated.get("billing_status") if updated else ""}


@app.post("/api/admin/flow/videos/jobs/{task_id}/credit-settlement")
async def admin_flow_video_job_credit_settlement(
    task_id: str,
    body: FlowVideoCreditSettlementRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    row = (
        flow_batch_store.get_for_owner(task_id, owner_id)
        if owner_id
        else flow_batch_store.get(task_id)
    )
    if not row or row.get("media_type") != "video":
        raise HTTPException(404, "Không tìm thấy video Flow")
    if not row.get("billing_reservation_id"):
        raise HTTPException(409, "Video Flow này không có reservation credit cần quyết toán")

    existing = str(row.get("billing_status") or "")
    if existing in {"committed", "released"}:
        return {"ok": True, "status": existing}
    terminal_status = str(row.get("status") or "")
    if terminal_status == "completed":
        expected = "committed" if row.get("result_url") else "released"
    else:
        expected = "released" if terminal_status in {"failed", "cancelled"} else ""
    if not expected:
        raise HTTPException(409, "Job Flow chưa có kết quả cuối cùng để quyết toán credit")
    if body.status != expected:
        raise HTTPException(409, "Trạng thái quyết toán credit không khớp kết quả video Flow")
    updated = await asyncio.to_thread(flow_batch_store.set_billing_status, task_id, body.status)
    return {"ok": True, "status": updated.get("billing_status") if updated else ""}


_VN_TZ = timezone(timedelta(hours=7))


def _parse_vn_date_bounds(
    date_from: str | None,
    date_to: str | None,
) -> tuple[float | None, float | None]:
    created_after: float | None = None
    created_before: float | None = None
    raw_from = str(date_from or "").strip()
    raw_to = str(date_to or "").strip()
    if raw_from:
        try:
            dt = datetime.strptime(raw_from, "%Y-%m-%d").replace(tzinfo=_VN_TZ)
        except ValueError as exc:
            raise HTTPException(422, "date_from phải có định dạng YYYY-MM-DD") from exc
        created_after = dt.timestamp()
    if raw_to:
        try:
            dt = datetime.strptime(raw_to, "%Y-%m-%d").replace(tzinfo=_VN_TZ) + timedelta(days=1)
        except ValueError as exc:
            raise HTTPException(422, "date_to phải có định dạng YYYY-MM-DD") from exc
        created_before = dt.timestamp()
    return created_after, created_before


@app.get("/api/admin/flow/videos/jobs")
async def admin_flow_video_jobs(
    limit: int = 100,
    offset: int = 0,
    include_owners: bool = False,
    compact: bool = False,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    created_after, created_before = _parse_vn_date_bounds(date_from, date_to)
    page_limit = min(max(int(limit or 100), 1), 500)
    page_offset = max(int(offset or 0), 0)

    def query_flow_jobs():
        email_map = _cached_owner_email_map()
        jobs = flow_batch_store.recent(
            page_limit,
            owner_id=owner_id,
            media_type="video",
            offset=page_offset,
            status=status,
            created_after=created_after,
            created_before=created_before,
            search=search,
            compact=compact,
        )
        total = flow_batch_store.count(
            owner_id=owner_id,
            media_type="video",
            status=status,
            created_after=created_after,
            created_before=created_before,
            search=search,
        )
        status_counts = flow_batch_store.status_counts(
            owner_id=owner_id,
            media_type="video",
            created_after=created_after,
            created_before=created_before,
            search=search,
        )
        result = {
            "jobs": [
                _flow_job_response(
                    row,
                    include_billing=True,
                    include_owner=True,
                    owner_email_map=email_map,
                    compact=compact,
                )
                for row in jobs
            ],
            "total": total,
            "limit": page_limit,
            "offset": page_offset,
            "has_more": page_offset + len(jobs) < total,
            "status_counts": status_counts,
        }
        if include_owners:
            summaries = flow_batch_store.owner_summaries(media_type="video")
            result["owners"] = [
                {
                    "owner_id": item["owner_id"],
                    "count": item["count"],
                    "owner_email": _normalize_owner_email(item.get("owner_email"))
                    or email_map.get(str(item.get("owner_id") or "").lower(), ""),
                }
                for item in summaries
            ]
        return result

    return await _run_fast(query_flow_jobs)


@app.get("/api/admin/flow/videos/jobs/{task_id}/details")
async def admin_flow_video_job_details(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Return full prompt and reference URLs for a Flow video job on demand."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise HTTPException(404, "Không tìm thấy video Flow")
    if owner_id:
        row = await asyncio.to_thread(flow_batch_store.get_for_owner, task_id, owner_id)
    else:
        row = await asyncio.to_thread(flow_batch_store.get, task_id)
    if not row or row.get("media_type") != "video":
        raise HTTPException(404, "Không tìm thấy video Flow")
    email_map = await asyncio.to_thread(_cached_owner_email_map)
    return _flow_job_response(
        row,
        include_billing=True,
        include_owner=True,
        owner_email_map=email_map,
        compact=False,
    )


@app.post("/api/admin/flow/videos/jobs/{task_id}/cancel")
async def admin_flow_video_cancel_job(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Cancel one active Flow video while retaining its queue record."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    row = (
        flow_batch_store.get_for_owner(task_id, owner_id)
        if owner_id
        else flow_batch_store.get(task_id)
    )
    if not row or row.get("media_type") != "video":
        raise HTTPException(404, "Không tìm thấy video Flow.")
    cancelled = await asyncio.to_thread(flow_batch_store.cancel_active, task_id)
    if not cancelled:
        raise HTTPException(409, "Video Flow không còn ở trạng thái đang chờ hoặc đang tạo.")
    updated = await asyncio.to_thread(flow_batch_store.get, task_id)
    return {
        **_flow_job_response(updated or row, include_billing=True),
        "message": "Đã dừng job Flow và giữ lại trong lịch sử.",
    }


@app.post("/api/admin/flow/videos/jobs/{task_id}/poll")
async def admin_flow_video_poll_job(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Reopen an already-submitted Flow video project in poll-only mode without resending."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    row = (
        flow_batch_store.get_for_owner(task_id, owner_id)
        if owner_id
        else flow_batch_store.get(task_id)
    )
    if not row or row.get("media_type") != "video":
        raise HTTPException(404, "Không tìm thấy video Flow.")
    if not FlowBatchStore.can_resume_poll_only(row):
        raise HTTPException(
            409,
            "Job video Flow này không đủ điều kiện poll lại dự án cũ.",
        )
    account_name = str(row.get("account") or "").strip()
    if not account_name or not any(
        str(item.get("name") or "") == account_name for item in pool.list_accounts()
    ):
        raise HTTPException(
            409,
            "Profile Flow của job này không còn trên hệ thống để mở lại.",
        )
    updated = await asyncio.to_thread(flow_batch_store.resume_poll_only, task_id)
    if not updated:
        raise HTTPException(
            409,
            "Job video Flow này không còn ở trạng thái cho phép poll lại.",
        )
    _schedule_flow_profile(account_name)
    email_map = store.owner_email_map()
    return {
        **_flow_job_response(
            updated,
            include_billing=True,
            include_owner=True,
            owner_email_map=email_map,
        ),
        "message": "Đã mở lại dự án Flow để poll tiếp; không gửi lại prompt.",
    }


@app.post("/api/admin/flow/videos/jobs/bulk-delete")
async def admin_flow_video_jobs_bulk_delete(
    body: FlowVideoBulkDelete,
    x_admin_key: str | None = Header(default=None),
    x_maivideo_auth_token: str | None = Header(default=None, alias="X-MaiVideo-Auth-Token"),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Delete selected terminal Flow video jobs and their own Gateway artifacts."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một video Flow")

    allow_unsettled_billing = owner_id is None
    if owner_id and x_maivideo_auth_token:
        for task_id in ids:
            row = await asyncio.to_thread(flow_batch_store.get, task_id)
            if (
                not row
                or row.get("media_type") != "video"
                or str(row.get("owner_id") or "") != owner_id
                or row.get("status") not in {"completed", "failed", "cancelled"}
                or not row.get("billing_reservation_id")
                or row.get("billing_status") != "reserved"
            ):
                continue
            outcome = "succeeded" if row.get("status") == "completed" else "failed"
            settlement_status = "committed" if outcome == "succeeded" else "released"
            try:
                await settle_seedance_video_credit(
                    token=x_maivideo_auth_token,
                    reservation_id=row.get("billing_reservation_id"),
                    billing_job_id=row.get("billing_job_id") or task_id,
                    quantity=row.get("billing_quantity") or 1,
                    successful_units=1 if outcome == "succeeded" else 0,
                    base_url=config.MAIVIDEO_LOCAL_URL,
                    outcome=outcome,
                )
                await asyncio.to_thread(flow_batch_store.set_billing_status, task_id, settlement_status)
            except Exception:
                continue

    removed_rows = await asyncio.to_thread(
        flow_batch_store.delete_terminal,
        ids,
        "video",
        owner_id,
        allow_unsettled_billing=allow_unsettled_billing,
    )
    deleted_ids = {str(row.get("id") or "") for row in removed_rows}
    skipped = []
    for task_id in ids:
        if task_id in deleted_ids:
            continue
        current = await asyncio.to_thread(flow_batch_store.get, task_id)
        if current and current.get("billing_reservation_id") and current.get("billing_status") == "reserved":
            error = "Video đang chờ quyết toán credit; hãy làm mới hàng đợi rồi thử xoá lại."
        else:
            error = "Job không còn tồn tại, đang chạy hoặc không thuộc phạm vi video Flow."
        skipped.append({"id": task_id, "error": error})
    file_deleted = []
    file_errors = []
    for row in removed_rows:
        path = _local_flow_video_path(row)
        if path is None or not path.exists():
            continue
        try:
            path.unlink()
            file_deleted.append(str(row.get("id") or ""))
        except OSError as exc:
            file_errors.append({"id": str(row.get("id") or ""), "error": str(exc)[:240]})
    return {
        "ok": True,
        "deleted": [str(row.get("id") or "") for row in removed_rows],
        "file_deleted": file_deleted,
        "file_errors": file_errors,
        "skipped": skipped,
    }


@app.post("/api/admin/flow/images/jobs/bulk-delete")
async def admin_flow_image_jobs_bulk_delete(
    body: FlowVideoBulkDelete,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Delete selected terminal Flow image jobs and their saved result files."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một ảnh Flow")

    removed_rows = await asyncio.to_thread(
        flow_batch_store.delete_terminal, ids, "image", owner_id
    )
    deleted_ids = {str(row.get("id") or "") for row in removed_rows}
    skipped = []
    for task_id in ids:
        if task_id in deleted_ids:
            continue
        current = await asyncio.to_thread(flow_batch_store.get, task_id)
        if current and current.get("billing_reservation_id") and current.get("billing_status") == "reserved":
            error = "Ảnh đang chờ quyết toán credit; hãy làm mới lịch sử rồi thử xoá lại."
        else:
            error = "Job không còn tồn tại, đang chạy hoặc không thuộc phạm vi ảnh Flow."
        skipped.append({"id": task_id, "error": error})
    file_deleted = []
    file_errors = []
    for row in removed_rows:
        path = _local_flow_image_path(row)
        if path is None or not path.exists():
            continue
        try:
            path.unlink()
            file_deleted.append(str(row.get("id") or ""))
        except OSError as exc:
            file_errors.append({"id": str(row.get("id") or ""), "error": str(exc)[:240]})
    return {
        "ok": True,
        "deleted": [str(row.get("id") or "") for row in removed_rows],
        "file_deleted": file_deleted,
        "file_errors": file_errors,
        "skipped": skipped,
    }


@app.delete("/api/admin/accounts/{name}/open-profile")
async def admin_account_close_profile(name: str, x_admin_key: str | None = Header(default=None)):
    """Closes an interactive profile and releases it back to the render pool."""
    _admin_auth(x_admin_key)
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid account name")
    if name not in pool.accounts:
        raise HTTPException(404, "account not found")
    closed, login_ok = await _close_open_profile(name)
    return {"ok": True, "name": name, "closed": closed, "login_ok": login_ok}


def _muse_profile_is_eligible(account: dict | None, media_type: str | None = None) -> bool:
    """Only route a Muse job to a profile explicitly enabled for its flow."""
    if not account or account.get("muse_enabled") is not True:
        return False
    if account.get("muse_login_ok") is False:
        return False
    if media_type == "video" and account.get("muse_video_enabled") is not True:
        return False
    return True


def _resolve_muse_profile(account_email: str) -> tuple[str, dict, str]:
    """Resolve an existing Studio profile by its stored or Google email."""
    email = str(account_email or MUSE_DEFAULT_PROFILE_EMAIL).strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Email profile Muse không hợp lệ")
    accounts = pool.list_accounts()
    exact = []
    alias = []
    for item in accounts:
        addresses = [
            str(item.get("email") or "").strip(),
            str(item.get("google_email") or "").strip(),
            str(item.get("name") or "").strip(),
        ]
        if any(value.casefold() == email.casefold() for value in addresses):
            exact.append(item)
        elif any(google_emails_match(value, email) for value in addresses if value):
            alias.append(item)
    matches = exact or alias
    if not matches:
        raise HTTPException(404, f"Không tìm thấy profile cho {email}")
    selected = matches[0]
    if selected.get("muse_enabled") is not True:
        reason = str(selected.get("muse_disabled_reason") or "").strip()
        if reason:
            raise HTTPException(409, f"Điều phối Muse của profile này đã tắt: {reason}")
        raise HTTPException(409, "Profile này chưa được bật cho Muse tại Tài khoản Muse và Flow")
    if selected.get("muse_login_ok") is False:
        raise HTTPException(409, "Profile chưa đăng nhập Muse. Hãy dùng Đăng nhập Muse tại Tài khoản Muse và Flow.")
    return (
        str(selected.get("name") or ""),
        selected,
        str(selected.get("google_email") or selected.get("email") or email),
    )


def _muse_video_unavailable_message(accounts: list[dict]) -> str:
    """Use an absolute estimate so stored job errors remain accurate when polled later."""
    message = "Hiện tại đã hết tài khoản Muse tạo video. Vui lòng thử lại sau"
    now = time.time()
    deadlines = []
    for account in accounts:
        if account.get("muse_login_ok") is False:
            continue
        until = account.get("muse_video_resume_at")
        if until is None:
            until = max(account.get("muse_weekly_until") or 0, account.get("muse_video_cooldown_until") or 0)
        if until > now:
            deadlines.append(until)
    if not deadlines:
        return message + ". Hiện chưa có thời gian dự kiến mở lại."
    retry_at = datetime.fromtimestamp(math.ceil(min(deadlines)), timezone(timedelta(hours=7)))
    return f"{message} {retry_at:%H:%M:%S ngày %d/%m/%Y} (dự kiến, giờ Việt Nam)."


def _muse_video_wait_message(accounts: list[dict]) -> str:
    waiting = [a for a in accounts if (a.get("muse_video_cooldown_until") or 0) > time.time()]
    if not waiting:
        return ""
    first = min(waiting, key=lambda a: a["muse_video_cooldown_until"])
    return first.get("muse_video_error") or "Đang chờ Muse cấp lại lượt video."


def _select_muse_profile(
    projected_load: dict[str, int] | None = None,
    *,
    media_type: str | None = None,
    exclude_profile_names: set[str] | None = None,
) -> tuple[str, dict, str]:
    """Pick the least-loaded eligible profile without per-profile duration limits."""
    projected_load = projected_load or {}
    excluded_names = {str(name) for name in (exclude_profile_names or set())}
    all_accounts = pool.list_accounts()
    muse_accounts = [
        account for account in all_accounts
        if _muse_profile_is_eligible(account)
        and str(account.get("name") or "") not in excluded_names
    ]
    accounts = [
        account for account in muse_accounts
        if _muse_profile_is_eligible(account, media_type)
    ]
    if not accounts:
        if media_type == "video":
            raise HTTPException(409, _muse_video_unavailable_message(all_accounts))
        credit_paused = [
            str(account.get("muse_disabled_reason") or "").strip()
            for account in all_accounts
            if account.get("muse_disabled_reason")
        ]
        detail = "Không có profile Muse đã đăng nhập trong nhóm đang bật. Hãy dùng Đăng nhập Muse hoặc bật profile tại Tài khoản Muse và Flow."
        if credit_paused:
            detail = "Không còn profile Muse được điều phối. " + " ".join(dict.fromkeys(credit_paused[:3]))
        raise HTTPException(409, detail)

    usage = muse_batch_store.profile_usage()
    flow_loads = flow_batch_store.active_counts_by_account()
    accounts.sort(key=lambda account: (
        int(usage.get(account["name"], {}).get("active_tasks", 0))
        + int(flow_loads.get(str(account.get("name") or ""), 0))
        + int(projected_load.get(str(account["name"]), 0)),
        bool(account.get("busy")),
        float(usage.get(account["name"], {}).get("last_used_at", 0)),
        int(account.get("used_today") or 0),
        float(account.get("last_used_at") or 0),
        str(account["name"]).casefold(),
    ))
    selected = accounts[0]
    name = str(selected.get("name") or "")
    email = str(selected.get("google_email") or selected.get("email") or name)
    return name, selected, email


def _select_muse_profiles(
    count: int,
    account_email: str | None = None,
    media_type: str | None = None,
    duration: int | None = None,
) -> list[tuple[str, str]]:
    """Assign every task to a profile, spreading an automatic batch by load."""
    if account_email:
        name, account, email = _resolve_muse_profile(account_email)
        if media_type == "video" and account.get("muse_video_enabled") is not True:
            if account.get("muse_video_cooldown_until"):
                raise HTTPException(409, _muse_video_wait_message([account]))
            reason = str(account.get("muse_video_error") or "Muse đã từ chối tạo video trên profile này.")
            raise HTTPException(
                409,
                f"Profile {email} hiện không được dùng để tạo video Muse: {reason} "
                "Bật lại Muse video sau khi quyền/khu vực đã thay đổi.",
            )
        if media_type == "video" and duration and int(duration) not in MUSE_ALLOWED_DURATIONS:
            raise HTTPException(422, "Thời lượng video Muse chỉ hỗ trợ từ 5s đến 30s")
        return [(name, email)] * count

    # Take one snapshot for the whole batch. Calling _select_muse_profile for
    # every prompt re-scans Chromium profiles, metadata, and task usage each
    # time; large batches can otherwise block this single Uvicorn event loop
    # long enough for /health and /api/admin/accounts to time out.
    all_accounts = pool.list_accounts()
    muse_accounts = [
        account for account in all_accounts
        if _muse_profile_is_eligible(account)
    ]
    accounts = [
        account for account in muse_accounts
        if _muse_profile_is_eligible(account, media_type)
    ]
    if not accounts:
        if media_type == "video":
            raise HTTPException(409, _muse_video_unavailable_message(all_accounts))
        credit_paused = [
            str(account.get("muse_disabled_reason") or "").strip()
            for account in all_accounts
            if account.get("muse_disabled_reason")
        ]
        detail = "Không có profile Muse đã đăng nhập trong nhóm đang bật. Hãy dùng Đăng nhập Muse hoặc bật profile tại Tài khoản Muse và Flow."
        if credit_paused:
            detail = "Không còn profile Muse được điều phối. " + " ".join(dict.fromkeys(credit_paused[:3]))
        raise HTTPException(409, detail)

    usage = muse_batch_store.profile_usage()
    flow_loads = flow_batch_store.active_counts_by_account()
    assignments = []
    projected_load: dict[str, int] = {}
    for _ in range(count):
        selected = min(accounts, key=lambda account: (
            int(usage.get(account["name"], {}).get("active_tasks", 0))
            + int(flow_loads.get(str(account.get("name") or ""), 0))
            + int(projected_load.get(str(account["name"]), 0)),
            # A profile lock serializes browser work; it should not remove an
            # otherwise eligible Muse profile from load balancing.
            bool(account.get("busy")),
            float(usage.get(account["name"], {}).get("last_used_at", 0)),
            int(account.get("used_today") or 0),
            float(account.get("last_used_at") or 0),
            str(account["name"]).casefold(),
        ))
        name = str(selected.get("name") or "")
        email = str(selected.get("google_email") or selected.get("email") or name)
        assignments.append((name, email))
        projected_load[name] = projected_load.get(name, 0) + 1
    return assignments


def _rebalance_queued_muse_jobs() -> set[str]:
    """Redistribute unsent automatic jobs to the least-loaded eligible Muse profiles."""
    pending = muse_batch_store.active_for_profile_rebalance()
    automatic_rows = [
        row for row in pending
        if row.get("status") == "queued"
        # A retry has already selected a profile that excludes prior failures.
        # Keep it pinned while queued so load balancing cannot route it back to
        # the profile that Muse already refused on.
        and not any(
            int(row.get(field) or 0) > 0
            for field in (
                "reference_image_retry_count",
                "automatic_profile_retry_count",
                "prompt_refusal_retry_count",
            )
        )
        and (
            row.get("assignment_mode") == "auto"
            or (
                row.get("assignment_mode") == "legacy"
                and not row.get("api_key_hash")
            )
        )
    ]
    if not automatic_rows:
        return set()

    automatic_ids = {str(row.get("id") or "") for row in automatic_rows}
    loads: dict[str, int] = flow_batch_store.active_counts_by_account()
    for row in pending:
        account_name = str(row.get("account") or "").strip()
        if account_name and str(row.get("id") or "") not in automatic_ids:
            loads[account_name] = loads.get(account_name, 0) + 1

    accounts = [
        account for account in pool.list_accounts()
        if _muse_profile_is_eligible(account)
    ]
    usage = muse_batch_store.profile_usage()
    changed_batches: set[str] = set()
    for row in automatic_rows:
        media_type = str(row.get("media_type") or "image")
        current_name = str(row.get("account") or "").strip()
        eligible = [
            account for account in accounts
            if _muse_profile_is_eligible(account, media_type)
        ]
        if not eligible:
            continue
        def sort_key(account: dict):
            name = str(account.get("name") or "")
            return (
                loads.get(name, 0),
                # Equal load is not progress: busy/last-used flags change as
                # workers open Chromium and can otherwise bounce queued jobs.
                name != current_name,
                # Keep locked profiles in the pool; their browser work will
                # wait on the per-profile lock while queued load is spread.
                bool(account.get("busy")),
                float(usage.get(name, {}).get("last_used_at", 0)),
                int(account.get("used_today") or 0),
                float(account.get("last_used_at") or 0),
                name.casefold(),
            )

        selected = min(eligible, key=sort_key)
        target_name = str(selected.get("name") or "").strip()
        target_email = str(selected.get("google_email") or selected.get("email") or target_name)
        current_name = str(row.get("account") or "").strip()
        assigned = target_name == current_name
        if target_name and target_name != current_name:
            assigned = muse_batch_store.reassign_queued(
                str(row.get("id") or ""), current_name, target_name, target_email
            )
            if assigned:
                batch_id = str(row.get("batch_id") or "").strip()
                if batch_id:
                    changed_batches.add(batch_id)
        actual_name = target_name if assigned else current_name
        if actual_name:
            loads[actual_name] = loads.get(actual_name, 0) + 1

    return changed_batches


async def _wake_queued_muse_jobs():
    async with MEDIA_PROFILE_SELECTION_LOCK:
        try:
            pending_batches = muse_batch_store.pending_batch_ids()
            # Profile assignments are chosen when the batch is accepted. A
            # worker finishing only frees a global slot; rebalancing here
            # would move every still-queued automatic task to the profile
            # that currently looks least loaded, causing visible profile churn.
            for batch_id in pending_batches:
                _schedule_muse_batch(batch_id)
        except Exception as exc:
            # A storage error is not a reason to relaunch Chromium profiles.
            print(
                f"[muse-batch] skipped queue wake after storage error: "
                f"{str(exc)[:240]}",
                flush=True,
            )


def _reroute_queued_muse_rows(
    rows: list[dict],
    *,
    media_type: str,
    failed_profile_email: str,
    failed_profile_name: str = "",
    failed_profile_reason: str = "",
) -> int:
    """Move unsent rows away from a profile when Muse rejects the media type."""
    rerouted = 0
    for row in rows:
        current = muse_batch_store.get(str(row.get("id") or ""))
        if not current or current.get("status") != "queued":
            continue
        try:
            account_name, _account, account_email = _select_muse_profile(
                media_type=media_type,
                exclude_profile_names={failed_profile_name} if failed_profile_name else set(),
            )
        except HTTPException as exc:
            muse_batch_store.update(
                str(current["id"]),
                status="failed",
                error=str(exc.detail) if media_type == "video" else (
                    f"Prompt chưa được gửi vì profile {failed_profile_email} "
                    f"{failed_profile_reason or f'bị Muse chặn tạo {media_type}'}; "
                    f"không còn profile phù hợp. {exc.detail}"
                )[:500],
                finished_at=time.time(),
            )
            continue
        muse_batch_store.update(
            str(current["id"]),
            account=account_name,
            account_email=account_email,
            error="",
        )
        rerouted += 1
    return rerouted


async def _muse_open_profile_page(
    account_name: str,
    email: str,
    target: str,
    allow_job_id: str | None = None,
    thread_url: str | None = None,
    thread_key: str | None = None,
) -> dict:
    """Open Muse or Gmail in the selected persistent profile for manual auth."""
    if thread_url and (target != "muse" or not _is_muse_thread_url(thread_url)):
        raise ValueError("URL hội thoại Muse không hợp lệ")
    existing = OPEN_PROFILE_SESSIONS.get(account_name)
    if existing is None or existing.get("cleaned"):
        await _open_account_profile(account_name, allow_job_id=allow_job_id, target="muse")
        existing = OPEN_PROFILE_SESSIONS.get(account_name)
    if existing is None or existing.get("cleaned"):
        raise RuntimeError("Không giữ được profile Chromium đang mở")

    context = existing["context"]
    destination = thread_url or (
        MUSE_NEW_THREAD_URL
        if target == "muse"
        else "https://mail.google.com/mail/u/0/#inbox"
    )
    pages = [page for page in context.pages if not page.is_closed()]
    page_key = f"thread:{thread_key}" if thread_url and thread_key else target
    muse_pages = existing.setdefault("muse_pages", {})
    if thread_url:
        # Keep the existing Muse page untouched; open each job's conversation
        # in a dedicated tab within the profile that created that job.
        page = muse_pages.get(page_key)
        if page is None or page.is_closed():
            page = await context.new_page()
    elif target == "muse":
        page = next((item for item in pages if "muse.ai" in str(item.url or "")), None)
    else:
        page = next((item for item in pages if "mail.google.com" in str(item.url or "")), None)
    if page is None:
        if target == "muse" and pages:
            page = pages[0]
        else:
            page = await context.new_page()
    await page.goto(destination, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(1200)

    email_filled = False
    email_submitted = False
    if target == "muse":
        email_inputs = page.locator("input[type='email'], input[inputmode='email'], input")
        for index in range(await email_inputs.count()):
            input_item = email_inputs.nth(index)
            try:
                if not await input_item.is_visible():
                    continue
                metadata = await input_item.evaluate(
                    """el => ({
                      type: el.getAttribute('type') || '',
                      mode: el.getAttribute('inputmode') || '',
                      autocomplete: el.getAttribute('autocomplete') || '',
                      name: el.getAttribute('name') || '',
                      label: el.getAttribute('aria-label') || '',
                      placeholder: el.getAttribute('placeholder') || '',
                      labelledby: (el.getAttribute('aria-labelledby') || '').split(/\\s+/)
                        .map(id => document.getElementById(id)?.innerText || '').join(' '),
                      labels: Array.from(el.labels || []).map(item => item.innerText || '').join(' ')
                    })"""
                )
                if str(metadata.get("type") or "").lower() in {"password", "search", "hidden", "submit"}:
                    continue
                searchable = " ".join(str(value or "") for value in metadata.values()).lower()
                if not (
                    metadata.get("type") == "email"
                    or metadata.get("mode") == "email"
                    or str(metadata.get("autocomplete") or "").lower() == "email"
                    or re.search(r"email|mobile number|phone number", searchable)
                ):
                    continue
                await input_item.fill(email)
                email_filled = True
                await page.wait_for_timeout(250)
                buttons = page.get_by_role("button")
                for button_index in range(await buttons.count()):
                    button = buttons.nth(button_index)
                    try:
                        label = " ".join([
                            str(await button.get_attribute("aria-label") or ""),
                            str(await button.get_attribute("title") or ""),
                            str(await button.inner_text() or ""),
                        ]).strip().lower()
                        if await button.is_visible() and await button.is_enabled() and re.search(
                            r"continue|next|send code|log in|sign in", label
                        ):
                            await button.click(timeout=10000)
                            email_submitted = True
                            await page.wait_for_timeout(1200)
                            break
                    except Exception:
                        continue
                if not email_submitted:
                    try:
                        await input_item.press("Enter", timeout=3000)
                        email_submitted = True
                        await page.wait_for_timeout(1200)
                    except Exception:
                        pass
                break
            except Exception:
                continue

    try:
        await page.bring_to_front()
    except Exception:
        pass
    muse_pages[page_key] = page
    if target == "gmail":
        message = "Đã mở Gmail trong profile để lấy mã xác minh."
    elif thread_url and _is_muse_thread_url(str(page.url or "")):
        message = f"Đã mở hội thoại Muse bằng profile {email}."
    elif email_submitted:
        message = "Đã gửi email profile cho Muse; hãy kiểm tra Gmail nếu Muse yêu cầu mã xác minh."
    elif email_filled:
        message = "Đã điền email profile vào Muse; hãy tiếp tục đăng nhập trên cửa sổ Muse."
    else:
        message = "Đã mở Muse trong profile; trang hiện tại chưa yêu cầu nhập email."
    return {
        "ok": True,
        "account": account_name,
        "account_email": email,
        "target": target,
        "url": str(page.url or destination),
        "email_filled": email_filled,
        "email_submitted": email_submitted,
        "message": message,
    }


async def _muse_gmail_search_page(context):
    """Open the profile inbox and search only recent Muse/Meta messages."""
    pages = [page for page in context.pages if not page.is_closed()]
    page = next((item for item in pages if "mail.google.com" in str(item.url or "")), None)
    if page is None:
        page = await context.new_page()
    await page.goto(
        "https://mail.google.com/mail/u/0/#inbox",
        wait_until="domcontentloaded",
        timeout=60000,
    )
    await page.wait_for_timeout(2500)

    search = page.locator(
        "input[name='q'], input[aria-label*='Search mail' i], "
        "input[placeholder*='Search mail' i], input[aria-label*='Tìm kiếm trong thư' i], "
        "input[placeholder*='Tìm kiếm trong thư' i]"
    )
    search_input = None
    for index in range(await search.count()):
        candidate = search.nth(index)
        try:
            if await candidate.is_visible() and await candidate.is_enabled():
                search_input = candidate
                break
        except Exception:
            continue
    if search_input is None:
        raise RuntimeError("Gmail chưa đăng nhập hoặc chưa mở được hộp thư trong profile này")

    await search_input.fill("newer_than:1d {muse meta}")
    await search_input.press("Enter")
    await page.wait_for_timeout(1800)
    rows = page.locator("tr[data-legacy-thread-id], tr.zA")
    thread_ids = set()
    row_count = await rows.count()
    for index in range(row_count):
        try:
            thread_id = await rows.nth(index).get_attribute("data-legacy-thread-id")
            if thread_id:
                thread_ids.add(str(thread_id))
        except Exception:
            continue
    # None means Gmail returned rows but did not expose stable thread IDs, so
    # a later result cannot be proven to have arrived after this login attempt.
    if row_count and len(thread_ids) != row_count:
        thread_ids = None
    return page, thread_ids


async def _muse_gmail_verification_code(context, old_thread_ids: set[str] | None):
    """Read a fresh six-digit Muse/Meta code from the same profile's Gmail."""
    if old_thread_ids is None:
        return None
    page, _ = await _muse_gmail_search_page(context)
    rows = page.locator("tr[data-legacy-thread-id], tr.zA")
    for index in range(min(await rows.count(), 30)):
        row = rows.nth(index)
        try:
            thread_id = str(await row.get_attribute("data-legacy-thread-id") or "")
            if not thread_id or thread_id in old_thread_ids:
                continue
            row_text = (await row.inner_text(timeout=3000)).strip()
            if not re.search(r"muse|meta|verification|login|security|code", row_text, re.I):
                continue
            code_match = re.search(r"(?<!\d)(\d{6})(?!\d)", row_text)
            if code_match:
                return code_match.group(1)
            await row.click(timeout=10000)
            await page.wait_for_timeout(1000)
            message_content = page.locator("div.a3s.aiL, div.a3s, [role='document']")
            message_text = ""
            for content_index in range(await message_content.count()):
                content = message_content.nth(content_index)
                try:
                    if await content.is_visible():
                        message_text = (await content.inner_text(timeout=3000)).strip()
                        if message_text:
                            break
                except Exception:
                    continue
            if not message_text:
                message_text = await page.locator("body").inner_text(timeout=10000)
            code_match = re.search(r"(?<!\d)(\d{6})(?!\d)", message_text)
            if code_match:
                return code_match.group(1)
            try:
                await page.go_back(timeout=10000)
                await page.wait_for_timeout(500)
            except Exception:
                await page.goto(
                    "https://mail.google.com/mail/u/0/#search/newer_than%3A1d%20%7Bmuse%20meta%7D",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await page.wait_for_timeout(1000)
            rows = page.locator("tr[data-legacy-thread-id], tr.zA")
        except Exception:
            continue
    return None


async def _muse_code_inputs(page):
    """Find visible Muse verification-code fields without mistaking email inputs."""
    inputs = page.locator("input")
    found = []
    for index in range(await inputs.count()):
        item = inputs.nth(index)
        try:
            if not await item.is_visible() or not await item.is_enabled():
                continue
            metadata = await item.evaluate(
                """el => ({
                  type: (el.getAttribute('type') || '').toLowerCase(),
                  autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
                  inputmode: (el.getAttribute('inputmode') || '').toLowerCase(),
                  name: el.getAttribute('name') || '',
                  label: el.getAttribute('aria-label') || '',
                  placeholder: el.getAttribute('placeholder') || '',
                  maxLength: Number(el.getAttribute('maxlength') || 0),
                  labels: Array.from(el.labels || []).map(label => label.innerText || '').join(' ')
                })"""
            )
            if metadata.get("type") in {"email", "password", "search", "hidden", "submit"}:
                continue
            searchable = " ".join(str(value or "") for value in metadata.values()).lower()
            if (
                metadata.get("autocomplete") == "one-time-code"
                or re.search(r"verification|one.?time|security.?code|\botp\b|\bcode\b", searchable)
            ):
                found.append((item, int(metadata.get("maxLength") or 0)))
        except Exception:
            continue
    return found


async def _muse_wait_for_code_or_login(page, timeout_sec: int = 25):
    deadline = time.monotonic() + max(1, timeout_sec)
    while time.monotonic() < deadline:
        try:
            if await _muse_code_inputs(page):
                return "code"
            if await _muse_is_authenticated(page):
                return "authenticated"
        except Exception:
            pass
        await page.wait_for_timeout(800)
    return "manual"


async def _muse_is_authenticated(page) -> bool:
    if await _muse_code_inputs(page):
        return False
    email_inputs = page.locator(
        "input[type='email'], input[inputmode='email'], "
        "input[aria-label*='email' i], input[placeholder*='email' i]"
    )
    for index in range(await email_inputs.count()):
        try:
            if await email_inputs.nth(index).is_visible():
                return False
        except Exception:
            continue
    return await _visible_composer(page) is not None


async def _verify_flow_profile_session(account_name: str) -> bool:
    """Check the saved Google Flow session without signing in or creating a project."""
    if account_name not in pool.accounts:
        raise FileNotFoundError(f"Profile does not exist: {account_name}")

    manager = None
    pool_slot = None
    driver_broken = False
    context = None
    async with pool.account_lock(account_name):
        try:
            pool_slot, manager = await _PLAYWRIGHT_DRIVER_POOL.acquire()
            proxy = await _run_slow_io(pool.proxy_for_account, account_name)
            context = await launch_account_context(
                manager,
                account_name,
                headless=True,
                use_extension=False,
                proxy=proxy,
            )
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("https://flow.google.com/", wait_until="domcontentloaded", timeout=60000)
            if urlparse(str(page.url or "")).path.rstrip("/") == "/about":
                create_button = page.get_by_role(
                    "button",
                    name=re.compile(r"^(Create with Google Flow|Try Google Flow)$", re.IGNORECASE),
                ).first
                if await create_button.count() and await create_button.is_visible():
                    await create_button.click(timeout=10000)
                    await page.wait_for_timeout(1000)

            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                body_text = await page.locator("body").inner_text(timeout=10000)
                page_url = str(page.url or "")
                if _flow_requires_sign_in(page_url, body_text):
                    pool.set_flow_login_status(account_name, False)
                    return False
                if await _flow_session_is_authenticated(page, body_text):
                    pool.set_flow_login_status(account_name, True)
                    return True
                await page.wait_for_timeout(700)

            raise RuntimeError("Google Flow chưa hiện rõ trạng thái đăng nhập; giữ nguyên trạng thái đã lưu.")
        except Exception as exc:
            driver_broken = context is None or _is_playwright_driver_broken_error(exc)
            raise
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pool_slot is not None:
                await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot, broken=driver_broken)
                pool_slot = None
                manager = None


async def _verify_muse_profile_session(account_name: str) -> bool:
    """Check the saved Muse session without starting a login or sending a code."""
    if account_name not in pool.accounts:
        raise FileNotFoundError(f"Profile does not exist: {account_name}")

    manager = None
    pool_slot = None
    driver_broken = False
    context = None
    async with pool.account_lock(account_name):
        try:
            pool_slot, manager = await _PLAYWRIGHT_DRIVER_POOL.acquire()
            proxy = await _run_slow_io(pool.proxy_for_account, account_name)
            context = await launch_account_context(
                manager,
                account_name,
                headless=True,
                use_extension=False,
                proxy=proxy,
            )
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("https://muse.ai/", wait_until="domcontentloaded", timeout=60000)

            email_inputs = page.locator(
                "input[type='email'], input[inputmode='email'], "
                "input[aria-label*='email' i], input[placeholder*='email' i]"
            )
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if await _muse_code_inputs(page):
                    pool.set_muse_login_status(account_name, False)
                    return False
                if await _visible_composer(page) is not None:
                    pool.set_muse_login_status(account_name, True)
                    return True
                for index in range(await email_inputs.count()):
                    try:
                        if await email_inputs.nth(index).is_visible():
                            pool.set_muse_login_status(account_name, False)
                            return False
                    except Exception:
                        continue
                body_text = (await page.locator("body").inner_text(timeout=3000)).lower()
                if "log in or create an account" in body_text or "sign in to continue" in body_text:
                    pool.set_muse_login_status(account_name, False)
                    return False
                await page.wait_for_timeout(700)

            raise RuntimeError("Muse chưa hiện rõ trạng thái đăng nhập; giữ nguyên trạng thái đã lưu.")
        except Exception as exc:
            driver_broken = context is None or _is_playwright_driver_broken_error(exc)
            raise
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pool_slot is not None:
                await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot, broken=driver_broken)
                pool_slot = None
                manager = None


async def _muse_wait_for_authenticated(page, timeout_sec: int = 15) -> bool:
    deadline = time.monotonic() + max(1, timeout_sec)
    while time.monotonic() < deadline:
        try:
            if await _muse_is_authenticated(page):
                return True
        except Exception:
            pass
        await page.wait_for_timeout(700)
    return False


async def _muse_submit_verification_code(page, code: str) -> bool:
    fields = await _muse_code_inputs(page)
    if not fields:
        return False
    if len(fields) >= len(code) and all(max_length == 1 for _, max_length in fields[:len(code)]):
        for (field, _), digit in zip(fields, code):
            await field.fill(digit)
    else:
        await fields[0][0].fill(code)
    await page.wait_for_timeout(300)
    buttons = page.get_by_role("button")
    submitted = False
    for index in range(await buttons.count()):
        button = buttons.nth(index)
        try:
            label = " ".join((
                str(await button.get_attribute("aria-label") or ""),
                str(await button.get_attribute("title") or ""),
                str(await button.inner_text() or ""),
            )).lower()
            if await button.is_visible() and await button.is_enabled() and re.search(
                r"verify|continue|next|confirm|submit|log in|sign in", label
            ):
                await button.click(timeout=10000)
                submitted = True
                break
        except Exception:
            continue
    if not submitted:
        try:
            await fields[0][0].press("Enter", timeout=3000)
        except Exception:
            pass
    return await _muse_wait_for_authenticated(page)


async def _run_muse_login_profile(name: str, email: str, job_id: str, pickup_url: str = ""):
    """Sign into Muse in one persistent profile, using remail.best pickup URL or Gmail for OTP."""
    opened_here = False
    async with MUSE_LOGIN_SEMAPHORE:
        if JOBS.get(name, {}).get("id") != job_id:
            return
        _update_job_if_current(
            name,
            job_id,
            status="running",
            started_at=time.time(),
            error="",
            needs_manual=False,
        )
        try:
            async with MUSE_PROFILE_LOCKS.setdefault(name, asyncio.Lock()):
                if name not in OPEN_PROFILE_SESSIONS:
                    opened_here = True
                    await _open_account_profile(name, allow_job_id=job_id, target="muse")
                session = OPEN_PROFILE_SESSIONS.get(name)
                if session is None or session.get("cleaned"):
                    raise RuntimeError("Không giữ được profile Chromium đang mở")
                context = session["context"]

                baseline_error = ""
                old_thread_ids = None
                if pickup_url:
                    try:
                        baseline_items = await asyncio.to_thread(fetch_remail_items, pickup_url)
                        old_thread_ids = {item.get("id") for item in baseline_items}
                    except Exception as exc:
                        baseline_error = str(exc)[:180]
                else:
                    try:
                        _gmail_page, old_thread_ids = await _muse_gmail_search_page(context)
                    except Exception as exc:
                        baseline_error = str(exc)[:180]

                muse_open = await _muse_open_profile_page(
                    name,
                    email,
                    "muse",
                    allow_job_id=job_id,
                )
                if muse_open.get("email_filled") or muse_open.get("email_submitted"):
                    pool.set_muse_login_status(name, False)
                muse_page = OPEN_PROFILE_SESSIONS[name].get("muse_pages", {}).get("muse")
                if muse_page is None:
                    raise RuntimeError("Không tìm thấy cửa sổ Muse trong profile")

                state = await _muse_wait_for_code_or_login(muse_page)
                if state == "authenticated":
                    logged_in = True
                elif state == "code":
                    pool.set_muse_login_status(name, False)
                    if baseline_error or old_thread_ids is None:
                        manual_reason = (
                            "Không đọc được hộp thư remail.best; hãy kiểm tra mã trên cửa sổ Chromium."
                            if pickup_url
                            else "Không xác minh được thư mới trong Gmail của profile; hãy kiểm tra mã trên cửa sổ Chromium."
                        )
                        logged_in = False
                    else:
                        if pickup_url:
                            code = await poll_remail_verification_code(pickup_url, old_thread_ids)
                        else:
                            code = await _muse_gmail_verification_code(context, old_thread_ids)
                        if not code:
                            manual_reason = (
                                "Chưa tìm thấy mã Muse mới trên remail.best; hãy kiểm tra mã trên cửa sổ Chromium."
                                if pickup_url
                                else "Chưa tìm thấy mã Muse mới trong Gmail; hãy mở Gmail và hoàn tất trên cửa sổ Chromium."
                            )
                            logged_in = False
                        else:
                            logged_in = await _muse_submit_verification_code(muse_page, code)
                            if not logged_in:
                                manual_reason = "Muse chưa xác nhận mã; hãy kiểm tra bước xác minh trên cửa sổ Chromium."
                else:
                    manual_reason = (
                        "Muse cần thêm thao tác đăng nhập hoặc xác minh; hãy hoàn tất trong cửa sổ Chromium đang mở."
                    )
                    logged_in = False

                if logged_in:
                    pool.set_muse_login_status(name, True)
                    _update_job_if_current(
                        name,
                        job_id,
                        status="completed",
                        error="",
                        needs_manual=False,
                        finished_at=time.time(),
                    )
                else:
                    if name in OPEN_PROFILE_SESSIONS:
                        try:
                            await muse_page.bring_to_front()
                        except Exception:
                            pass
                    _update_job_if_current(
                        name,
                        job_id,
                        status="paused",
                        error=manual_reason,
                        needs_manual=True,
                        finished_at=time.time(),
                    )
                    return

            if opened_here:
                await _close_open_profile(name, verify_on_close=False)
        except asyncio.CancelledError:
            if JOBS.get(name, {}).get("id") == job_id:
                _update_job_if_current(
                    name,
                    job_id,
                    status="paused",
                    error="Đã dừng đăng nhập Muse.",
                    finished_at=time.time(),
                )
            if opened_here and name in OPEN_PROFILE_SESSIONS:
                await _close_open_profile(name, verify_on_close=False)
            raise
        except Exception as exc:
            _update_job_if_current(
                name,
                job_id,
                status="failed",
                error=(str(exc) or type(exc).__name__)[:300],
                finished_at=time.time(),
            )
            if opened_here and name in OPEN_PROFILE_SESSIONS:
                await _close_open_profile(name, verify_on_close=False)


@app.post("/api/admin/muse/profiles/login", status_code=202)
async def admin_muse_profiles_login(
    body: MuseBulkLoginRequest,
    x_admin_key: str | None = Header(default=None),
):
    """Queue Muse login for existing profiles, resolving fresh email codes in Gmail."""
    _admin_auth(x_admin_key)
    accounts = {account["name"]: account for account in pool.list_accounts()}
    results = []
    seen = set()
    names = []
    for raw_name in body.names:
        name = str(raw_name or "").strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)

    for name in names:
        account = accounts.get(name)
        error = ""
        email = str((account or {}).get("google_email") or (account or {}).get("email") or "").strip()
        current_job = JOBS.get(name, {})
        if not NAME_RE.match(name):
            error = "Tên profile không hợp lệ"
        elif account is None:
            error = "Không tìm thấy profile"
        elif not email or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            error = "Profile chưa có email Gmail để đăng nhập Muse"
        elif current_job.get("status") in {"queued", "running"}:
            error = "Profile đang có tác vụ khác"
        elif pool.account_is_busy(name) and name not in OPEN_PROFILE_SESSIONS:
            error = "Profile đang xử lý tác vụ khác"
        if error:
            results.append({"name": name, "email": email, "status": "failed", "error": error})
            continue

        pickup_url = str(
            body.pickup_urls.get(name)
            or body.pickup_urls.get(email)
            or body.pickup_urls.get(email.lower())
            or ""
        ).strip()
        job = _new_login_job("muse-login")
        JOBS[name] = job
        _start_login_job(
            name,
            _run_muse_login_profile(name, email, job["id"], pickup_url=pickup_url),
            job_id=job["id"],
        )
        results.append({"name": name, "email": email, "status": "accepted", "job": "queued"})

    accepted = sum(1 for item in results if item["status"] == "accepted")
    return {
        "ok": True,
        "summary": {"total": len(names), "accepted": accepted, "failed": len(names) - accepted},
        "results": results,
        "login_concurrency": config.LOGIN_CONCURRENCY,
    }


@app.post("/api/admin/muse/profile/open")
async def admin_muse_profile_open(
    body: MuseProfileOpenRequest,
    x_admin_key: str | None = Header(default=None),
):
    _admin_auth(x_admin_key)
    account_name, _account, email = _resolve_muse_profile(body.account_email)
    try:
        result = await _muse_open_profile_page(account_name, email, body.target)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, f"Không mở được Muse trong profile: {str(exc)[:240]}") from exc
    return result


@asynccontextmanager
async def _muse_generation_slot(profile_lock: asyncio.Lock):
    """Reserve one profile and one of the bounded global Muse worker slots."""
    # Take the profile lock first so same-profile waiters do not consume one
    # of the 30 global slots while they are queued behind an active job.
    async with profile_lock:
        async with MUSE_GENERATION_SEMAPHORE:
            yield


def _muse_instruction_for_row(row: dict) -> str:
    """Rebuild the persisted Muse prompt for legacy tasks that predate journaling."""
    media_type = str(row.get("media_type") or "image")
    prompt = str(row.get("prompt") or "").strip()
    if media_type == "video" and str(row.get("reference_image_mode") or "none") == "sketch":
        prompt = ensure_sketch_color_restoration(prompt)
        color_description = str(row.get("character_color_description") or "").strip()
        if color_description:
            prompt += f"\n\nCharacter color details to preserve: {color_description}"
    reference_images = list(row.get("reference_images") or [])
    reference_names = list(row.get("reference_image_names") or [])
    reference_instruction = _build_muse_reference_instruction(
        reference_images,
        reference_names,
    )
    return _build_muse_generation_instruction(
        media_type=media_type,
        prompt=prompt,
        duration=row.get("duration"),
        ratio=str(row.get("ratio") or "9:16"),
        reference_instruction=reference_instruction,
    )


def _muse_poll_exception_is_transient(exc: Exception) -> bool:
    """Retry transport/browser failures; terminal Muse/media errors must fail."""
    return not isinstance(exc, MuseGenerationError)


def _muse_profile_retry_count(row: dict) -> int:
    values = []
    for key in ("automatic_profile_retry_count", "prompt_refusal_retry_count"):
        try:
            values.append(max(0, int(row.get(key) or 0)))
        except (TypeError, ValueError):
            values.append(0)
    return max(values, default=0)


def _expire_muse_render_wait(row: dict, *, force: bool = False) -> bool:
    """Stop reopening a saved thread forever when Muse never finishes rendering."""
    if row.get("status") != "processing" or row.get("submission_state") != "polling":
        return False
    started_at = float(row.get("started_at") or row.get("created_at") or time.time())
    if not force and time.time() - started_at < MUSE_RENDER_MAX_WAIT_SEC:
        return False
    if row.get("media_type") == "video" and row.get("selected_artifact_label"):
        muse_batch_store.update(
            str(row["id"]), status="failed", submission_state="failed",
            failure_code="MUSE_VIDEO_DOWNLOAD_FAILED",
            error="Muse đã hiển thị video nhưng Gateway chưa tải được tệp. Mở hội thoại đã lưu để tải lại.",
            finished_at=time.time(),
        )
        return True
    muse_batch_store.update(
        str(row["id"]),
        status="failed",
        submission_state="failed",
        error=(
            f"Gateway đã dừng chờ Muse sau {max(1, round(MUSE_RENDER_MAX_WAIT_SEC / 60))} phút "
            "để tránh vòng lặp poll vô hạn. Mở hội thoại Muse đã lưu để kiểm tra kết quả trước khi tạo lại job."
        ),
        failure_code="MUSE_RENDER_WAIT_EXHAUSTED",
        finished_at=time.time(),
    )
    return True


def _defer_muse_poll_recovery(task_id: str, detail: str) -> bool:
    """Schedule a bounded poll-only retry without resubmitting an accepted prompt."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return False
    attempt = muse_batch_store.increment_poll_recovery_count(task_id)
    if attempt is None:
        return False
    current = muse_batch_store.get(task_id) or {}
    if _expire_muse_render_wait({
        **current, "status": "processing", "submission_state": "polling"
    }):
        return False
    reason = re.sub(r"\s+", " ", str(detail or "Muse chưa thể tiếp tục poll.")).strip()
    if attempt >= MUSE_POLL_ONLY_MAX_ATTEMPTS:
        inspect_hint = (
            "Hãy mở hội thoại Muse đã lưu để kiểm tra kết quả trước khi tạo lại job."
            if current.get("conversation_url")
            else "Hãy kiểm tra profile Muse trước khi tạo lại job để tránh gửi trùng."
        )
        message = (
            f"Gateway đã dừng poll-only sau {attempt} lần lỗi liên tiếp. {reason} "
            f"{inspect_hint}"
        )
        muse_batch_store.update(
            task_id,
            status="failed",
            submission_state="failed",
            error=message[:500],
            failure_code="MUSE_POLL_RECOVERY_EXHAUSTED",
            finished_at=time.time(),
        )
        print(
            f"[muse-batch] stopping poll-only retries task={task_id} "
            f"attempt={attempt}/{MUSE_POLL_ONLY_MAX_ATTEMPTS}: {reason[:180]}",
            flush=True,
        )
        return False

    poll_error = (
        f"{MUSE_PROMPT_RECOVERY_PENDING_MESSAGE} "
        f"(lượt {attempt}/{MUSE_POLL_ONLY_MAX_ATTEMPTS}) {reason}"
    )
    muse_batch_store.update(
        task_id,
        status="processing",
        submission_state="polling",
        error=poll_error[:500],
        finished_at=None,
    )
    return True


def _muse_profile_in_use_error(error: Exception) -> bool:
    """Recognize Chromium's persistent-profile lock without treating it as bad login."""
    message = str(error or "").casefold()
    return any(marker in message for marker in (
        "opening in existing browser session",
        "failed to create a processsingleton for your profile directory",
        "profile is already in use by another instance of chromium",
    ))


def _schedule_muse_pre_submit_retry(
    row: dict,
    reason: str,
    *,
    max_retries: int = 1,
) -> tuple[str, str]:
    """Move a task that has not sent its prompt to one different eligible profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"queued", "submitting"}
        or current.get("submitted_prompt")
        or current.get("conversation_url")
    ):
        return "state_changed", ""
    try:
        retry_limit = max(1, int(max_retries))
    except (TypeError, ValueError):
        retry_limit = 1
    if _muse_profile_retry_count(current) >= retry_limit:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=str(current.get("media_type") or ""),
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_before_prompt_send(
        task_id,
        failed_account,
        next_account,
        next_email,
        reason,
        max_retries=retry_limit,
    ):
        return "state_changed", ""
    return "retried", next_email


def _schedule_muse_profile_launch_retry(row: dict) -> tuple[str, str]:
    """Move an unsent Muse task away from a Chromium profile owned elsewhere."""
    outcome, detail = _schedule_muse_pre_submit_retry(
        row,
        "Profile Chromium đang được tiến trình khác sử dụng; đang thử một lần "
        "trên profile Muse khác. Prompt chưa được gửi.",
    )
    if outcome != "retried":
        return outcome, detail
    print(
        f"[muse-batch] Chromium profile is already in use "
        f"profile={str(row.get('account') or '').strip()} task={row.get('id')}; "
        "retrying unsent task once on another Muse profile",
        flush=True,
    )
    return outcome, detail


def _schedule_muse_reference_upload_retry(row: dict) -> tuple[str, str]:
    """Retry an attachment failure elsewhere before the prompt has been sent."""
    outcome, detail = _schedule_muse_pre_submit_retry(
        row,
        "Muse chưa nhận đủ ảnh tham chiếu; đang thử profile Muse khác. "
        "Prompt chưa được gửi.",
        max_retries=MUSE_REFERENCE_UPLOAD_PROFILE_RETRY_LIMIT,
    )
    if outcome == "retried":
        current = muse_batch_store.get(str(row.get("id") or "")) or row
        retry_number = _muse_profile_retry_count(current)
        print(
            f"[muse-batch] reference upload failed before prompt send task={row.get('id')}; "
            f"retrying on another Muse profile attempt={retry_number}/"
            f"{MUSE_REFERENCE_UPLOAD_PROFILE_RETRY_LIMIT}",
            flush=True,
        )
    return outcome, detail


def _schedule_muse_prompt_refusal_retry(row: dict) -> tuple[str, str]:
    """Move a prompt refusal to one untried profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"submitting", "processing"}
        or current.get("selected_artifact_label")
        or current.get("result_url")
    ):
        return "state_changed", ""
    media_type = str(current.get("media_type") or "video").strip().lower()
    if media_type not in {"video", "image"}:
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= 1:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=media_type,
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_prompt_refusal(
        task_id,
        failed_account,
        next_account,
        next_email,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] prompt refusal task={task_id} media_type={media_type}; "
        f"retrying once on another profile ({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_stalled_artifact_retry(row: dict) -> tuple[str, str]:
    """Rotate a stalled Muse video card (MP4 never ready) once to an untried profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"submitting", "processing"}
        or str(current.get("media_type") or "") != "video"
        or current.get("result_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= 1:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type="video",
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_provider_error(
        task_id,
        failed_account,
        next_account,
        next_email,
        reason="stalled_artifact",
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] stalled video artifact task={task_id}; "
        f"retrying once on another profile ({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_chat_switcher_retry(row: dict) -> tuple[str, str]:
    """Move an unsent task to another profile if Muse's new-thread route fails."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") != "submitting"
        or current.get("submission_state") != "preparing"
        or current.get("submitted_prompt")
        or current.get("conversation_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("automatic_profile_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=str(current.get("media_type") or ""),
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_chat_switcher_failure(
        task_id,
        failed_account,
        next_account,
        next_email,
        max_retries=MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] new-thread navigation task={task_id}; retrying on another profile "
        f"({failed_account} -> {next_account}); prompt was not sent",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_thread_url_retry(row: dict) -> tuple[str, str]:
    """Retry completed media once on another profile when its thread URL is unavailable."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") not in {"submitting", "processing"}
        or current.get("submission_state") not in {"sending", "sent", "polling"}
        or not current.get("submitted_prompt")
        or _is_muse_thread_url(str(current.get("conversation_url") or ""))
        or current.get("result_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= 1:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=str(current.get("media_type") or ""),
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_missing_thread_url(
        task_id,
        failed_account,
        next_account,
        next_email,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] thread URL unavailable task={task_id}; "
        f"retrying once on another profile ({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _discard_muse_result_file(task_id: str, result_url: str) -> bool:
    """Remove an unlinked first-attempt file after a safe profile-rotation retry."""
    filename = Path(unquote(urlparse(str(result_url or "")).path)).name
    if not task_id or Path(filename).stem != str(task_id):
        return False
    root = (Path(config.DOWNLOAD_DIR) / "muse").resolve()
    candidate = root / filename
    try:
        if candidate.resolve().parent != root or not candidate.is_file():
            return False
        candidate.unlink()
        return True
    except OSError as exc:
        print(
            f"[muse-batch] could not remove unlinked retry artifact task={task_id}: {str(exc)[:160]}",
            flush=True,
        )
        return False


def _finish_muse_thread_url_retry(
    row: dict,
    *,
    outcome: str,
    detail: str = "",
    result_url: str = "",
) -> str:
    """Apply one bounded fallback or make a URL-less Muse task terminal."""
    task_id = str(row.get("id") or "").strip()
    if outcome == "retried":
        if result_url:
            _discard_muse_result_file(task_id, result_url)
        _schedule_muse_batch(str(row.get("batch_id") or ""))
        return "retried"

    current = muse_batch_store.get(task_id) if task_id else None
    if not current:
        return "inactive"
    active = current.get("status") in {"submitting", "processing"}
    has_thread_url = _is_muse_thread_url(str(current.get("conversation_url") or ""))
    if outcome == "state_changed" and active and has_thread_url:
        if result_url:
            muse_batch_store.update(
                task_id,
                status="completed",
                result_url=result_url,
                error="",
                finished_at=time.time(),
            )
            return "completed"
        return "url_recovered"
    if not active:
        return "inactive"

    message = (
        "Muse chưa cung cấp URL thread riêng sau ba lần kiểm tra cách nhau 10 giây; "
        "Gateway đã dừng để tránh mở lại profile liên tục."
    )
    if outcome == "no_alternate_profile" and detail:
        message += f" Không còn profile Muse khác phù hợp: {detail}."
    elif outcome == "retry_exhausted":
        message += " Tác vụ đã dùng hết một lần chuyển profile tự động."
    if result_url:
        message += " File đã tạo được giữ lại trong result_url để tải xuống."
    muse_batch_store.update(
        task_id,
        status="failed",
        result_url=result_url or None,
        error=message[:500],
        failure_code=MuseThreadUrlUnavailableError.failure_code,
        finished_at=time.time(),
    )
    return "failed"


MUSE_REGION_RETRY_LIMIT = 5
MUSE_REGION_RESET_COOLDOWN_SEC = 1800
MUSE_REGION_RESET_LAST_AT: dict[str, float] = {}


def _schedule_muse_profile_restriction_retry(row: dict) -> tuple[str, str]:
    """Retry an explicit country/region refusal on different Muse profiles up to the bounded limit."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") != "processing"
        or current.get("submission_state") not in {"sent", "polling"}
        or not current.get("submitted_prompt")
        or not current.get("conversation_url")
        or current.get("selected_artifact_label")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= MUSE_REGION_RETRY_LIMIT:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=str(current.get("media_type") or ""),
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_profile_restriction(
        task_id,
        failed_account,
        next_account,
        next_email,
        max_retries=MUSE_REGION_RETRY_LIMIT,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] region restriction task={task_id}; retrying on another profile "
        f"({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_credit_exhaustion_retry(row: dict) -> tuple[str, str]:
    """Retry an explicit zero-credit refusal once on a different Muse profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") != "processing"
        or current.get("submission_state") not in {"sent", "polling"}
        or not current.get("submitted_prompt")
        or not current.get("conversation_url")
        or current.get("selected_artifact_label")
        or current.get("result_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= 1:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type=str(current.get("media_type") or ""),
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_profile_restriction(
        task_id,
        failed_account,
        next_account,
        next_email,
        error_message="Muse báo profile trước đã hết credit; đang thử một lần trên profile Muse khác.",
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] credit exhausted task={task_id}; retrying on another profile "
        f"({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_video_quota_retry(row: dict, *, weekly: bool) -> tuple[str, str]:
    """Move a confirmed daily or weekly quota failure without creating a second task."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("account") != row.get("account")
        or current.get("assignment_mode") == "pinned"
        or current.get("status") != "processing"
        or current.get("media_type") != "video"
        or current.get("submission_state") not in {"sent", "polling"}
        or not current.get("submitted_prompt")
        or not current.get("conversation_url")
        or current.get("selected_artifact_label")
        or current.get("result_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= MUSE_VIDEO_QUOTA_RETRY_LIMIT:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type="video",
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    period = "tuần" if weekly else "ngày"
    if not muse_batch_store.retry_after_profile_restriction(
        task_id,
        failed_account,
        next_account,
        next_email,
        error_message=f"Tài khoản trước đã hết hạn mức {period}. Đang thử tạo video trên tài khoản Muse khác.",
        max_retries=MUSE_VIDEO_QUOTA_RETRY_LIMIT,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] video quota limit weekly={weekly} task={task_id}; retrying on another profile "
        f"({failed_account} -> {next_account})",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_reference_image_retry(row: dict) -> tuple[str, str]:
    """Retry a confirmed no-video reference-load refusal on another profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") != "processing"
        or current.get("submission_state") not in {"sent", "polling"}
        or not current.get("submitted_prompt")
        or not current.get("conversation_url")
        or current.get("selected_artifact_label")
        or current.get("result_url")
    ):
        return "state_changed", ""
    if int(current.get("reference_image_retry_count") or 0) >= MUSE_REFERENCE_IMAGE_RETRY_LIMIT:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("reference_image_tried_accounts") or []),
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type="video",
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_reference_image_refusal(
        task_id,
        failed_account,
        next_account,
        next_email,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] reference-image refusal task={task_id}; "
        f"retry {int(current.get('reference_image_retry_count') or 0) + 1}/"
        f"{MUSE_REFERENCE_IMAGE_RETRY_LIMIT} on another profile "
        f"({failed_account} -> {next_account}); Muse confirmed no video was created",
        flush=True,
    )
    return "retried", next_email


def _schedule_muse_upstream_generation_retry(row: dict) -> tuple[str, str]:
    """Move a confirmed no-file upstream failure to one untried video profile."""
    task_id = str(row.get("id") or "").strip()
    current = muse_batch_store.get(task_id) if task_id else None
    if (
        not current
        or current.get("status") != "processing"
        or current.get("media_type") != "video"
        or current.get("submission_state") not in {"sent", "polling"}
        or not current.get("submitted_prompt")
        or not current.get("conversation_url")
        or current.get("selected_artifact_label")
        or current.get("result_url")
    ):
        return "state_changed", ""
    if _muse_profile_retry_count(current) >= 1:
        return "retry_exhausted", ""

    tried_accounts = [
        *(current.get("automatic_profile_tried_accounts") or []),
        *(current.get("prompt_refusal_tried_accounts") or []),
        *(current.get("reference_image_tried_accounts") or []),
    ]
    excluded = {str(name).strip() for name in tried_accounts if str(name).strip()}
    failed_account = str(current.get("account") or "").strip()
    if failed_account:
        excluded.add(failed_account)
    try:
        next_account, _profile, next_email = _select_muse_profile(
            media_type="video",
            exclude_profile_names=excluded,
        )
    except HTTPException as exc:
        return "no_alternate_profile", str(exc.detail or "")

    if not muse_batch_store.retry_after_upstream_generation_failure(
        task_id,
        failed_account,
        next_account,
        next_email,
    ):
        return "state_changed", ""
    print(
        f"[muse-batch] confirmed upstream failure task={task_id}; "
        f"retrying once on another profile ({failed_account} -> {next_account}); no artifact exists",
        flush=True,
    )
    return "retried", next_email


def _muse_prompt_refusal_final_message(
    row: dict,
    *,
    response_excerpt: str = "",
    no_alternate_profile: str = "",
) -> str:
    """Give clients a stable, actionable error after an explicit Muse refusal."""
    media_type = str(row.get("media_type") or "").strip().lower()
    media_label = "ảnh" if media_type == "image" else "video"
    action_verb = "tạo ảnh" if media_type == "image" else "tạo video"
    retry_count = _muse_profile_retry_count(row)
    if retry_count:
        summary = (
            f"Muse không hoàn thành {media_label} này sau khi Gateway đã thử lại đúng một lần "
            "trên profile Muse khác. Hãy chỉnh sửa prompt rồi gửi lại."
        )
    elif no_alternate_profile:
        summary = (
            f"Muse không hoàn thành {media_label} này; không có profile Muse khác đã đăng nhập "
            f"và bật {action_verb} để thử một lần. Hãy chỉnh sửa prompt rồi gửi lại."
        )
    else:
        summary = f"Muse không hoàn thành yêu cầu tạo {media_label} này và đề xuất hướng khác. Hãy chỉnh sửa prompt theo hướng được đề xuất rồi gửi lại."
    if response_excerpt:
        summary += " Phản hồi của Muse: " + str(response_excerpt).strip()[:240]
    if no_alternate_profile:
        summary += f" Thông tin profile: {str(no_alternate_profile)[:180]}"
    return summary[:500]


async def _prepare_muse_profile_page(context, row: dict, task_id: str, *, poll_only: bool):
    """Navigate a Muse profile before reference preparation can leave it blank."""
    target_url = (
        str(row.get("conversation_url") or "").strip()
        if poll_only
        else MUSE_NEW_THREAD_URL
    )
    pages = []
    for candidate in list(getattr(context, "pages", []) or []):
        try:
            if not candidate.is_closed():
                pages.append(candidate)
        except Exception:
            continue

    def route_key(value: str) -> tuple[str, str, str]:
        parsed = urlparse(str(value or ""))
        return (
            str(parsed.scheme or "").casefold(),
            str(parsed.hostname or "").casefold(),
            str(parsed.path or "").rstrip("/") or "/",
        )

    def is_muse_page(candidate) -> bool:
        try:
            host = str(urlparse(str(candidate.url or "")).hostname or "").casefold()
            return host == "muse.ai" or host.endswith(".muse.ai")
        except Exception:
            return False

    muse_pages = [page for page in pages if is_muse_page(page)]
    if poll_only:
        page = next(
            (candidate for candidate in muse_pages
             if route_key(str(candidate.url or "")) == route_key(target_url)),
            muse_pages[-1] if muse_pages else None,
        )
    else:
        page = muse_pages[-1] if muse_pages else None
    if page is None:
        blank_pages = [
            candidate for candidate in pages
            if str(candidate.url or "").strip().casefold() in {"about:blank", "about://blank"}
        ]
        page = blank_pages[-1] if blank_pages else None
    if page is None:
        page = await context.new_page()

    if not target_url:
        return page
    if poll_only:
        if route_key(str(page.url or "")) != route_key(target_url):
            try:
                await page.goto(
                    target_url[:2000],
                    wait_until="commit",
                    timeout=MUSE_NEW_THREAD_LOAD_TIMEOUT_MS,
                )
            except Exception as exc:
                print(
                    f"[muse-batch] poll-only thread navigation task={task_id} "
                    f"failed: {type(exc).__name__}: {str(exc)[:140]}",
                    flush=True,
                )
    else:
        # Always verify the composer before downloading references or starting
        # prompt preparation. The helper navigates only if the route differs.
        loaded, detail = await _navigate_muse_new_thread(page, task_id, attempt=1)
        if not loaded:
            raise MuseChatSwitcherUnavailableError(
                f"{MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE} "
                f"Đã chờ tối đa {MUSE_NEW_THREAD_LOAD_TIMEOUT_MS // 1000} giây ở /thread/new; prompt chưa được gửi. ({detail})"
            )

    current_url = str(page.url or "")
    if route_key(current_url) == route_key(target_url):
        # Some Chromium builds restore their default blank tab even when a
        # startup URL was supplied. Keep the intended Muse route and remove
        # any leftover blank tab from this task's profile window.
        for candidate in list(getattr(context, "pages", []) or []):
            if candidate is page:
                continue
            try:
                if str(candidate.url or "").strip().casefold() in {
                    "about:blank", "about://blank"
                }:
                    await candidate.close()
            except Exception:
                continue
    print(
        f"[muse-batch] profile navigated before task preparation task={task_id} "
        f"target={route_key(target_url)} current={route_key(current_url)} "
        f"poll_only={poll_only}",
        flush=True,
    )
    return page


def _muse_worker_current_rows(rows: list[dict], account_name: str) -> list[dict]:
    """Refresh a profile worker's queue snapshot before opening Chromium.

    A worker can wait behind the global Muse semaphore while Studio cancels
    or deletes its jobs. Never open a persistent profile from that stale
    snapshot; only queued submissions and durable poll-only threads may run.
    """
    account_name = str(account_name or "").strip()
    current_rows = []
    for original in rows:
        task_id = str(original.get("id") or "").strip()
        if not task_id:
            continue
        current = muse_batch_store.get(task_id)
        if not current or str(current.get("account") or "").strip() != account_name:
            continue
        if current.get("status") == "queued":
            current_rows.append(current)
        elif (
            current.get("status") == "processing"
            and current.get("submission_state") == "polling"
            and _is_muse_thread_url(str(current.get("conversation_url") or ""))
        ):
            current_rows.append(current)
    return current_rows


async def _retrieve_muse_result(context, **options):
    """Never route a saved video download through generation retry handlers."""
    download_only = (
        options.get("resume_only") and options.get("media_type") == "video"
        and options.get("selected_artifact_label")
    )
    try:
        return await generate_muse_media(context, **options)
    except (MuseRenderPendingError, MuseArtifactMismatchError, MuseDurationMismatchError,
            MuseAspectRatioMismatchError, MuseLoginRequiredError):
        raise
    except MuseGenerationError as exc:
        if not download_only:
            raise
        error = MuseGenerationError(f"Không tải được video từ hội thoại đã lưu. {exc}")
        error.failure_code = "MUSE_VIDEO_DOWNLOAD_FAILED"
        raise error from exc


async def _run_muse_batch(
    batch_id: str,
    account_name: str,
    task_ids: list[str],
):
    """Run one profile's portion of a batch under its profile lock."""
    selected_ids = set(task_ids)
    rows = [
        row for row in muse_batch_store.batch(batch_id)
        if row.get("id") in selected_ids and row.get("account") == account_name
    ]
    if not rows:
        return
    account_name = str(account_name or "").strip()
    rows = [row for row in rows if not _expire_muse_render_wait(row)]
    if not rows:
        return
    queued_rows = [row for row in rows if row.get("status") == "queued"]
    if queued_rows:
        profiles = await asyncio.to_thread(pool.list_accounts)
        account = next(
            (item for item in profiles if str(item.get("name") or "").strip() == account_name),
            None,
        )
        ineligible_rows = [
            row for row in queued_rows
            if not _muse_profile_is_eligible(
                account, str(row.get("media_type") or "image")
            )
        ]
        if ineligible_rows:
            # A Muse toggle may have changed after assignment. Move safe,
            # unsent automatic jobs to enabled profiles before any browser is
            # opened; explicitly pinned jobs stay pinned and fail clearly.
            await asyncio.to_thread(_rebalance_queued_muse_jobs)
            refreshed_rows = [
                current
                for row in queued_rows
                if (current := muse_batch_store.get(str(row.get("id") or "")))
            ]
            for current in refreshed_rows:
                if (
                    current.get("status") != "queued"
                    or str(current.get("account") or "").strip() != account_name
                    or _muse_profile_is_eligible(
                        account, str(current.get("media_type") or "image")
                    )
                ):
                    continue
                profile_label = str(
                    current.get("account_email") or account_name or "profile đã chọn"
                )
                media_label = "video" if current.get("media_type") == "video" else "ảnh"
                wait_message = _muse_video_wait_message([account]) if media_label == "video" and account else ""
                if media_label == "video" and not any(_muse_profile_is_eligible(a, "video") for a in profiles):
                    wait_message = _muse_video_unavailable_message(profiles)
                muse_batch_store.update(
                    str(current["id"]),
                    status="failed",
                    error=wait_message or (
                        f"Prompt chưa được gửi vì profile {profile_label} không còn được bật "
                        f"cho luồng Muse {media_label}; hãy bật profile hoặc tạo lại job."
                    ),
                    failure_code="MUSE_VIDEO_LIMIT" if wait_message else "MUSE_PROFILE_DISABLED",
                    finished_at=time.time(),
                )
            rows = [
                current
                for original in rows
                if (current := muse_batch_store.get(str(original.get("id") or "")))
                and str(current.get("account") or "").strip() == account_name
                and (
                    current.get("status") == "queued"
                    or (
                        current.get("status") == "processing"
                        and current.get("submission_state") == "polling"
                    )
                )
            ]
            if not rows:
                return
    for row in rows:
        if (
            row.get("status") == "processing"
            and row.get("submission_state") == "polling"
            and not _is_muse_thread_url(str(row.get("conversation_url") or ""))
        ):
            outcome, detail = _schedule_muse_thread_url_retry(row)
            _finish_muse_thread_url_retry(
                row,
                outcome=outcome,
                detail=detail,
                result_url=str(row.get("result_url") or ""),
            )
    rows = [
        current
        for original in rows
        if (current := muse_batch_store.get(str(original.get("id") or "")))
        and str(current.get("account") or "").strip() == account_name
        and (
            current.get("status") == "queued"
            or (
                current.get("status") == "processing"
                and current.get("submission_state") == "polling"
                and _is_muse_thread_url(str(current.get("conversation_url") or ""))
            )
        )
    ]
    if not rows:
        return
    profile_lock = MUSE_PROFILE_LOCKS.setdefault(account_name, asyncio.Lock())
    async with _muse_generation_slot(profile_lock):
        # Rows may have been cancelled while this worker waited for a global
        # slot. Refresh before taking the profile lock or launching Chromium.
        rows = _muse_worker_current_rows(rows, account_name)
        if not rows:
            return
        selected_ids = {str(row.get("id") or "") for row in rows}
        active_for_profile = muse_batch_store.active_for_account(account_name)
        if active_for_profile and str(active_for_profile[0].get("id") or "") not in selected_ids:
            # A render can remain active after its worker yields the profile
            # lock for delayed poll-only recovery. Never send queued work while
            # that durable task is unresolved.
            return
        account_lock = pool.account_lock(account_name)
        profile_session = OPEN_PROFILE_SESSIONS.get(account_name)
        manager = None
        pool_slot = None
        driver_broken = False
        context = None
        reference_root = None
        acquired_profile_lock = False
        owns_context = False
        show_muse_window = (not config.MUSE_VIDEO_HEADLESS) and any(
            row.get("media_type") == "video" for row in rows
        )
        try:
            rows = _muse_worker_current_rows(rows, account_name)
            if not rows:
                return
            selected_ids = {str(row.get("id") or "") for row in rows}
            show_muse_window = (not config.MUSE_VIDEO_HEADLESS) and any(
                row.get("media_type") == "video" for row in rows
            )
            if profile_session and not profile_session.get("cleaned"):
                context = profile_session.get("context")
            else:
                while account_name in pool._polling_accounts and not account_lock.locked():
                    await asyncio.sleep(1)
                await account_lock.acquire()
                acquired_profile_lock = True
                # A manually opened Muse profile may have taken the profile
                # lock while this task waited; use its context rather than
                # attempting to open the same Chromium directory twice.
                profile_session = OPEN_PROFILE_SESSIONS.get(account_name)
                if profile_session and not profile_session.get("cleaned"):
                    context = profile_session.get("context")
                    acquired_profile_lock = False
                else:
                    rows = _muse_worker_current_rows(rows, account_name)
                    if not rows:
                        return
                    selected_ids = {str(row.get("id") or "") for row in rows}
                    show_muse_window = (not config.MUSE_VIDEO_HEADLESS) and any(row.get("media_type") == "video" for row in rows)
                    startup_row = next(
                        (
                            candidate for candidate in rows
                            if candidate.get("status") == "processing"
                            and candidate.get("submission_state") == "polling"
                            and _is_muse_thread_url(
                                str(candidate.get("conversation_url") or "")
                            )
                        ),
                        rows[0],
                    )
                    startup_url = (
                        str(startup_row.get("conversation_url") or "").strip()
                        if startup_row.get("status") == "processing"
                        and startup_row.get("submission_state") == "polling"
                        else None
                    )
                    pool_slot, manager = await _PLAYWRIGHT_DRIVER_POOL.acquire()
                    proxy = await _run_slow_io(pool.proxy_for_account, account_name)
                    context = await launch_account_context(
                        manager,
                        account_name,
                        # Video jobs use headed Chromium but stay minimized
                        # during automation. Image workers retain their
                        # existing background behavior.
                        headless=not show_muse_window,
                        use_extension=False,
                        proxy=proxy,
                        defer_window_activation=True,
                        hide_window=not show_muse_window,
                        minimize_window=True,
                        initial_url=startup_url,
                    )
                    owns_context = True
            if context is None:
                raise MuseGenerationError("Profile Chromium không sẵn sàng.")
            if show_muse_window:
                await _minimize_render_window(context, reset_bounds=False)
            elif not owns_context:
                await _minimize_render_window(context)

            for original_row in rows:
                task_id = str(original_row["id"])
                current = muse_batch_store.get(task_id)
                active_for_profile = muse_batch_store.active_for_account(account_name)
                if active_for_profile and str(active_for_profile[0].get("id") or "") != task_id:
                    # Poll older accepted work first; same-profile image and
                    # video submissions share this queue and reservation.
                    break
                is_poll_recovery = bool(
                    current
                    and current.get("status") == "processing"
                    and current.get("submission_state") == "polling"
                )
                if (
                    not current
                    or (current.get("status") != "queued" and not is_poll_recovery)
                    or str(current.get("account") or "").strip() != account_name
                ):
                    continue
                row = current
                if is_poll_recovery and str(row.get("error") or "").strip():
                    # The stored error describes the previous poll attempt.
                    # Clear it as this durable thread starts a fresh poll so
                    # the Studio does not keep showing a recovered browser
                    # shutdown as the current job state.
                    muse_batch_store.update(
                        task_id,
                        error="",
                        finished_at=None,
                    )
                    row = muse_batch_store.get(task_id) or row
                    print(
                        f"[muse-batch] cleared stale poll error task={task_id}; "
                        "resuming the saved thread without resubmitting",
                        flush=True,
                    )
                api_key_hash = row.get("api_key_hash")
                client_limit = max(0, int(row.get("client_concurrency_limit") or 0))
                acquired_key_slot = False
                muse_upload_root = None
                try:
                    if not is_poll_recovery:
                        await key_limiter.acquire(api_key_hash, client_limit)
                        acquired_key_slot = bool(api_key_hash and client_limit > 0)
                        if not muse_batch_store.claim_for_account(task_id, account_name):
                            # The database condition also protects against a
                            # concurrent claimant outside this process lock.
                            break
                        row = muse_batch_store.get(task_id) or row

                    # Navigate immediately after claiming the task, before
                    # downloading references or doing any other preparation.
                    # This prevents a newly opened persistent profile from
                    # sitting visibly on Chromium's initial about:blank tab.
                    prepared_page = await _prepare_muse_profile_page(
                        context,
                        row,
                        task_id,
                        poll_only=is_poll_recovery,
                    )
                    if show_muse_window:
                        prepared_url = str(prepared_page.url or "").strip()
                        print(
                            f"[muse-batch] keeping video profile minimized after Muse navigation "
                            f"task={task_id} route={urlparse(prepared_url).netloc}"
                            f"{urlparse(prepared_url).path}",
                            flush=True,
                        )
                    elif not owns_context:
                        await _minimize_render_window(context)

                    reference_paths = []
                    row_references = list(row.get("reference_images") or [])
                    row_reference_names = list(row.get("reference_image_names") or [])
                    if row_references and not is_poll_recovery:
                        reference_manifest = (
                            tuple(row_references),
                            tuple(row_reference_names),
                        )
                        cached = _load_task_reference_cache(task_id, reference_manifest)
                        cached_paths = list(cached.get("paths") or []) if cached else []
                        can_reuse_references = bool(
                            cached
                            and cached.get("root")
                            and Path(cached["root"]).is_dir()
                            and len(cached_paths) == len(row_references)
                            and all(Path(path).is_file() for path in cached_paths)
                        )
                        if can_reuse_references:
                            reference_paths = cached_paths
                        else:
                            if cached:
                                _clear_task_reference_cache(task_id)
                            reference_root, downloaded_paths = await download_reference_images(
                                row_references, task_id, row_reference_names
                            )
                            if len(downloaded_paths) != len(row_references):
                                if reference_root:
                                    shutil.rmtree(reference_root, ignore_errors=True)
                                raise MuseGenerationError(
                                    "Gateway chưa tải đủ ảnh tham chiếu đã tải lên."
                                )
                            cached = _persist_task_reference_cache(
                                task_id,
                                reference_manifest,
                                reference_root,
                                downloaded_paths,
                            )
                            TASK_REFERENCE_IMAGE_CACHE[task_id] = cached
                            reference_paths = list(cached.get("paths") or downloaded_paths)

                        muse_upload_root, muse_upload_paths = await asyncio.to_thread(
                            optimize_muse_reference_images,
                            reference_paths,
                        )
                        raw_total_bytes = sum(
                            Path(path).stat().st_size for path in reference_paths if Path(path).exists()
                        )
                        upload_total_bytes = sum(
                            Path(path).stat().st_size for path in muse_upload_paths if Path(path).exists()
                        )
                        print(
                            f"[muse-batch] prepared references task={task_id} count={len(muse_upload_paths)} "
                            f"bytes={raw_total_bytes}->{upload_total_bytes}",
                            flush=True,
                        )
                        for source_path, upload_path in zip(
                            reference_paths, muse_upload_paths
                        ):
                            if Path(source_path).resolve() == Path(upload_path).resolve():
                                continue
                            source_size = Path(source_path).stat().st_size
                            upload_size = Path(upload_path).stat().st_size
                            print(
                                f"[muse-batch] optimized reference image task={task_id} "
                                f"source={Path(source_path).name!r} "
                                f"bytes={source_size}->{upload_size} "
                                f"upload={Path(upload_path).name!r}",
                                flush=True,
                            )
                        reference_paths = muse_upload_paths

                    def before_prompt_send(instruction: str, conversation_url: str):
                        if not muse_batch_store.mark_submission_sending(
                            task_id, instruction, conversation_url
                        ):
                            raise MuseGenerationError(
                                "Không lưu được dấu mốc gửi Muse; prompt chưa được gửi để tránh tạo trùng."
                            )

                    conversation_url_state = {
                        "last_saved": str(row.get("conversation_url") or ""),
                        "prompt_accepted": False,
                    }

                    def after_prompt_sent(conversation_url: str | None = None):
                        conversation_url_state["prompt_accepted"] = True
                        if not _is_muse_thread_url(conversation_url):
                            current = muse_batch_store.get(task_id) or {}
                            conversation_url = str(current.get("conversation_url") or "")
                            if not _is_muse_thread_url(conversation_url):
                                print(
                                    f"[muse-batch] Muse accepted prompt but thread ID is not visible yet "
                                    f"task={task_id}; keeping submission durable until URL is captured",
                                    flush=True,
                                )
                                return
                        if not muse_batch_store.mark_prompt_sent(task_id, conversation_url):
                            print(
                                f"[muse-batch] could not mark prompt sent with thread URL "
                                f"task={task_id} route={conversation_url[:220]}",
                                flush=True,
                            )

                    def persist_conversation_url(conversation_url: str):
                        if not _is_muse_thread_url(conversation_url):
                            return False
                        updated = muse_batch_store.update_conversation_url(
                            task_id, conversation_url
                        )
                        current = muse_batch_store.get(task_id) or {}
                        saved_url = str(current.get("conversation_url") or "")
                        if updated:
                            if conversation_url_state["last_saved"] != conversation_url:
                                print(
                                    f"[muse-batch] saved Muse thread URL task={task_id} "
                                    f"route={conversation_url[:220]}",
                                    flush=True,
                                )
                                conversation_url_state["last_saved"] = conversation_url
                            if (
                                conversation_url_state["prompt_accepted"]
                                and current.get("status") == "submitting"
                                and current.get("submission_state") == "sending"
                            ):
                                muse_batch_store.mark_prompt_sent(task_id, conversation_url)
                            return True
                        elif saved_url != conversation_url:
                            print(
                                f"[muse-batch] Muse thread URL observed but not persisted "
                                f"task={task_id} route={conversation_url[:220]} "
                                f"status={current.get('status')} "
                                f"submission_state={current.get('submission_state')}",
                                flush=True,
                            )
                            return False
                        return True

                    def persist_selected_artifact(label: str):
                        muse_batch_store.mark_selected_artifact(task_id, label)

                    submitted_instruction = None
                    if is_poll_recovery:
                        submitted_instruction = (
                            str(row.get("submitted_prompt") or "").strip()
                            or _muse_instruction_for_row(row)
                        )
                    video_timeout_sec = MUSE_VIDEO_RENDER_TIMEOUT_SEC
                    if is_poll_recovery:
                        remaining_wait_sec = max(
                            1,
                            int(
                                MUSE_RENDER_MAX_WAIT_SEC
                                - max(0.0, time.time() - float(row.get("started_at") or time.time()))
                            ),
                        )
                        video_timeout_sec = min(MUSE_VIDEO_RENDER_TIMEOUT_SEC, remaining_wait_sec)
                    result_url = await _retrieve_muse_result(
                        context,
                        media_type=str(row["media_type"]),
                        prompt=str(row["prompt"]),
                        task_id=task_id,
                        account_email=str(row["account_email"]),
                        download_dir=config.DOWNLOAD_DIR,
                        duration=row.get("duration"),
                        ratio=str(row.get("ratio") or "9:16"),
                        reference_image_paths=reference_paths,
                        reference_image_names=row_reference_names,
                        reference_image_mode=str(row.get("reference_image_mode") or "none"),
                        character_color_description=str(row.get("character_color_description") or ""),
                        timeout_sec=(
                            video_timeout_sec
                            if str(row["media_type"]) == "video"
                            else MUSE_IMAGE_RENDER_TIMEOUT_SEC
                        ),
                        resume_only=is_poll_recovery,
                        reuse_muse_page=bool(is_poll_recovery and owns_context),
                        submitted_instruction=submitted_instruction,
                        conversation_url=(row.get("conversation_url") if is_poll_recovery else None),
                        selected_artifact_label=(
                            row.get("selected_artifact_label") if is_poll_recovery else None
                        ),
                        on_prompt_submitting=(None if is_poll_recovery else before_prompt_send),
                        on_prompt_submitted=(None if is_poll_recovery else after_prompt_sent),
                        on_conversation_url=persist_conversation_url,
                        on_artifact_selected=persist_selected_artifact,
                    )
                    muse_batch_store.update(
                        task_id,
                        status="completed",
                        result_url=result_url,
                        error="",
                        finished_at=time.time(),
                    )
                    pool.set_muse_login_status(account_name, True)
                except MuseReferenceUploadError as exc:
                    outcome, detail = _schedule_muse_reference_upload_retry(row)
                    if outcome == "retried":
                        _schedule_muse_batch(batch_id)
                        break
                    current = muse_batch_store.get(task_id) or row
                    if current.get("status") in {"submitting", "processing"}:
                        message = str(exc)
                        if outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác phù hợp: {detail}."
                        elif outcome == "retry_exhausted":
                            retry_count = _muse_profile_retry_count(current)
                            if retry_count:
                                message += (
                                    f" Tác vụ đã thử thêm {retry_count} profile Muse khác."
                                )
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            submission_state="failed",
                            error=message[:500],
                            failure_code=exc.failure_code,
                            finished_at=time.time(),
                        )
                    break
                except MuseVideoArtifactStalledError as exc:
                    outcome = "skipped"
                    detail = ""
                    if (
                        not is_poll_recovery
                        and str(row.get("assignment_mode") or "") != "pinned"
                    ):
                        outcome, detail = _schedule_muse_stalled_artifact_retry(row)
                        if outcome == "retried":
                            _schedule_muse_batch(batch_id)
                            break
                    if outcome != "state_changed":
                        message = str(exc)
                        if outcome == "retry_exhausted":
                            message += " Hệ thống đã tự động thử lại 1 lần trên profile Muse khác nhưng video vẫn chưa tải được."
                        elif outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác để thử lại: {detail}"
                        message += " Bạn có thể mở hội thoại đã lưu để tải lại."
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            submission_state="failed",
                            error=message[:500],
                            failure_code=exc.failure_code,
                            finished_at=time.time(),
                        )
                    break
                except MuseUntrackedRenderPendingError as exc:
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        submission_state="failed",
                        error=str(exc)[:500],
                        failure_code=exc.failure_code,
                        finished_at=time.time(),
                    )
                except (MuseVideoSafetyBlockError, MuseImageSafetyBlockError) as exc:
                    is_image_safety = isinstance(exc, MuseImageSafetyBlockError)
                    media_label_vi = "ảnh" if is_image_safety else "video"
                    current = muse_batch_store.get(task_id) or row
                    if _muse_profile_retry_count(current) < 1:
                        rewritten = rewrite_sensitive_prompt(str(current.get("prompt") or ""))
                        if rewritten.changed:
                            muse_batch_store.update(task_id, prompt=rewritten.text)
                    outcome, detail = _schedule_muse_prompt_refusal_retry(row)
                    if outcome == "retried":
                        _schedule_muse_batch(batch_id)
                    elif outcome != "state_changed":
                        message = (
                            "Muse đã chặn ảnh ở bước kiểm tra an toàn và không tạo ảnh đầu ra."
                            if is_image_safety
                            else "Muse đã chặn video ở bước kiểm tra an toàn và không tạo tệp MP4."
                        )
                        if outcome == "retry_exhausted":
                            message += " Hệ thống đã tự động thử lại 1 lần trên profile Muse khác nhưng vẫn bị chặn."
                        elif outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác để thử lại: {detail}"
                        message += f" Hãy xem phản hồi trong hội thoại Muse và chỉnh lại nội dung trước khi tạo lại {media_label_vi}."
                        excerpt = getattr(exc, "response_excerpt", "")
                        if excerpt:
                            message += f" Phản hồi Muse: {excerpt}"
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            submission_state="failed",
                            error=message[:500],
                            failure_code=exc.failure_code,
                            finished_at=time.time(),
                        )
                    break
                    if outcome != "state_changed":
                        message = str(exc)
                        if outcome == "retry_exhausted":
                            message += " Hệ thống đã tự động thử lại 1 lần trên profile Muse khác nhưng video vẫn chưa tải được."
                        elif outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác để thử lại: {detail}"
                        message += " Bạn có thể mở hội thoại đã lưu để tải lại."
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            submission_state="failed",
                            error=message[:500],
                            failure_code=exc.failure_code,
                            finished_at=time.time(),
                        )
                    break
                except MuseImageRenderTimeoutError as exc:
                    # Images have a hard 300-second deadline. Mark timeout
                    # terminally so worker cleanup cannot schedule another poll.
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        submission_state="failed",
                        error=str(exc)[:500],
                        failure_code=exc.failure_code,
                        finished_at=time.time(),
                    )
                except MuseThreadUrlUnavailableError as exc:
                    outcome, detail = _schedule_muse_thread_url_retry(row)
                    if outcome == "retried":
                        _discard_muse_result_file(task_id, exc.result_url)
                        _schedule_muse_batch(batch_id)
                    else:
                        current = muse_batch_store.get(task_id) or row
                        if (
                            outcome == "state_changed"
                            and current.get("status") in {"submitting", "processing"}
                            and _is_muse_thread_url(str(current.get("conversation_url") or ""))
                        ):
                            muse_batch_store.update(
                                task_id,
                                status="completed",
                                result_url=exc.result_url,
                                error="",
                                finished_at=time.time(),
                            )
                        elif current.get("status") in {"submitting", "processing"}:
                            message = str(exc)
                            if outcome == "no_alternate_profile" and detail:
                                message += f" Không còn profile Muse khác phù hợp: {detail}."
                            elif outcome == "retry_exhausted":
                                message += " Tác vụ đã dùng hết một lần chuyển profile tự động."
                            message += " File đã tạo được giữ lại trong result_url để tải xuống."
                            muse_batch_store.update(
                                task_id,
                                status="failed",
                                result_url=exc.result_url,
                                error=message[:500],
                                failure_code=exc.failure_code,
                                finished_at=time.time(),
                            )
                        print(
                            f"[muse-batch] thread URL fallback task={task_id} outcome={outcome} "
                            f"detail={detail[:160]}",
                            flush=True,
                        )
                    break
                except MuseChatSwitcherUnavailableError as exc:
                    outcome, detail = _schedule_muse_chat_switcher_retry(row)
                    if outcome == "retried":
                        # Direct navigation failed before the prompt was
                        # entered or sent; it is safe to retry on another profile.
                        _schedule_muse_batch(batch_id)
                    elif outcome != "state_changed":
                        retry_note = " Prompt chưa được gửi."
                        if outcome == "no_alternate_profile" and detail:
                            retry_note = f" Không còn profile Muse khác phù hợp: {detail}. Prompt chưa được gửi."
                        elif outcome == "retry_exhausted":
                            retry_note = f" Đã dùng hết {MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT} lần chuyển sang profile Muse khác; prompt chưa được gửi."
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=(str(exc) + retry_note)[:500],
                            failure_code="MUSE_CHAT_MENU_UNAVAILABLE",
                            finished_at=time.time(),
                        )
                    break
                except MuseReferenceImageRefusalError as exc:
                    outcome, detail = _schedule_muse_reference_image_retry(row)
                    if outcome == "retried":
                        # Muse explicitly says no video exists, so it is safe
                        # to resubmit with the same saved references on a
                        # profile that has not been tried for this task.
                        _schedule_muse_batch(batch_id)
                    elif outcome != "state_changed":
                        current = muse_batch_store.get(task_id) or row
                        message = (
                            "Muse không mở được ảnh tham chiếu và xác nhận chưa tạo video; "
                            "hệ thống đã hết lượt thử trên profile khác."
                        )
                        if outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác phù hợp: {detail}"
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=(message + f" Phản hồi Muse: {exc.response_excerpt}")[:500],
                            failure_code="MUSE_REFERENCE_IMAGE_REFUSED",
                            finished_at=time.time(),
                        )
                    break
                except MuseUpstreamGenerationError as exc:
                    outcome, detail = _schedule_muse_upstream_generation_retry(row)
                    if outcome == "retried":
                        # Muse confirmed the upstream attempt ended without a
                        # file, so reuse the saved prompt/references once on a
                        # different profile. The old thread is never resent.
                        _schedule_muse_batch(batch_id)
                    elif outcome != "state_changed":
                        current = muse_batch_store.get(task_id) or row
                        message = (
                            "Muse xác nhận lỗi upstream sau khi thử lại và chưa tạo file; "
                            "hệ thống không gửi lại trên cùng profile."
                        )
                        if outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác phù hợp: {detail}"
                        elif outcome == "retry_exhausted":
                            message += " Tác vụ đã dùng hết một lần chuyển profile tự động."
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=(message + f" Phản hồi Muse: {exc.response_excerpt}")[:500],
                            failure_code=exc.failure_code,
                            finished_at=time.time(),
                        )
                    break
                except MusePromptRefusalError as exc:
                    outcome, detail = _schedule_muse_prompt_refusal_retry(row)
                    if outcome == "retried":
                        _schedule_muse_batch(batch_id)
                    elif outcome != "state_changed":
                        current = muse_batch_store.get(task_id) or row
                        message = _muse_prompt_refusal_final_message(
                            current,
                            response_excerpt=exc.response_excerpt,
                            no_alternate_profile=detail if outcome == "no_alternate_profile" else "",
                        )
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=message[:500],
                            failure_code="PROMPT_CONTENT_REFUSED",
                            finished_at=time.time(),
                        )
                    break
                except MuseLoginRequiredError as exc:
                    pool.set_muse_enabled(account_name, False, reason=str(exc))
                    pool.set_muse_login_status(account_name, False)
                    outcome = "pinned"
                    detail = ""
                    if str(row.get("assignment_mode") or "") != "pinned":
                        outcome, detail = _schedule_muse_chat_switcher_retry(row)
                    batches_to_schedule: set[str] = {batch_id} if outcome == "retried" else set()
                    if outcome != "retried" and outcome != "state_changed":
                        message = str(exc)
                        if outcome == "no_alternate_profile" and detail:
                            message += f" Không còn profile Muse khác phù hợp: {detail}"
                        elif outcome == "retry_exhausted":
                            message += f" Đã dùng hết {MUSE_PRE_SUBMIT_PROFILE_RETRY_LIMIT} lần chuyển sang profile Muse khác."
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=message[:500],
                            failure_code=getattr(exc, "failure_code", None),
                            finished_at=time.time(),
                        )
                    queued_for_logged_out_profile = muse_batch_store.queued_for_account(account_name)
                    for queued_type in ("image", "video"):
                        queued_rows = [
                            item for item in queued_for_logged_out_profile
                            if str(item.get("media_type") or "") == queued_type
                        ]
                        if queued_rows:
                            _reroute_queued_muse_rows(
                                queued_rows,
                                media_type=queued_type,
                                failed_profile_email=str(row.get("account_email") or account_name),
                                failed_profile_name=account_name,
                                failed_profile_reason="đã hết phiên đăng nhập Muse",
                            )
                            batches_to_schedule.update(
                                str(item.get("batch_id") or "")
                                for item in queued_rows
                                if item.get("batch_id")
                            )
                    for affected_batch_id in batches_to_schedule:
                        _schedule_muse_batch(affected_batch_id)
                    break
                except MuseCreditExhaustedError as exc:
                    pool.set_muse_enabled(account_name, False, reason=str(exc))
                    outcome, detail = _schedule_muse_credit_exhaustion_retry(row)
                    batches_to_schedule: set[str] = {batch_id} if outcome == "retried" else set()
                    if outcome != "retried":
                        current = muse_batch_store.get(task_id) or row
                        if current.get("status") in {"submitting", "processing"}:
                            message = (
                                f"{exc} Profile {row.get('account_email') or account_name} đã được tắt "
                                "điều phối Muse."
                            )
                            if outcome == "no_alternate_profile" and detail:
                                message += f" Không còn profile Muse khác phù hợp: {detail}"
                            elif outcome == "retry_exhausted":
                                message += " Job đã dùng hết một lần thử trên profile khác."
                            elif outcome == "state_changed":
                                message += " Job không thể chuyển an toàn sang profile khác."
                            muse_batch_store.update(
                                task_id,
                                status="failed",
                                error=message[:500],
                                failure_code=exc.failure_code,
                                finished_at=time.time(),
                            )

                    # Do not let unsent work continue on a depleted profile.
                    queued_for_disabled_profile = muse_batch_store.queued_for_account(account_name)
                    for queued_type in ("image", "video"):
                        queued_rows = [
                            item for item in queued_for_disabled_profile
                            if str(item.get("media_type") or "") == queued_type
                        ]
                        if queued_rows:
                            _reroute_queued_muse_rows(
                                queued_rows,
                                media_type=queued_type,
                                failed_profile_email=str(row.get("account_email") or account_name),
                                failed_profile_name=account_name,
                                failed_profile_reason="đã hết credit",
                            )
                            batches_to_schedule.update(
                                str(item.get("batch_id") or "")
                                for item in queued_rows
                                if item.get("batch_id")
                            )
                    for affected_batch_id in batches_to_schedule:
                        _schedule_muse_batch(affected_batch_id)
                    break
                except MuseVideoLimitError as exc:
                    weekly = isinstance(exc, MuseVideoWeeklyLimitError)
                    until = pool.pause_muse_video_until(account_name, exc.reset_at, weekly=weekly)
                    reset = time.strftime("%H:%M:%S %d/%m/%Y %Z", time.localtime(until))
                    qualifier = "dự kiến " if exc.estimated else ""
                    message = (
                        f"Hết hạn mức video tuần. Tạm dừng video trên tài khoản này {qualifier}đến {reset}."
                        if weekly else f"Muse đã hết lượt tạo video. Tạm dừng video trên tài khoản này {qualifier}đến {reset}."
                    )
                    outcome = "stopped"
                    if (weekly or isinstance(exc, MuseVideoDailyLimitError)) and row.get("media_type") == "video":
                        if row.get("assignment_mode") == "pinned":
                            message += " Tác vụ đã ghim tài khoản nên không tự chuyển."
                        else:
                            outcome, detail = _schedule_muse_video_quota_retry(row, weekly=weekly)
                            if outcome == "no_alternate_profile":
                                message = detail
                            elif outcome == "retry_exhausted":
                                profiles = pool.list_accounts()
                                if any(_muse_profile_is_eligible(a, "video") for a in profiles):
                                    message += f" Đã đạt giới hạn {MUSE_VIDEO_QUOTA_RETRY_LIMIT} lần chuyển tài khoản."
                                else:
                                    message = _muse_video_unavailable_message(profiles)
                    batches_to_schedule = {batch_id} if outcome == "retried" else set()
                    if outcome != "retried":
                        current = muse_batch_store.get(task_id) or row
                        if current.get("account") == account_name and current.get("status") in {"submitting", "processing"}:
                            muse_batch_store.update(
                                task_id, status="failed", submission_state="failed",
                                error=message, failure_code=exc.failure_code, finished_at=time.time(),
                            )
                    queued = muse_batch_store.queued_for_account(account_name, media_type="video")
                    movable = [item for item in queued if item.get("assignment_mode") != "pinned"]
                    if movable:
                        _reroute_queued_muse_rows(
                            movable, media_type="video",
                            failed_profile_email=str(row.get("account_email") or account_name),
                            failed_profile_name=account_name,
                            failed_profile_reason=message,
                        )
                    for item in queued:
                        if item.get("assignment_mode") == "pinned":
                            muse_batch_store.update(
                                item["id"], status="failed", submission_state="failed",
                                error=message, failure_code=exc.failure_code, finished_at=time.time(),
                            )
                        elif item.get("batch_id"):
                            batches_to_schedule.add(item["batch_id"])
                    for affected_batch_id in batches_to_schedule:
                        _schedule_muse_batch(affected_batch_id)
                    break
                except MuseUnsupportedMediaError as exc:
                    if exc.profile_restricted:
                        reset_ok = False
                        now_ts = time.time()
                        if (
                            context is not None
                            and now_ts - MUSE_REGION_RESET_LAST_AT.get(account_name, 0.0) >= MUSE_REGION_RESET_COOLDOWN_SEC
                        ):
                            MUSE_REGION_RESET_LAST_AT[account_name] = now_ts
                            reset_page = None
                            try:
                                reset_page = await context.new_page()
                                reset_ok = await reset_muse_agent_data(reset_page, task_id=task_id)
                            except Exception as reset_exc:
                                print(
                                    f"[muse-batch] region reset attempt error task={task_id} profile={account_name}: {str(reset_exc)[:160]}",
                                    flush=True,
                                )
                            finally:
                                if reset_page is not None:
                                    try:
                                        await reset_page.close()
                                    except Exception:
                                        pass
                        if not reset_ok:
                            # A regional restriction blocks Muse coordination for
                            # this profile entirely, across image and video jobs.
                            pool.set_muse_enabled(account_name, False, reason=str(exc))
                        outcome, detail = _schedule_muse_profile_restriction_retry(row)
                        if outcome == "retried":
                            batches_to_schedule = {batch_id}
                        else:
                            batches_to_schedule = set()
                            if outcome != "state_changed":
                                retry_note = (
                                    " Đã tự động Reset Muse để giữ profile hoạt động."
                                    if reset_ok
                                    else " Profile đã được tắt điều phối Muse để bạn kiểm tra thủ công."
                                )
                                if outcome == "no_alternate_profile" and detail:
                                    retry_note += f" Không còn profile Muse khác phù hợp: {detail}"
                                elif outcome == "retry_exhausted":
                                    retry_note += f" Tác vụ đã đạt giới hạn {MUSE_REGION_RETRY_LIMIT} lần chuyển profile khác."
                                muse_batch_store.update(
                                    task_id,
                                    status="failed",
                                    error=(str(exc) + retry_note)[:500],
                                    failure_code="MUSE_REGION_RESTRICTED",
                                    finished_at=time.time(),
                                )

                        # Only move unsent jobs off this profile when Reset Muse did not succeed.
                        if not reset_ok:
                            queued_for_disabled_profile = muse_batch_store.queued_for_account(account_name)
                            for queued_type in ("image", "video"):
                                queued_rows = [
                                    item for item in queued_for_disabled_profile
                                    if str(item.get("media_type") or "") == queued_type
                                ]
                                if queued_rows:
                                    _reroute_queued_muse_rows(
                                        queued_rows,
                                        media_type=queued_type,
                                        failed_profile_email=str(row.get("account_email") or account_name),
                                        failed_profile_name=account_name,
                                    )
                                    batches_to_schedule.update(
                                        str(item.get("batch_id") or "")
                                        for item in queued_rows
                                        if item.get("batch_id")
                                    )
                        for affected_batch_id in batches_to_schedule:
                            _schedule_muse_batch(affected_batch_id)
                    else:
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=str(exc)[:500],
                            finished_at=time.time(),
                        )
                        for remaining in rows:
                            pending = muse_batch_store.get(str(remaining.get("id") or ""))
                            if (
                                pending
                                and pending.get("id") != task_id
                                and pending.get("status") == "queued"
                            ):
                                muse_batch_store.update(
                                    pending["id"],
                                    status="failed",
                                    error=str(exc)[:500],
                                    finished_at=time.time(),
                                )
                    break
                except (MuseDurationMismatchError, MuseAspectRatioMismatchError) as exc:
                    current = muse_batch_store.get(task_id) or row
                    selected_label = str(current.get("selected_artifact_label") or "").strip()
                    artifact_note = (
                        f"Artifact đã chọn: {selected_label}. " if selected_label else ""
                    )
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        error=(
                            f"{artifact_note}{exc} Gateway không tự đổi profile hoặc gửi lại; "
                            "hãy xác nhận đúng artifact trong hội thoại Muse trước khi retry."
                        )[:500],
                        failure_code=exc.failure_code,
                        finished_at=time.time(),
                    )
                except MusePromptIncompleteError as exc:
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        submission_state="failed",
                        error=str(exc)[:500],
                        failure_code=exc.failure_code,
                        finished_at=time.time(),
                    )
                except MusePromptNotVisibleError as exc:
                    current = muse_batch_store.get(task_id) or row
                    if not _is_muse_thread_url(
                        str(current.get("conversation_url") or "")
                    ):
                        # A URL-less poll cannot make progress by reopening
                        # the same profile. Rotate at most once, then fail it
                        # terminally so worker cleanup cannot restart it in a
                        # tight loop.
                        outcome, detail = _schedule_muse_thread_url_retry(current)
                        current = muse_batch_store.get(task_id) or current
                        result_url = str(current.get("result_url") or "")
                        action = _finish_muse_thread_url_retry(
                            current,
                            outcome=outcome,
                            detail=detail,
                            result_url=result_url,
                        )
                        print(
                            f"[muse-batch] missing thread URL during poll task={task_id} "
                            f"action={action} outcome={outcome} detail={detail[:160]}",
                            flush=True,
                        )
                        break

                    # The prompt was previously submitted and this task has a
                    # concrete thread URL. Keep it in poll-only state and
                    # retry after a delay; never resubmit.
                    _defer_muse_poll_recovery(task_id, str(exc))
                    break
                except MuseRenderPendingError as exc:
                    current = muse_batch_store.get(task_id) or row
                    # A normal pending response is not a transport error, but
                    # it still needs a deadline across successive poll workers.
                    if _expire_muse_render_wait(
                        {**current, "status": "processing", "submission_state": "polling"},
                        force=(str(row.get("media_type")) == "video" and not is_poll_recovery),
                    ):
                        break
                    # The old conversation is confirmed, but its render is
                    # still pending. Release the profile and resume poll-only
                    # after a delay; never submit this prompt again. This is
                    # the expected render timeout path, not a failed poll
                    # recovery attempt, so it must not exhaust the error cap.
                    print(
                        f"[muse-batch] render still pending task={task_id}; "
                        "will resume poll-only",
                        flush=True,
                    )
                    muse_batch_store.update(
                        task_id,
                        status="processing",
                        submission_state="polling",
                        error=str(exc or MUSE_RENDER_PENDING_MESSAGE)[:500],
                        poll_recovery_count=0,
                        finished_at=None,
                    )
                    break
                except MuseSubmissionUncertainError as exc:
                    # Without a thread, scheduling a poll would actually rotate
                    # profiles and send the ambiguous prompt a second time.
                    current = muse_batch_store.get(task_id) or row
                    if not _is_muse_thread_url(str(current.get("conversation_url") or "")):
                        muse_batch_store.update(
                            task_id, status="failed", submission_state="failed",
                            failure_code="MUSE_SUBMISSION_UNCONFIRMED",
                            error=str(exc)[:500], finished_at=time.time(),
                        )
                        break
                    print(
                        f"[muse-batch] send acknowledgement uncertain task={task_id}; "
                        "switching to poll-only recovery.",
                        flush=True,
                    )
                    _defer_muse_poll_recovery(
                        task_id,
                        "Muse chưa xác nhận trạng thái gửi; Gateway giữ job ở chế độ chỉ poll để tránh gửi trùng.",
                    )
                    break
                except MuseArtifactMismatchError as exc:
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        error=str(exc)[:500],
                        failure_code="MUSE_ARTIFACT_NAME_MISMATCH",
                        finished_at=time.time(),
                    )
                except Exception as exc:
                    current = muse_batch_store.get(task_id) or row
                    has_durable_submission = bool(
                        current.get("submitted_prompt")
                        and _is_muse_thread_url(str(current.get("conversation_url") or ""))
                    )
                    if (
                        (is_poll_recovery or has_durable_submission)
                        and _muse_poll_exception_is_transient(exc)
                    ):
                        # Navigation and provider reads can time out while
                        # sending or polling an already-submitted prompt. Once
                        # both prompt and thread URL are durable, keep the
                        # poll marker and retry later; never fail it into a
                        # state that could invite a duplicate submission.
                        # MuseGenerationError is a terminal provider/media
                        # outcome and must release this profile instead.
                        print(
                            f"[muse-batch] poll-only retry task={task_id} "
                            f"durable_submission={has_durable_submission}: "
                            f"{str(exc or type(exc).__name__)[:180]}",
                            flush=True,
                        )
                        _defer_muse_poll_recovery(
                            task_id,
                            f"Muse tạm thời không tải được để poll: {str(exc) or type(exc).__name__}",
                        )
                        break
                    muse_batch_store.update(
                        task_id,
                        status="failed",
                        error=(str(exc) or type(exc).__name__)[:500],
                        failure_code=getattr(exc, "failure_code", None),
                        finished_at=time.time(),
                    )
                finally:
                    if muse_upload_root:
                        shutil.rmtree(muse_upload_root, ignore_errors=True)
                    if acquired_key_slot:
                        await key_limiter.release(api_key_hash)
        except asyncio.CancelledError:
            for row in rows:
                current = muse_batch_store.get(str(row.get("id") or ""))
                if current and current.get("status") in {"submitting", "processing"}:
                    if current.get("submission_state") in {"queued", "preparing"}:
                        muse_batch_store.update(
                            current["id"],
                            status="queued",
                            submission_state="queued",
                            started_at=None,
                            error="Gateway đang dừng; prompt chưa gửi và sẽ được xếp lại khi khởi động.",
                        )
                    else:
                        muse_batch_store.update(
                            current["id"],
                            status="processing",
                            submission_state="polling",
                            error="Gateway đang dừng; sẽ tiếp tục poll Muse sau khi khởi động.",
                        )
            raise
        except Exception as exc:
            profile_in_use = _muse_profile_in_use_error(exc)
            if profile_in_use:
                print(
                    f"[muse-batch] Chromium launch lock account={account_name} "
                    f"reason={str(exc)[:220]}",
                    flush=True,
                )
            for row in rows:
                current = muse_batch_store.get(str(row.get("id") or ""))
                if not current or current.get("status") not in {"queued", "submitting", "processing"}:
                    continue
                if profile_in_use:
                    if (
                        current.get("status") == "processing"
                        and current.get("submission_state") == "polling"
                        and current.get("submitted_prompt")
                        and _is_muse_thread_url(str(current.get("conversation_url") or ""))
                    ):
                        # A submitted task must remain poll-only if its profile
                        # is temporarily opened elsewhere; never submit it again.
                        _defer_muse_poll_recovery(
                            current["id"],
                            "Profile Chromium "
                            f"{str(current.get('account') or '').strip()} "
                            "đang được tiến trình khác sử dụng.",
                        )
                        continue
                    outcome, detail = _schedule_muse_profile_launch_retry(current)
                    if outcome in {"retried", "state_changed"}:
                        continue
                    message = (
                        "Profile Chromium đang được tiến trình khác sử dụng. "
                        "Prompt chưa được gửi."
                    )
                    tried_profiles = [
                        str(name).strip()
                        for name in (current.get("automatic_profile_tried_accounts") or [])
                        if str(name).strip()
                    ]
                    current_profile = str(current.get("account") or "").strip()
                    if current_profile and current_profile not in tried_profiles:
                        tried_profiles.append(current_profile)
                    if tried_profiles:
                        message += " Profile đã thử: " + " → ".join(tried_profiles) + "."
                    if outcome == "no_alternate_profile":
                        message += " Không còn profile Muse khác sẵn sàng. "
                        if detail:
                            message += detail + " "
                        message += "Đóng cửa sổ đang dùng profile này hoặc bật profile Muse khác rồi thử lại."
                    elif outcome == "retry_exhausted":
                        message += " Tác vụ đã dùng hết một lần chuyển sang profile Muse khác."
                    muse_batch_store.update(
                        current["id"],
                        status="failed",
                        error=message[:500],
                        failure_code="MUSE_PROFILE_IN_USE",
                        finished_at=time.time(),
                    )
                    continue
                muse_batch_store.update(
                    current["id"],
                    status="failed",
                    error=(str(exc) or type(exc).__name__)[:500],
                    failure_code="MUSE_PROFILE_LAUNCH_FAILED" if context is None else getattr(exc, "failure_code", None),
                    finished_at=time.time(),
                )
        finally:
            if owns_context and context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pool_slot is not None:
                await _PLAYWRIGHT_DRIVER_POOL.release(pool_slot, broken=driver_broken)
                pool_slot = None
                manager = None
            if acquired_profile_lock and account_lock.locked():
                account_lock.release()

def _schedule_muse_batch(batch_id: str):
    rows = [
        row for row in muse_batch_store.batch(batch_id)
        if row.get("status") == "queued"
        or (row.get("status") == "processing" and row.get("submission_state") == "polling")
    ]
    grouped_rows: dict[str, list[dict]] = {}
    for row in rows:
        account_name = str(row.get("account") or "").strip()
        if account_name:
            grouped_rows.setdefault(account_name, []).append(row)

    scheduled = []

    def schedule_profile_worker(worker_batch_id: str, account_name: str, task_ids: list[str]):
        task_key = (worker_batch_id, account_name)
        retry = MUSE_BATCH_RETRY_TASKS.get(task_key)
        if retry is not None and not retry.done():
            return None
        existing = MUSE_BATCH_TASKS.get(task_key)
        if existing is not None and not existing.done():
            return None
        task = asyncio.create_task(_run_muse_batch(worker_batch_id, account_name, task_ids))
        MUSE_BATCH_TASKS[task_key] = task

        def clear(done_task, *, key=task_key):
            if MUSE_BATCH_TASKS.get(key) is done_task:
                MUSE_BATCH_TASKS.pop(key, None)
            worker_cancelled = False
            worker_error = None
            try:
                done_task.result()
            except asyncio.CancelledError:
                worker_cancelled = True
            except Exception as exc:
                worker_error = exc
                print(
                    f"[muse-batch] worker crashed batch={key[0]} profile={key[1]}: "
                    f"{str(exc)[:240]}",
                    flush=True,
                )
            # A poll-only job must never be reopened immediately just because
            # its latest error text changed. Keep the retry delay based on the
            # durable state, not a message prefix.
            try:
                deferred_poll = any(
                    (current := muse_batch_store.get(task_id))
                    and current.get("status") == "processing"
                    and current.get("submission_state") == "polling"
                    for task_id in task_ids
                )
            except Exception as exc:
                deferred_poll = False
                if worker_error is None:
                    worker_error = exc
                print(
                    f"[muse-batch] could not inspect worker state batch={key[0]} "
                    f"profile={key[1]}: {str(exc)[:180]}",
                    flush=True,
                )
            if worker_cancelled:
                # Cancellation is an explicit stop or Gateway shutdown. Do
                # not fan out a global rebalance here: the cancel route wakes
                # surviving rows after its debounce, and startup recovery
                # handles shutdown.
                MUSE_BATCH_WORKER_CRASH_COUNTS.pop(key, None)
                return
            elif worker_error is not None and not GATEWAY_DRAINING:
                # A transient worker exception must not immediately rebalance
                # every queued profile. Back off exponentially so a persistent
                # failure cannot create a rapid open/crash/close loop.
                sqlite_interface_error = isinstance(
                    worker_error, sqlite3.InterfaceError
                )
                attempt = MUSE_BATCH_WORKER_CRASH_COUNTS.get(key, 0) + 1
                if sqlite_interface_error:
                    # The shared BrowserPool connection was concurrently used
                    # through SQLite's C API. Stop this worker immediately;
                    # retries against the same broken access pattern only
                    # reopen profiles and produce the same exception.
                    attempt = MUSE_WORKER_CRASH_MAX_ATTEMPTS
                MUSE_BATCH_WORKER_CRASH_COUNTS[key] = attempt
                if attempt >= MUSE_WORKER_CRASH_MAX_ATTEMPTS:
                    failed_tasks = 0
                    for task_id in task_ids:
                        current = muse_batch_store.get(task_id)
                        if not current or current.get("status") not in {
                            "queued", "submitting", "processing"
                        } or str(current.get("account") or "").strip() != key[1]:
                            continue
                        has_saved_thread = _is_muse_thread_url(
                            str(current.get("conversation_url") or "")
                        )
                        guidance = (
                            " Mở hội thoại Muse đã lưu để kiểm tra kết quả trước khi tạo lại."
                            if has_saved_thread
                            else " Kiểm tra profile rồi thử lại job."
                        )
                        failure_message = (
                            f"Gateway đã dừng job ngay sau lỗi SQLite trên profile Muse "
                            f"{key[1]}: {str(worker_error)[:180]}.{guidance}"
                            if sqlite_interface_error
                            else (
                                f"Gateway đã dừng job sau {attempt} lỗi worker liên tiếp "
                                f"trên profile Muse {key[1]}: {str(worker_error)[:180]}."
                                f"{guidance}"
                            )
                        )
                        muse_batch_store.update(
                            task_id,
                            status="failed",
                            error=failure_message[:500],
                            failure_code=(
                                "MUSE_WORKER_STORAGE_ERROR"
                                if sqlite_interface_error
                                else "MUSE_WORKER_CRASH_LOOP"
                            ),
                            finished_at=time.time(),
                        )
                        failed_tasks += 1
                    MUSE_BATCH_WORKER_CRASH_COUNTS.pop(key, None)
                    stop_reason = (
                        "sqlite_interface_error"
                        if sqlite_interface_error
                        else f"attempts={attempt}"
                    )
                    print(
                        f"[muse-batch] stopped profile worker batch={key[0]} "
                        f"profile={key[1]} reason={stop_reason} failed_tasks={failed_tasks}",
                        flush=True,
                    )
                    return
                delay = min(
                    MUSE_WORKER_CRASH_RETRY_MAX_SEC,
                    MUSE_WORKER_CRASH_RETRY_BASE_SEC * (2 ** min(attempt - 1, 4)),
                )
                print(
                    f"[muse-batch] delaying crashed worker retry batch={key[0]} "
                    f"profile={key[1]} attempt={attempt} delay={delay}s",
                    flush=True,
                )
                _schedule_muse_batch_after(key, delay)
            elif deferred_poll and not GATEWAY_DRAINING:
                # A worker that returned normally did not crash. Do not carry
                # an earlier crash count across successful poll-only cycles.
                MUSE_BATCH_WORKER_CRASH_COUNTS.pop(key, None)
                _schedule_muse_batch_after(key, MUSE_PROMPT_RECOVERY_RETRY_SEC)
            else:
                MUSE_BATCH_WORKER_CRASH_COUNTS.pop(key, None)
                # Wake pinned and automatically assigned jobs in every batch
                # once a profile is actually free. A queued batch may have
                # yielded while an older Muse render was still polling.
                asyncio.create_task(_wake_queued_muse_jobs())

        task.add_done_callback(clear)
        return task

    for account_name, profile_rows in grouped_rows.items():
        active_rows = muse_batch_store.active_for_account(account_name)
        if active_rows:
            active = active_rows[0]
            if (
                active.get("status") == "processing"
                and active.get("submission_state") == "polling"
            ):
                active_batch_id = str(active.get("batch_id") or "").strip()
                active_task_id = str(active.get("id") or "").strip()
                if active_batch_id and active_task_id:
                    task = schedule_profile_worker(
                        active_batch_id,
                        account_name,
                        [active_task_id],
                    )
                    if task is not None:
                        scheduled.append(task)
            # An in-flight submission or render owns this profile. New jobs
            # stay queued until the accepted task reaches a terminal result.
            continue

        queued_rows = [row for row in profile_rows if row.get("status") == "queued"]
        if not queued_rows:
            continue
        task_ids = [str(row["id"]) for row in queued_rows]
        task = schedule_profile_worker(batch_id, account_name, task_ids)
        if task is not None:
            scheduled.append(task)
    return scheduled


def _schedule_muse_batch_after(task_key: tuple[str, str], delay_sec: int):
    """Retry poll-only recovery after a pause, without spinning the profile."""
    existing = MUSE_BATCH_RETRY_TASKS.get(task_key)
    if existing is not None and not existing.done():
        return existing

    async def delayed_retry():
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(max(1, int(delay_sec)))
        finally:
            if MUSE_BATCH_RETRY_TASKS.get(task_key) is current_task:
                MUSE_BATCH_RETRY_TASKS.pop(task_key, None)
        try:
            _schedule_muse_batch(task_key[0])
        except Exception as exc:
            print(
                f"[muse-batch] delayed retry could not schedule batch={task_key[0]} "
                f"profile={task_key[1]}: {str(exc)[:200]}",
                flush=True,
            )

    retry_task = asyncio.create_task(delayed_retry())
    MUSE_BATCH_RETRY_TASKS[task_key] = retry_task
    return retry_task


def _schedule_muse_batch_cancel_wake(
    batch_id: str,
    task_key: tuple[str, str],
    delay_sec: int = MUSE_CANCEL_WORKER_WAKE_SEC,
):
    """Debounce queue wake-up after cancellation and wait for browser cleanup."""
    existing = MUSE_BATCH_CANCEL_WAKE_TASKS.get(task_key)
    if existing is not None and not existing.done():
        return existing

    async def delayed_wake():
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(max(1, int(delay_sec)))
            while any(
                task is not None and not task.done()
                for task in (
                    MUSE_BATCH_TASKS.get(task_key),
                    MUSE_BATCH_RETRY_TASKS.get(task_key),
                )
            ):
                await asyncio.sleep(0.25)
            if not GATEWAY_DRAINING:
                _schedule_muse_batch(batch_id)
        finally:
            if MUSE_BATCH_CANCEL_WAKE_TASKS.get(task_key) is current_task:
                MUSE_BATCH_CANCEL_WAKE_TASKS.pop(task_key, None)

    wake_task = asyncio.create_task(delayed_wake())
    MUSE_BATCH_CANCEL_WAKE_TASKS[task_key] = wake_task
    return wake_task


def _personal_api_client(authorization: str | None, service_name: str) -> dict:
    """Require a real user API key for public media endpoints."""
    client = _auth(authorization)
    if not client.get("api_key_hash") or client.get("api_key_name") == "Anonymous":
        raise HTTPException(401, f"{service_name} API requires a personal API key")
    return client


def _muse_api_client(authorization: str | None) -> dict:
    return _personal_api_client(authorization, "Muse")


def _flow_api_client(authorization: str | None) -> dict:
    client = _personal_api_client(authorization, "Flow")
    if not client.get("owner_id"):
        raise HTTPException(403, "Flow API cần API key cá nhân gắn với tài khoản MaiVideo.")
    return client


def _ensure_muse_job_intake_open():
    if GATEWAY_DRAINING:
        raise HTTPException(503, "Gateway đang hoàn tất hàng đợi; không nhận job mới.")
    if config.MUSE_JOB_INTAKE_PAUSED:
        raise HTTPException(503, "Gateway đang tạm ngưng nhận job Muse mới.")


def _ensure_gateway_job_intake_open():
    if GATEWAY_DRAINING:
        raise HTTPException(503, "Gateway đang hoàn tất hàng đợi; không nhận job mới.")


async def _cache_muse_task_references(row: dict):
    """Snapshot signed Muse reference URLs before the task enters the queue."""
    task_id = str(row.get("id") or "").strip()
    references = tuple(str(value) for value in (row.get("reference_images") or []))
    names = tuple(str(value) for value in (row.get("reference_image_names") or []))
    if not task_id or not references:
        return
    manifest = (references, names)
    cached = _load_task_reference_cache(task_id, manifest)
    cached_paths = list(cached.get("paths") or []) if cached else []
    if (
        cached
        and cached.get("root")
        and Path(cached["root"]).is_dir()
        and len(cached_paths) == len(references)
        and all(Path(path).is_file() for path in cached_paths)
    ):
        return
    if cached:
        _clear_task_reference_cache(task_id)
    root, paths = await download_reference_images(
        list(references), task_id, list(names)
    )
    if len(paths) != len(references):
        if root:
            shutil.rmtree(root, ignore_errors=True)
        raise MuseGenerationError(
            "Gateway chưa tải đủ ảnh tham chiếu trước khi xếp hàng Muse."
        )
    try:
        snapshot = _persist_task_reference_cache(task_id, manifest, root, paths)
    except Exception:
        if root:
            shutil.rmtree(root, ignore_errors=True)
        raise
    TASK_REFERENCE_IMAGE_CACHE[task_id] = snapshot


def _muse_api_job_response(
    row: dict,
    *,
    include_owner_id: bool = False,
    include_billing: bool = False,
    compact: bool = False,
) -> dict:
    """Public task representation; omit owner and API key metadata."""
    if compact:
        prompt_value, prompt_truncated = _compact_prompt_preview(row["prompt"])
    else:
        prompt_value, prompt_truncated = row["prompt"], False
    result = {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "status": row["status"],
        "media_type": row["media_type"],
        "prompt": prompt_value,
        "prompt_truncated": prompt_truncated,
        "account_email": row["account_email"],
        "duration": row.get("duration"),
        "ratio": row.get("ratio") or "9:16",
        "reference_image_mode": row.get("reference_image_mode") or "none",
        "reference_count": len(row.get("reference_images") or []),
        "conversation_url": row.get("conversation_url"),
        "result_url": row.get("result_url"),
        "error": row.get("error"),
        "failure_code": row.get("failure_code"),
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }
    if row.get("reused_from_task_id"):
        result["reused_from_task_id"] = row["reused_from_task_id"]
    if include_owner_id:
        result["owner_id"] = row.get("owner_id") or None
    return result


def _muse_api_batch_response(batch_id: str, rows: list[dict]) -> dict:
    jobs = [_muse_api_job_response(row) for row in rows]
    counts = {
        status: sum(1 for job in jobs if job["status"] == status)
        for status in ("queued", "submitting", "processing", "completed", "failed", "cancelled")
    }
    active_statuses = ("processing", "submitting", "queued")
    status = next((value for value in active_statuses if counts[value]), "completed")
    if not any(counts[value] for value in active_statuses) and counts["failed"]:
        status = "completed_with_errors" if counts["completed"] else "failed"
    elif (
        not any(counts[value] for value in active_statuses)
        and counts["cancelled"]
        and not counts["completed"]
        and not counts["failed"]
    ):
        status = "cancelled"
    return {
        "batch_id": batch_id,
        "status": status,
        "summary": {
            "total": len(jobs),
            "accepted": len(jobs),
            "queued": counts["queued"],
            "submitting": counts["submitting"],
            "processing": counts["processing"],
            "completed": counts["completed"],
            "failed": counts["failed"],
            "cancelled": counts["cancelled"],
        },
        "jobs": jobs,
    }


async def _normalize_muse_batch_options(
    media_type: str,
    duration: int | None,
    ratio: str,
    reference_images: list[str],
    reference_image_names: list[str],
    reference_image_mode: str,
    character_color_description: str,
    *,
    allow_sketch: bool,
) -> dict:
    if ratio not in MUSE_ALLOWED_RATIOS:
        raise HTTPException(422, "Tỷ lệ khung hình phải là 9:16, 16:9, 1:1, 4:3 hoặc 3:4")
    requested_duration = int(duration or 10) if media_type == "video" else None
    if media_type == "video" and requested_duration not in MUSE_ALLOWED_DURATIONS:
        raise HTTPException(422, "Thời lượng video Muse chỉ hỗ trợ từ 5s đến 30s")
    if len(reference_images) > 30:
        raise HTTPException(422, "Mỗi tác vụ tối đa 30 ảnh tham chiếu")
    mode = reference_image_mode if media_type == "video" else "none"
    if mode == "sketch" and not allow_sketch:
        raise HTTPException(
            422,
            "Chế độ ảnh chì cần gửi qua Studio để xử lý ảnh tham chiếu trước khi tạo Muse",
        )
    if not reference_images:
        mode = "none"
    try:
        normalized_references = await validate_reference_urls(reference_images)
    except (ReferenceImageSizeError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    supplied_names = [str(name or "").strip()[:180] for name in reference_image_names]
    names = []
    for index, url in enumerate(normalized_references):
        name = supplied_names[index] if index < len(supplied_names) else ""
        names.append(name or (Path(urlparse(url).path).name or f"reference-{index + 1}"))
    return {
        "duration": requested_duration,
        "ratio": ratio,
        "reference_images": normalized_references,
        "reference_image_names": names,
        "reference_image_mode": mode,
        "character_color_description": str(character_color_description or "").strip()[:800]
        if mode == "sketch"
        else "",
    }


async def _create_muse_api_batch(
    media_type: str,
    prompts: list[str],
    account_email: str | None,
    client: dict,
    *,
    duration: int | None = None,
    ratio: str = "9:16",
    reference_images: list[str] | None = None,
    reference_image_names: list[str] | None = None,
    reference_image_mode: str = "none",
    character_color_description: str = "",
    billing_reservation_id: str = "",
    billing_job_id: str = "",
    billing_quantity: int = 0,
    billing_chargeable: bool = True,
) -> dict:
    _ensure_muse_job_intake_open()
    input_prompts = [str(prompt or "").strip() for prompt in prompts]
    if not input_prompts or any(not prompt for prompt in input_prompts):
        raise HTTPException(422, "prompts must not contain blank items")
    if any(len(prompt) > config.MAX_PROMPT_CHARS for prompt in input_prompts):
        raise HTTPException(422, f"Each prompt may contain at most {config.MAX_PROMPT_CHARS} characters")
    cleaned_prompts = [
        rewrite_sensitive_prompt(prompt).text.strip()
        for prompt in input_prompts
    ]
    if any(not prompt for prompt in cleaned_prompts):
        raise HTTPException(422, "Prompt không còn nội dung sau khi chuẩn hoá")
    if any(len(prompt) > config.MAX_PROMPT_CHARS for prompt in cleaned_prompts):
        raise HTTPException(422, f"Each prompt may contain at most {config.MAX_PROMPT_CHARS} characters")

    options = await _normalize_muse_batch_options(
        media_type,
        duration,
        ratio,
        reference_images or [],
        reference_image_names or [],
        reference_image_mode,
        character_color_description,
        allow_sketch=False,
    )

    batch_id = "musebatch_" + uuid.uuid4().hex[:16]
    task_rows = [
        {
            "id": "muse_" + uuid.uuid4().hex,
            "batch_id": batch_id,
            "media_type": media_type,
            "prompt": prompt,
            "owner_id": client.get("owner_id"),
            "api_key_hash": client["api_key_hash"],
            "api_key_name": client.get("api_key_name"),
            "client_concurrency_limit": client.get("concurrency_limit", 0),
            "assignment_mode": "pinned" if account_email else "auto",
            "billing_reservation_id": billing_reservation_id,
            "billing_job_id": billing_job_id,
            "billing_quantity": billing_quantity,
            "billing_chargeable": billing_chargeable,
            **options,
        }
        for prompt in cleaned_prompts
    ]
    cached_reference_ids = []
    try:
        # Snapshot signed references while they are fresh. A Muse task can
        # wait behind a long single-profile queue before its browser work
        # starts, so downloading only in the worker can yield HTTP 403.
        for row in task_rows:
            if row.get("reference_images"):
                await _cache_muse_task_references(row)
                cached_reference_ids.append(row["id"])
        async with MUSE_BATCH_SELECTION_LOCK:
            profile_assignments = await asyncio.to_thread(
                _select_muse_profiles,
                len(cleaned_prompts),
                account_email,
                media_type,
                options.get("duration"),
            )
            for row, (account_name, resolved_email) in zip(task_rows, profile_assignments):
                row["account"] = account_name
                row["account_email"] = resolved_email
            _ensure_muse_job_intake_open()
            await asyncio.to_thread(
                muse_batch_store.create_many,
                task_rows,
                max_pending=config.MAX_PENDING_TASKS,
                daily_limit=client.get("daily_limit", 0),
                api_key_hash=client["api_key_hash"],
                owner_id=client.get("owner_id"),
            )
            _schedule_muse_batch(batch_id)
    except MuseTaskQuotaExceeded as exc:
        for task_id in cached_reference_ids:
            _clear_task_reference_cache(task_id)
        raise HTTPException(429, str(exc)) from exc
    except MusePendingTaskLimitExceeded as exc:
        for task_id in cached_reference_ids:
            _clear_task_reference_cache(task_id)
        raise HTTPException(429, str(exc)) from exc
    except HTTPException:
        for task_id in cached_reference_ids:
            _clear_task_reference_cache(task_id)
        raise
    except Exception as exc:
        for task_id in cached_reference_ids:
            _clear_task_reference_cache(task_id)
        raise HTTPException(
            422,
            f"Không tải được ảnh tham chiếu trước khi xếp hàng Muse: {str(exc)[:240]}",
        ) from exc
    rows = await asyncio.to_thread(muse_batch_store.batch, batch_id)
    return _muse_api_batch_response(batch_id, rows)


@app.post(
    "/v1/muse/images/generations",
    status_code=202,
    tags=["Muse"],
    summary="Tạo một ảnh Muse",
    description="Nhận một prompt và xếp đúng một job tạo ảnh Muse. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo.",
)
async def create_muse_image(
    req: MuseApiGenerationRequest,
    authorization: str | None = Header(default=None),
):
    _ensure_muse_job_intake_open()
    client = _muse_api_client(authorization)
    result = await _create_muse_api_batch(
        "image", [req.prompt], req.account_email, client, ratio=req.ratio,
        reference_images=req.reference_images, reference_image_names=req.reference_image_names,
    )
    return {**result["jobs"][0], "status": "queued"}


@app.post(
    "/v1/muse/videos/generations",
    status_code=202,
    tags=["Muse"],
    summary="Tạo một video Muse",
    description="Nhận một prompt và xếp đúng một job tạo video Muse. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo. Có thể truyền thời lượng, tỷ lệ và tối đa 30 ảnh tham chiếu (URL công khai hoặc Base64).",
)
async def create_muse_video(
    req: MuseApiGenerationRequest,
    authorization: str | None = Header(default=None),
):
    _ensure_muse_job_intake_open()
    client = _muse_api_client(authorization)
    result = await _create_muse_api_batch(
        "video", [req.prompt], req.account_email, client,
        duration=req.duration, ratio=req.ratio,
        reference_images=req.reference_images,
        reference_image_names=req.reference_image_names,
        reference_image_mode=req.reference_image_mode,
        character_color_description=req.character_color_description,
    )
    return {**result["jobs"][0], "status": "queued"}


@app.post(
    "/v1/muse/images/batches",
    status_code=202,
    tags=["Muse"],
    summary="Tạo nhiều ảnh Muse",
    description="Nhận từ 1 đến 100 prompt; mỗi prompt tạo một job ảnh Muse. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo.",
)
async def create_muse_image_batch(
    req: MuseApiBatchRequest,
    authorization: str | None = Header(default=None),
):
    _ensure_muse_job_intake_open()
    client = _muse_api_client(authorization)
    return await _create_muse_api_batch(
        "image", req.prompts, req.account_email, client, ratio=req.ratio,
        reference_images=req.reference_images, reference_image_names=req.reference_image_names,
    )


@app.post(
    "/v1/muse/videos/batches",
    status_code=202,
    tags=["Muse"],
    summary="Tạo nhiều video Muse",
    description="Nhận từ 1 đến 100 prompt; mỗi prompt tạo một job video Muse. Chỉ cần API key cá nhân (Authorization: Bearer); không cần X-MaiVideo-Auth-Token và không trừ credit MaiVideo. Thời lượng, tỷ lệ và ảnh tham chiếu được dùng chung cho cả batch.",
)
async def create_muse_video_batch(
    req: MuseApiBatchRequest,
    authorization: str | None = Header(default=None),
):
    _ensure_muse_job_intake_open()
    client = _muse_api_client(authorization)
    return await _create_muse_api_batch(
        "video", req.prompts, req.account_email, client,
        duration=req.duration, ratio=req.ratio,
        reference_images=req.reference_images,
        reference_image_names=req.reference_image_names,
        reference_image_mode=req.reference_image_mode,
        character_color_description=req.character_color_description,
    )


async def _settle_public_muse_image_billing(rows: list[dict], token: str | None) -> list[dict]:
    if not rows or str(rows[0].get("media_type") or "") != "image":
        return rows
    billing = rows[0]
    if not billing.get("billing_reservation_id") or str(billing.get("billing_status") or "") != "reserved":
        return rows
    if any(str(row.get("billing_job_id") or "") != str(billing.get("billing_job_id") or "") for row in rows):
        return rows
    visible_ids = {row["id"] for row in rows}
    billing_rows = await asyncio.to_thread(
        muse_batch_store.billing_group, str(billing.get("billing_job_id") or "")
    )
    if not billing_rows:
        return rows
    if any(str(row.get("status") or "") not in {"completed", "failed", "cancelled"} for row in billing_rows):
        return rows
    successful_units = sum(
        1 for row in billing_rows
        if row.get("status") == "completed" and str(row.get("result_url") or "").strip()
    )
    outcome = "succeeded" if successful_units else "failed"
    try:
        await settle_image_credit(
            token=(token or "").strip(),
            reservation_id=billing.get("billing_reservation_id"),
            billing_job_id=billing.get("billing_job_id"),
            quantity=billing.get("billing_quantity"),
            successful_units=successful_units,
            base_url=config.MAIVIDEO_LOCAL_URL,
            outcome=outcome,
            reason=next((row.get("error") for row in billing_rows if row.get("error")), "Không có ảnh nào được tạo thành công."),
        )
    except HTTPException:
        return rows
    settlement_status = "committed" if outcome == "succeeded" else "released"
    await asyncio.to_thread(
        muse_batch_store.set_billing_status_by_job,
        str(billing.get("billing_job_id") or ""),
        settlement_status,
    )
    updated = await asyncio.to_thread(muse_batch_store.billing_group, str(billing.get("billing_job_id") or ""))
    return [row for row in updated if row["id"] in visible_ids]


async def _settle_public_muse_video_billing(rows: list[dict], token: str | None) -> list[dict]:
    if not rows or str(rows[0].get("media_type") or "") != "video":
        return rows
    billing = rows[0]
    billing_job_id = str(billing.get("billing_job_id") or "")
    if not billing.get("billing_reservation_id") or str(billing.get("billing_status") or "") != "reserved":
        return rows
    if not billing_job_id or any(str(row.get("billing_job_id") or "") != billing_job_id for row in rows):
        return rows
    visible_ids = {row["id"] for row in rows}
    billing_rows = await asyncio.to_thread(
        muse_batch_store.billing_group, str(billing.get("billing_job_id") or "")
    )
    if not billing_rows:
        return rows
    if any(str(row.get("status") or "") not in {"completed", "failed", "cancelled"} for row in billing_rows):
        return rows
    successful_units = sum(
        1 for row in billing_rows
        if row.get("status") == "completed" and str(row.get("result_url") or "").strip()
    )
    outcome = "succeeded" if successful_units else "failed"
    try:
        await settle_seedance_video_credit(
            token=(token or "").strip(),
            reservation_id=billing.get("billing_reservation_id"),
            billing_job_id=billing_job_id,
            quantity=billing.get("billing_quantity"),
            successful_units=successful_units,
            base_url=config.MAIVIDEO_LOCAL_URL,
            outcome=outcome,
            reason=next((row.get("error") for row in billing_rows if row.get("error")), "Không có video nào có file kết quả."),
        )
    except HTTPException:
        return rows
    settlement_status = "committed" if outcome == "succeeded" else "released"
    await asyncio.to_thread(muse_batch_store.set_billing_status_by_job, billing_job_id, settlement_status)
    updated = await asyncio.to_thread(muse_batch_store.billing_group, billing_job_id)
    return [row for row in updated if row["id"] in visible_ids]


@app.get(
    "/v1/muse/jobs/{task_id}",
    tags=["Muse"],
    summary="Theo dõi một job Muse",
    description="Poll trạng thái job ảnh hoặc video Muse. Chỉ cần API key cá nhân (Authorization: Bearer).",
)
async def get_muse_job(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_maivideo_auth_token: str | None = Header(default=None, alias="X-MaiVideo-Auth-Token", include_in_schema=False),
):
    client = _muse_api_client(authorization)
    row = await asyncio.to_thread(
        muse_batch_store.get_for_client,
        task_id,
        client["api_key_hash"],
        owner_id=client.get("owner_id"),
    )
    if not row:
        raise HTTPException(404, "Muse task not found")
    return _muse_api_job_response(row)


@app.get(
    "/v1/muse/batches/{batch_id}",
    tags=["Muse"],
    summary="Theo dõi một batch Muse",
    description="Poll trạng thái toàn bộ batch ảnh hoặc video Muse. Chỉ cần API key cá nhân (Authorization: Bearer).",
)
async def get_muse_batch(
    batch_id: str,
    authorization: str | None = Header(default=None),
    x_maivideo_auth_token: str | None = Header(default=None, alias="X-MaiVideo-Auth-Token", include_in_schema=False),
):
    client = _muse_api_client(authorization)
    rows = await asyncio.to_thread(
        muse_batch_store.batch_for_client,
        batch_id,
        client["api_key_hash"],
        owner_id=client.get("owner_id"),
    )
    if not rows:
        raise HTTPException(404, "Muse batch not found")
    return _muse_api_batch_response(batch_id, rows)


async def _create_admin_muse_batch(
    body: MuseBatchRequest,
    owner_id: str | None,
    *,
    reference_cache_source_task_id: str | None = None,
):
    _ensure_muse_job_intake_open()
    prompts = [str(prompt or "").strip() for prompt in body.prompts]
    if any(not prompt for prompt in prompts):
        raise HTTPException(422, "prompts không được chứa dòng trống")
    if any(len(prompt) > config.MAX_PROMPT_CHARS for prompt in prompts):
        raise HTTPException(422, f"Mỗi prompt tối đa {config.MAX_PROMPT_CHARS} ký tự")

    options = await _normalize_muse_batch_options(
        body.media_type,
        body.duration,
        body.ratio,
        body.reference_images,
        body.reference_image_names,
        body.reference_image_mode,
        body.character_color_description,
        allow_sketch=True,
    )

    batch_id = "musebatch_" + uuid.uuid4().hex[:16]
    task_rows = [
        {
            "id": "muse_" + uuid.uuid4().hex,
            "batch_id": batch_id,
            "media_type": body.media_type,
            "prompt": prompt,
            "owner_id": owner_id,
            "assignment_mode": "pinned" if body.account_email else "auto",
            "billing_reservation_id": "",
            "billing_job_id": "",
            "billing_quantity": 0,
            "billing_chargeable": False,
            **options,
        }
        for prompt in prompts
    ]
    cached_reference_ids = []
    try:
        if reference_cache_source_task_id:
            for row in task_rows:
                references = tuple(row.get("reference_images") or [])
                if not references:
                    continue
                manifest = (
                    references,
                    tuple(row.get("reference_image_names") or []),
                )
                cached = _clone_task_reference_cache(
                    reference_cache_source_task_id,
                    row["id"],
                    manifest,
                )
                if not cached:
                    # The parent cache may be missing on tasks created by
                    # an older Gateway version. Refresh its signed URLs
                    # before queueing, then give the retry its own copy.
                    await _cache_muse_task_references(row)
                cached_reference_ids.append(row["id"])
        async with MUSE_BATCH_SELECTION_LOCK:
            profile_assignments = await asyncio.to_thread(
                _select_muse_profiles,
                len(prompts),
                body.account_email,
                body.media_type,
                options.get("duration"),
            )
            for row, (account_name, resolved_email) in zip(task_rows, profile_assignments):
                row["account"] = account_name
                row["account_email"] = resolved_email
            _ensure_muse_job_intake_open()
            await asyncio.to_thread(
                muse_batch_store.create_many, task_rows, owner_id=owner_id
            )
            _schedule_muse_batch(batch_id)
    except Exception:
        for cached_task_id in cached_reference_ids:
            _clear_task_reference_cache(cached_task_id)
        for row in task_rows:
            if row.get("id") not in cached_reference_ids and reference_cache_source_task_id:
                _clear_task_reference_cache(row["id"])
        raise
    rows = await asyncio.to_thread(muse_batch_store.batch, batch_id)
    return {
        "batch_id": batch_id,
        "summary": {"total": len(task_rows), "accepted": len(task_rows), "failed": 0},
        "jobs": [_muse_api_job_response(row) for row in rows],
        "media_type": body.media_type,
    }


@app.post("/api/admin/muse/batches", status_code=202)
async def admin_muse_create_batch(
    body: MuseBatchRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _ensure_muse_job_intake_open()
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    normalized_owner_email = _normalize_owner_email(x_dola_owner_email)
    if owner_id and normalized_owner_email:
        store.set_owner_email(owner_id, normalized_owner_email)
    return await _create_admin_muse_batch(body, owner_id)


@app.post("/api/admin/muse/generations", status_code=202)
async def admin_muse_create_generation(
    body: MuseGenerationRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
    x_muse_reference_cache_source: str | None = Header(
        default=None,
        alias="X-Muse-Reference-Cache-Source",
        include_in_schema=False,
    ),
):
    """Create exactly one Muse task for the single-prompt Studio screens."""
    _ensure_muse_job_intake_open()
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    normalized_owner_email = _normalize_owner_email(x_dola_owner_email)
    if owner_id and normalized_owner_email:
        store.set_owner_email(owner_id, normalized_owner_email)
    result = await _create_admin_muse_batch(
        MuseBatchRequest(
            media_type=body.media_type,
            prompts=[body.prompt],
            account_email=body.account_email,
            duration=body.duration,
            ratio=body.ratio,
            reference_images=body.reference_images,
            reference_image_names=body.reference_image_names,
            reference_image_mode=body.reference_image_mode,
            character_color_description=body.character_color_description,
            billing_reservation_id=None,
            billing_job_id=None,
            billing_quantity=0,
            billing_chargeable=False,
        ),
        owner_id,
        reference_cache_source_task_id=x_muse_reference_cache_source,
    )
    return result["jobs"][0]


@app.post("/api/admin/muse/jobs/{task_id}/retry", status_code=202)
async def admin_muse_retry_job(
    task_id: str,
    body: MuseRetryBillingRequest | None = None,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Create a fresh Muse task from a saved failed, stopped, or completed task."""
    _ensure_muse_job_intake_open()
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    rows = muse_batch_store.tasks_by_ids([task_id])
    if not rows:
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
    row = rows[0]
    if owner_id and str(row.get("owner_id") or "") != owner_id:
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
    if row.get("status") == "failed" and row.get("failure_code") == "MUSE_VIDEO_REFUSED":
        raise HTTPException(409, "Muse đã từ chối video. Hãy chọn ‘Tạo tương tự’ và chỉnh nội dung trước khi gửi lại.")
    switcher_error = str(row.get("error") or "")
    is_unsent_chat_switcher_failure = (
        row.get("status") == "failed"
        and (
            row.get("failure_code") == "MUSE_CHAT_MENU_UNAVAILABLE"
            or switcher_error.startswith(MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE)
            or switcher_error.casefold().startswith(
                "không tìm thấy menu chat của muse (hatch-chat-switcher-trigger)"
            )
        )
        and not row.get("submitted_prompt")
        and not row.get("conversation_url")
    )
    if is_unsent_chat_switcher_failure:
        if _muse_profile_retry_count(row) >= 1:
            raise HTTPException(409, "Tác vụ này đã dùng hết một lần thử mở trang thread mới của Muse.")
        if not muse_batch_store.requeue_chat_switcher_failure(
            task_id,
            str(row.get("account") or ""),
        ):
            raise HTTPException(409, "Tác vụ đã thay đổi trạng thái hoặc không còn an toàn để gửi lại.")
        _schedule_muse_batch(str(row.get("batch_id") or ""))
        retried = muse_batch_store.get(task_id)
        return {
            **_muse_api_job_response(retried),
            "retry_profile_email": str(row.get("account_email") or row.get("account") or ""),
            "message": (
                "Đã xếp lại task trên profile ban đầu để mở trực tiếp trang thread mới; "
                "nếu thất bại, Gateway sẽ chuyển task sang một profile Muse khác."
            ),
        }
    if row.get("status") not in {"failed", "cancelled", "completed"}:
        raise HTTPException(409, "Chỉ có thể tạo lại tác vụ Muse đã dừng, hoàn tất hoặc bị lỗi.")
    if row.get("media_type") == "video" and int(row.get("duration") or 10) not in MUSE_ALLOWED_DURATIONS:
        raise HTTPException(
            422,
            "Cấu hình thời lượng của job cũ không còn được hỗ trợ. Hãy dùng ‘Tạo tương tự’ "
            "để chọn thời lượng từ 5s đến 30s.",
        )
    retry_prompt = row["prompt"]
    if row.get("failure_code") == "MUSE_VIDEO_SAFETY_BLOCKED":
        rewritten = rewrite_sensitive_prompt(str(retry_prompt or ""))
        if rewritten.changed:
            retry_prompt = rewritten.text
    request = MuseGenerationRequest(
        media_type=row["media_type"],
        prompt=retry_prompt,
        account_email=None,
        duration=row.get("duration"),
        ratio=row.get("ratio") or "9:16",
        reference_images=row.get("reference_images") or [],
        reference_image_names=row.get("reference_image_names") or [],
        reference_image_mode=row.get("reference_image_mode") or "none",
        character_color_description=row.get("character_color_description") or "",
    )
    result = await _create_admin_muse_batch(
        MuseBatchRequest(
            media_type=request.media_type,
            prompts=[request.prompt],
            account_email=request.account_email,
            duration=request.duration,
            ratio=request.ratio,
            reference_images=request.reference_images,
            reference_image_names=request.reference_image_names,
            reference_image_mode=request.reference_image_mode,
            character_color_description=request.character_color_description,
            billing_reservation_id=None,
            billing_job_id=None,
            billing_quantity=0,
            billing_chargeable=False,
        ),
        owner_id or row.get("owner_id"),
        reference_cache_source_task_id=task_id,
    )
    return result["jobs"][0]


@app.post("/api/admin/muse/jobs/{task_id}/resume-download", status_code=202)
async def admin_muse_resume_download(task_id: str, x_admin_key: str | None = Header(default=None)):
    """Retrieve an existing video without creating a generation or changing profiles."""
    _admin_auth(x_admin_key)
    _ensure_muse_job_intake_open()
    batch_id = muse_batch_store.resume_video_download(task_id)
    if not batch_id:
        raise HTTPException(409, "Tác vụ không có video Muse đủ điều kiện tải lại hoặc profile đang bận.")
    _schedule_muse_batch(batch_id)
    return {"id": task_id, "status": "processing"}


@app.post("/api/admin/muse/jobs/repoll-image-downloads", status_code=202)
async def admin_muse_repoll_image_downloads(
    x_admin_key: str | None = Header(default=None),
):
    """Poll-only recovery for image artifacts saved as failed on filename mismatch."""
    _ensure_muse_job_intake_open()
    _admin_auth(x_admin_key)
    rows = muse_batch_store.repoll_failed_image_downloads()
    batch_ids = list(dict.fromkeys(str(row.get("batch_id") or "") for row in rows))
    for batch_id in batch_ids:
        if batch_id:
            _schedule_muse_batch(batch_id)
    return {
        "count": len(rows),
        "task_ids": [str(row.get("id") or "") for row in rows],
        "message": "Đã xếp poll lại artifact ảnh Muse trong hội thoại cũ; không gửi lại prompt.",
    }


@app.post("/api/admin/muse/jobs/{task_id}/retry-refusal", status_code=202)
async def admin_muse_retry_prompt_refusal(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
):
    """Reject profile rotation for content refusals; require a revised prompt."""
    _admin_auth(x_admin_key)
    row = muse_batch_store.get(task_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
    raise HTTPException(
        409,
        "Muse đã từ chối nội dung; không thể đổi profile để gửi lại cùng prompt. "
        "Hãy chỉnh prompt theo phương án an toàn hơn rồi tạo một job mới.",
    )


@app.get("/api/admin/muse/jobs/{task_id}/details")
async def admin_muse_job_details(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
):
    """Return saved composition settings for the Studio's similar action."""
    _admin_auth(x_admin_key)
    rows = muse_batch_store.tasks_by_ids([task_id])
    if not rows:
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
    row = rows[0]
    return {
        "id": row["id"],
        "owner_id": row.get("owner_id") or "",
        "media_type": row["media_type"],
        "prompt": row["prompt"],
        "duration": row.get("duration"),
        "ratio": row.get("ratio") or "9:16",
        "reference_images": row.get("reference_images") or [],
        "reference_image_names": row.get("reference_image_names") or [],
        "reference_image_mode": row.get("reference_image_mode") or "none",
        "character_color_description": row.get("character_color_description") or "",
    }


@app.get("/api/admin/muse/jobs")
async def admin_muse_jobs(
    limit: int = 100,
    offset: int = 0,
    batch_id: str | None = None,
    owner_id: str | None = None,
    media_type: str | None = None,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    include_owners: bool = False,
    compact: bool = False,
    x_admin_key: str | None = Header(default=None),
):
    _admin_auth(x_admin_key)
    if media_type and media_type not in {"image", "video"}:
        raise HTTPException(422, "media_type phải là image hoặc video")
    created_after, created_before = _parse_vn_date_bounds(date_from, date_to)
    normalized_search = str(search or "").strip()[:200].lower()
    selected_owner_id = None
    if owner_id:
        selected_owner_id = "unassigned" if owner_id.strip().lower() == "unassigned" else _normalize_owner_id(owner_id, required=True)
    page_limit = min(max(int(limit or 100), 1), 500)
    page_offset = max(int(offset or 0), 0)
    def load_jobs():
        if batch_id:
            jobs = muse_batch_store.batch(batch_id)
            if media_type:
                jobs = [row for row in jobs if row.get("media_type") == media_type]
            if selected_owner_id == "unassigned":
                jobs = [row for row in jobs if not row.get("owner_id")]
            elif selected_owner_id:
                jobs = [row for row in jobs if row.get("owner_id") == selected_owner_id]
            if created_after is not None:
                jobs = [row for row in jobs if float(row.get("created_at") or 0) >= created_after]
            if created_before is not None:
                jobs = [row for row in jobs if float(row.get("created_at") or 0) < created_before]
            if normalized_search:
                jobs = [
                    row for row in jobs
                    if normalized_search in str(row.get("id") or "").lower()
                    or normalized_search in str(row.get("prompt") or "").lower()
                    or normalized_search in str(row.get("account_email") or "").lower()
                    or normalized_search in str(row.get("account") or "").lower()
                ]
            total = len(jobs)
            status_counts = {
                "total": total,
                "queued": sum(1 for row in jobs if row.get("status") == "queued"),
                "submitting": sum(1 for row in jobs if row.get("status") == "submitting"),
                "processing": sum(1 for row in jobs if row.get("status") == "processing"),
                "completed": sum(1 for row in jobs if row.get("status") == "completed"),
                "failed": sum(1 for row in jobs if row.get("status") == "failed"),
                "cancelled": sum(1 for row in jobs if row.get("status") == "cancelled"),
            }
            status_counts["active"] = (
                status_counts["queued"] + status_counts["submitting"] + status_counts["processing"]
            )
            norm_status = str(status or "").strip().lower()
            if norm_status in {"processing", "active"}:
                jobs = [row for row in jobs if row.get("status") in {"queued", "submitting", "processing", "downloading"}]
                total = len(jobs)
            elif norm_status in {"completed", "failed", "cancelled", "queued", "submitting"}:
                jobs = [row for row in jobs if row.get("status") == norm_status]
                total = len(jobs)
            has_more = False
        else:
            jobs = muse_batch_store.recent(
                page_limit,
                owner_id=selected_owner_id,
                media_type=media_type,
                offset=page_offset,
                status=status,
                created_after=created_after,
                created_before=created_before,
                search=normalized_search or None,
                compact=compact,
            )
            total = muse_batch_store.count(
                owner_id=selected_owner_id,
                media_type=media_type,
                status=status,
                created_after=created_after,
                created_before=created_before,
                search=normalized_search or None,
            )
            status_counts = muse_batch_store.status_counts(
                owner_id=selected_owner_id,
                media_type=media_type,
                created_after=created_after,
                created_before=created_before,
                search=normalized_search or None,
            )
            has_more = page_offset + len(jobs) < total
        payload = {
            "jobs": [
                _muse_api_job_response(
                    row,
                    include_owner_id=True,
                    include_billing=True,
                    compact=compact,
                )
                for row in jobs
            ],
            "total": total,
            "limit": page_limit,
            "offset": page_offset,
            "has_more": has_more,
            "status_counts": status_counts,
        }
        if include_owners:
            payload["owners"] = muse_batch_store.owner_summaries(media_type=media_type)
            payload["owner_emails"] = _cached_owner_email_map()
        return payload

    # This endpoint is refreshed repeatedly by the queue UI. Keep SQLite reads
    # and row decoding off uvloop so a busy task database cannot stall every
    # request on the Gateway port.
    return await asyncio.to_thread(load_jobs)


@app.get("/api/admin/muse/jobs/billing-pending")
async def admin_muse_image_billing_pending(
    owner_id: str | None = None,
    limit: int = 40,
    media_type: str = "image",
    x_admin_key: str | None = Header(default=None),
):
    _admin_auth(x_admin_key)
    if media_type not in {"image", "video"}:
        raise HTTPException(422, "media_type phải là image hoặc video")
    selected_owner_id = (
        "unassigned" if owner_id and owner_id.strip().lower() == "unassigned"
        else _normalize_owner_id(owner_id, required=True) if owner_id
        else None
    )
    groups = await asyncio.to_thread(
        muse_batch_store.pending_billing_groups,
        owner_id=selected_owner_id,
        media_type=media_type,
        limit=limit,
    )
    return {
        "groups": [[_muse_api_job_response(row, include_owner_id=True, include_billing=True) for row in group]
                   for group in groups],
        "total": len(groups),
    }


@app.post("/api/admin/muse/jobs/credit-settlement")
async def admin_muse_image_credit_settlement(
    body: MuseCreditSettlementRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    rows = await asyncio.to_thread(muse_batch_store.billing_group, body.billing_job_id)
    rows = [row for row in rows if row.get("media_type") == body.media_type]
    if owner_id:
        rows = [row for row in rows if str(row.get("owner_id") or "") == owner_id]
    if not rows or any(not row.get("billing_reservation_id") for row in rows):
        raise HTTPException(404, "Không tìm thấy nhóm job Muse cần quyết toán")
    statuses = {str(row.get("billing_status") or "") for row in rows}
    if statuses == {"committed"} or statuses == {"released"}:
        return {"ok": True, "status": next(iter(statuses))}
    if statuses != {"reserved"}:
        raise HTTPException(409, "Nhóm job Muse có trạng thái billing không đồng nhất")
    terminal = {"completed", "failed", "cancelled"}
    if any(str(row.get("status") or "") not in terminal for row in rows):
        raise HTTPException(409, "Batch Muse vẫn còn job đang chạy")
    success_units = sum(
        1 for row in rows
        if row.get("status") == "completed" and str(row.get("result_url") or "").strip()
    )
    expected = "committed" if success_units else "released"
    if body.status != expected:
        raise HTTPException(409, "Trạng thái credit không khớp với số file media được tạo thành công")
    updated = await asyncio.to_thread(
        muse_batch_store.set_billing_status_by_job,
        body.billing_job_id,
        body.status,
    )
    return {"ok": True, "status": updated[0].get("billing_status") if updated else ""}


@app.post("/api/admin/muse/jobs/{task_id}/open-chat")
async def admin_muse_open_job_chat(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Open a job's saved Muse thread inside the exact profile that created it."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")

    row = muse_batch_store.get(task_id)
    if not row or (owner_id and str(row.get("owner_id") or "") != owner_id):
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")
    conversation_url = str(row.get("conversation_url") or "").strip()
    if not _is_muse_thread_url(conversation_url):
        raise HTTPException(409, "Job chưa lưu URL hội thoại Muse hợp lệ.")

    account_name = str(row.get("account") or "").strip()
    account_email = str(row.get("account_email") or "").strip()
    profile = next(
        (item for item in pool.list_accounts() if str(item.get("name") or "") == account_name),
        None,
    )
    if not account_name or profile is None:
        raise HTTPException(404, "Profile đã tạo job này không còn trong Gateway.")
    profile_emails = [
        str(profile.get(key) or "").strip()
        for key in ("google_email", "email")
        if str(profile.get(key) or "").strip()
    ]
    if account_email and profile_emails and not any(
        google_emails_match(account_email, candidate) for candidate in profile_emails
    ):
        raise HTTPException(409, "Email profile hiện tại không khớp profile đã tạo job này.")

    try:
        return await _muse_open_profile_page(
            account_name,
            account_email or str(profile.get("google_email") or profile.get("email") or account_name),
            "muse",
            thread_url=conversation_url,
            thread_key=task_id,
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, f"Không mở được hội thoại Muse đúng profile: {str(exc)[:240]}") from exc


@app.post("/api/admin/muse/jobs/{task_id}/cancel")
async def admin_muse_cancel_job(
    task_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Stop an active Muse task while preserving its history row."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")

    row = muse_batch_store.get(task_id)
    if not row or (owner_id and str(row.get("owner_id") or "") != owner_id):
        raise HTTPException(404, "Không tìm thấy tác vụ Muse.")

    previous = muse_batch_store.cancel_active(task_id)
    if not previous:
        raise HTTPException(409, "Tác vụ Muse không còn đang chạy.")

    # A profile worker can also be waiting behind the global semaphore for a
    # queued row. Cancel that waiter when this was its last live row; otherwise
    # it could launch Chromium from a stale pre-cancel snapshot. Active rows
    # always interrupt their worker so the browser action stops promptly.
    task_key = (
        str(previous.get("batch_id") or "").strip(),
        str(previous.get("account") or "").strip(),
    )
    batch_rows = await asyncio.to_thread(muse_batch_store.batch, task_key[0])
    remaining_for_profile = [
        item for item in batch_rows
        if str(item.get("account") or "").strip() == task_key[1]
        and item.get("status") in {"queued", "submitting", "processing"}
    ]
    stop_worker = (
        previous.get("status") in {"submitting", "processing"}
        or not remaining_for_profile
    )
    runtime_tasks = [
        task
        for task in (
            MUSE_BATCH_TASKS.get(task_key),
            MUSE_BATCH_RETRY_TASKS.get(task_key),
        )
        if task is not None and not task.done()
    ]
    if stop_worker:
        for task in runtime_tasks:
            task.cancel()
        if runtime_tasks:
            await asyncio.wait(runtime_tasks, timeout=8)

    remaining_batch_rows = await asyncio.to_thread(muse_batch_store.batch, task_key[0])
    runnable_rows = [
        item for item in remaining_batch_rows
        if item.get("status") == "queued"
        or (
            item.get("status") == "processing"
            and item.get("submission_state") == "polling"
        )
    ]
    if runnable_rows and (stop_worker or not runtime_tasks):
        deferred_poll = any(
            item.get("status") == "processing"
            and item.get("submission_state") == "polling"
            for item in runnable_rows
        )
        _schedule_muse_batch_cancel_wake(
            task_key[0],
            task_key,
            MUSE_PROMPT_RECOVERY_RETRY_SEC if deferred_poll else MUSE_CANCEL_WORKER_WAKE_SEC,
        )

    cancelled = muse_batch_store.get(task_id)
    return {
        **_muse_api_job_response(cancelled or {
            **previous,
            "status": "cancelled",
            "error": "Đã dừng bởi người dùng",
            "failure_code": "CANCELLED",
        }),
        "message": "Gateway đã dừng tác vụ Muse và giữ job trong lịch sử.",
    }


class ImageBulkCancelRequest(BaseModel):
    muse_ids: list[str] = Field(default_factory=list, max_length=200)
    flow_ids: list[str] = Field(default_factory=list, max_length=200)


class ImageHistoryBulkDeleteRequest(BaseModel):
    provider: Literal["all", "muse", "flow"] = "all"
    status: Literal["all", "completed", "failed", "cancelled"] = "all"
    search: str = Field(default="", max_length=200)
    owner_filter: str = Field(default="", max_length=64)
    admin_scope: bool = False


@app.post("/api/admin/images/bulk-delete")
async def admin_images_bulk_delete(
    body: ImageHistoryBulkDeleteRequest,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Bulk delete all terminal Muse/Flow images matching the current filters."""
    _admin_auth(x_admin_key)
    owner = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if not owner:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    if body.admin_scope:
        raw_filter = str(body.owner_filter or "").strip().lower()
        if raw_filter == "unassigned":
            effective_owner = "unassigned"
        elif re.fullmatch(r"[a-f0-9]{64}", raw_filter):
            effective_owner = raw_filter
        else:
            effective_owner = None
    else:
        effective_owner = owner

    chunk_limit = max(1, int(config.IMAGE_RETENTION_BATCH_SIZE))
    muse_deleted = 0
    flow_deleted = 0
    files_deleted = 0
    file_errors = 0
    if body.provider in ("all", "muse"):
        while True:
            muse_rows = await _run_slow_io(
                lambda: muse_batch_store.delete_matching_images(
                    owner_id=effective_owner,
                    status=body.status,
                    search=body.search,
                    limit=chunk_limit,
                )
            )
            if not muse_rows:
                break
            muse_deleted += len(muse_rows)
            deleted_count, error_count = await _run_slow_io(
                _cleanup_expired_image_files, muse_rows, []
            )
            files_deleted += deleted_count
            file_errors += error_count
            if len(muse_rows) < chunk_limit:
                break
    if body.provider in ("all", "flow"):
        while True:
            flow_rows = await _run_slow_io(
                lambda: flow_batch_store.delete_matching_images(
                    owner_id=effective_owner,
                    status=body.status,
                    search=body.search,
                    limit=chunk_limit,
                )
            )
            if not flow_rows:
                break
            flow_deleted += len(flow_rows)
            deleted_count, error_count = await _run_slow_io(
                _cleanup_expired_image_files, [], flow_rows
            )
            files_deleted += deleted_count
            file_errors += error_count
            if len(flow_rows) < chunk_limit:
                break
    return {
        "ok": True,
        "muse_deleted": muse_deleted,
        "flow_deleted": flow_deleted,
        "total_deleted": muse_deleted + flow_deleted,
        "files_deleted": files_deleted,
        "file_errors": file_errors,
    }


@app.post("/api/admin/images/delete-cancelled")
async def admin_images_delete_cancelled(body: ImageBulkCancelRequest, admin_scope: bool = False,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature")):
    _admin_auth(x_admin_key)
    owner = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if not owner:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    if not body.muse_ids and not body.flow_ids or len(body.muse_ids) + len(body.flow_ids) > 200:
        raise HTTPException(422, "Chọn từ 1 đến 200 job ảnh.")
    scope = None if admin_scope else owner
    muse = await asyncio.to_thread(muse_batch_store.delete_cancelled_images, body.muse_ids, scope)
    flow = await asyncio.to_thread(flow_batch_store.delete_cancelled, body.flow_ids, scope)
    for row in muse:
        _clear_task_reference_cache(row["id"])
    return {"deleted_muse": [row["id"] for row in muse], "deleted_flow": flow}


@app.post("/api/admin/images/cancel")
async def admin_images_cancel(body: ImageBulkCancelRequest, x_admin_key: str | None = Header(default=None)):
    """Stop the specified image jobs, preserving all history and references."""
    _admin_auth(x_admin_key)
    muse_ids = list(dict.fromkeys(body.muse_ids))
    flow_ids = list(dict.fromkeys(body.flow_ids))
    if not muse_ids and not flow_ids or len(muse_ids) + len(flow_ids) > 200:
        raise HTTPException(422, "Chọn từ 1 đến 200 job ảnh.")
    semaphore = asyncio.Semaphore(8)

    async def cancel_muse(task_id):
        async with semaphore:
            row = await asyncio.to_thread(muse_batch_store.get, task_id)
            if not row or row.get("media_type") != "image":
                return False
            try:
                await admin_muse_cancel_job(task_id, x_admin_key=x_admin_key,
                    x_dola_owner=None, x_dola_internal_signature=None)
                return True
            except HTTPException:
                return False

    results = await asyncio.gather(*(cancel_muse(task_id) for task_id in muse_ids))
    cancelled_muse = [task_id for task_id, success in zip(muse_ids, results) if success]
    cancelled_flow = [task_id for task_id in flow_ids if await asyncio.to_thread(flow_batch_store.cancel_active, task_id)]
    return {"cancelled_muse": cancelled_muse, "cancelled_flow": cancelled_flow,
            "skipped": len(muse_ids) + len(flow_ids) - len(cancelled_muse) - len(cancelled_flow)}


def _local_muse_result_path(row: dict) -> Path | None:
    """Resolve only the task's own Muse artifact inside DOWNLOAD_DIR/muse."""
    task_id = str(row.get("id") or "")
    if not re.fullmatch(r"muse_[a-f0-9]{32}", task_id):
        return None
    raw_url = str(row.get("result_url") or "").strip()
    if not raw_url:
        return None
    try:
        parsed = urlparse(raw_url)
        path = unquote(parsed.path or "")
    except Exception:
        return None
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        return None
    marker = "/videos/muse/"
    if not path.startswith(marker):
        return None
    filename = path[len(marker):]
    if not filename or "/" in filename or "\\" in filename:
        return None
    suffix = Path(filename).suffix.lower()
    allowed_suffixes = (
        {".png", ".jpg", ".webp", ".avif", ".gif"}
        if row.get("media_type") == "image"
        else {".mp4", ".webm", ".mov"}
    )
    if suffix not in allowed_suffixes or filename != f"{task_id}{suffix}":
        return None

    download_root = Path(config.DOWNLOAD_DIR).resolve()
    muse_dir = download_root / "muse"
    if muse_dir.is_symlink():
        return None
    resolved_muse_dir = muse_dir.resolve()
    if resolved_muse_dir.parent != download_root:
        return None
    candidate = muse_dir / filename
    if candidate.is_symlink() or candidate.resolve().parent != resolved_muse_dir:
        return None
    return candidate


@app.post("/api/admin/muse/jobs/bulk-delete")
async def admin_muse_jobs_bulk_delete(
    body: MuseJobsBulkDelete,
    x_admin_key: str | None = Header(default=None),
    x_maivideo_auth_token: str | None = Header(default=None, alias="X-MaiVideo-Auth-Token"),
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
    x_dola_internal_signature: str | None = Header(default=None, alias="X-Dola-Internal-Signature"),
):
    """Delete terminal Muse jobs of the requested type and owner scope."""
    _admin_auth(x_admin_key)
    owner_id = _signed_studio_owner(x_dola_owner, x_dola_internal_signature)
    if x_dola_owner and not owner_id:
        raise HTTPException(403, "Không xác thực được người dùng Dola Studio")
    ids = list(dict.fromkeys(str(value).strip() for value in body.task_ids if str(value).strip()))
    rows_by_id = {
        row["id"]: row for row in muse_batch_store.tasks_by_ids(ids)
        if not owner_id or str(row.get("owner_id") or "") == owner_id
    }
    # Unscoped admin requests can remove another user's terminal jobs. Keep
    # their pending accounting in the durable billing ledger instead of trying
    # to settle a different user's reservation with the admin's session.
    retain_pending_billing = owner_id is None
    billing_job_ids = list(dict.fromkeys(
        str(row.get("billing_job_id") or "") for row in rows_by_id.values()
        if row.get("media_type") == "video"
        and row.get("billing_reservation_id")
        and row.get("billing_status") == "reserved"
        and row.get("billing_job_id")
    ))
    if owner_id and x_maivideo_auth_token and body.media_type == "video":
        semaphore = asyncio.Semaphore(5)

        async def settle_group(billing_job_id):
            async with semaphore:
                rows = await asyncio.to_thread(muse_batch_store.billing_group, billing_job_id)
                if owner_id and any(str(row.get("owner_id") or "") != owner_id for row in rows):
                    return
                await _settle_public_muse_video_billing(rows, x_maivideo_auth_token)

        await asyncio.gather(*(settle_group(job_id) for job_id in billing_job_ids))
        rows_by_id = {
            row["id"]: row for row in muse_batch_store.tasks_by_ids(ids)
            if not owner_id or str(row.get("owner_id") or "") == owner_id
        }
    skipped = []
    file_errors = []
    candidates = []
    failed_candidates = []
    cancelled_candidates = []
    candidate_paths = {}

    for task_id in ids:
        row = rows_by_id.get(task_id)
        if row is None:
            skipped.append({"id": task_id, "error": "Không tìm thấy tác vụ Muse."})
            continue
        if row.get("media_type") != body.media_type:
            skipped.append({"id": task_id, "error": "Tác vụ thuộc tab ảnh/video khác."})
            continue
        status = row.get("status")
        if (not retain_pending_billing and row.get("billing_reservation_id")
                and row.get("billing_status") not in {"committed", "released"}):
            skipped.append({
                "id": task_id,
                "error": "Chưa quyết toán được credit Muse. Chủ job cần đăng nhập MaiVideo và thử lại; nếu batch còn job đang chạy, hãy đợi batch kết thúc.",
            })
            continue
        if status == "failed":
            failed_candidates.append(task_id)
            continue
        if status == "cancelled" and body.media_type == "video":
            cancelled_candidates.append(task_id)
            continue
        if status != "completed":
            skipped.append({"id": task_id, "error": "Chỉ có thể xoá tác vụ đã hoàn tất, bị lỗi hoặc video đã huỷ."})
            continue
        path = _local_muse_result_path(row)
        if path is None:
            skipped.append({"id": task_id, "error": "Không xác định được tệp kết quả Muse an toàn."})
            continue
        if path.exists() and not path.is_file():
            skipped.append({"id": task_id, "error": "Tệp kết quả Muse không phải tệp thường."})
            continue
        candidates.append(task_id)
        candidate_paths[task_id] = path

    removed_rows = muse_batch_store.delete_completed(
        candidates, body.media_type, owner_id, retain_pending_billing=retain_pending_billing
    )
    removed_rows.extend(muse_batch_store.delete_failed(
        failed_candidates, body.media_type, owner_id, retain_pending_billing=retain_pending_billing
    ))
    removed_rows.extend(muse_batch_store.delete_cancelled(
        cancelled_candidates, body.media_type, owner_id, retain_pending_billing=retain_pending_billing
    ))
    file_deleted = []
    for row in removed_rows:
        path = candidate_paths.get(row["id"])
        if path is None:
            continue
        try:
            if path.exists():
                path.unlink()
                file_deleted.append(row["id"])
        except OSError as exc:
            file_errors.append({"id": row["id"], "error": str(exc)[:240]})

    deleted_ids = {row["id"] for row in removed_rows}
    for task_id in deleted_ids:
        _clear_task_reference_cache(task_id)
    for task_id in [*candidates, *failed_candidates, *cancelled_candidates]:
        if task_id not in deleted_ids:
            skipped.append({"id": task_id, "error": "Tác vụ đã đổi trạng thái trước khi xoá."})

    deleted = [row["id"] for row in removed_rows]
    return {
        "ok": True,
        "deleted": deleted,
        "file_deleted": file_deleted,
        "skipped": skipped,
        "file_errors": file_errors,
        "summary": {
            "requested": len(ids),
            "deleted": len(deleted),
            "files_deleted": len(file_deleted),
            "skipped": len(skipped),
            "file_errors": len(file_errors),
        },
    }


async def _check_profile_auth_after_login(name: str, profile_dir: Path | None = None,
                                          proxy: dict | None = None) -> bool:
    """Verify a completed login from the persisted Dola session/page state."""
    selected_proxy = (
        proxy
        if proxy is not None
        else await _run_slow_io(pool.proxy_for_account, name)
    )
    state = await check_login_state_details(
        name,
        profile_dir=profile_dir,
        proxy=selected_proxy,
        timeout_sec=config.LOGIN_PERSISTENCE_VERIFY_TIMEOUT_SEC,
    )
    if state.get("ok"):
        pool.mark_session_verified(name, enable_scheduling=True)
        return True
    if state.get("risk_control"):
        pool._mark_risk_control(
            name,
            "post-login session verification saw a Dola login wall with a valid cookie",
        )
    detail = str(state.get("error") or "Dola chưa xác nhận session sau đăng nhập")
    raise RuntimeError(detail)


async def _run_add_job(name: str, email: str, password: str, totp: str,
                       staged_profile_dir: Path | None = None):
    global ACCOUNT_ADD_LAST_FINISHED

    staged = staged_profile_dir is not None
    profile_dir = Path(staged_profile_dir) if staged else pool.accounts_dir / name
    previous_account = (await _run_fast(_pool_account_by_name, name)) if staged else None
    initial_job = dict(JOBS.get(name, {}))
    job_id = initial_job.get("id") or uuid.uuid4().hex
    if initial_job.get("id") and JOBS.get(name, {}).get("id") != job_id:
        print(f"[admin] Ignoring stale login worker name={name}", flush=True)
        return
    job_kind = initial_job.get("kind") or "add"
    queued_at = initial_job.get("queued_at") or time.time()
    JOBS[name] = {
        **initial_job,
        "kind": job_kind,
        "id": job_id,
        "status": "queued",
        "error": "",
        "queued_at": queued_at,
        "started_at": 0,
        "finished_at": 0,
    }
    print(
        f"[admin] Login worker started name={name} kind={job_kind} id={job_id}",
        flush=True,
    )

    # Reserve the profile directory while it is waiting, but keep it out of
    # video scheduling until the OAuth flow has completed successfully. A
    # relogin uses a hidden staging directory so the old session can be kept
    # until the new OAuth flow succeeds.
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
        if not staged:
            # Keep the non-secret identifier visible while the login is queued
            # or running. Passwords and TOTP secrets are never persisted here.
            pool.set_email(name, email)
        pool.set_scheduling(name, False)
    except Exception as e:
        _update_job_if_current(
            name,
            job_id,
            status="failed",
            error=str(e)[:300],
            finished_at=time.time(),
        )
        if staged and profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
        return

    try:
        async with ACCOUNT_LOGIN_SEMAPHORE:
            wait_seconds = max(
                0.0,
                ACCOUNT_ADD_LAST_FINISHED + config.LOGIN_INTERVAL_SEC - time.monotonic(),
            )
            if wait_seconds > 0:
                if not _update_job_if_current(
                    name,
                    job_id,
                    status="queued",
                    wait_seconds=int(wait_seconds + 0.999),
                    scheduled_at=time.time() + wait_seconds,
                ):
                    return
                await asyncio.sleep(wait_seconds)

            started_at = time.time()
            if not _update_job_if_current(
                name,
                job_id,
                status="running",
                started_at=started_at,
                wait_seconds=0,
                scheduled_at=started_at,
            ):
                return
            try:
                await add_account_flow(
                    name,
                    email,
                    password,
                    totp,
                    profile_dir=profile_dir,
                    proxy=await _run_slow_io(pool.proxy_for_account, name),
                )
                # add_account_flow returns after the OAuth callback, but the
                # persistent profile may still be flushing cookies while its
                # headed context is closing. Verify the actual profile before
                # installing a staged replacement or marking a new account
                # active; otherwise the next render can immediately see Dola
                # logged out even though the login job reported success.
                if not await _check_profile_auth_after_login(
                    name,
                    profile_dir=profile_dir,
                    proxy=await _run_slow_io(pool.proxy_for_account, name),
                ):
                    raise RuntimeError(
                        "Google login completed but a fresh Chromium check "
                        "still shows Dola logged out"
                    )
                if staged:
                    await pool.replace_account_profile(name, profile_dir)
                    # The staged directory was just verified in a fresh
                    # persistent context. Renaming that exact directory does
                    # not change its cookies; avoid a second immediate launch
                    # which can race Chromium's profile lock and make a valid
                    # login look expired again.
                pool.set_email(name, email)
                pool.set_login_status(name, True)
                pool.set_scheduling(name, True)
                _update_job_if_current(
                    name,
                    job_id,
                    status="success",
                    finished_at=time.time(),
                )
            except Exception as e:
                if staged and previous_account is not None:
                    # A staged relogin must never make the last known profile
                    # less usable when the replacement credentials fail. The
                    # original profile was intentionally kept untouched.
                    previous_login_ok = previous_account.get("login_ok")
                    if previous_login_ok is not None:
                        pool.set_login_status(name, previous_login_ok == 1)
                    pool.set_scheduling(name, bool(previous_account.get("scheduling")))
                else:
                    pool.set_login_status(name, False)
                    pool.set_scheduling(name, False)
                _update_job_if_current(
                    name,
                    job_id,
                    status="failed",
                    error=str(e)[:300],
                    finished_at=time.time(),
                )
                print(
                    f"[admin] Login failed name={name} kind={job_kind}: "
                    f"{type(e).__name__}: {str(e)[:260]}",
                    flush=True,
                )
            finally:
                # Keep the existing queue cooldown after completion. The
                # semaphore independently permits up to two flows to overlap.
                ACCOUNT_ADD_LAST_FINISHED = time.monotonic()
    finally:
        if staged and profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)


async def _run_existing_relogin_job(name: str, email: str):
    """Reauthenticate Dola without replacing the existing Chromium profile."""
    global ACCOUNT_ADD_LAST_FINISHED

    initial_job = dict(JOBS.get(name, {}))
    job_id = initial_job.get("id") or uuid.uuid4().hex
    if initial_job.get("id") and JOBS.get(name, {}).get("id") != job_id:
        print(f"[admin] Ignoring stale relogin worker name={name}", flush=True)
        return
    queued_at = initial_job.get("queued_at") or time.time()
    JOBS[name] = {
        **initial_job,
        "kind": "relogin-existing",
        "id": job_id,
        "status": "queued",
        "error": "",
        "queued_at": queued_at,
        "started_at": 0,
        "finished_at": 0,
    }
    print(
        f"[admin] Login worker started name={name} kind=relogin-existing id={job_id}",
        flush=True,
    )

    try:
        async with ACCOUNT_LOGIN_SEMAPHORE:
            wait_seconds = max(
                0.0,
                ACCOUNT_ADD_LAST_FINISHED + config.LOGIN_INTERVAL_SEC - time.monotonic(),
            )
            if wait_seconds > 0:
                if not _update_job_if_current(
                    name,
                    job_id,
                    status="queued",
                    wait_seconds=int(wait_seconds + 0.999),
                    scheduled_at=time.time() + wait_seconds,
                ):
                    return
                await asyncio.sleep(wait_seconds)

            started_at = time.time()
            if not _update_job_if_current(
                name,
                job_id,
                status="running",
                started_at=started_at,
                wait_seconds=0,
                scheduled_at=started_at,
            ):
                return
            try:
                # The same lock is used by the render pool.  This prevents a
                # render from opening the profile while the visible relogin
                # flow is using it.
                async with pool.account_lock(name):
                    relogin_result = await relogin_existing_account_flow(
                        name, email, proxy=await _run_slow_io(pool.proxy_for_account, name)
                    )
                    if not relogin_result:
                        raise RuntimeError("profile relogin did not restore a Dola session")
                # Verify after the headed context has closed.  This catches
                # OAuth callbacks that briefly look valid before Chromium
                # persists the new Dola cookies to the profile directory.
                if not await _check_profile_auth_after_login(name):
                    raise RuntimeError(
                        "Dola relogin completed but a fresh Chromium check "
                        "still shows the profile logged out"
                    )
                if email:
                    pool.set_email(name, email)
                pool.set_login_status(name, True)
                pool.set_scheduling(name, True)
                _update_job_if_current(
                    name,
                    job_id,
                    status="success",
                    finished_at=time.time(),
                )
            except Exception as exc:
                pool.set_login_status(name, False)
                pool.set_scheduling(name, False)
                _update_job_if_current(
                    name,
                    job_id,
                    status="failed",
                    error=str(exc)[:300],
                    finished_at=time.time(),
                )
                print(
                    f"[admin] Login failed name={name} kind=relogin-existing: "
                    f"{type(exc).__name__}: {str(exc)[:260]}",
                    flush=True,
                )
            finally:
                ACCOUNT_ADD_LAST_FINISHED = time.monotonic()
    except asyncio.CancelledError:
        raise


async def admin_account_add(body: AccountAdd, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    email = body.email.strip()
    if not re.match(r"^\S+@\S+\.\S+$", email):
        raise HTTPException(422, "invalid Google email")
    if not body.password:
        raise HTTPException(422, "Google password is required")

    requested_name = (body.name or "").strip()
    name = requested_name or _generated_profile_name(email)
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid account name")
    if name in pool.accounts:
        raise HTTPException(409, "account exists")
    if not requested_name:
        existing = next(
            (account for account in pool.list_accounts()
             if account.get("email", "").strip().lower() == email.lower()),
            None,
        )
        if existing:
            raise HTTPException(409, "account already exists for this email")

    await _cancel_profile_sync_for_login(name)
    existing_job = JOBS.get(name, {})
    if existing_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "add job queued or running")
    try:
        credential_store.save(name, email, body.password, body.totp.strip())
    except CredentialStoreError as exc:
        raise HTTPException(503, "Không thể lưu thông tin đăng nhập an toàn trên Gateway") from exc
    login_job = _new_login_job("add")
    JOBS[name] = login_job
    _start_login_job(
        name,
        _run_add_job(name, email, body.password, body.totp.strip()),
        job_id=login_job["id"],
    )
    print(
        f"[admin] Login queued name={name} email={email} kind=add",
        flush=True,
    )
    return {
        "ok": True,
        "name": name,
        "job": "queued",
        "login_concurrency": config.LOGIN_CONCURRENCY,
        "login_interval_sec": config.LOGIN_INTERVAL_SEC,
    }


async def admin_account_relogin(name: str, body: AccountRelogin,
                                x_admin_key: str | None = Header(default=None)):
    """Replace a failed/expired profile and queue a fresh Google OAuth flow."""
    _admin_auth(x_admin_key)
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid account name")
    if name not in pool.accounts:
        raise HTTPException(404, "account not found")
    await _cancel_profile_sync_for_login(name)
    existing_job = JOBS.get(name, {})
    if existing_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "account login is queued or running")

    requested_email = str(body.email or "").strip()
    requested_password = str(body.password or "")
    requested_totp = str(body.totp or "").strip()
    has_requested_credentials = bool(requested_email or requested_password or requested_totp)
    credentials = None
    if has_requested_credentials:
        if not requested_email or not requested_password:
            raise HTTPException(422, "Cần nhập cả email và mật khẩu Google để cập nhật thông tin đăng nhập")
        email = requested_email
        password = requested_password
        totp_secret = requested_totp
    else:
        try:
            credentials = credential_store.get(name)
        except CredentialStoreError as exc:
            raise HTTPException(503, "Không thể đọc thông tin đăng nhập đã mã hoá") from exc
        if credentials is None:
            raise HTTPException(422, "Profile chưa có thông tin đăng nhập đã lưu; hãy gửi email và mật khẩu một lần")
        email = credentials["email"]
        password = credentials["password"]
        totp_secret = credentials.get("totp", "")

    if not re.match(r"^\S+@\S+\.\S+$", email):
        raise HTTPException(422, "invalid Google email")
    if not password:
        raise HTTPException(422, "Google password is required")

    # Avoid replacing a profile that is still healthy. A failed verify marks
    # login_ok=0, which is the explicit signal used by the UI's relogin button.
    if name in OPEN_PROFILE_SESSIONS:
        raise HTTPException(409, "profile Chromium đang mở; hãy đóng profile trước khi đăng nhập lại")
    current = next((item for item in pool.list_accounts() if item["name"] == name), None)
    if current and current["login_ok"] == 1:
        raise HTTPException(409, "account is active; verify it before relogin")
    if current and current["busy"]:
        raise HTTPException(409, "account is generating video, please relogin later")

    if has_requested_credentials:
        try:
            credential_store.save(name, email, password, totp_secret)
        except CredentialStoreError as exc:
            raise HTTPException(503, "Không thể lưu thông tin đăng nhập an toàn trên Gateway") from exc

    # Keep the old profile until the new OAuth session is completely valid.
    # Hidden staging directories are ignored by account discovery.
    pool.accounts_dir.mkdir(parents=True, exist_ok=True)
    staged_profile_dir = Path(tempfile.mkdtemp(
        prefix=f".relogin-{name}-", dir=pool.accounts_dir
    ))
    pool.set_scheduling(name, False)

    login_job = _new_login_job("add")
    JOBS[name] = login_job
    _start_login_job(name, _run_add_job(
        name,
        email,
        password,
        totp_secret,
        staged_profile_dir=staged_profile_dir,
    ), job_id=login_job["id"])
    print(
        f"[admin] Login queued name={name} email={email} kind=add",
        flush=True,
    )
    return {
        "ok": True,
        "job": "queued",
        "login_concurrency": config.LOGIN_CONCURRENCY,
        "login_interval_sec": config.LOGIN_INTERVAL_SEC,
    }


async def admin_account_relogin_session(name: str,
                                        x_admin_key: str | None = Header(default=None)):
    """Queue a Dola relogin through the Google session in the existing profile."""
    _admin_auth(x_admin_key)
    if not NAME_RE.match(name):
        raise HTTPException(400, "invalid account name")
    if name not in pool.accounts:
        raise HTTPException(404, "account not found")

    await _cancel_profile_sync_for_login(name)
    existing_job = JOBS.get(name, {})
    if existing_job.get("status") in {"queued", "running"}:
        raise HTTPException(409, "account login is queued or running")
    if name in OPEN_PROFILE_SESSIONS:
        raise HTTPException(409, "profile Chromium đang mở; hãy đóng profile trước khi đăng nhập lại")

    current = next((item for item in pool.list_accounts() if item["name"] == name), None)
    if current is None:
        raise HTTPException(404, "account not found")
    risk_control = current.get("cooldown_reason") == "risk_control"
    if current.get("login_ok") == 1 and not risk_control:
        raise HTTPException(409, "account is active; verify it before relogin")
    if current.get("busy"):
        raise HTTPException(409, "account is generating video, please relogin later")

    # This path deliberately does not read or replace the encrypted password.
    # It opens the existing persistent profile so an already authenticated
    # Gmail account can complete Dola's OAuth flow in place.
    pool.set_scheduling(name, False)
    login_job = _new_login_job("relogin-existing")
    JOBS[name] = login_job
    _start_login_job(
        name,
        _run_existing_relogin_job(name, current.get("email", "")),
        job_id=login_job["id"],
    )
    print(
        f"[admin] Login queued name={name} email={current.get('email', '')} kind=relogin-existing",
        flush=True,
    )
    return {
        "ok": True,
        "job": "queued",
        "mode": "gmail-session",
        "login_concurrency": config.LOGIN_CONCURRENCY,
        "login_interval_sec": config.LOGIN_INTERVAL_SEC,
    }


@app.post("/api/admin/accounts/{name}/pause-login")
async def pause_account_login(name: str, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    job = JOBS.get(name, {})
    if job.get("kind") == "profile-sync" or not job:
        raise HTTPException(409, "Profile không có tác vụ đăng nhập")
    if job.get("status") == "paused":
        return {"ok": True, "status": "paused"}
    if job.get("status") not in {"queued", "running"}:
        raise HTTPException(409, "Tác vụ đăng nhập đã kết thúc")
    task = LOGIN_TASKS.get(name)
    if task is None or task.done():
        raise HTTPException(409, "Tác vụ đã kết thúc; hãy tải lại danh sách")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if job.get("kind") != "muse-login":
        pool.set_scheduling(name, False)
    JOBS[name] = {**JOBS.get(name, job), "status": "paused", "error": "", "finished_at": time.time()}
    return {"ok": True, "status": "paused"}


@app.post("/api/admin/accounts/{name}/pause-sync")
async def pause_profile_sync(name: str, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    job = JOBS.get(name, {})
    if job.get("kind") != "profile-sync":
        raise HTTPException(409, "Profile không có tác vụ đồng bộ session")
    if job.get("status") == "paused":
        return {"ok": True, "status": "paused"}
    if job.get("status") not in {"queued", "running"}:
        raise HTTPException(409, "Đồng bộ session đã kết thúc")
    task = PROFILE_SYNC_TASKS.get(name)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if JOBS.get(name, {}).get("id") != job.get("id"):
        raise HTTPException(409, "Tác vụ đồng bộ đã thay đổi; hãy tải lại")
    JOBS[name] = {**job, "status": "paused", "finished_at": time.time(), "error": ""}
    return {"ok": True, "status": "paused"}


@app.get("/api/admin/jobs")
async def admin_jobs(x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    return {"jobs": JOBS, "open_profiles": _open_profiles_snapshot()}


@app.get("/api/admin/tasks")
async def admin_tasks(
    limit: int = 50,
    offset: int = 0,
    owner_id: str | None = None,
    include_owners: bool = False,
    x_admin_key: str | None = Header(default=None),
):
    _admin_auth(x_admin_key)
    selected_owner_id = _normalize_owner_id(owner_id)
    page_limit = min(max(limit, 1), 500)
    page_offset = max(offset, 0)

    def query_tasks():
        tasks = [
            {**row, "chat_url": _dola_chat_url(row.get("conversation_id"))}
            for row in store.recent_queue_tasks(
                page_limit,
                owner_id=selected_owner_id,
                offset=page_offset,
            )
        ]
        total = store.count_tasks(owner_id=selected_owner_id)
        result = {
            "tasks": tasks,
            "total": total,
            "limit": page_limit,
            "offset": page_offset,
            "has_more": page_offset + len(tasks) < total,
        }
        if include_owners:
            result["owners"] = store.task_owner_summaries()
            result["owner_emails"] = _cached_owner_email_map()
            result["flow_owners"] = flow_batch_store.owner_summaries(media_type="video")
            result["muse_owners"] = muse_batch_store.owner_summaries(media_type="video")
        return result

    return await _run_fast(query_tasks)


@app.get("/api/admin/tasks/status")
async def admin_tasks_status(ids: str = "", x_admin_key: str | None = Header(default=None)):
    """Return selected task states for the admin queue poller."""
    _admin_auth(x_admin_key)
    task_ids = []
    seen = set()
    for raw_id in str(ids or "").split(","):
        task_id = raw_id.strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        task_ids.append(task_id)
    if not task_ids:
        raise HTTPException(422, "ids must contain at least one task id")
    if len(task_ids) > 100:
        raise HTTPException(422, "A maximum of 100 task ids can be queried at once")
    def query_task_statuses():
        return {
            "tasks": [
                _task_status_response(row)
                for task_id in task_ids
                if (row := store.get(task_id))
            ]
        }

    return await _run_fast(query_task_statuses)


async def admin_retry_no_video(
    task_id: str,
    body: AdminNoVideoRetryRequest,
    x_admin_key: str | None = Header(default=None),
):
    """Stop an accepted no-video conversation and retry it on another profile."""
    _ensure_gateway_job_intake_open()
    _admin_auth(x_admin_key)
    response_error = _terminal_provider_response_error(body.response)
    if not isinstance(response_error, CannotAnswerQuestionError):
        raise HTTPException(
            422,
            "Dola response is not a generic no-video reply; use its classified error path.",
        )

    row = store.get(task_id)
    if not row:
        raise HTTPException(404, "task not found")
    if row.get("video_url"):
        raise HTTPException(409, "Task already has a video")
    if row.get("status") in {"submitting", "processing"}:
        if not row.get("account") or not row.get("conversation_id"):
            raise HTTPException(409, "Task has no accepted Dola conversation to replace")
        await _cancel_video_runtime(task_id)
        row = store.get(task_id)
    if row.get("status") not in {"submitting", "processing", "cancelled"}:
        raise HTTPException(409, f"Task is {row.get('status')}; cannot rotate its profile")
    if not row.get("account") or not row.get("conversation_id"):
        raise HTTPException(409, "Task has no accepted Dola conversation to replace")
    if task_id in VIDEO_CANCELLED_TASKS:
        raise HTTPException(409, "The existing worker is still stopping; retry this action shortly")

    # Cancellation preserves task history. Restore the live state just long
    # enough for the guarded retry scheduler to atomically bind a new attempt.
    store.update(
        task_id,
        status="processing",
        error=None,
        failure_code=None,
        finished_at=None,
    )
    row = store.get(task_id)
    if not _schedule_cannot_answer_retry(row, body.response):
        current = store.get(task_id)
        if (
            current
            and current.get("status") in {"submitting", "processing"}
            and current.get("account") == row.get("account")
            and current.get("conversation_id") == row.get("conversation_id")
        ):
            stop_reason = (
                _decode_task_timings(current.get("timings_json")) or {}
            ).get("cannot_answer_retry_stop_reason")
            error = (
                "Dola không tạo video và hiện không còn profile khả dụng khác để thử."
                if stop_reason == "no_untried_profiles"
                else "Dola không tạo video; đã hết lượt thử tự động an toàn."
            )
            store.update(
                task_id,
                status="failed",
                error=error,
                failure_code="PROVIDER_NO_VIDEO",
                finished_at=time.time(),
            )
        return _task_response(store.get(task_id))
    return _task_response(store.get(task_id))


def _local_video_path(video_url: str | None) -> Path | None:
    """Resolve a gateway-owned /videos/<file> URL within DOWNLOAD_DIR."""
    raw_url = str(video_url or "").strip()
    if not raw_url:
        return None
    try:
        path = unquote(urlparse(raw_url).path or "")
    except Exception:
        return None
    marker = "/videos/"
    if marker not in path:
        return None
    relative = path.split(marker, 1)[1].strip("/")
    # Generated files are always a single basename. Reject nested paths so a
    # malformed database row can never escape the configured download folder.
    if not relative or "/" in relative or "\\" in relative:
        return None
    root = Path(config.DOWNLOAD_DIR).resolve()
    candidate = (root / relative).resolve()
    if candidate.parent != root:
        return None
    return candidate


def _local_flow_video_path(row: dict) -> Path | None:
    """Resolve only the Flow artifact whose basename belongs to this video job."""
    task_id = str(row.get("id") or "")
    if row.get("media_type") != "video" or not re.fullmatch(r"[a-f0-9]{32}", task_id):
        return None
    path = _local_video_path(row.get("result_url"))
    if path is None or path.is_symlink():
        return None
    expected_names = {f"flow-{task_id}.mp4", f"flow-{task_id}.webm"}
    return path if path.name in expected_names else None


def _local_flow_image_path(row: dict) -> Path | None:
    """Resolve only the locally saved image artifact for this Flow image job."""
    task_id = str(row.get("id") or "")
    if row.get("media_type") != "image" or not re.fullmatch(r"[a-f0-9]{32}", task_id):
        return None
    path = _local_video_path(row.get("result_url"))
    if path is None or path.is_symlink():
        return None
    return path if path.name == f"flow-image-{task_id}.png" else None


async def _bulk_delete_tasks(ids: list[str], owner_id=None):
    """Cancel local runtimes and remove task rows within an optional owner scope."""
    rows_by_id = {
        row["id"]: row
        for row in store.tasks_by_ids(ids, owner_id=owner_id)
    }
    existing_ids = []
    skipped = []
    for task_id in ids:
        row = rows_by_id.get(task_id)
        if row is None:
            skipped.append({"id": task_id, "error": "task not found"})
            continue
        existing_ids.append(task_id)

    active_ids = [
        task_id for task_id in existing_ids
        if rows_by_id[task_id].get("status") in ACTIVE_VIDEO_STATUSES
    ]
    cancelled_rows = store.cancel_tasks(active_ids)
    cancelled_ids = [row["id"] for row in cancelled_rows]
    if active_ids:
        # Cancel all requested active runtimes before deleting their rows. This
        # closes the local Playwright context/profile and prevents a delayed
        # poll window from recovering the task again after a restart.
        await asyncio.gather(*(_cancel_video_runtime(task_id) for task_id in active_ids))

    # The active status was changed to `cancelled` above. Delete without a
    # status exclusion so a fast task that completed during cancellation is
    # removed as the operator requested as well.
    removed_rows = store.delete_tasks(existing_ids)
    removed_ids = {row["id"] for row in removed_rows}
    for task_id in removed_ids:
        _clear_task_reference_cache(task_id)
    for task_id in existing_ids:
        if task_id not in removed_ids:
            latest = next(
                (row for row in store.tasks_by_ids([task_id], owner_id=owner_id)),
                None,
            )
            skipped.append({
                "id": task_id,
                "error": "task not found" if latest is None else "task could not be removed",
            })

    deleted_files = []
    file_errors = []
    for row in removed_rows:
        path = _local_video_path(row.get("video_url"))
        if path is None or not path.exists():
            continue
        try:
            path.unlink()
            deleted_files.append(row["id"])
        except OSError as exc:
            file_errors.append({"id": row["id"], "error": str(exc)[:240]})

    deleted = [row["id"] for row in removed_rows]
    return {
        "ok": True,
        "deleted": deleted,
        "cancelled": cancelled_ids,
        "skipped": skipped,
        "file_deleted": deleted_files,
        "file_errors": file_errors,
        "summary": {
            "requested": len(ids),
            "deleted": len(deleted),
            "skipped": len(skipped),
            "files_deleted": len(deleted_files),
            "file_errors": len(file_errors),
        },
    }


async def _cancel_tasks(ids: list[str], owner_id=None):
    """Stop active runtimes but keep their durable task history."""
    rows_by_id = {
        row["id"]: row
        for row in store.tasks_by_ids(ids, owner_id=owner_id)
    }
    existing_ids = []
    skipped = []
    for task_id in ids:
        row = rows_by_id.get(task_id)
        if row is None:
            skipped.append({"id": task_id, "error": "task not found"})
            continue
        existing_ids.append(task_id)

    active_ids = [
        task_id for task_id in existing_ids
        if rows_by_id[task_id].get("status") in ACTIVE_VIDEO_STATUSES
    ]
    cancelled_rows = store.cancel_tasks(active_ids)
    cancelled_ids = [row["id"] for row in cancelled_rows]
    if cancelled_ids:
        await asyncio.gather(*(_cancel_video_runtime(task_id) for task_id in cancelled_ids))

    cancelled_set = set(cancelled_ids)
    for task_id in existing_ids:
        if task_id in cancelled_set:
            continue
        status = rows_by_id[task_id].get("status")
        skipped.append({
            "id": task_id,
            "error": "task is not active" if status not in ACTIVE_VIDEO_STATUSES
            else "task changed state before it could be cancelled",
        })

    return {
        "ok": True,
        "cancelled": cancelled_ids,
        "skipped": skipped,
        "summary": {
            "requested": len(ids),
            "cancelled": len(cancelled_ids),
            "skipped": len(skipped),
        },
    }


@app.post("/api/tasks/cancel")
async def client_tasks_cancel(
    body: TaskBulkDelete,
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
):
    """Cancel active tasks without deleting their queue records."""
    owner_id = _normalize_owner_id(x_dola_owner, required=True)
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một tác vụ")
    return await _cancel_tasks(ids, owner_id=owner_id)


@app.post("/api/admin/tasks/cancel")
async def admin_tasks_cancel(body: TaskBulkDelete,
                             x_admin_key: str | None = Header(default=None)):
    """Cancel active local workers while preserving selected task records."""
    _admin_auth(x_admin_key)
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một tác vụ")
    return await _cancel_tasks(ids)


@app.post("/api/tasks/bulk-delete")
async def client_tasks_bulk_delete(
    body: TaskBulkDelete,
    x_dola_owner: str | None = Header(default=None, alias="X-Dola-Owner"),
):
    """Delete only tasks belonging to the MaiVideo user represented by the Studio."""
    owner_id = _normalize_owner_id(x_dola_owner, required=True)
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một tác vụ")
    return await _bulk_delete_tasks(ids, owner_id=owner_id)


@app.post("/api/admin/tasks/bulk-delete")
async def admin_tasks_bulk_delete(body: TaskBulkDelete,
                                  x_admin_key: str | None = Header(default=None)):
    """Cancel active local workers and remove selected task records/files."""
    _admin_auth(x_admin_key)
    ids = list(dict.fromkeys(str(value).strip() for value in body.ids if str(value).strip()))
    if not ids:
        raise HTTPException(422, "Hãy chọn ít nhất một tác vụ")
    return await _bulk_delete_tasks(ids)


@app.get("/api/admin/stats")
async def admin_stats(x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    st = store.stats()
    accs = pool.list_accounts()
    sched = [a for a in accs if a["scheduling"] and not a["cooling"]]
    st["total_accounts"] = len(accs)
    st["available_accounts"] = sum(1 for a in sched if a["remaining"] > 0)
    st["total_remaining"] = sum(a["remaining"] for a in sched)
    totals = st.pop("per_account_total", {})
    st["per_account"] = [{**a, "completed_total": totals.get(a["name"], 0)} for a in accs]
    return st


@app.get("/api/admin/keys")
async def admin_keys(x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    keys = []
    for key in store.list_keys():
        usage = store.key_usage(store.hash_api_key(key["key"]))
        keys.append({**key, **{
            "today_total": usage["total"],
            "today_completed": usage["completed"],
            "today_failed": usage["failed"],
            "today_active": usage["active"],
            "today_queued": usage["queued"],
        }})
    return {"keys": keys, "env_keys": len(config.API_KEYS)}


@app.post("/api/admin/keys")
async def admin_key_create(body: KeyCreate, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    allowed = _normalize_allowed_durations(body.allowed_durations)
    return {"created": store.create_key(
        body.name,
        daily_limit=body.daily_limit,
        concurrency_limit=body.concurrency_limit,
        allowed_durations=allowed,
        expires_at=body.expires_at,
    )}


@app.patch("/api/admin/keys/{key}")
async def admin_key_patch(key: str, body: KeyPatch,
                          x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not store.get_key(key):
        raise HTTPException(404, "api key not found")
    fields = {}
    if body.name is not None:
        fields["name"] = body.name
    if body.enabled is not None:
        fields["enabled"] = 1 if body.enabled else 0
    if body.daily_limit is not None:
        fields["daily_limit"] = body.daily_limit
    if body.concurrency_limit is not None:
        fields["concurrency_limit"] = body.concurrency_limit
    if body.allowed_durations is not None:
        fields["allowed_durations"] = _normalize_allowed_durations(body.allowed_durations)
    if body.expires_at is not None:
        fields["expires_at"] = body.expires_at
    store.update_key(key, **fields)
    return {"ok": True}


@app.delete("/api/admin/keys/{key}")
async def admin_key_delete(key: str, x_admin_key: str | None = Header(default=None)):
    _admin_auth(x_admin_key)
    if not store.get_key(key):
        raise HTTPException(404, "api key not found")
    store.delete_key(key)
    return {"ok": True}


@app.get("/api/admin/user-keys")
async def user_api_keys(
    x_admin_key: str | None = Header(default=None),
    x_dola_owner_id: str | None = Header(default=None, alias="X-Dola-Owner-ID"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
):
    """Ensure one API key exists on first use, then list masked key metadata."""
    _user_key_admin_auth(x_admin_key)
    owner_id = _normalize_owner_id(x_dola_owner_id, required=True)
    owner_email = _normalize_owner_email(x_dola_owner_email)
    created = store.ensure_user_key(owner_id, "Muse & Flow API", owner_email=owner_email)
    if created:
        created.pop("owner_id", None)
    return {"keys": store.list_user_keys(owner_id), "created": created}


@app.get("/api/admin/user-keys/{key_id}")
async def user_api_key_reveal(
    key_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner_id: str | None = Header(default=None, alias="X-Dola-Owner-ID"),
):
    """Reveal an active key only to its authenticated owner for copying."""
    _user_key_admin_auth(x_admin_key)
    owner_id = _normalize_owner_id(x_dola_owner_id, required=True)
    if not re.fullmatch(r"[0-9a-f]{64}", str(key_id or "")):
        raise HTTPException(404, "api key not found")
    key = store.get_user_key_secret(owner_id, key_id)
    if not key:
        raise HTTPException(404, "api key not found")
    return JSONResponse({"key": key}, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.post("/api/admin/user-keys")
async def user_api_key_create(
    body: UserApiKeyCreate,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner_id: str | None = Header(default=None, alias="X-Dola-Owner-ID"),
    x_dola_owner_email: str | None = Header(default=None, alias="X-Dola-Owner-Email"),
):
    """Create a user-bound key; the raw secret is returned only in this response."""
    _user_key_admin_auth(x_admin_key)
    owner_id = _normalize_owner_id(x_dola_owner_id, required=True)
    owner_email = _normalize_owner_email(x_dola_owner_email)
    key_name = body.name.strip()
    if not key_name:
        raise HTTPException(422, "Tên API key không được để trống")
    try:
        created = store.create_key(
            key_name,
            allowed_durations=list(SUPPORTED_DURATIONS),
            owner_id=owner_id,
            owner_email=owner_email,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if owner_email:
        store.set_owner_email(owner_id, owner_email)
    created.pop("owner_id", None)
    return {"created": created}


@app.delete("/api/admin/user-keys/{key_id}")
async def user_api_key_delete(
    key_id: str,
    x_admin_key: str | None = Header(default=None),
    x_dola_owner_id: str | None = Header(default=None, alias="X-Dola-Owner-ID"),
):
    """Revoke a key only if its non-secret id belongs to the Studio user."""
    _user_key_admin_auth(x_admin_key)
    owner_id = _normalize_owner_id(x_dola_owner_id, required=True)
    if not re.fullmatch(r"[0-9a-f]{64}", str(key_id or "")):
        raise HTTPException(404, "api key not found")
    if not store.delete_user_key(owner_id, key_id):
        raise HTTPException(404, "api key not found")
    return {"ok": True}


# Dashboard single-file frontend
app.mount("/", StaticFiles(directory="web", html=True), name="web")
