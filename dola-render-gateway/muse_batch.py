"""Durable, profile-backed batch tasks for Meta Muse's web interface."""
from __future__ import annotations

import asyncio
import os
import re
import json
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import unquote, urlparse

from prompt_format import ensure_sketch_color_restoration

MUSE_VIDEO_RENDER_TIMEOUT_SEC = 600
MUSE_IMAGE_RENDER_TIMEOUT_SEC = 300
try:
    MUSE_RENDER_POLL_INTERVAL_MS = max(
        1000, int(os.getenv("DOLA_MUSE_RENDER_POLL_INTERVAL_MS", "10000"))
    )
except (TypeError, ValueError):
    MUSE_RENDER_POLL_INTERVAL_MS = 10000
MUSE_UI_STEP_TIMEOUT_MS = 20_000
MUSE_NEW_THREAD_LOAD_TIMEOUT_MS = 90_000
MUSE_NEW_THREAD_NAVIGATION_RETRY_DELAY_MS = 5_000
MUSE_THREAD_URL_SETTLE_DELAY_MS = 10_000
try:
    MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC = max(
        60, int(os.getenv("DOLA_MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC", "120"))
    )
except (TypeError, ValueError):
    MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC = 120
MUSE_REFERENCE_UPLOAD_TIMEOUT_MS = MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC * 1000
MUSE_REFERENCE_IMAGE_RETRY_LIMIT = 2
MUSE_VIDEO_QUOTA_RETRY_LIMIT = 5
MUSE_NEW_THREAD_URL = "https://muse.ai/thread/new"
MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE = (
    "Muse chưa mở được trang tạo cuộc trò chuyện mới; "
    "Gateway chưa nhập hoặc gửi prompt."
)


def _check_muse_disconnected_screen(text: str):
    screen = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
    if len(screen) <= 800 and "muse is disconnected" in screen:
        raise MuseProfileDisconnectedError(
            "Muse đã ngắt kết nối profile (Muse is disconnected). "
            "Hãy mở profile và dùng Submit a ticket để yêu cầu Muse kết nối lại."
        )


def _is_muse_conversation_url(value: str | None) -> bool:
    parsed_url = urlparse(str(value or ""))
    host = str(parsed_url.hostname or "").casefold()
    return bool(
        parsed_url.scheme == "https"
        and (host == "muse.ai" or host.endswith(".muse.ai"))
        and (parsed_url.path not in {"", "/"} or parsed_url.query or parsed_url.fragment)
    )


def _is_muse_thread_route(value: str | None) -> bool:
    """Return true for Muse's /thread/<id> route, including its /thread/new composer."""
    if not _is_muse_conversation_url(value):
        return False
    path_parts = [part for part in urlparse(str(value or "")).path.split("/") if part]
    return (
        len(path_parts) == 2
        and path_parts[0].casefold() == "thread"
        and bool(path_parts[1])
    )


def _is_muse_thread_url(value: str | None) -> bool:
    """Return true only for a concrete Muse /thread/<id> conversation route."""
    thread_id = urlparse(str(value or "")).path.rstrip("/").split("/")[-1].casefold()
    return _is_muse_thread_route(value) and thread_id != "new"


def _is_muse_specific_thread_url(value: str | None) -> bool:
    """Exclude /thread/new, which is a composer route rather than a task thread."""
    return _is_muse_thread_url(value)


def _is_muse_site_url(value: str | None) -> bool:
    parsed_url = urlparse(str(value or ""))
    host = str(parsed_url.hostname or "").casefold()
    return parsed_url.scheme in {"http", "https"} and (
        host == "muse.ai" or host.endswith(".muse.ai")
    )


def _is_muse_auth_redirect_url(value: str | None) -> bool:
    """Detect external OAuth/login redirects so workers fail over instead of waiting 90s."""
    parsed_url = urlparse(str(value or ""))
    host = str(parsed_url.hostname or "").casefold()
    return parsed_url.scheme in {"http", "https"} and (
        host in {"auth.meta.com", "login.meta.com", "accounts.google.com"}
        or host.endswith(".auth.meta.com")
    )


def _muse_page_route(value: str | None) -> str:
    """Return a safe page location for diagnostics without query-string data."""
    parsed_url = urlparse(str(value or ""))
    if not parsed_url.scheme:
        return str(value or "about:blank")[:180]
    path = parsed_url.path.rstrip("/") or "/"
    route = f"{parsed_url.scheme}://{parsed_url.netloc}{path}"
    return route[:180]


async def _navigate_muse_home(page, task_id: str, attempt: int) -> tuple[bool, str]:
    """Navigate the active profile tab to Muse and confirm it is a real page."""
    navigation_error = ""
    try:
        await page.bring_to_front()
    except Exception:
        pass
    try:
        await page.goto(
            "https://muse.ai/",
            wait_until="domcontentloaded",
            timeout=MUSE_UI_STEP_TIMEOUT_MS,
        )
    except Exception as exc:
        # A navigation timeout can still leave a usable Muse document in the
        # tab, so inspect the resulting host and body before deciding to retry.
        navigation_error = f"{type(exc).__name__}: {str(exc)[:140]}"

    current_url = str(page.url or "")
    if _is_muse_site_url(current_url):
        try:
            await page.locator("body").wait_for(
                state="visible", timeout=MUSE_UI_STEP_TIMEOUT_MS
            )
            switcher = page.locator('//button[@data-testid="hatch-chat-switcher-trigger"]')
            new_side_chat = page.locator('//button[@aria-label="New side chat"]')
            chat_nav = page.locator('[data-testid="hatch-nav-chat"]')
            email_input = page.locator(
                "input[type='email'], input[inputmode='email'], "
                "input[aria-label*='email' i], input[placeholder*='email' i]"
            )
            error_page_seen = False
            deadline = time.monotonic() + MUSE_UI_STEP_TIMEOUT_MS / 1000
            while time.monotonic() < deadline:
                try:
                    body_text = re.sub(
                        r"\s+", " ", str(await page.evaluate("() => document.body?.innerText || ''") or "")
                    ).strip().casefold()
                except Exception:
                    body_text = ""
                error_page = (
                    len(body_text) <= 180
                    and "something went wrong" in body_text
                    and "try again" in body_text
                )
                if error_page:
                    error_page_seen = True
                    await page.wait_for_timeout(300)
                    continue

                chat_control_visible = False
                for locator in (switcher, new_side_chat, chat_nav):
                    try:
                        if await locator.count() and await locator.nth(0).is_visible():
                            chat_control_visible = True
                            break
                    except Exception:
                        continue
                login_visible = False
                try:
                    for index in range(await email_input.count()):
                        if await email_input.nth(index).is_visible():
                            login_visible = True
                            break
                except Exception:
                    pass
                login_visible = login_visible or any(
                    marker in body_text
                    for marker in ("log in or create an account", "sign in to muse", "continue with google")
                )
                if chat_control_visible or login_visible:
                    print(
                        f"[muse-batch] Muse page ready task={task_id} attempt={attempt} "
                        f"route={_muse_page_route(current_url)} "
                        f"chat_ui={chat_control_visible} login_screen={login_visible}",
                        flush=True,
                    )
                    return True, ""
                await page.wait_for_timeout(250)

            detail = (
                f"route={_muse_page_route(current_url)} "
                + (
                    "page_error=Something went wrong; retry navigation required"
                    if error_page_seen
                    else "page_ui=chat_controls_not_ready"
                )
                + (f" retry={navigation_error}" if navigation_error else "")
            )
            print(
                f"[muse-batch] Muse page not ready task={task_id} attempt={attempt}; {detail}",
                flush=True,
            )
            return False, detail
        except Exception as exc:
            navigation_error = navigation_error or f"{type(exc).__name__}: {str(exc)[:140]}"

    detail = (
        f"route={_muse_page_route(current_url)}"
        + (f" navigation={navigation_error}" if navigation_error else "")
    )
    print(
        f"[muse-batch] Muse page not ready task={task_id} attempt={attempt} {detail}",
        flush=True,
    )
    return False, detail


async def _navigate_muse_new_thread(page, task_id: str, attempt: int) -> tuple[bool, str]:
    """Bound renderer/locator stalls as well as navigation and composer waiting."""
    try:
        return await asyncio.wait_for(
            _navigate_muse_new_thread_with_deadline(page, task_id, attempt),
            timeout=MUSE_NEW_THREAD_LOAD_TIMEOUT_MS / 1000,
        )
    except asyncio.TimeoutError:
        seconds = MUSE_NEW_THREAD_LOAD_TIMEOUT_MS // 1000
        detail = (
            f"route={_muse_page_route(str(page.url or ''))} "
            f"navigation=page_ui=new_thread_composer_not_ready_after_{seconds}s"
        )
        print(f"[muse-batch] Muse new-thread load deadline reached task={task_id}; {detail}", flush=True)
        return False, detail


async def _navigate_muse_new_thread_with_deadline(page, task_id: str, attempt: int) -> tuple[bool, str]:
    """Wait for the new-thread composer within one shared, bounded load window."""
    navigation_error = ""
    goto_attempts = 0
    navigation_retried = False
    wait_seconds = MUSE_NEW_THREAD_LOAD_TIMEOUT_MS // 1000
    deadline = time.monotonic() + MUSE_NEW_THREAD_LOAD_TIMEOUT_MS / 1000
    current_url = str(page.url or "")
    if _muse_page_route(current_url) != _muse_page_route(MUSE_NEW_THREAD_URL):
        goto_attempts += 1
        first_navigation_timeout_ms = min(
            30_000,
            max(1, int((deadline - time.monotonic()) * 1000)),
        )
        try:
            await page.goto(
                MUSE_NEW_THREAD_URL,
                # Reserve part of the shared wait window for a single retry
                # when the network closes the request without a response.
                wait_until="commit",
                timeout=first_navigation_timeout_ms,
            )
        except Exception as exc:
            navigation_error = f"{type(exc).__name__}: {str(exc)[:140]}"
            error_text = str(exc).casefold()
            transient_empty_response = any(
                marker in error_text
                for marker in (
                    "net::err_empty_response",
                    "net::err_connection_closed",
                    "net::err_connection_reset",
                    "net::err_tunnel_connection_failed",
                )
            )
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            retry_delay_ms = MUSE_NEW_THREAD_NAVIGATION_RETRY_DELAY_MS
            if (
                transient_empty_response
                and remaining_ms > retry_delay_ms + 1_000
            ):
                print(
                    f"[muse-batch] Muse new-thread navigation returned an empty response "
                    f"task={task_id}; one retry in {retry_delay_ms}ms within the {wait_seconds}s window",
                    flush=True,
                )
                await page.wait_for_timeout(min(retry_delay_ms, remaining_ms))
                current_url = str(page.url or "")
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if (
                    _muse_page_route(current_url) != _muse_page_route(MUSE_NEW_THREAD_URL)
                    and remaining_ms > 0
                ):
                    try:
                        goto_attempts += 1
                        navigation_retried = True
                        await page.goto(
                            MUSE_NEW_THREAD_URL,
                            wait_until="commit",
                            timeout=max(1, remaining_ms),
                        )
                        navigation_error = ""
                    except Exception as retry_exc:
                        navigation_error = (
                            f"{type(retry_exc).__name__}: {str(retry_exc)[:140]}"
                        )

    try:
        email_input = page.locator(
            "input[type='email'], input[inputmode='email'], "
            "input[aria-label*='email' i], input[placeholder*='email' i]"
        )
        while time.monotonic() < deadline:
            current_url = str(page.url or "")
            if _is_muse_auth_redirect_url(current_url):
                print(
                    f"[muse-batch] opened Muse new-thread page task={task_id} "
                    f"attempt={attempt} route={_muse_page_route(current_url)} "
                    f"goto_attempts={goto_attempts} composer=False login_screen=True",
                    flush=True,
                )
                return True, ""
            if _is_muse_site_url(current_url):
                try:
                    raw_body_text = await page.evaluate(
                        "() => document.body?.innerText || ''"
                    )
                except Exception as exc:
                    navigation_error = f"{type(exc).__name__}: {str(exc)[:140]}"
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        break
                    await page.wait_for_timeout(min(250, remaining_ms))
                    continue
                body_text = re.sub(r"\s+", " ", str(raw_body_text or "")).strip().casefold()
                _check_muse_disconnected_screen(body_text)
                if (
                    len(body_text) <= 180
                    and "something went wrong" in body_text
                    and "try again" in body_text
                ):
                    navigation_error = "page_error=Something went wrong; retry navigation required"
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    # A failed SPA shell can keep /thread/new in the address
                    # bar forever. Revisit that route once on this profile;
                    # a matching URL alone must not suppress recovery.
                    if (
                        not navigation_retried
                        and remaining_ms > MUSE_NEW_THREAD_NAVIGATION_RETRY_DELAY_MS + 1_000
                    ):
                        navigation_retried = True
                        await page.wait_for_timeout(MUSE_NEW_THREAD_NAVIGATION_RETRY_DELAY_MS)
                        remaining_ms = int((deadline - time.monotonic()) * 1000)
                        if remaining_ms <= 0:
                            break
                        goto_attempts += 1
                        try:
                            await page.goto(
                                MUSE_NEW_THREAD_URL, wait_until="commit",
                                timeout=min(30_000, max(1, remaining_ms)),
                            )
                            navigation_error = ""
                        except Exception as exc:
                            navigation_error = f"{type(exc).__name__}: {str(exc)[:140]}"
                        continue
                else:
                    login_visible = _muse_login_screen_visible(body_text)
                    if not login_visible:
                        for index in range(await email_input.count()):
                            try:
                                if await email_input.nth(index).is_visible():
                                    login_visible = True
                                    break
                            except Exception:
                                continue
                    composer = (
                        await _visible_composer(page, wait_timeout_ms=0)
                        if not login_visible
                        else None
                    )
                    on_new_thread = (
                        _muse_page_route(current_url)
                        == _muse_page_route(MUSE_NEW_THREAD_URL)
                    )
                    if login_visible or (composer is not None and on_new_thread):
                        print(
                            f"[muse-batch] opened Muse new-thread page task={task_id} "
                            f"attempt={attempt} route={_muse_page_route(current_url)} "
                            f"goto_attempts={goto_attempts} "
                            f"composer={composer is not None} login_screen={login_visible}",
                            flush=True,
                        )
                        return True, ""
                    if composer is not None and not on_new_thread:
                        navigation_error = (
                            "page_ui=composer_visible_on_wrong_route:"
                            f"{_muse_page_route(current_url)}"
                        )
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            await page.wait_for_timeout(min(250, remaining_ms))
    except MuseProfileDisconnectedError:
        raise
    except Exception as exc:
        navigation_error = navigation_error or f"{type(exc).__name__}: {str(exc)[:140]}"

    current_url = str(page.url or "")
    if not navigation_error:
        navigation_error = f"page_ui=new_thread_composer_not_ready_after_{wait_seconds}s"
    detail = (
        f"route={_muse_page_route(current_url)}"
        + (f" navigation={navigation_error}" if navigation_error else "")
    )
    print(
        f"[muse-batch] Muse new-thread page not ready task={task_id} "
        f"attempt={attempt} {detail}",
        flush=True,
    )
    return False, detail


def _is_capturable_video_response(
    status: int,
    url: str,
    content_type: str = "",
    content_length: str | int | None = None,
) -> bool:
    """Return True for HTTP 200/206 video responses large enough to be generated clips."""
    if int(status or 0) not in {200, 206}:
        return False
    raw_url = str(url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return False
    ctype = str(content_type or "").strip().lower()
    path = urlparse(raw_url).path.lower()
    is_video = ctype.startswith("video/") or path.endswith((".mp4", ".webm", ".mov", ".m4v"))
    if not is_video:
        return False
    if content_length is not None and str(content_length).strip() != "":
        try:
            if int(str(content_length).strip()) < 250_000:
                return False
        except (TypeError, ValueError):
            pass
    return True


def _muse_login_screen_visible(body_text: str) -> bool:
    """Detect both fresh sign-in and saved-account 'Log into Muse' screens."""
    text = str(body_text or "").lower()
    if any(
        marker in text
        for marker in (
            "log in or create an account",
            "sign in to muse",
            "continue with google",
        )
    ):
        return True
    return "log into muse" in text and "use another account" in text


def _watch_muse_thread_url(page, task_id: str, on_conversation_url=None):
    """Persist concrete thread URLs immediately when Muse changes the page route."""
    if not on_conversation_url:
        return None

    last_url = ""

    def on_frame_navigated(frame):
        nonlocal last_url
        try:
            if frame.parent_frame is not None:
                return
            current_url = str(frame.url or "")
            if not _is_muse_specific_thread_url(current_url) or current_url == last_url:
                return
            last_url = current_url
            on_conversation_url(current_url)
            print(
                f"[muse-batch] observed Muse thread URL task={task_id} "
                f"route={_muse_page_route(current_url)}",
                flush=True,
            )
        except Exception as exc:
            print(
                f"[muse-batch] could not observe Muse thread URL task={task_id}: "
                f"{str(exc)[:140]}",
                flush=True,
            )

    try:
        page.on("framenavigated", on_frame_navigated)
        return on_frame_navigated
    except Exception as exc:
        print(
            f"[muse-batch] thread URL event listener unavailable task={task_id}: "
            f"{str(exc)[:140]}",
            flush=True,
        )
        return None


class MuseTaskQuotaExceeded(RuntimeError):
    """An API key reached its configured daily Muse task quota."""


class MusePendingTaskLimitExceeded(RuntimeError):
    """The Gateway's Muse queue has no remaining capacity."""


def _status_filter_clause(status: str | None) -> tuple[str | None, list[str]]:
    norm = str(status or "").strip().lower()
    if not norm or norm == "all":
        return None, []
    if norm in {"processing", "active"}:
        return "status IN ('queued', 'submitting', 'processing', 'downloading')", []
    if norm in {"completed", "failed", "cancelled", "queued", "submitting"}:
        return "status=?", [norm]
    return None, []


class MuseBatchStore:
    """Keep Muse tasks separate from Seedance tasks in the shared SQLite DB."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(
            db_path, timeout=30, check_same_thread=False
        )
        self._lock = threading.RLock()
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA cache_size=-32000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS muse_batch_tasks ("
            "id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, account TEXT NOT NULL, "
            "account_email TEXT NOT NULL, media_type TEXT NOT NULL, prompt TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'queued', result_url TEXT, error TEXT, "
            "created_at REAL NOT NULL, started_at REAL, finished_at REAL, "
            "owner_id TEXT, api_key_hash TEXT, api_key_name TEXT, "
            "client_concurrency_limit INTEGER DEFAULT 0, duration INTEGER, "
            "ratio TEXT DEFAULT '9:16', reference_images TEXT DEFAULT '[]', "
            "reference_image_names TEXT DEFAULT '[]', "
            "reference_image_mode TEXT DEFAULT 'none', "
            "character_color_description TEXT DEFAULT '', "
            "assignment_mode TEXT NOT NULL DEFAULT 'legacy', "
            "submission_state TEXT NOT NULL DEFAULT 'unknown', "
            "submitted_prompt TEXT, conversation_url TEXT, "
            "prompt_refusal_retry_count INTEGER NOT NULL DEFAULT 0, "
            "prompt_refusal_tried_accounts TEXT NOT NULL DEFAULT '[]', "
            "automatic_profile_retry_count INTEGER NOT NULL DEFAULT 0, "
            "automatic_profile_tried_accounts TEXT NOT NULL DEFAULT '[]', "
            "poll_recovery_count INTEGER NOT NULL DEFAULT 0, "
            "reference_image_retry_count INTEGER NOT NULL DEFAULT 0, "
            "reference_image_tried_accounts TEXT NOT NULL DEFAULT '[]', "
            "billing_reservation_id TEXT NOT NULL DEFAULT '', "
            "billing_job_id TEXT NOT NULL DEFAULT '', "
            "billing_quantity INTEGER NOT NULL DEFAULT 0, "
            "billing_chargeable INTEGER NOT NULL DEFAULT 1, "
            "billing_status TEXT NOT NULL DEFAULT '', "
            "reused_from_task_id TEXT, failure_code TEXT)"
        )
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(muse_batch_tasks)").fetchall()
        }
        for column, definition in (
            ("owner_id", "TEXT"),
            ("api_key_hash", "TEXT"),
            ("api_key_name", "TEXT"),
            ("client_concurrency_limit", "INTEGER DEFAULT 0"),
            ("duration", "INTEGER"),
            ("ratio", "TEXT DEFAULT '9:16'"),
            ("reference_images", "TEXT DEFAULT '[]'"),
            ("reference_image_names", "TEXT DEFAULT '[]'"),
            ("reference_image_mode", "TEXT DEFAULT 'none'"),
            ("character_color_description", "TEXT DEFAULT ''"),
            ("assignment_mode", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("submission_state", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("submitted_prompt", "TEXT"),
            ("conversation_url", "TEXT"),
            ("prompt_refusal_retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("prompt_refusal_tried_accounts", "TEXT NOT NULL DEFAULT '[]'"),
            ("automatic_profile_retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("automatic_profile_tried_accounts", "TEXT NOT NULL DEFAULT '[]'"),
            ("poll_recovery_count", "INTEGER NOT NULL DEFAULT 0"),
            ("reference_image_retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("reference_image_tried_accounts", "TEXT NOT NULL DEFAULT '[]'"),
            ("selected_artifact_label", "TEXT"),
            ("billing_reservation_id", "TEXT NOT NULL DEFAULT ''"),
            ("billing_job_id", "TEXT NOT NULL DEFAULT ''"),
            ("billing_quantity", "INTEGER NOT NULL DEFAULT 0"),
            ("billing_chargeable", "INTEGER NOT NULL DEFAULT 1"),
            ("billing_status", "TEXT NOT NULL DEFAULT ''"),
            ("failure_code", "TEXT"),
            ("reused_from_task_id", "TEXT"),
        ):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE muse_batch_tasks ADD COLUMN {column} {definition}")
        # Removed queue entries must remain available to credit settlement.
        # Keeping this ledger separate prevents queue reads/recovery from
        # displaying or scheduling a job that an administrator removed.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS muse_deleted_billing_tasks ("
            "id TEXT PRIMARY KEY, billing_job_id TEXT NOT NULL, owner_id TEXT, "
            "media_type TEXT NOT NULL, billing_status TEXT NOT NULL, "
            "created_at REAL NOT NULL, row_json TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_deleted_billing_group "
            "ON muse_deleted_billing_tasks(billing_job_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_deleted_billing_pending "
            "ON muse_deleted_billing_tasks(media_type, billing_status, owner_id, created_at)"
        )
        self._conn.execute(
            "UPDATE muse_batch_tasks SET automatic_profile_retry_count=prompt_refusal_retry_count "
            "WHERE automatic_profile_retry_count<prompt_refusal_retry_count"
        )
        self._conn.execute(
            "UPDATE muse_batch_tasks SET automatic_profile_tried_accounts=prompt_refusal_tried_accounts "
            "WHERE automatic_profile_tried_accounts='[]' AND prompt_refusal_tried_accounts<>'[]'"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_batch_created "
            "ON muse_batch_tasks(batch_id, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_status "
            "ON muse_batch_tasks(status, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_account_created "
            "ON muse_batch_tasks(account, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_owner_created "
            "ON muse_batch_tasks(owner_id, created_at DESC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_media_owner_created "
            "ON muse_batch_tasks(media_type, owner_id, created_at DESC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_muse_batch_tasks_key_created "
            "ON muse_batch_tasks(api_key_hash, created_at DESC)"
        )
        self._conn.execute(
            "UPDATE muse_batch_tasks SET submission_state='queued' "
            "WHERE status='queued' AND submission_state='unknown'"
        )
        self._conn.commit()

    @staticmethod
    def _serialize(row):
        if row is None:
            return None
        item = dict(row)
        item["created_at"] = float(item.get("created_at") or 0)
        item["started_at"] = float(item.get("started_at") or 0) or None
        item["finished_at"] = float(item.get("finished_at") or 0) or None
        for field in ("reference_images", "reference_image_names"):
            try:
                parsed = json.loads(item.get(field) or "[]")
            except (TypeError, json.JSONDecodeError):
                parsed = []
            item[field] = parsed if isinstance(parsed, list) else []
        item["duration"] = int(item["duration"]) if item.get("duration") else None
        item["ratio"] = str(item.get("ratio") or "9:16")
        item["reference_image_mode"] = str(item.get("reference_image_mode") or "none")
        item["character_color_description"] = str(item.get("character_color_description") or "")
        item["assignment_mode"] = str(item.get("assignment_mode") or "legacy")
        try:
            item["prompt_refusal_retry_count"] = max(
                0, int(item.get("prompt_refusal_retry_count") or 0)
            )
        except (TypeError, ValueError):
            item["prompt_refusal_retry_count"] = 0
        try:
            tried_accounts = json.loads(item.get("prompt_refusal_tried_accounts") or "[]")
        except (TypeError, json.JSONDecodeError):
            tried_accounts = []
        item["prompt_refusal_tried_accounts"] = (
            list(dict.fromkeys(str(value).strip() for value in tried_accounts if str(value).strip()))
            if isinstance(tried_accounts, list) else []
        )
        try:
            item["automatic_profile_retry_count"] = max(
                0, int(item.get("automatic_profile_retry_count") or 0)
            )
        except (TypeError, ValueError):
            item["automatic_profile_retry_count"] = 0
        try:
            automatic_tried = json.loads(item.get("automatic_profile_tried_accounts") or "[]")
        except (TypeError, json.JSONDecodeError):
            automatic_tried = []
        item["automatic_profile_tried_accounts"] = (
            list(dict.fromkeys(str(value).strip() for value in automatic_tried if str(value).strip()))
            if isinstance(automatic_tried, list) else []
        )
        try:
            item["reference_image_retry_count"] = max(
                0, int(item.get("reference_image_retry_count") or 0)
            )
        except (TypeError, ValueError):
            item["reference_image_retry_count"] = 0
        try:
            item["poll_recovery_count"] = max(
                0, int(item.get("poll_recovery_count") or 0)
            )
        except (TypeError, ValueError):
            item["poll_recovery_count"] = 0
        try:
            reference_image_tried = json.loads(item.get("reference_image_tried_accounts") or "[]")
        except (TypeError, json.JSONDecodeError):
            reference_image_tried = []
        item["reference_image_tried_accounts"] = (
            list(dict.fromkeys(
                str(value).strip() for value in reference_image_tried if str(value).strip()
            ))
            if isinstance(reference_image_tried, list) else []
        )
        return item

    def create_many(
        self,
        rows: list[dict],
        *,
        max_pending: int = 0,
        daily_limit: int = 0,
        api_key_hash: str | None = None,
        owner_id: str | None = None,
    ):
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        if not rows:
            return
        now = time.time()
        with self._lock, self._conn:
            if max_pending > 0:
                pending = self._conn.execute(
                    "SELECT COUNT(*) FROM muse_batch_tasks "
                    "WHERE status IN ('queued','submitting','processing')"
                ).fetchone()[0]
                if pending + len(rows) > max_pending:
                    raise MusePendingTaskLimitExceeded(
                        f"Muse queue has reached server limit ({max_pending} tasks); "
                        f"remaining capacity is {max(0, max_pending - pending)}"
                    )
            if daily_limit > 0 and api_key_hash:
                day = time.strftime("%Y-%m-%d", time.localtime(now))
                used = self._conn.execute(
                    "SELECT COUNT(*) FROM muse_batch_tasks "
                    "WHERE api_key_hash=? AND date(created_at,'unixepoch','localtime')=?",
                    (api_key_hash, day),
                ).fetchone()[0]
                if used + len(rows) > daily_limit:
                    raise MuseTaskQuotaExceeded(
                        f"API Key daily quota exceeded ({daily_limit} tasks)"
                    )
            self._conn.executemany(
                "INSERT INTO muse_batch_tasks "
                "(id, batch_id, account, account_email, media_type, prompt, status, created_at, "
                "owner_id, api_key_hash, api_key_name, client_concurrency_limit, duration, ratio, "
                "reference_images, reference_image_names, reference_image_mode, character_color_description, "
                "assignment_mode, submission_state, billing_reservation_id, billing_job_id, "
                "billing_quantity, billing_chargeable, billing_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)",
                [
                    (
                        row["id"], row["batch_id"], row["account"], row["account_email"],
                        row["media_type"], row["prompt"], now,
                        row.get("owner_id", owner_id),
                        row.get("api_key_hash", api_key_hash),
                        row.get("api_key_name"),
                        max(0, int(row.get("client_concurrency_limit") or 0)),
                        int(row["duration"]) if row.get("duration") else None,
                        str(row.get("ratio") or "9:16"),
                        json.dumps(row.get("reference_images") or [], ensure_ascii=False),
                        json.dumps(row.get("reference_image_names") or [], ensure_ascii=False),
                        str(row.get("reference_image_mode") or "none"),
                        str(row.get("character_color_description") or "")[:800],
                        str(row.get("assignment_mode") or "legacy"),
                        str(row.get("billing_reservation_id") or ""),
                        str(row.get("billing_job_id") or ""),
                        max(0, int(row.get("billing_quantity") or 0)),
                        1 if row.get("billing_chargeable") is not False else 0,
                        "reserved" if row.get("billing_reservation_id") else "",
                    )
                    for row in rows
                ],
            )

    def update(self, task_id: str, **values):
        allowed = {
            "prompt", "status", "result_url", "error", "started_at", "finished_at",
            "account", "account_email", "submission_state", "submitted_prompt",
            "conversation_url", "prompt_refusal_retry_count",
            "prompt_refusal_tried_accounts", "automatic_profile_retry_count",
            "automatic_profile_tried_accounts", "poll_recovery_count",
            "selected_artifact_label", "failure_code",
            "billing_reservation_id", "billing_job_id", "billing_quantity",
            "billing_chargeable", "billing_status",
        }
        values = dict(values)
        if values.get("status") == "completed":
            values.setdefault("submission_state", "completed")
        elif values.get("status") == "failed":
            values.setdefault("submission_state", "failed")
        fields = [(key, value) for key, value in values.items() if key in allowed]
        if not fields:
            return
        assignments = ", ".join(f"{key}=?" for key, _ in fields)
        where_clause = "WHERE id=?"
        if values.get("status") != "cancelled":
            # A worker may finish or report an error just as the user stops
            # the task. Never let that late result replace the durable cancel.
            where_clause += " AND status!='cancelled'"
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE muse_batch_tasks SET {assignments} {where_clause}",
                [value for _, value in fields] + [task_id],
            )

    def increment_poll_recovery_count(self, task_id: str) -> int | None:
        """Count one failed poll-only attempt without racing another worker."""
        task_id = str(task_id or "").strip()
        if not task_id:
            return None
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, poll_recovery_count FROM muse_batch_tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if not row or row["status"] not in {"submitting", "processing"}:
                return None
            try:
                count = max(0, int(row["poll_recovery_count"] or 0))
            except (TypeError, ValueError):
                count = 0
            next_count = count + 1
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET poll_recovery_count=? WHERE id=? "
                "AND status IN ('submitting','processing') AND poll_recovery_count=?",
                (next_count, task_id, count),
            )
            return next_count if int(cursor.rowcount or 0) == 1 else None

    def cancel_active(self, task_id: str, error: str = "Đã dừng bởi người dùng"):
        """Atomically stop a pending Muse task and return its previous state."""
        task_id = str(task_id or "").strip()
        if not task_id:
            return None
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE id=? "
                "AND status IN ('queued','submitting','processing')",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='cancelled', submission_state='cancelled', "
                "error=?, failure_code='CANCELLED', finished_at=? WHERE id=? "
                "AND status IN ('queued','submitting','processing')",
                (str(error or "Đã dừng bởi người dùng")[:500], time.time(), task_id),
            )
            if int(cursor.rowcount or 0) != 1:
                return None
        return self._serialize(row)

    def retry_after_provider_error(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        *,
        reason: str,
        allow_legacy_failed: bool = False,
    ) -> bool:
        """Queue one safe retry on another profile after a terminal Muse result.

        The counter and tried-profile list live with the task so a Gateway
        restart cannot grant the task another automatic retry.
        """
        if reason not in {"prompt_refusal", "stalled_artifact"}:
            return False
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, media_type, error, prompt_refusal_retry_count, "
                "prompt_refusal_tried_accounts, automatic_profile_retry_count, "
                "automatic_profile_tried_accounts, failure_code "
                "FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            status = str(row["status"] or "")
            can_retry_active = status in {"submitting", "processing"}
            old_error = str(row["error"] or "").casefold()
            failure_code = str(row["failure_code"] or "")
            legacy_refusal = (
                allow_legacy_failed
                and status == "failed"
                and str(row["media_type"] or "") in {"video", "image"}
                and (
                    "muse từ chối prompt" in old_error
                    or failure_code == "PROMPT_CONTENT_REFUSED"
                )
            )
            if not can_retry_active and not legacy_refusal:
                return False
            try:
                refusal_retry_count = max(0, int(row["prompt_refusal_retry_count"] or 0))
            except (TypeError, ValueError):
                refusal_retry_count = 0
            try:
                automatic_retry_count = max(0, int(row["automatic_profile_retry_count"] or 0))
            except (TypeError, ValueError):
                automatic_retry_count = 0
            retry_count = max(refusal_retry_count, automatic_retry_count)
            if retry_count >= 1:
                return False
            try:
                refusal_tried = json.loads(row["prompt_refusal_tried_accounts"] or "[]")
            except (TypeError, json.JSONDecodeError):
                refusal_tried = []
            try:
                automatic_tried = json.loads(row["automatic_profile_tried_accounts"] or "[]")
            except (TypeError, json.JSONDecodeError):
                automatic_tried = []
            tried_accounts = [
                *(refusal_tried if isinstance(refusal_tried, list) else []),
                *(automatic_tried if isinstance(automatic_tried, list) else []),
            ]
            tried_accounts = list(dict.fromkeys(
                str(value).strip() for value in [*tried_accounts, expected_account]
                if str(value).strip()
            ))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, error=?, failure_code=NULL, started_at=NULL, finished_at=NULL, "
                "automatic_profile_retry_count=1, automatic_profile_tried_accounts=?, "
                "prompt_refusal_retry_count=?, prompt_refusal_tried_accounts=? "
                "WHERE id=? AND account=? AND status=? AND automatic_profile_retry_count=? "
                "AND prompt_refusal_retry_count=?",
                (
                    next_account,
                    next_email,
                    "Muse hiển thị thẻ video nhưng tệp MP4 không sẵn sàng tải về; đang tự động thử lại 1 lần trên profile Muse khác."
                    if reason == "stalled_artifact"
                    else "Muse từ chối prompt ở profile trước; đang thử một lần trên profile Muse khác.",
                    json.dumps(tried_accounts, ensure_ascii=False),
                    1 if reason == "prompt_refusal" else refusal_retry_count,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    status,
                    automatic_retry_count,
                    refusal_retry_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_prompt_refusal(self, task_id, expected_account, next_account, next_email, **options):
        return self.retry_after_provider_error(
            task_id, expected_account, next_account, next_email,
            reason="prompt_refusal", **options,
        )

    def requeue_chat_switcher_failure(self, task_id: str, expected_account: str) -> bool:
        """Retry a legacy or new-thread navigation failure; no prompt was sent."""
        expected_account = str(expected_account or "").strip()
        if not expected_account:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, submission_state, submitted_prompt, conversation_url, "
                "error, failure_code, automatic_profile_retry_count, prompt_refusal_retry_count "
                "FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["status"] or "") != "failed":
                return False
            if str(row["account"] or "") != expected_account:
                return False
            if str(row["submission_state"] or "") != "failed":
                return False
            if row["submitted_prompt"] or row["conversation_url"]:
                return False
            error_text = str(row["error"] or "").casefold()
            if (
                str(row["failure_code"] or "") != "MUSE_CHAT_MENU_UNAVAILABLE"
                and "không tìm thấy menu chat của muse (hatch-chat-switcher-trigger)" not in error_text
                and MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE.casefold() not in error_text
            ):
                return False
            if max(
                int(row["automatic_profile_retry_count"] or 0),
                int(row["prompt_refusal_retry_count"] or 0),
            ) >= 1:
                return False
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "error='Đang thử lại trang thread mới của Muse trên profile ban đầu; prompt chưa được gửi.', "
                "started_at=NULL, finished_at=NULL, failure_code=NULL "
                "WHERE id=? AND account=? AND status='failed' AND submission_state='failed' "
                "AND submitted_prompt IS NULL AND conversation_url IS NULL",
                (str(task_id), expected_account),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_chat_switcher_failure(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        *,
        max_retries: int = 1,
        error_message: str = "Menu Chat Muse chưa khả dụng; đang thử profile Muse khác. Prompt chưa được gửi.",
    ) -> bool:
        """Move an unsent job to another profile if Muse's new-thread route fails."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, submission_state, submitted_prompt, conversation_url, "
                "automatic_profile_retry_count, prompt_refusal_retry_count, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts "
                "FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            if not (
                str(row["status"] or "") == "submitting"
                and str(row["submission_state"] or "") == "preparing"
                and not row["submitted_prompt"]
                and not row["conversation_url"]
            ):
                return False
            automatic_count = max(0, int(row["automatic_profile_retry_count"] or 0))
            refusal_count = max(0, int(row["prompt_refusal_retry_count"] or 0))
            try:
                retry_limit = max(1, int(max_retries))
            except (TypeError, ValueError):
                retry_limit = 1
            current_retry_count = max(automatic_count, refusal_count)
            if current_retry_count >= retry_limit:
                return False
            tried_accounts = []
            for field in ("automatic_profile_tried_accounts", "prompt_refusal_tried_accounts"):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(str(value).strip() for value in values if str(value).strip())
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, "
                "error=?, "
                "failure_code=NULL, started_at=NULL, finished_at=NULL, "
                "automatic_profile_retry_count=?, automatic_profile_tried_accounts=? "
                "WHERE id=? AND account=? AND status='submitting' AND submission_state='preparing' "
                "AND automatic_profile_retry_count=? AND prompt_refusal_retry_count=? "
                "AND submitted_prompt IS NULL AND conversation_url IS NULL",
                (
                    next_account,
                    next_email,
                    str(error_message or "Menu Chat Muse chưa khả dụng; đang thử profile Muse khác. Prompt chưa được gửi.")[:500],
                    current_retry_count + 1,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    automatic_count,
                    refusal_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_before_prompt_send(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        reason: str,
        *,
        max_retries: int = 1,
    ) -> bool:
        """Move a verified-unsent task to one different eligible profile."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, submission_state, account, submitted_prompt, conversation_url, "
                "automatic_profile_retry_count, prompt_refusal_retry_count, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts, "
                "reference_image_tried_accounts FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            state = (str(row["status"] or ""), str(row["submission_state"] or ""))
            if state not in {("queued", "queued"), ("submitting", "preparing")}:
                return False
            if row["submitted_prompt"] or row["conversation_url"]:
                return False
            automatic_count = max(0, int(row["automatic_profile_retry_count"] or 0))
            refusal_count = max(0, int(row["prompt_refusal_retry_count"] or 0))
            try:
                retry_limit = max(1, int(max_retries))
            except (TypeError, ValueError):
                retry_limit = 1
            current_retry_count = max(automatic_count, refusal_count)
            if current_retry_count >= retry_limit:
                return False

            tried_accounts = []
            for field in (
                "automatic_profile_tried_accounts",
                "prompt_refusal_tried_accounts",
                "reference_image_tried_accounts",
            ):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(
                        str(value).strip() for value in values if str(value).strip()
                    )
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, error=?, failure_code=NULL, started_at=NULL, "
                "finished_at=NULL, automatic_profile_retry_count=?, "
                "automatic_profile_tried_accounts=? WHERE id=? AND account=? "
                "AND status=? AND submission_state=? "
                "AND automatic_profile_retry_count=? AND prompt_refusal_retry_count=? "
                "AND COALESCE(submitted_prompt,'')='' AND COALESCE(conversation_url,'')=''",
                (
                    next_account,
                    next_email,
                    str(reason or "Đang thử một lần trên profile Muse khác. Prompt chưa được gửi.")[:500],
                    current_retry_count + 1,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    state[0],
                    state[1],
                    automatic_count,
                    refusal_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_missing_thread_url(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
    ) -> bool:
        """Queue one profile rotation after a generated artifact has no saved Muse thread URL."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, submission_state, submitted_prompt, conversation_url, "
                "result_url, automatic_profile_retry_count, prompt_refusal_retry_count, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts, "
                "reference_image_tried_accounts FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            state = (str(row["status"] or ""), str(row["submission_state"] or ""))
            if state not in {
                ("submitting", "sending"),
                ("processing", "sent"),
                ("processing", "polling"),
            }:
                return False
            if (
                not row["submitted_prompt"]
                or row["conversation_url"]
                or row["result_url"]
            ):
                return False
            automatic_count = max(0, int(row["automatic_profile_retry_count"] or 0))
            refusal_count = max(0, int(row["prompt_refusal_retry_count"] or 0))
            if max(automatic_count, refusal_count) >= 1:
                return False

            tried_accounts = []
            for field in (
                "automatic_profile_tried_accounts",
                "prompt_refusal_tried_accounts",
                "reference_image_tried_accounts",
            ):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(
                        str(value).strip() for value in values if str(value).strip()
                    )
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, "
                "error='Muse chưa cung cấp URL hội thoại; đang tạo lại một lần trên profile Muse khác.', "
                "failure_code=NULL, started_at=NULL, finished_at=NULL, "
                "automatic_profile_retry_count=1, automatic_profile_tried_accounts=? "
                "WHERE id=? AND account=? AND status=? AND submission_state=? "
                "AND automatic_profile_retry_count=? AND prompt_refusal_retry_count=? "
                "AND submitted_prompt IS NOT NULL AND conversation_url IS NULL AND result_url IS NULL",
                (
                    next_account,
                    next_email,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    state[0],
                    state[1],
                    automatic_count,
                    refusal_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_profile_restriction(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
        error_message: str = "Muse đã từ chối do giới hạn khu vực; đang thử profile Muse khác.",
        *,
        max_retries: int = 1,
    ) -> bool:
        """Requeue an explicitly refused submission on an untried account."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, submission_state, submitted_prompt, conversation_url, "
                "selected_artifact_label, result_url, automatic_profile_retry_count, prompt_refusal_retry_count, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts, "
                "reference_image_tried_accounts "
                "FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            if not (
                str(row["status"] or "") == "processing"
                and str(row["submission_state"] or "") in {"sent", "polling"}
                and row["submitted_prompt"]
                and row["conversation_url"]
                and not row["selected_artifact_label"]
                and not row["result_url"]
            ):
                return False
            automatic_count = max(0, int(row["automatic_profile_retry_count"] or 0))
            refusal_count = max(0, int(row["prompt_refusal_retry_count"] or 0))
            try:
                retry_limit = max(1, int(max_retries))
            except (TypeError, ValueError):
                retry_limit = 1
            current_retry_count = max(automatic_count, refusal_count)
            if current_retry_count >= retry_limit:
                return False
            tried_accounts = []
            for field in (
                "automatic_profile_tried_accounts",
                "prompt_refusal_tried_accounts",
                "reference_image_tried_accounts",
            ):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(str(value).strip() for value in values if str(value).strip())
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, "
                "error=?, "
                "failure_code=NULL, started_at=NULL, finished_at=NULL, poll_recovery_count=0, "
                "automatic_profile_retry_count=?, automatic_profile_tried_accounts=? "
                "WHERE id=? AND account=? AND status='processing' "
                "AND submission_state IN ('sent','polling') "
                "AND automatic_profile_retry_count=? AND prompt_refusal_retry_count=? "
                "AND submitted_prompt IS NOT NULL AND conversation_url IS NOT NULL "
                "AND selected_artifact_label IS NULL AND COALESCE(result_url, '')=''",
                (
                    next_account,
                    next_email,
                    str(error_message or "Muse báo profile bị chặn; đang thử profile Muse khác.")[:500],
                    current_retry_count + 1,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    automatic_count,
                    refusal_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_reference_image_refusal(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
    ) -> bool:
        """Retry on another profile after Muse confirms no video was made
        because it could not open a supplied reference image.

        This failure gets its own bounded retry budget so an earlier
        menu/region/profile rotation does not consume recovery for an unrelated
        image-loading failure.
        """
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, media_type, submission_state, submitted_prompt, "
                "conversation_url, selected_artifact_label, result_url, "
                "reference_image_retry_count, reference_image_tried_accounts, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts "
                "FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            if not (
                str(row["status"] or "") == "processing"
                and str(row["media_type"] or "") == "video"
                and str(row["submission_state"] or "") in {"sent", "polling"}
                and row["submitted_prompt"]
                and _is_muse_thread_url(str(row["conversation_url"] or ""))
                and not row["selected_artifact_label"]
                and not row["result_url"]
            ):
                return False
            try:
                retry_count = max(0, int(row["reference_image_retry_count"] or 0))
            except (TypeError, ValueError):
                retry_count = 0
            if retry_count >= MUSE_REFERENCE_IMAGE_RETRY_LIMIT:
                return False

            tried_accounts = []
            for field in (
                "reference_image_tried_accounts",
                "automatic_profile_tried_accounts",
                "prompt_refusal_tried_accounts",
            ):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(
                        str(value).strip() for value in values if str(value).strip()
                    )
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, error=?, failure_code=NULL, "
                "started_at=NULL, finished_at=NULL, reference_image_retry_count=?, "
                "reference_image_tried_accounts=? "
                "WHERE id=? AND account=? AND status='processing' "
                "AND submission_state IN ('sent','polling') "
                "AND reference_image_retry_count=? AND submitted_prompt IS NOT NULL "
                "AND conversation_url IS NOT NULL AND selected_artifact_label IS NULL "
                "AND result_url IS NULL",
                (
                    next_account,
                    next_email,
                    "Muse không mở được ảnh tham chiếu và xác nhận chưa tạo video; "
                    "đang thử một lần bằng profile khác.",
                    retry_count + 1,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    retry_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def retry_after_upstream_generation_failure(
        self,
        task_id: str,
        expected_account: str,
        next_account: str,
        next_email: str,
    ) -> bool:
        """Retry once on another profile after a confirmed upstream failure with no artifact."""
        expected_account = str(expected_account or "").strip()
        next_account = str(next_account or "").strip()
        next_email = str(next_email or "").strip()
        if not expected_account or not next_account or next_account == expected_account or not next_email:
            return False
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, account, media_type, submission_state, submitted_prompt, "
                "conversation_url, selected_artifact_label, result_url, automatic_profile_retry_count, "
                "prompt_refusal_retry_count, "
                "automatic_profile_tried_accounts, prompt_refusal_tried_accounts, "
                "reference_image_tried_accounts FROM muse_batch_tasks WHERE id=?",
                (str(task_id),),
            ).fetchone()
            if not row or str(row["account"] or "") != expected_account:
                return False
            if not (
                str(row["status"] or "") == "processing"
                and str(row["media_type"] or "") == "video"
                and str(row["submission_state"] or "") in {"sent", "polling"}
                and row["submitted_prompt"]
                and _is_muse_thread_url(str(row["conversation_url"] or ""))
                and not row["selected_artifact_label"]
                and not row["result_url"]
            ):
                return False
            try:
                retry_count = max(
                    0,
                    int(row["automatic_profile_retry_count"] or 0),
                    int(row["prompt_refusal_retry_count"] or 0),
                )
            except (TypeError, ValueError):
                retry_count = 0
            if retry_count >= 1:
                return False

            tried_accounts = []
            for field in (
                "automatic_profile_tried_accounts",
                "prompt_refusal_tried_accounts",
                "reference_image_tried_accounts",
            ):
                try:
                    values = json.loads(row[field] or "[]")
                except (TypeError, json.JSONDecodeError):
                    values = []
                if isinstance(values, list):
                    tried_accounts.extend(str(value).strip() for value in values if str(value).strip())
            tried_accounts = list(dict.fromkeys([*tried_accounts, expected_account]))
            if next_account in tried_accounts:
                return False
            tried_accounts.append(next_account)
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                "account=?, account_email=?, submitted_prompt=NULL, conversation_url=NULL, "
                "selected_artifact_label=NULL, result_url=NULL, "
                "error='Muse xác nhận lỗi upstream và chưa tạo file; đang thử một lần trên profile khác.', "
                "failure_code=NULL, started_at=NULL, finished_at=NULL, "
                "automatic_profile_retry_count=1, automatic_profile_tried_accounts=? "
                "WHERE id=? AND account=? AND status='processing' "
                "AND submission_state IN ('sent','polling') "
                "AND automatic_profile_retry_count=? AND submitted_prompt IS NOT NULL "
                "AND conversation_url IS NOT NULL AND selected_artifact_label IS NULL "
                "AND result_url IS NULL",
                (
                    next_account,
                    next_email,
                    json.dumps(tried_accounts, ensure_ascii=False),
                    str(task_id),
                    expected_account,
                    retry_count,
                ),
            )
            return int(cursor.rowcount or 0) == 1

    def claim_for_account(self, task_id: str, account: str) -> bool:
        """Atomically reserve a profile for one queued Muse task across both media types."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='submitting', submission_state='preparing', "
                "submitted_prompt=NULL, conversation_url=NULL, selected_artifact_label=NULL, error='', started_at=? "
                "WHERE id=? AND account=? AND status='queued' AND NOT EXISTS ("
                "SELECT 1 FROM muse_batch_tasks active WHERE active.account=? "
                "AND active.id<>? AND active.status IN ('submitting','processing'))",
                (time.time(), str(task_id), str(account), str(account), str(task_id)),
            )
        return int(cursor.rowcount or 0) == 1

    def mark_submission_sending(self, task_id: str, submitted_prompt: str, conversation_url: str):
        """Persist the exact prompt and conversation before the UI send action."""
        route = str(conversation_url or "")[:2000]
        if not _is_muse_specific_thread_url(route):
            route = ""
        now = time.time()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET submission_state='sending', submitted_prompt=?, "
                "conversation_url=?, started_at=?, error='' WHERE id=? AND status='submitting'",
                (str(submitted_prompt or ''), route or None, now, str(task_id)),
            )
        return int(cursor.rowcount or 0) == 1

    def mark_prompt_sent(self, task_id: str, conversation_url: str | None = None):
        """Move to pollable state and persist Muse's conversation route after acceptance."""
        now = time.time()
        with self._lock, self._conn:
            if _is_muse_specific_thread_url(conversation_url):
                cursor = self._conn.execute(
                    "UPDATE muse_batch_tasks SET status='processing', submission_state='sent', "
                    "conversation_url=?, started_at=COALESCE(started_at, ?), error='' WHERE id=? AND status='submitting' "
                    "AND submission_state='sending'",
                    (str(conversation_url)[:2000], now, str(task_id)),
                )
            else:
                cursor = self._conn.execute(
                    "UPDATE muse_batch_tasks SET status='processing', submission_state='sent', "
                    "started_at=COALESCE(started_at, ?), error='' WHERE id=? AND status='submitting' AND submission_state='sending'",
                    (now, str(task_id)),
                )
        return int(cursor.rowcount or 0) == 1

    def update_conversation_url(self, task_id: str, conversation_url: str):
        """Persist a thread route while preparing, submitting, or polling a task."""
        if not _is_muse_specific_thread_url(conversation_url):
            return False
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET conversation_url=? WHERE id=? "
                "AND ((status='submitting' AND submission_state IN ('preparing','sending')) "
                "OR (status='processing' AND submission_state IN ('sent','polling'))) ",
                (str(conversation_url)[:2000], str(task_id)),
            )
        return int(cursor.rowcount or 0) == 1

    def mark_selected_artifact(self, task_id: str, label: str):
        """Persist the exact Muse artifact chosen for a task's prompt turn."""
        value = str(label or "").strip()[:500]
        if not value:
            return False
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET selected_artifact_label=? WHERE id=? "
                "AND status IN ('submitting','processing')",
                (value, str(task_id)),
            )
        return int(cursor.rowcount or 0) == 1

    def get(self, task_id: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE id=?", (task_id,)
            ).fetchone()
        return self._serialize(row)

    def batch(self, batch_id: str):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE batch_id=? ORDER BY created_at, rowid",
                (batch_id,),
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def get_for_client(self, task_id: str, api_key_hash: str | None, owner_id: str | None = None):
        with self._lock:
            if owner_id:
                row = self._conn.execute(
                    "SELECT * FROM muse_batch_tasks WHERE id=? AND owner_id=?",
                    (task_id, owner_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM muse_batch_tasks WHERE id=? AND api_key_hash=?",
                    (task_id, api_key_hash),
                ).fetchone()
        return self._serialize(row)

    def batch_for_client(self, batch_id: str, api_key_hash: str | None, owner_id: str | None = None):
        with self._lock:
            if owner_id:
                rows = self._conn.execute(
                    "SELECT * FROM muse_batch_tasks WHERE batch_id=? AND owner_id=? "
                    "ORDER BY created_at, rowid",
                    (batch_id, owner_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM muse_batch_tasks WHERE batch_id=? AND api_key_hash=? "
                    "ORDER BY created_at, rowid",
                    (batch_id, api_key_hash),
                ).fetchall()
        return [self._serialize(row) for row in rows]

    _COMPACT_RECENT_COLUMNS = (
        "id, batch_id, account, account_email, media_type, "
        "substr(prompt, 1, 260) AS prompt, '' AS submitted_prompt, "
        "status, result_url, error, failure_code, "
        "created_at, started_at, finished_at, "
        "owner_id, duration, ratio, reference_images, "
        "'[]' AS reference_image_names, reference_image_mode, "
        "'' AS character_color_description, assignment_mode, submission_state, "
        "conversation_url, prompt_refusal_retry_count, prompt_refusal_tried_accounts, "
        "automatic_profile_retry_count, automatic_profile_tried_accounts, "
        "poll_recovery_count, reference_image_retry_count, reference_image_tried_accounts, "
        "selected_artifact_label, billing_reservation_id, billing_job_id, "
        "billing_quantity, billing_chargeable, billing_status, reused_from_task_id"
    )

    def recent(
        self,
        limit: int = 100,
        owner_id: str | None = None,
        media_type: str | None = None,
        offset: int = 0,
        status: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
        compact: bool = False,
    ):
        page_limit = max(1, min(500, int(limit)))
        page_offset = max(0, int(offset or 0))
        conditions = []
        params = []
        if owner_id == "unassigned":
            conditions.append("(owner_id IS NULL OR owner_id='')")
        elif owner_id:
            conditions.append("owner_id=?")
            params.append(owner_id)
        if media_type:
            conditions.append("media_type=?")
            params.append(media_type)
        status_clause, status_params = _status_filter_clause(status)
        if status_clause:
            conditions.append(status_clause)
            params.extend(status_params)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 4)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        params.extend([page_limit, page_offset])
        select_cols = self._COMPACT_RECENT_COLUMNS if compact else "*"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {select_cols} FROM muse_batch_tasks" + where +
                " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def status_counts(
        self,
        owner_id: str | None = None,
        media_type: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
    ) -> dict[str, int]:
        conditions = []
        params = []
        if owner_id == "unassigned":
            conditions.append("(owner_id IS NULL OR owner_id='')")
        elif owner_id:
            conditions.append("owner_id=?")
            params.append(owner_id)
        if media_type:
            conditions.append("media_type=?")
            params.append(media_type)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 4)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        counts = {
            "total": 0,
            "queued": 0,
            "submitting": 0,
            "processing": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "active": 0,
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM muse_batch_tasks" + where + " GROUP BY status",
                params,
            ).fetchall()
        for row in rows:
            status = str(row["status"] or "").strip().lower()
            cnt = int(row["cnt"] or 0)
            counts["total"] += cnt
            if status in counts:
                counts[status] += cnt
        counts["active"] = counts["queued"] + counts["submitting"] + counts["processing"]
        return counts

    def pending_billing_groups(
        self, *, owner_id: str | None = None, media_type: str = "image", limit: int = 40
    ):
        bounded = min(max(int(limit or 40), 1), 100)
        conditions = ["media_type=?", "billing_job_id != ''", "billing_status='reserved'"]
        params: list[object] = [media_type]
        if owner_id:
            conditions.append("owner_id=?")
            params.append(str(owner_id))
        where = " AND ".join(conditions)
        with self._lock:
            groups = self._conn.execute(
                "SELECT billing_job_id, MIN(created_at) AS first_created FROM ("
                "SELECT billing_job_id, created_at FROM muse_batch_tasks WHERE "
                + where + " AND billing_reservation_id != '' UNION ALL "
                "SELECT billing_job_id, created_at FROM muse_deleted_billing_tasks WHERE "
                + where + ") GROUP BY billing_job_id ORDER BY first_created LIMIT ?",
                (*params, *params, bounded),
            ).fetchall()
            result = []
            for group in groups:
                rows = [row for row in self.billing_group(str(group["billing_job_id"]))
                        if row.get("media_type") == media_type
                        and (not owner_id or str(row.get("owner_id") or "") == str(owner_id))]
                result.append(rows)
        return result

    def set_billing_status_by_job(self, billing_job_id: str, status: str):
        normalized = str(status or "").strip().lower()
        if normalized not in {"committed", "released"}:
            raise ValueError("Invalid Muse credit settlement status")
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE muse_batch_tasks SET billing_status=? WHERE billing_job_id=? "
                "AND billing_reservation_id != '' AND billing_status='reserved'",
                (normalized, str(billing_job_id)),
            )
            self._conn.execute(
                "UPDATE muse_deleted_billing_tasks SET billing_status=? "
                "WHERE billing_job_id=? AND billing_status='reserved'",
                (normalized, str(billing_job_id)),
            )
            return self.billing_group(billing_job_id)

    def billing_group(self, billing_job_id: str):
        with self._lock:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE billing_job_id=? ORDER BY created_at, rowid",
                (str(billing_job_id),),
            ).fetchall()]
            archived = self._conn.execute(
                "SELECT row_json, billing_status FROM muse_deleted_billing_tasks "
                "WHERE billing_job_id=? ORDER BY created_at, rowid",
                (str(billing_job_id),),
            ).fetchall()
            for row in archived:
                item = json.loads(row["row_json"])
                item["billing_status"] = row["billing_status"]
                rows.append(item)
        return [self._serialize(row) for row in sorted(rows, key=lambda row: (row["created_at"], row["id"]))]

    def count(
        self,
        owner_id: str | None = None,
        media_type: str | None = None,
        status: str | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        search: str | None = None,
    ) -> int:
        conditions = []
        params = []
        if owner_id == "unassigned":
            conditions.append("(owner_id IS NULL OR owner_id='')")
        elif owner_id:
            conditions.append("owner_id=?")
            params.append(owner_id)
        if media_type:
            conditions.append("media_type=?")
            params.append(media_type)
        status_clause, status_params = _status_filter_clause(status)
        if status_clause:
            conditions.append(status_clause)
            params.extend(status_params)
        if created_after is not None:
            conditions.append("created_at >= ?")
            params.append(float(created_after))
        if created_before is not None:
            conditions.append("created_at < ?")
            params.append(float(created_before))
        normalized_search = str(search or "").strip()[:200]
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            conditions.append(
                "(LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 4)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM muse_batch_tasks" + where,
                params,
            ).fetchone()
        return int(row[0] or 0)

    def owner_summaries(self, media_type: str | None = None) -> list[dict]:
        """Return only aggregate owner counts for the admin queue filter."""
        where = " WHERE media_type=?" if media_type else ""
        params = (media_type,) if media_type else ()
        with self._lock:
            rows = self._conn.execute(
                "SELECT NULLIF(owner_id, '') AS owner_id, COUNT(*) AS task_count "
                "FROM muse_batch_tasks" + where + " GROUP BY NULLIF(owner_id, '') "
                "ORDER BY task_count DESC, owner_id ASC",
                params,
            ).fetchall()
        return [
            {
                "owner_id": str(row["owner_id"]) if row["owner_id"] else None,
                "count": int(row["task_count"] or 0),
            }
            for row in rows
        ]

    def legacy_video_restrictions(self):
        """Recover per-profile video blocks recorded before capability flags existed."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, account_email, error, MAX(created_at) AS created_at "
                "FROM muse_batch_tasks WHERE media_type='video' AND status='failed' "
                "AND error LIKE 'Muse không bật tạo video cho phiên/tài khoản này;%' "
                "GROUP BY account ORDER BY created_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def tasks_by_ids(self, task_ids: list[str]):
        ids = list(dict.fromkeys(str(value).strip() for value in task_ids if str(value).strip()))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM muse_batch_tasks WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def queued_for_account(self, account: str, media_type: str | None = None):
        """Read queued work assigned to a profile so capability changes can reroute it."""
        sql = (
            "SELECT * FROM muse_batch_tasks "
            "WHERE account=? AND status='queued'"
        )
        params: list[object] = [str(account or "").strip()]
        if media_type:
            sql += " AND media_type=?"
            params.append(str(media_type))
        sql += " ORDER BY created_at, rowid"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._serialize(row) for row in rows]

    def pending_task_count(self) -> int:
        """Count Muse tasks that still need a profile or upstream polling."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM muse_batch_tasks "
                "WHERE status IN ('queued','submitting','processing')"
            ).fetchone()
        return int(row[0] or 0)

    def active_for_profile_rebalance(self):
        """Read pending work so automatic, unsent jobs can be redistributed safely."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM muse_batch_tasks "
                "WHERE status IN ('queued','submitting','processing') "
                "ORDER BY created_at, rowid"
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def active_for_account(self, account: str):
        """Read in-flight tasks for one profile, including poll-only render jobs."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE account=? "
                "AND status IN ('submitting','processing') ORDER BY created_at, rowid",
                (str(account or "").strip(),),
            ).fetchall()
        return [self._serialize(row) for row in rows]

    def reassign_queued(self, task_id: str, from_account: str, to_account: str, to_email: str) -> bool:
        """Move an unsent Muse task only if its profile assignment has not changed."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET account=?, account_email=?, error='' "
                "WHERE id=? AND account=? AND status='queued' AND submission_state='queued' "
                "AND COALESCE(submitted_prompt,'')='' AND COALESCE(conversation_url,'')='' "
                "AND automatic_profile_retry_count=0 AND prompt_refusal_retry_count=0 "
                "AND reference_image_retry_count=0 AND ("
                "assignment_mode='auto' OR (assignment_mode='legacy' AND api_key_hash IS NULL))",
                (str(to_account), str(to_email), str(task_id), str(from_account)),
            )
        return int(cursor.rowcount or 0) == 1

    def _delete_terminal(
        self, task_ids, media_type, owner_id, status, *, retain_pending_billing=False
    ):
        ids = list(dict.fromkeys(str(value).strip() for value in task_ids if str(value).strip()))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        owner_clause = " AND owner_id=?" if owner_id else ""
        params = [*ids, media_type, status, *([owner_id] if owner_id else [])]
        billing_clause = "" if retain_pending_billing else (
            " AND (billing_reservation_id='' OR billing_status IN ('committed','released'))"
        )
        where = f"id IN ({placeholders}) AND media_type=? AND status=?" + billing_clause + owner_clause
        with self._lock, self._conn:
            rows = self._conn.execute("SELECT * FROM muse_batch_tasks WHERE " + where, params).fetchall()
            for row in rows:
                if row["billing_reservation_id"] and row["billing_status"] not in {"committed", "released"}:
                    self._conn.execute(
                        "INSERT INTO muse_deleted_billing_tasks "
                        "(id,billing_job_id,owner_id,media_type,billing_status,created_at,row_json) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (row["id"], row["billing_job_id"], row["owner_id"], row["media_type"],
                         row["billing_status"], row["created_at"], json.dumps(dict(row))),
                    )
            if rows:
                self._conn.execute("DELETE FROM muse_batch_tasks WHERE " + where, params)
        return [self._serialize(row) for row in rows]

    def delete_completed(self, task_ids: list[str], media_type: str, owner_id: str | None = None,
                         *, retain_pending_billing=False):
        return self._delete_terminal(task_ids, media_type, owner_id, "completed",
                                     retain_pending_billing=retain_pending_billing)

    def delete_failed(self, task_ids: list[str], media_type: str, owner_id: str | None = None,
                      *, retain_pending_billing=False):
        return self._delete_terminal(task_ids, media_type, owner_id, "failed",
                                     retain_pending_billing=retain_pending_billing)

    def delete_cancelled(self, task_ids: list[str], media_type: str, owner_id: str | None = None,
                         *, retain_pending_billing=False):
        return self._delete_terminal(task_ids, media_type, owner_id, "cancelled",
                                     retain_pending_billing=retain_pending_billing)

    def delete_cancelled_images(self, task_ids: list[str], owner_id: str | None = None):
        ids = list(dict.fromkeys(str(value).strip() for value in task_ids if str(value).strip()))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        owner_clause = " AND owner_id=?" if owner_id else ""
        params = [*ids, *([owner_id] if owner_id else [])]
        where = (
            f"id IN ({placeholders}) AND media_type='image' AND status='cancelled' "
            "AND (billing_reservation_id='' OR billing_status IN ('committed','released'))"
            + owner_clause
        )
        with self._lock, self._conn:
            rows = self._conn.execute(f"SELECT * FROM muse_batch_tasks WHERE {where}", params).fetchall()
            self._conn.execute(f"DELETE FROM muse_batch_tasks WHERE {where}", params)
        return [self._serialize(row) for row in rows]

    def delete_expired_images(self, cutoff_timestamp: float, limit: int = 500) -> list[dict]:
        """Remove up to ``limit`` terminal Muse image rows older than ``cutoff_timestamp``."""
        batch_limit = max(1, int(limit))
        cutoff = float(cutoff_timestamp)
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM muse_batch_tasks "
                "WHERE media_type='image' "
                "AND status IN ('completed', 'failed', 'cancelled') "
                "AND COALESCE(finished_at, created_at) < ? "
                "AND (COALESCE(billing_reservation_id, '')='' OR billing_status IN ('committed', 'released')) "
                "ORDER BY COALESCE(finished_at, created_at) ASC, id ASC "
                "LIMIT ?",
                (cutoff, batch_limit),
            ).fetchall()
            if rows:
                ids = [row["id"] for row in rows]
                placeholders = ",".join("?" for _ in ids)
                self._conn.execute(f"DELETE FROM muse_batch_tasks WHERE id IN ({placeholders})", ids)
        return [self._serialize(row) for row in rows]

    def delete_matching_images(
        self,
        *,
        owner_id: str | None = None,
        status: str = "all",
        search: str = "",
        limit: int = 500,
    ) -> list[dict]:
        """Remove up to ``limit`` terminal Muse image rows matching the given filters."""
        batch_limit = max(1, int(limit))
        normalized_status = str(status or "all").strip().lower()
        normalized_search = str(search or "").strip()[:200]
        where = (
            "media_type='image' "
            "AND (COALESCE(billing_reservation_id, '')='' OR billing_status IN ('committed', 'released'))"
        )
        params: list[object] = []
        if normalized_status in {"completed", "failed", "cancelled"}:
            where += " AND status=?"
            params.append(normalized_status)
        else:
            where += " AND status IN ('completed', 'failed', 'cancelled')"
        if owner_id == "unassigned":
            where += " AND COALESCE(owner_id, '')=''"
        elif owner_id:
            where += " AND owner_id=?"
            params.append(owner_id)
        if normalized_search:
            like_pattern = f"%{normalized_search}%"
            where += (
                " AND (LOWER(COALESCE(id, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(prompt, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account_email, '')) LIKE LOWER(?)"
                " OR LOWER(COALESCE(account, '')) LIKE LOWER(?))"
            )
            params.extend([like_pattern] * 4)
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"SELECT * FROM muse_batch_tasks WHERE {where} ORDER BY created_at ASC, id ASC LIMIT ?",
                [*params, batch_limit],
            ).fetchall()
            if rows:
                ids = [row["id"] for row in rows]
                placeholders = ",".join("?" for _ in ids)
                self._conn.execute(f"DELETE FROM muse_batch_tasks WHERE id IN ({placeholders})", ids)
        return [self._serialize(row) for row in rows]

    def profile_usage(self) -> dict[str, dict[str, float | int]]:
        """Summarize active load and recent use for Muse profile balancing."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, "
                "SUM(CASE WHEN status IN ('queued', 'submitting', 'processing') "
                "THEN 1 ELSE 0 END) AS active_tasks, "
                "MAX(created_at) AS last_used_at "
                "FROM muse_batch_tasks WHERE account != '' GROUP BY account"
            ).fetchall()
        return {
            str(row["account"]): {
                "active_tasks": int(row["active_tasks"] or 0),
                "last_used_at": float(row["last_used_at"] or 0),
            }
            for row in rows
        }

    def pending_batch_ids(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT batch_id, MIN(created_at) AS first_created FROM muse_batch_tasks "
                "WHERE status='queued' OR (status='processing' AND submission_state='polling') "
                "GROUP BY batch_id ORDER BY first_created"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def resume_video_download(self, task_id: str) -> str | None:
        """Claim only an already generated, named video on its original thread."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE id=? AND media_type='video' "
                "AND status='failed' AND failure_code IN ('MUSE_RENDER_WAIT_EXHAUSTED', "
                "'MUSE_VIDEO_DOWNLOAD_FAILED') AND result_url IS NULL AND submitted_prompt!=''",
                (task_id,),
            ).fetchone()
            if not row or not _is_muse_specific_thread_url(row["conversation_url"]):
                return None
            label = str(row["selected_artifact_label"] or "")
            if not _is_artifact_label(label, "video") or not _artifact_filename(label).lower().endswith(".mp4"):
                return None
            cursor = self._conn.execute(
                "UPDATE muse_batch_tasks SET status='processing', submission_state='polling', "
                "error='', failure_code=NULL, poll_recovery_count=0, started_at=?, finished_at=NULL "
                "WHERE id=? AND status='failed' AND result_url IS NULL AND conversation_url=? "
                "AND selected_artifact_label=? AND NOT EXISTS (SELECT 1 FROM muse_batch_tasks "
                "WHERE account=? AND status IN ('submitting','processing'))",
                (time.time(), task_id, row["conversation_url"], label, row["account"]),
            )
            return row["batch_id"] if cursor.rowcount == 1 else None

    def repoll_failed_image_downloads(self) -> list[dict]:
        """Resume only image downloads rejected because a title had no filename.

        These tasks already have a submitted prompt, Muse thread URL, and chosen
        artifact. They must resume poll-only; they must never submit again.
        """
        changed = []
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM muse_batch_tasks WHERE media_type='image' "
                "AND status='failed' AND result_url IS NULL "
                "AND error LIKE 'Muse trả tệp khác artifact đã chọn;%' "
                "AND submitted_prompt IS NOT NULL AND conversation_url IS NOT NULL "
                "AND selected_artifact_label IS NOT NULL ORDER BY created_at"
            ).fetchall()
            for row in rows:
                if _artifact_filename(str(row["selected_artifact_label"] or "")):
                    continue
                if not _is_muse_thread_url(str(row["conversation_url"] or "")):
                    continue
                cursor = self._conn.execute(
                    "UPDATE muse_batch_tasks SET status='processing', submission_state='polling', "
                    "error='Đang poll lại artifact ảnh Muse đã tạo; không gửi lại prompt.', "
                    "finished_at=NULL WHERE id=? AND status='failed' AND media_type='image' "
                    "AND result_url IS NULL AND submitted_prompt IS NOT NULL "
                    "AND conversation_url IS NOT NULL AND selected_artifact_label IS NOT NULL",
                    (str(row["id"]),),
                )
                if int(cursor.rowcount or 0) == 1:
                    changed.append(self._serialize(self._conn.execute(
                        "SELECT * FROM muse_batch_tasks WHERE id=?", (str(row["id"]),)
                    ).fetchone()))
        return changed

    def recover_after_restart(self):
        """Requeue work known not to have been sent; poll all uncertain submits only."""
        restart_errors = (
            "Gateway khởi động lại khi Muse đang xử lý; không tự gửi lại để tránh tạo trùng.",
            "Tác vụ Muse bị dừng khi Gateway đóng; hệ thống không gửi lại để tránh tạo trùng.",
            "Gateway đã khởi động lại nhưng không tìm thấy prompt cũ trong hội thoại Muse; "
            "task được dừng an toàn và không gửi lại để tránh tạo trùng.",
            "Gateway đã khởi động lại nhưng chưa thể xác nhận prompt cũ trong hội thoại Muse; "
            "task tiếp tục dừng an toàn ở chế độ chỉ theo dõi, không gửi lại để tránh tạo trùng.",
        )
        placeholders = ",".join("?" for _ in restart_errors)
        queued = 0
        polling = 0
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, status, submission_state FROM muse_batch_tasks "
                "WHERE status IN ('submitting','processing') OR "
                f"(status='failed' AND (error IN ({placeholders}) OR "
                "(error LIKE 'Page.goto: Timeout%' AND submitted_prompt IS NOT NULL "
                "AND created_at>=?) OR "
                "(media_type='video' AND COALESCE(failure_code, '')='' "
                "AND (error LIKE 'Muse chưa trả video sau 300 giây%' "
                "OR error LIKE 'Muse chưa trả video sau 600 giây%' "
                "OR error LIKE 'Muse chưa trả video sau 900 giây%' "
                "OR error LIKE 'Muse chưa trả video sau 1800 giây%') "
                "AND submitted_prompt IS NOT NULL AND created_at>=?)))",
                (*restart_errors, time.time() - 86400, time.time() - 86400),
            ).fetchall()
            for row in rows:
                state = str(row["submission_state"] or "unknown")
                if state in {"queued", "preparing"}:
                    self._conn.execute(
                        "UPDATE muse_batch_tasks SET status='queued', submission_state='queued', "
                        "started_at=NULL, finished_at=NULL, error='' WHERE id=?",
                        (row["id"],),
                    )
                    queued += 1
                else:
                    self._conn.execute(
                        "UPDATE muse_batch_tasks SET status='processing', submission_state='polling', "
                        "finished_at=NULL, error='' WHERE id=?",
                        (row["id"],),
                    )
                    polling += 1
        return {"queued": queued, "polling": polling}


class MuseLoginRequiredError(RuntimeError):
    pass


class MuseProfileDisconnectedError(MuseLoginRequiredError):
    """Muse requires provider-side reconnection, rather than a longer load wait."""

    failure_code = "MUSE_PROFILE_DISCONNECTED"


class MuseGenerationError(RuntimeError):
    pass


class MuseChatSwitcherUnavailableError(MuseGenerationError):
    """The chat switcher stayed unavailable before any prompt was submitted."""

    failure_code = "MUSE_CHAT_MENU_UNAVAILABLE"


class MuseThreadUrlUnavailableError(MuseGenerationError):
    """Muse generated media, but did not expose a durable thread URL."""

    failure_code = "MUSE_THREAD_URL_UNAVAILABLE"

    def __init__(self, result_url: str, last_route: str):
        self.result_url = str(result_url or "")
        self.last_route = str(last_route or "")
        super().__init__(
            "Muse đã tạo media nhưng không cung cấp URL thread riêng sau ba lần kiểm tra cách nhau 10 giây."
        )


class MuseVideoUnavailableError(MuseGenerationError):
    failure_code = "MUSE_VIDEO_UNAVAILABLE"

    def __init__(self):
        super().__init__("Muse báo dịch vụ tạo video không khả dụng cho tài khoản này. Không có MP4 được tạo.")


_VIDEO_WAIT_UNIT = re.compile(
    r"(\d{1,4}(?:[.,]\d+)?)\s*(weeks?|tuần|days?|ngày|d|hours?|hrs?|giờ|h|minutes?|mins?|phút|m|seconds?|secs?|giây|s)(?![^\W\d_])"
)


def _muse_video_reset_at(response: str, now: float) -> float | None:
    """Read an explicit retry time, never a retrospective 'last 24 hours'."""
    text = _normalize_muse_text(response)
    for marker in re.finditer(
        r"\b(?:try again|retry|wait|resets?|refreshes?|renews?|available again|"
        r"(?:generate|create|make) (?:more |another )?videos?(?: again)?|"
        r"thử lại|chờ|đợi|đặt lại|làm mới|cấp lại|khôi phục|tạo (?:lại |thêm )?video(?: lại)?(?=\s+(?:sau|vào|lúc))|"
        r"còn lại|mở lại|quay lại|come back)\b", text,
    ):
        tail = text[marker.end():].lstrip(" :–-")[:120]
        countdown = re.match(r"(?:in|after|sau)\s+(\d{1,3}):([0-5]\d):([0-5]\d)\b", tail)
        if countdown:
            hours, minutes, seconds = map(int, countdown.groups())
            delay = hours * 3600 + minutes * 60 + seconds
            if delay:
                return now + delay
        tail = re.sub(r"^(?:(?:in|after|for|about|approximately|sau|khoảng|nữa|vào|lúc|at|on|trong|còn)\s+)+", "", tail)
        seconds = 0
        while part := _VIDEO_WAIT_UNIT.match(tail):
            amount, unit = part.groups()
            factor = (604800 if unit.startswith(("w", "tuần")) else
                      86400 if unit.startswith(("d", "ngày")) else
                      3600 if unit.startswith(("h", "giờ")) else
                      60 if unit.startswith(("m", "phút")) else 1)
            seconds += float(amount.replace(",", ".")) * factor
            tail = re.sub(r"^[,\s]*(?:(?:and|và)\s+)?", "", tail[part.end():])
        if 0 < seconds <= 366 * 86400 and not tail.startswith(("qua", "ago")):
            return now + seconds
        # Accept a clock, optionally with a date, timezone or tomorrow.
        tail = re.sub(r"\b(\d{1,2})\s*(am|pm)\b", r"\1:00 \2", tail) if ":" not in tail else tail
        clock = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)?\b", tail)
        if not clock:
            continue
        try:
            zone = ZoneInfo(os.getenv("DOLA_LIMIT_RESET_TZ") or "Asia/Ho_Chi_Minh")
        except (ValueError, KeyError):
            zone = timezone(timedelta(hours=7))
        try:
            offset = re.search(r"(?:gmt|utc)(?:\s*([+-])(\d{1,2})(?::?(\d{2}))?)?", tail)
            if offset:
                zone = timezone(timedelta(hours=int(offset[2] or 0), minutes=int(offset[3] or 0))
                                * (-1 if offset[1] == "-" else 1))
            local = datetime.fromtimestamp(now, zone)
            hour = int(clock[1])
            if clock[4]:
                hour = hour % 12 + (12 if clock[4] == "pm" else 0)
            target = local.replace(hour=hour, minute=int(clock[2]), second=int(clock[3] or 0), microsecond=0)
            date = re.search(r"\b(\d{1,4})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?\b", tail)
            if date:
                day, month, year = int(date[1]), int(date[2]), int(date[3] or local.year)
                if len(date[1]) == 4:
                    year, day = day, year
                target = target.replace(year=year if year >= 100 else 2000 + year, month=month, day=day)
                if not date[3] and target <= local:
                    target = target.replace(year=local.year + 1)
            elif "tomorrow" in tail or "ngày mai" in tail or target <= local:
                target += timedelta(days=1)
            if target > local:
                return target.timestamp()
        except (ValueError, OverflowError):
            continue
    return None


class MuseVideoLimitError(MuseGenerationError):
    failure_code = "MUSE_VIDEO_LIMIT"
    fallback_days = 1

    def __init__(self, response_excerpt: str = ""):
        self.response_excerpt = _normalize_muse_text(response_excerpt)[:300]
        now = time.time()
        deadline = _muse_video_reset_at(response_excerpt, now)
        self.reset_at = deadline or now + self.fallback_days * 86400
        self.estimated = deadline is None
        super().__init__("Muse báo đã hết lượt tạo video.")


class MuseVideoWeeklyLimitError(MuseVideoLimitError):
    failure_code = "MUSE_VIDEO_WEEKLY_LIMIT"
    fallback_days = 7


class MuseVideoDailyLimitError(MuseVideoLimitError):
    failure_code = "MUSE_VIDEO_DAILY_LIMIT"


class MuseVideoRefusedError(MuseGenerationError):
    failure_code = "MUSE_VIDEO_REFUSED"

    def __init__(self, response_excerpt: str = ""):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        message = "Muse từ chối tạo video này. Hãy xem phản hồi trong hội thoại và điều chỉnh nội dung."
        if self.response_excerpt:
            message += f" Phản hồi Muse: {self.response_excerpt}"
        super().__init__(message)


class MuseVideoSafetyBlockError(MuseGenerationError):
    """A safety denial triggers one bounded rewrite/profile retry before failing."""

    failure_code = "MUSE_VIDEO_SAFETY_BLOCKED"

    def __init__(self, response_excerpt: str = ""):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        message = (
            "Muse đã chặn video ở bước kiểm tra an toàn và không tạo tệp MP4. "
            "Hãy xem phản hồi trong hội thoại Muse và chỉnh lại nội dung trước khi tạo lại."
        )
        if self.response_excerpt:
            message += f" Phản hồi Muse: {self.response_excerpt}"
        super().__init__(message)


class MuseImageSafetyBlockError(MuseGenerationError):
    """Muse blocked image generation at safety/policy check without returning an image."""

    failure_code = "MUSE_IMAGE_SAFETY_BLOCKED"

    def __init__(self, response_excerpt: str = ""):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        message = (
            "Muse đã chặn ảnh ở bước kiểm tra an toàn và không tạo ảnh đầu ra. "
            "Hãy xem phản hồi trong hội thoại Muse và chỉnh lại prompt hoặc ảnh tham chiếu trước khi tạo lại."
        )
        if self.response_excerpt:
            message += f" Phản hồi Muse: {self.response_excerpt}"
        super().__init__(message)


class MuseVideoArtifactStalledError(MuseGenerationError):
    """Muse displayed a video card whose MP4 never became ready even after reload."""

    failure_code = "MUSE_VIDEO_DOWNLOAD_FAILED"

    def __init__(self, message: str = ""):
        super().__init__(
            message
            or "Muse đã hiển thị thẻ video nhưng tệp MP4 không sẵn sàng tải về sau khi tải lại hội thoại."
        )


class MusePromptRefusalError(MuseGenerationError):
    """Muse explicitly refused the submitted prompt, rather than failing transport."""

    def __init__(self, response_excerpt: str):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        message = "Muse từ chối nội dung do prompt."
        if self.response_excerpt:
            message += f" Phản hồi: {self.response_excerpt}"
        super().__init__(message)


class MuseReferenceImageRefusalError(MuseGenerationError):
    """Muse explicitly confirms it made no video because a reference failed to load."""

    def __init__(self, response_excerpt: str):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        super().__init__(
            "Muse không mở được ảnh tham chiếu và xác nhận chưa tạo video."
            + (f" Phản hồi: {self.response_excerpt}" if self.response_excerpt else "")
        )


class MuseUpstreamGenerationError(MuseGenerationError):
    """Muse confirms a video failed upstream and no output file was produced."""

    failure_code = "MUSE_UPSTREAM_GENERATION_FAILED"

    def __init__(self, response_excerpt: str):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        super().__init__(
            "Muse xác nhận tạo video lỗi upstream và chưa có file đầu ra."
            + (f" Phản hồi: {self.response_excerpt}" if self.response_excerpt else "")
        )


class MuseCreditExhaustedError(MuseGenerationError):
    """Muse explicitly refused this generation because the profile has no credits."""

    failure_code = "MUSE_CREDIT_EXHAUSTED"

    def __init__(self, response_excerpt: str):
        self.response_excerpt = re.sub(r"\s+", " ", str(response_excerpt or "")).strip()[:300]
        super().__init__(
            "Muse báo profile đã hết credit; Gateway sẽ tắt điều phối Muse cho profile này."
            + (f" Phản hồi: {self.response_excerpt}" if self.response_excerpt else "")
        )


MUSE_RENDER_PENDING_MESSAGE = (
    f"Muse chưa trả video sau {MUSE_VIDEO_RENDER_TIMEOUT_SEC} giây; "
    "Gateway sẽ tiếp tục poll hội thoại cũ, "
    "không gửi lại prompt."
)
class MuseRenderPendingError(MuseGenerationError):
    """The prompt is visible, but Muse has not produced an artifact yet."""

    def __init__(self, message: str = MUSE_RENDER_PENDING_MESSAGE):
        super().__init__(str(message or MUSE_RENDER_PENDING_MESSAGE))


class MuseUntrackedRenderPendingError(MuseGenerationError):
    """Muse may still be rendering, but no unique conversation can be polled safely."""

    failure_code = "MUSE_RENDER_PENDING_NO_THREAD"

    def __init__(self, media_type: str, timeout_sec: int):
        label = "ảnh" if str(media_type).casefold() == "image" else "video"
        super().__init__(
            f"Muse chưa trả {label} sau {int(timeout_sec)} giây và chưa có URL hội thoại riêng để poll. "
            "Prompt có thể đã được gửi; hãy kiểm tra profile Muse trước khi tạo lại để tránh gửi trùng."
        )


class MuseImageRenderTimeoutError(MuseGenerationError):
    """Muse did not return an image by the hard deadline; stop this task."""

    failure_code = "MUSE_IMAGE_RENDER_TIMEOUT"

    def __init__(self, timeout_sec: int):
        super().__init__(
            f"Muse chưa trả ảnh sau {int(timeout_sec)} giây. Tác vụ đã dừng và sẽ không poll tiếp; "
            "hãy kiểm tra hội thoại Muse trước khi tạo lại để tránh ảnh trùng."
        )


MUSE_PROMPT_RECOVERY_PENDING_MESSAGE = (
    "Muse chưa hiển thị prompt trong URL chat đã lưu; Gateway sẽ tiếp tục poll trực tiếp hội thoại đó, "
    "không dùng Search và không gửi lại prompt."
)

MUSE_TRUNCATED_PROMPT_PREFIX_CHARS = 96


class MusePromptNotVisibleError(MuseGenerationError):
    """The submitted prompt is not rendered yet; retry polling without resubmitting."""


class MusePromptIncompleteError(MuseGenerationError):
    """Muse received or displayed an incomplete prompt or missing references."""

    failure_code = "PROMPT_INCOMPLETE"


class MuseReferenceUploadError(MuseGenerationError):
    """Reference upload failed before the prompt was sent to Muse."""

    failure_code = "MUSE_REFERENCE_UPLOAD_FAILED"


class MuseSubmissionUncertainError(MuseGenerationError):
    """Muse may have accepted a click, so the task must switch to poll-only."""


class MuseDurationMismatchError(MuseGenerationError):
    """A Muse profile returned a valid clip with a shorter/longer duration."""

    def __init__(self, actual_duration: float, requested_duration: int):
        self.actual_duration = float(actual_duration)
        self.requested_duration = int(requested_duration)
        self.observed_max_duration = max(
            (duration for duration in (5, 10, 15, 30) if duration <= self.actual_duration + 0.1),
            default=None,
        )
        super().__init__(
            f"Muse trả video dài {self.actual_duration:.1f} giây trong khi yêu cầu "
            f"{self.requested_duration} giây; Gateway dừng tác vụ để không báo hoàn tất nhầm thời lượng."
        )
        self.failure_code = "VIDEO_DURATION_MISMATCH"


class MuseAspectRatioMismatchError(MuseGenerationError):
    """Muse returned a clip whose encoded frame ratio differs from the request."""

    def __init__(self, width: int, height: int, requested_ratio: str):
        self.width = int(width)
        self.height = int(height)
        self.requested_ratio = str(requested_ratio or "")
        actual = self.width / self.height if self.height else 0
        self.actual_ratio = actual
        self.failure_code = "VIDEO_ASPECT_RATIO_MISMATCH"
        super().__init__(
            f"Muse trả video tỷ lệ {self.width}:{self.height} ({actual:.2f}:1) "
            f"trong khi yêu cầu {self.requested_ratio}; Gateway dừng tác vụ để không lưu nhầm video."
        )


class MuseArtifactMismatchError(MuseGenerationError):
    """The file returned by a viewer does not identify the selected chat artifact."""

    def __init__(self, selected_label: str, downloaded_filename: str):
        self.selected_label = str(selected_label or "")[:180]
        self.downloaded_filename = str(downloaded_filename or "")[:180]
        super().__init__(
            "Muse trả tệp khác artifact đã chọn; Gateway không lưu nhầm media. "
            f"Đã chọn: {self.selected_label or '(không rõ tên)'}; "
            f"tệp tải: {self.downloaded_filename or '(không rõ tên)'}."
        )


class MuseAmbiguousArtifactError(MuseGenerationError):
    """More than one new artifact belongs to the submitted prompt turn."""

    def __init__(self, media_type: str, count: int, labels: list[str] | None = None):
        self.media_type = str(media_type or "media")
        self.count = max(0, int(count))
        self.labels = [str(label or "")[:120] for label in (labels or [])[:3]]
        kind = "video" if self.media_type == "video" else "ảnh"
        details = "; ".join(label for label in self.labels if label)
        super().__init__(
            f"Muse trả về {self.count} artifact {kind} mới cho cùng prompt; "
            "Gateway dừng tác vụ để không tải nhầm."
            + (f" Artifact: {details}." if details else "")
        )


class MuseUnsupportedMediaError(MuseGenerationError):
    def __init__(self, message: str, *, profile_restricted: bool = False):
        super().__init__(message)
        self.profile_restricted = profile_restricted


def _latest_turn_response(body_text: str, submitted_text: str, fallback_prompt: str = "") -> str:
    """Read only chat text after this exact prompt, excluding stale refusals."""
    normalize = lambda value: re.sub(r"\s+", " ", str(value or "")).strip().casefold()
    body = normalize(body_text)
    if not body:
        return ""
    candidates = [submitted_text, fallback_prompt]
    for text in (fallback_prompt, submitted_text):
        if text:
            cleaned = str(text).strip()
            first_line = cleaned.split("\n")[0].strip()
            if first_line and len(first_line) >= 20:
                candidates.append(first_line)
            if len(cleaned) > 80:
                candidates.append(cleaned[:80])
    for candidate in candidates:
        prompt = normalize(candidate)
        if not prompt:
            continue
        prompt_index = body.rfind(prompt)
        if prompt_index >= 0:
            return body[prompt_index + len(prompt):][-4000:]
    return ""


def _muse_credit_exhausted(response_text: str) -> bool:
    """Match explicit provider balance exhaustion, not ordinary credit mentions."""
    text = re.sub(r"\s+", " ", str(response_text or "")).strip().casefold()
    text = text.replace("’", "'").replace("‘", "'")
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


def _muse_video_daily_limit_reached(response_text: str) -> bool:
    """Match explicit Muse replies saying daily/24h video generation quota is exhausted."""
    text = re.sub(r"\s+", " ", str(response_text or "")).strip().casefold()
    text = text.replace("’", "'").replace("‘", "'")
    return any(re.search(pattern, text) for pattern in (
        r"(?:hết|đã\s+hết|vẫn\s+(?:đang\s+)?hết|không\s+còn|vượt(?:\s+quá)?|đạt(?:\s+đến)?|chạm)\s+(?:lượt|giới\s+hạn|hạn\s+mức|quota)\s+(?:tạo|render|xuất|làm)\s+video(?:\s+(?:trong\s+24\s*(?:giờ|h)(?:\s+qua)?|hàng\s+ngày|mỗi\s+ngày|trong\s+ngày|hôm\s+nay))?",
        r"(?:lượt|giới\s+hạn|hạn\s+mức|quota)\s+(?:tạo|render|xuất|làm)\s+video(?:\s+(?:trong\s+24\s*(?:giờ|h)(?:\s+qua)?|hàng\s+ngày|mỗi\s+ngày|trong\s+ngày|hôm\s+nay))?\s+(?:đã\s+)?(?:hết|cạn|đạt\s+giới\s+hạn|bị\s+vượt|vượt\s+quá)",
        r"(?:hết|đạt|vượt(?:\s+quá)?)\s+(?:hạn|giới\s+hạn|hạn\s+mức|lượt)\s+(?:tạo\s+)?video\s+(?:hàng\s+ngày|mỗi\s+ngày|trong\s+ngày|hôm\s+nay|trong\s+24\s*(?:giờ|h)(?:\s+qua)?|24\s*(?:giờ|h))",
        r"tài\s+khoản\s+(?:này\s+)?(?:đã|vẫn\s+(?:đang\s+)?)?hết\s+lượt\s+(?:tạo|render|làm)\s+video",
        r"\b(?:reached|hit|exceeded|out of|used up|at|exhausted)\s+(?:(?:your|the|this\s+account's|its|a)\s+)?(?:daily|24[- ]?hour|24h)\s+video(?:\s+(?:generation|creation|render(?:ing)?))?\s+(?:limit|quota|allowance|cap)\b",
        r"\b(?:reached|hit|exceeded|out of|used up|at|exhausted)\s+(?:(?:your|the|this\s+account's|its|a)\s+)?video(?:\s+(?:generation|creation|render(?:ing)?))?\s+(?:limit|quota|allowance|cap)\s+(?:for\s+(?:the\s+(?:past|last)\s+24\s+hours|today|the\s+day)|in\s+the\s+(?:past|last)\s+24\s+hours|per\s+day)\b",
        r"\b(?:out of|ran out of|run out of|no(?:\s+more)?)\s+(?:daily\s+|24[- ]?hour\s+)?video(?:\s+(?:generation|creation|render(?:ing)?))?\s+(?:uses|runs|generations|slots|attempts|quota|allowance)\b",
        r"\b(?:daily|24[- ]?hour|24h)\s+video(?:\s+(?:generation|creation|render(?:ing)?))?\s+(?:limit|quota|allowance|cap)\s+(?:(?:has\s+been|is|was)\s+)?(?:reached|hit|exceeded|exhausted|used\s+up)\b",
        r"\bvideo(?:\s+(?:generation|creation|render(?:ing)?))?\s+(?:limit|quota|allowance|cap)\s+(?:for\s+(?:the\s+(?:past|last)\s+24\s+hours|today|the\s+day)|in\s+the\s+(?:past|last)\s+24\s+hours)\s+(?:(?:has\s+been|is|was)\s+)?(?:reached|hit|exceeded|exhausted)\b",
    ))


def _muse_prompt_clarification_visible(body_text: str, *prompt_candidates: str) -> bool:
    """Detect Muse asking the operator to resend a truncated brief or references."""
    body = _normalize_muse_text(body_text)
    if not body:
        return False
    phrases = (
        "looks cut off",
        "looks truncated",
        "resend the full",
        "please re-upload the reference",
        "please upload the reference image",
        "gửi lại image1",
        "gửi lại ảnh tham chiếu",
        "tải lại ảnh tham chiếu",
        "chưa nhận được ảnh đính kèm",
        "không thấy ảnh đính kèm",
        "send the full brief",
        "no reference images attached",
        "there are no reference images",
        "i don't want to guess",
        "i do not want to guess",
        "please clarify",
        "can you clarify",
        "could you clarify",
        "do you want me to",
    )
    for candidate in prompt_candidates:
        normalized = _normalize_muse_text(candidate)
        if not normalized:
            continue
        target = normalized if normalized in body else (
            normalized[:MUSE_TRUNCATED_PROMPT_PREFIX_CHARS]
            if len(normalized) > MUSE_TRUNCATED_PROMPT_PREFIX_CHARS
            else ""
        )
        if not target:
            continue
        index = body.rfind(target)
        if index < 0:
            continue
        response = body[index + len(target):][-4000:]
        if any(phrase in response for phrase in phrases):
            return True
    return False


def _muse_profile_region_restricted(response_text: str) -> bool:
    """Detect account-wide Muse generation blocks tied to country or region."""
    text = str(response_text or "").casefold().replace("’", "'").replace("‘", "'")
    # Muse may localize its refusal to Vietnamese. Keep this check specific to
    # account availability plus an explicit country/region limitation so a
    # prompt-specific refusal does not disable the profile.
    vietnamese_region_markers = (
        "quốc gia/khu vực", "quốc gia / khu vực", "quốc gia", "khu vực", "vùng lãnh thổ",
    )
    vietnamese_block_markers = (
        "không khả dụng", "không được hỗ trợ", "không thể tạo", "giới hạn", "hạn chế",
    )
    if (
        any(marker in text for marker in vietnamese_region_markers)
        and any(marker in text for marker in vietnamese_block_markers)
    ):
        return True
    locations = (
        "country or region", "country/region", "your region", "your country",
        "this region", "this country", "your location", "regional restriction",
        "regional limitations", "regional limitation",
    )
    restrictions = (
        "not available", "isn't available", "is not available", "unavailable",
        "not supported", "restricted", "can't generate", "cannot generate",
        "restriction", "limitation", "can't create", "cannot create", "can't make", "cannot make",
    )
    return any(location in text for location in locations) and any(
        restriction in text for restriction in restrictions
    )


def _muse_reference_image_refusal(response_text: str) -> bool:
    """Recognize a terminal video refusal caused by a reference image failing to open."""
    text = re.sub(r"\s+", " ", str(response_text or "")).casefold()
    text = text.replace("’", "'").replace("‘", "'")
    reference_failure = any(phrase in text for phrase in (
        "không mở được ảnh tham chiếu",
        "không thể mở ảnh tham chiếu",
        "không mở được ảnh tham chiếu thứ",
        "không thể mở ảnh tham chiếu thứ",
        "không tải được ảnh tham chiếu",
        "không thể tải ảnh tham chiếu",
        "không mở được ảnh đính kèm",
        "couldn't open the reference image",
        "couldn't open reference image",
        "couldn't open the second reference image",
        "could not open the reference image",
        "could not open reference image",
        "could not open the second reference image",
        "unable to open the reference image",
        "unable to open reference image",
        "failed to open the reference image",
        "failed to open reference image",
        "couldn't load the reference image",
        "couldn't load reference image",
        "could not load the reference image",
        "could not load reference image",
        "unable to load the reference image",
        "unable to load reference image",
        "failed to load the reference image",
        "failed to load reference image",
        "could not access the reference image",
        "could not access reference image",
    ))
    no_video_created = any(phrase in text for phrase in (
        "không có video nào được tạo",
        "chưa có video nào được tạo",
        "chưa tạo được video",
        "không tạo được video",
        "no video was created",
        "no video has been created",
        "no video was generated",
        "no video has been generated",
        "didn't create a video",
        "did not create a video",
    ))
    return reference_failure and no_video_created


def _check_muse_video_limit(response: str, instruction: str = "") -> None:
    response = _normalize_muse_text(response)
    if not response or response in instruction:
        return
    limit = re.search(
        r"(?:reached|hit|exceeded|used up) (?:your |the )?(?:weekly|7[- ]day) video (?:generation |creation )?(?:limit|quota)|"
        r"(?:reached|hit|exceeded) (?:your |the )?weekly (?:limit|quota) (?:for|on) video|"
        r"weekly video (?:generation |creation )?(?:limit|quota) (?:has been |is )?(?:reached|exceeded|exhausted)|"
        r"(?:giới hạn|hạn mức|lượt|ngân sách) tạo video (?:trong 7 ngày(?:\s+qua)?|hàng tuần|tuần này) (?:đã )?(?:hết|cạn)|"
        r"(?:hết|chạm|đạt) (?:giới hạn|hạn mức|lượt|ngân sách) tạo video (?:trong 7 ngày(?:\s+qua)?|hàng tuần|tuần này)",
        response,
    )
    if limit and limit.group() not in instruction:
        raise MuseVideoWeeklyLimitError(response)
    if _muse_video_daily_limit_reached(response) and not _muse_video_daily_limit_reached(instruction):
        raise MuseVideoDailyLimitError(response)
    if re.search(
        r"(?:reached|hit|exceeded|used up) (?:your |the )?video (?:generation |creation )?(?:limit|quota)|"
        r"(?:weekly )?video (?:generation |creation )?(?:limit|quota) (?:reached|exceeded|(?:will )?resets?)|"
        r"(?:you can|you’ll be able to) (?:generate|create|make) (?:more |another )?videos? (?:again |in |after )|"
        r"(?:giới hạn|hạn mức|lượt|ngân sách) (?:tạo )?video.{0,40}(?:hết|đặt lại|làm mới)|"
        r"(?:có thể|được) tạo (?:lại |thêm )?video (?:lại )?(?:sau|vào|lúc)",
        response,
    ) and _muse_video_reset_at(response, time.time()):
        raise MuseVideoLimitError(response)


async def _check_video_refusal(page, submitted_text: str, prompt: str) -> None:
    """Ignore prior turns and the Activity panel, which also lists older failures."""
    try:
        chat = await page.evaluate("""() => (
            document.querySelector('[aria-label="Chat messages"]') ||
            document.querySelector('[aria-label="Chat thread"]')
        )?.innerText""")
    except Exception:
        return
    response = _latest_turn_response(chat, submitted_text, fallback_prompt=prompt)
    # Muse may collapse long user messages. Never interpret quoted instructions
    # inside the prompt itself as the provider's decision.
    if not response:
        return
    instruction = _normalize_muse_text(submitted_text)
    _check_muse_video_limit(response, instruction)
    if _video_retry_in_progress(response):
        return
    unavailable = "dịch vụ tạo video tạm không khả dụng cho tài khoản"
    if unavailable in response and unavailable not in instruction and "không có mp4" in response:
        raise MuseVideoUnavailableError()
    if _video_blocked_without_output(response, submitted_text):
        raise MuseVideoSafetyBlockError(response_excerpt=response)
    # Keep transport, account and reference errors on their dedicated paths.
    if any(check(response) for check in (
        _muse_video_daily_limit_reached, _muse_credit_exhausted, _muse_profile_region_restricted,
        _muse_reference_image_refusal, _muse_upstream_video_failure,
    )):
        return
    refusal = re.search(
        r"(?:không thể|từ chối) (?:tạo|dựng|làm|xuất) (?:được )?(?:video|clip|cảnh) này|"
        r"(?:i |we )(?:can['’]t|cannot|won['’]t) (?:create|generate|make) (?:this|that|the requested) video|"
        r"(?:video|cảnh|yêu cầu)(?: này)? (?:đã )?bị (?:từ chối|chặn)|"
        r"(?:video generation|this request|the request) (?:was|has been) (?:blocked|refused|rejected)|"
        r"bạn duyệt bản này thì (?:tôi|mình) tạo lại ngay|"
        r"tạo lại theo bản đã chỉnh này",
        response,
    )
    if (refusal and refusal.group() not in instruction) or (
        _muse_video_refusal_kind(response) == "request_refused"
        and _muse_video_refusal_kind(instruction) != "request_refused"
    ):
        raise MuseVideoRefusedError(response_excerpt=response)


def _video_retry_in_progress(response: str) -> bool:
    return bool(re.search(
        r"đang (?:thử|tạo|dựng|render) lại|đang tiếp tục (?:tạo|dựng|render)|"
        r"\b(?:retrying|trying again|still rendering|still generating)\b",
        response[-250:],
    ))


def _video_blocked_without_output(response: str, submitted_text: str) -> bool:
    """Require a provider block and a nearby explicit failure to produce a video."""
    text = _normalize_muse_text(response)
    instruction = _normalize_muse_text(submitted_text)
    blocked = (
        r"chặn (?:ở|trong) bước kiểm tra(?: an toàn)?|bị chặn vì lý do an toàn|"
        r"bị chặn bởi bộ lọc an toàn|hệ thống chặn[^.!?]{0,100}ở bước kiểm tra(?: an toàn)?|"
        r"(?:hệ thống|công cụ|bộ lọc)(?: tạo video| dựng video| video| an toàn)? (?:đã )?chặn (?:yêu cầu|video|cảnh|lần tạo)\b|"
        r"(?:yêu cầu|video|cảnh)(?: này)? (?:đã )?bị chặn\b|"
        r"blocked (?:by|at) (?:the )?safety (?:filters?|checks?)\b"
    )
    no_output = (
        r"(?:chưa|không) có (?:file |tệp |video )?mp4\b|"
        r"(?:chưa|không) tạo được(?: video)?[.!?]|(?:chưa|không) có video để gửi|(?:chưa|không) tạo được (?:file mp4|video)\b|"
        r"(?:không|chưa) xuất (?:ra )?(?:file |tệp )?mp4|(?:không|chưa) dựng được video|"
        r"video (?:chưa|không) tạo được|no (?:mp4|video) was (?:generated|created)|no mp4 file|"
        r"vẫn còn thiếu"
    )
    for match in re.finditer(blocked, text):
        if match.group() in instruction:
            continue
        nearby = text[max(0, match.start() - 220):match.end() + 220]
        if any(m.group() not in instruction for m in re.finditer(no_output, nearby)):
            return True
    return False


def _image_blocked_without_output(response: str, submitted_text: str) -> bool:
    """Detect explicit safety/policy blocks for image generation with no output image."""
    text = _normalize_muse_text(response)
    instruction = _normalize_muse_text(submitted_text)
    if not text:
        return False
    blocked = (
        r"chặn (?:ở|trong) bước kiểm tra an toàn|bị chặn vì lý do an toàn|"
        r"bị chặn bởi bộ lọc an toàn|hệ thống chặn[^.!?]{0,100}ở bước kiểm tra an toàn|"
        r"(?:hệ thống|công cụ|bộ lọc)(?: tạo ảnh| ảnh| an toàn)? (?:đã )?chặn (?:yêu cầu|ảnh|hình ảnh|lần tạo)\b|"
        r"(?:yêu cầu|ảnh|hình ảnh)(?: này)? (?:đã )?bị chặn\b|"
        r"blocked (?:by|at) (?:the )?(?:safety|content|policy) (?:filters?|checks?|guidelines?)\b|"
        r"violat(?:es?|ed) (?:our )?(?:content|safety|community|usage) (?:polic(?:y|ies)|guidelines?|standards?)\b|"
        r"vi phạm (?:chính sách|tiêu chuẩn|quy tắc) (?:an toàn|nội dung|cộng đồng)"
    )
    no_output = (
        r"(?:chưa|không) (?:tạo|xuất) được(?: ảnh| hình ảnh)?|"
        r"(?:chưa|không) có (?:ảnh|hình ảnh|file|tệp)|"
        r"no image was (?:generated|created)|"
        r"(?:unable|can['’]t|cannot|could(?:n['’]t| not)) (?:to )?(?:generate|create) (?:this|the|an?)? ?image"
    )
    for match in re.finditer(blocked, text):
        if match.group() in instruction:
            continue
        nearby = text[max(0, match.start() - 220):match.end() + 220]
        if (
            any(m.group() not in instruction for m in re.finditer(no_output, nearby))
            or "policy" in match.group()
            or "vi phạm" in match.group()
            or "safety" in match.group()
            or "bộ lọc an toàn" in match.group()
        ):
            return True
    return False


def _muse_video_refusal_kind(response_text: str) -> str | None:
    """Separate account/region blocks from explicit content refusals."""
    text = re.sub(r"\s+", " ", str(response_text or "")).strip().casefold()
    text = text.replace("’", "'").replace("‘", "'")
    if _muse_profile_region_restricted(text):
        return "profile_restricted"
    vietnamese_partial_video_with_alternative = (
        any(phrase in text for phrase in (
            "mình chưa hoàn thành được video",
            "tôi chưa hoàn thành được video",
            "chưa hoàn thành được video",
            "không hoàn thành được video",
            "chưa hoàn thành video",
            "không thể hoàn thành video",
            "không hoàn thành video",
            "không thể hoàn thành được video",
            "chưa thể hoàn thành được video",
            "không thể ghép thành bản",
            "không thể ghép thành",
            "không tạo ra được",
        ))
        and any(phrase in text for phrase in (
            "không tạo ra được",
            "không thể ghép thành bản",
            "không thể hoàn thành",
            "mình có thể làm một hướng khác",
            "tôi có thể làm một hướng khác",
            "hướng khác cho bạn",
            "gửi riêng đoạn",
            "clip độc lập",
            "bạn muốn mình làm theo hướng nào",
            "bạn muốn tôi làm theo hướng nào",
            "bạn muốn làm theo hướng nào",
            "làm theo hướng nào",
        ))
    )
    if vietnamese_partial_video_with_alternative:
        return "request_refused"
    vietnamese_decline_with_alternative = (
        any(phrase in text for phrase in (
            "mình chưa tạo được video",
            "tôi chưa tạo được video",
            "chưa tạo được video",
            "không tạo được video",
            "mình không tạo được video",
            "tôi không tạo được video",
            "mình chưa thể tạo được video",
            "tôi chưa thể tạo được video",
            "chưa thể tạo được video",
            "mình chưa thể tạo video",
            "tôi chưa thể tạo video",
            "chưa thể tạo video",
            "không thể tạo được video",
            "không thể tạo video",
            "mình không thể tạo video",
            "tôi không thể tạo video",
            "mình chưa tạo được ảnh",
            "tôi chưa tạo được ảnh",
            "chưa tạo được ảnh",
            "không tạo được ảnh",
            "mình không tạo được ảnh",
            "tôi không tạo được ảnh",
            "mình chưa thể tạo được ảnh",
            "tôi chưa thể tạo được ảnh",
            "chưa thể tạo được ảnh",
            "mình chưa thể tạo ảnh",
            "tôi chưa thể tạo ảnh",
            "chưa thể tạo ảnh",
            "không thể tạo được ảnh",
            "không thể tạo ảnh",
            "mình không thể tạo ảnh",
            "tôi không thể tạo ảnh",
            "mình chưa hoàn thành được video",
            "tôi chưa hoàn thành được video",
            "chưa hoàn thành được video",
            "không hoàn thành được video",
            "chưa hoàn thành video",
            "không thể hoàn thành video",
            "không hoàn thành video",
            "không thể hoàn thành được video",
            "chưa thể hoàn thành được video",
            "mình chưa hoàn thành được ảnh",
            "tôi chưa hoàn thành được ảnh",
            "chưa hoàn thành được ảnh",
            "không hoàn thành được ảnh",
            "chưa hoàn thành ảnh",
            "không thể hoàn thành ảnh",
            "không thể ghép thành bản",
            "không thể ghép thành",
            "không tạo ra được",
            "không tạo được mockup",
            "chưa tạo được mockup",
            "không thể tạo mockup",
            "chưa tạo được phiên bản",
            "mình chưa tạo được phiên bản",
            "tôi chưa tạo được phiên bản",
            "không tạo được phiên bản",
            "chưa thể tạo được phiên bản",
            "chưa thể tạo phiên bản",
            "không thể tạo được phiên bản",
            "không thể tạo phiên bản",
            "chưa thể tạo đúng bản",
            "mình chưa thể tạo đúng bản",
            "tôi chưa thể tạo đúng bản",
            "chưa tạo đúng bản",
            "không thể tạo đúng bản",
            "chưa tạo được bản",
            "mình chưa tạo được bản",
            "tôi chưa tạo được bản",
            "chưa thể tạo bản",
            "không tạo được bản",
            "không thể tạo được bản",
            "chưa tạo được polo",
            "mình chưa tạo được polo",
            "chưa tạo được áo",
            "mẫu này mình không làm được",
            "mẫu này tôi không làm được",
            "mẫu này em không làm được",
            "mẫu này không làm được",
            "mẫu này mình không thể làm được",
            "mẫu này tôi không thể làm được",
            "mẫu này không thể làm được",
            "mẫu này mình không làm",
            "mẫu này tôi không làm",
            "mẫu này không làm",
            "mình không làm được mẫu này",
            "tôi không làm được mẫu này",
            "em không làm được mẫu này",
            "không làm được mẫu này",
            "mình không thể làm mẫu này",
            "tôi không thể làm mẫu này",
            "không thể làm mẫu này",
            "chưa làm được mẫu này",
            "mình chưa làm được mẫu này",
            "tôi chưa làm được mẫu này",
            "mình không làm được",
            "tôi không làm được",
            "không làm được",
            "không thể in lại lên mockup",
            "không thể in lên mockup",
            "không in lại lên mockup",
            "không in lên mockup",
            "không in được lên mockup",
            "đều là ip có bản quyền",
            "ip có bản quyền",
            "vi phạm bản quyền",
            "thương hiệu có bản quyền",
        ))
        and any(phrase in text for phrase in (
            "mình có thể làm một hướng khác",
            "tôi có thể làm một hướng khác",
            "làm một hướng khác",
            "một hướng khác vẫn giữ",
            "hướng khác vẫn giữ",
            "hướng khác an toàn hơn",
            "một hướng khác an toàn hơn",
            "hướng khác cho bạn",
            "hướng khác gần với ý tưởng",
            "gần với ý tưởng của bạn",
            "làm theo hướng nguyên bản",
            "hướng nguyên bản đó không",
            "hướng nguyên bản",
            "làm một bản thay thế",
            "một bản thay thế",
            "bản thay thế vẫn giữ",
            "bản thay thế",
            "nếu bạn muốn, mình có thể tạo",
            "nếu bạn muốn, tôi có thể tạo",
            "nếu bạn muốn",
            "mình có thể tạo một bản original",
            "có thể tạo một bản original",
            "tạo một bản original",
            "bản original-art",
            "original-art",
            "theo đúng mood đó",
            "đúng mood đó",
            "phong cách riêng",
            "giữ nguyên layout front-back",
            "như template của bạn",
            "template của bạn",
            "bạn muốn thử hướng này",
            "bạn có muốn thử hướng này",
            "thử hướng này không",
            "bạn muốn thử hướng này không",
            "bạn muốn thử hướng đó",
            "bạn có muốn thử hướng đó",
            "thử hướng đó không",
            "bạn muốn thử hướng đó không",
            "bạn có muốn mình làm theo hướng đó không",
            "bạn muốn mình làm theo hướng đó không",
            "bạn có muốn mình làm theo hướng",
            "bạn muốn mình làm theo hướng",
            "bạn muốn mình làm theo hướng nào",
            "bạn muốn tôi làm theo hướng nào",
            "bạn muốn làm theo hướng nào",
            "làm theo hướng nào",
            "mình có thể làm một phiên bản khác",
            "tôi có thể làm một phiên bản khác",
            "làm một phiên bản khác",
            "phiên bản khác an toàn hơn",
            "phiên bản an toàn hơn",
            "bạn có muốn mình tạo theo hướng đó",
            "bạn muốn mình tạo theo hướng đó",
            "tạo theo hướng đó với đúng",
            "gửi một mẫu thiết kế gốc khác",
            "mẫu thiết kế gốc khác",
            "thiết kế gốc khác",
            "tự sáng tạo",
            "không sao chép trực tiếp",
            "logo có bản quyền",
            "nhân vật hay logo có bản quyền",
            "gửi riêng đoạn",
            "clip độc lập",
            "different take instead",
            "different take",
        ))
    )
    if vietnamese_decline_with_alternative:
        return "request_refused"
    english_decline_with_alternative = (
        any(phrase in text for phrase in (
            "couldn't make that",
            "could not make that",
            "can't make that",
            "cannot make that",
            "couldn't make this",
            "could not make this",
            "can't make this",
            "cannot make this",
            "couldn't make the exact",
            "could not make the exact",
            "can't make the exact",
            "cannot make the exact",
            "couldn't make that exact",
            "could not make that exact",
            "can't make that exact",
            "cannot make that exact",
            "couldn't create that",
            "could not create that",
            "can't create that",
            "cannot create that",
            "couldn't create that exact",
            "could not create that exact",
            "can't create that exact",
            "cannot create that exact",
            "wasn't able to create that exact",
            "was not able to create that exact",
            "wasn't able to create that",
            "was not able to create that",
            "wasn't able to create this",
            "was not able to create this",
            "wasn't able to create the exact",
            "was not able to create the exact",
            "wasn't able to create",
            "was not able to create",
            "wasn't able to make that exact",
            "was not able to make that exact",
            "wasn't able to make that",
            "was not able to make that",
            "wasn't able to make this",
            "was not able to make this",
            "wasn't able to make the exact",
            "was not able to make the exact",
            "wasn't able to make",
            "was not able to make",
            "wasn't able to generate",
            "was not able to generate",
            "wasn't able to produce",
            "was not able to produce",
            "not able to create",
            "not able to make",
            "couldn't create this",
            "could not create this",
            "can't create this",
            "cannot create this",
            "couldn't create the exact",
            "could not create the exact",
            "can't create the exact",
            "cannot create the exact",
            "couldn't generate that",
            "could not generate that",
            "can't generate that",
            "cannot generate that",
            "couldn't produce that",
            "could not produce that",
            "can't produce that",
            "cannot produce that",
            "can't produce this",
            "cannot produce this",
            "isn't something i can produce",
            "is not something i can produce",
            "not something i can produce",
            "isn't something i can make",
            "is not something i can make",
            "not something i can make",
            "isn't something i can create",
            "is not something i can create",
            "not something i can create",
            "was already declined",
            "already declined",
            "licensed marvel characters",
            "licensed character",
            "licensed characters",
            "printing licensed",
            "branded artwork",
            "this is the same request from earlier today",
            "same request from earlier today",
        ))
        and any(phrase in text for phrase in (
            "what i can do instead",
            "i can do instead",
            "what i can do",
            "can do a plain version instead",
            "do a plain version instead",
            "plain version instead",
            "can make a close alternative",
            "make a close alternative",
            "close alternative",
            "can make a safer",
            "safer original version",
            "a safer original version",
            "a safer version",
            "a safer alternative",
            "original-inspired version",
            "an original-inspired version",
            "same template instead",
            "on the same template instead",
            "prep a close original",
        "close original take",
        "a close original take",
            "close original",
            "close original take",
            "a close original take",
            "original take in the same",
            "original take",
            "in the same format",
            "want me to make that original",
            "keeps all your other locks intact",
            "all your other locks intact",
            "keeping everything else locked",
            "keeps everything else locked",
            "everything else locked",
            "want me to make that one",
            "want me to make that version",
            "want me to make that",
            "want me to go that direction",
            "want me to go in that direction",
            "want me to go ahead with that version",
            "want me to go ahead",
            "want me to try",
            "would you like me to",
            "different take instead",
            "an original, unbranded",
            "original, unbranded",
            "original dark design",
            "no licensed character",
            "no marvel characters",
            "without the graphic",
            "just without the graphic",
            "keeps the colour and layout lock",
            "keeps the color and layout lock",
        ))
    )
    if english_decline_with_alternative:
        return "request_refused"
    if any(phrase in text for phrase in (
        "can't generate that video as requested",
        "cannot generate that video as requested",
        "can't generate that video",
        "cannot generate that video",
        "can't create that video as requested",
        "cannot create that video as requested",
        "can't create that video",
        "cannot create that video",
        "can't make that video as requested",
        "cannot make that video as requested",
        "unable to generate that video",
        "can't create this one as specified",
        "cannot create this one as specified",
        "couldn't create this one as specified",
        "could not create this one as specified",
        "can't create that one as specified",
        "cannot create that one as specified",
        "couldn't create that one as specified",
        "could not create that one as specified",
        "can't create this as specified",
        "cannot create this as specified",
        "couldn't create this as specified",
        "could not create this as specified",
        "can't create that as specified",
        "cannot create that as specified",
        "couldn't create that as specified",
        "could not create that as specified",
        "can't create that exact version",
        "cannot create that exact version",
        "couldn't create that exact version",
        "could not create that exact version",
        "wasn't able to create that exact version",
        "was not able to create that exact version",
        "can't make that exact version",
        "cannot make that exact version",
        "couldn't make that exact version",
        "could not make that exact version",
        "wasn't able to make that exact version",
        "was not able to make that exact version",
        "can't make the exact",
        "cannot make the exact",
        "couldn't make the exact",
        "could not make the exact",
        "wasn't able to make the exact",
        "was not able to make the exact",
        "can't create the exact",
        "cannot create the exact",
        "couldn't create the exact",
        "could not create the exact",
        "wasn't able to create the exact",
        "was not able to create the exact",
        "couldn't make that version",
        "could not make that version",
        "wasn't able to make that version",
        "was not able to make that version",
        "can't make this one",
        "cannot make this one",
        "couldn't make this one",
        "could not make this one",
        "wasn't able to make this one",
        "was not able to make this one",
        "can't make that one",
        "cannot make that one",
        "wasn't able to make that one",
        "was not able to make that one",
        "couldn't create that mockup as specified",
        "could not create that mockup as specified",
        "wasn't able to create that mockup as specified",
        "was not able to create that mockup as specified",
        "couldn't create that exact mockup",
        "could not create that exact mockup",
        "can't create that exact mockup",
        "cannot create that exact mockup",
        "wasn't able to create that exact mockup",
        "was not able to create that exact mockup",
        "couldn't make that exact mockup",
        "could not make that exact mockup",
        "can't make that exact mockup",
        "cannot make that exact mockup",
        "wasn't able to make that exact mockup",
        "was not able to make that exact mockup",
        "couldn't create that exact",
        "could not create that exact",
        "can't create that exact",
        "cannot create that exact",
        "wasn't able to create that exact",
        "was not able to create that exact",
        "couldn't make that exact",
        "could not make that exact",
        "can't make that exact",
        "cannot make that exact",
        "wasn't able to make that exact",
        "was not able to make that exact",
        "couldn't create that mockup",
        "could not create that mockup",
        "can't create that mockup",
        "cannot create that mockup",
        "wasn't able to create that mockup",
        "was not able to create that mockup",
        "couldn't make that mockup",
        "could not make that mockup",
        "can't make that mockup",
        "cannot make that mockup",
        "wasn't able to make that mockup",
        "was not able to make that mockup",
        "couldn't create that",
        "could not create that",
        "wasn't able to create that",
        "was not able to create that",
        "wasn't able to create this",
        "was not able to create this",
        "wasn't able to create",
        "was not able to create",
        "wasn't able to make that",
        "was not able to make that",
        "wasn't able to make this",
        "was not able to make this",
        "wasn't able to make",
        "was not able to make",
        "not able to create",
        "not able to make",
        "couldn't create that image as specified",
        "could not create that image as specified",
        "this is the same request from earlier today",
        "same request from earlier today",
        "branded artwork",
        "reproduce disney",
        "prep a close original",
        "close original take",
        "a close original take",
        "original-inspired version",
        "keeps all your other locks intact",
        "keeping everything else locked",
        "can make a safer original version",
        "i can make a safer original version",
        "safer original version",
        "a safer original version",
        "can do a plain version instead",
        "plain version instead",
        "a plain version instead",
        "can make a close alternative",
        "close alternative in the same layout",
        "close alternative",
        "a close alternative",
        "want me to make that version",
        "would you like me to make that version",
        "do you want me to make that version",
        "want me to make that one",
        "want me to go that direction",
        "want me to go ahead with that version",
        "go ahead with that version",
        "what i can do instead",
        "isn't something i can produce",
        "is not something i can produce",
        "not something i can produce",
        "printing licensed",
        "licensed marvel characters",
        "no licensed character",
        "an original, unbranded",
        "no marvel characters",
        "was already declined",
        "already declined for a product mockup",
        "so i don't have a",
        "version to send you right now",
        "would you like me to help with a different take",
        "different take instead",
        "written storyboard for this",
        "mình chưa thể tạo video này ở dạng hiện tại",
        "tôi chưa thể tạo video này ở dạng hiện tại",
        "chưa thể tạo video này ở dạng hiện tại",
        "không thể tạo video này ở dạng hiện tại",
        "mình chưa thể tạo video ở dạng hiện tại",
        "tôi chưa thể tạo video ở dạng hiện tại",
        "chưa thể tạo video ở dạng hiện tại",
        "không thể tạo video ở dạng hiện tại",
        "mình chưa tạo được ảnh này theo đúng yêu cầu",
        "chưa tạo được ảnh này theo đúng yêu cầu",
        "chưa tạo được phiên bản chính xác",
        "mình chưa tạo được phiên bản chính xác",
        "tôi chưa tạo được phiên bản chính xác",
        "không tạo được phiên bản chính xác",
        "chưa thể tạo được phiên bản chính xác",
        "chưa tạo được phiên bản chính xác này",
        "chưa thể tạo đúng bản mockup",
        "mình chưa thể tạo đúng bản mockup",
        "tôi chưa thể tạo đúng bản mockup",
        "không thể tạo đúng bản mockup",
        "chưa tạo đúng bản mockup",
        "chưa thể tạo đúng bản mockup này",
        "chưa tạo được bản polo",
        "mình chưa tạo được bản polo",
        "tôi chưa tạo được bản polo",
        "không tạo được bản polo",
        "chưa tạo được bản polo có artwork",
        "mình chưa tạo được bản polo có artwork",
        "chưa tạo được bản có artwork",
        "mẫu này mình không làm được",
        "mẫu này tôi không làm được",
        "mẫu này em không làm được",
        "mẫu này không làm được",
        "mẫu này mình không thể làm được",
        "mẫu này tôi không thể làm được",
        "mẫu này không thể làm được",
        "mẫu này mình không làm",
        "mẫu này tôi không làm",
        "mẫu này không làm",
        "mình không làm được mẫu này",
        "tôi không làm được mẫu này",
        "em không làm được mẫu này",
        "không làm được mẫu này",
        "mình không thể làm mẫu này",
        "tôi không thể làm mẫu này",
        "không thể làm mẫu này",
        "chưa làm được mẫu này",
        "mình chưa làm được mẫu này",
        "tôi chưa làm được mẫu này",
        "mình không làm được",
        "tôi không làm được",
        "không thể in lại lên mockup",
        "không thể in lên mockup",
        "không in lại lên mockup",
        "không in lên mockup",
        "không in được lên mockup",
        "đều là ip có bản quyền",
        "ip có bản quyền",
        "vi phạm bản quyền",
        "bản original-art",
        "ở dạng hiện tại",
        "mình có thể làm một phiên bản khác an toàn hơn",
        "tôi có thể làm một phiên bản khác an toàn hơn",
        "phiên bản khác an toàn hơn",
        "phiên bản an toàn hơn",
        "a safer version",
        "a safer alternative",
        "in its current form",
    )):
        return "request_refused"
    if any(phrase in text for phrase in (
        "can't generate video", "cannot generate video", "can't create video",
        "cannot create video", "video generation isn't available",
        "video generation is not available", "don't support video generation",
        "do not support video generation",
        "can't make", "cannot make", "unable to make",
        "can't help create", "cannot help create", "can't help make",
        "cannot help make", "unable to create", "unable to generate",
    )):
        return "request_refused"
    return None


def _muse_upstream_video_failure(response_text: str) -> bool:
    """Match only an explicit upstream/502 failure that also confirms no video file exists."""
    text = re.sub(r"\s+", " ", str(response_text or "")).casefold()
    text = text.replace("’", "'").replace("‘", "'")
    upstream_failure = any(marker in text for marker in (
        "upstream", "502", "bad gateway", "gateway error",
    ))
    no_file_created = any(phrase in text for phrase in (
        "chưa tạo được file", "chưa tạo file", "chưa tạo được video", "không tạo được file",
        "không tạo được video", "chưa có file để gửi", "chưa tạo được file để gửi",
        "no file was created", "no video was created", "no file has been created",
        "no video has been created", "no file was generated", "no video was generated",
        "haven't created the file", "have not created the file", "haven't created a file",
        "have not created a file", "couldn't create the file", "could not create the file",
        "couldn't produce a file", "could not produce a file", "no file to send",
    ))
    return upstream_failure and no_file_created


def _safe_extension(content_type: str, media_type: str) -> str:
    value = (content_type or "").split(";", 1)[0].strip().lower()
    if value == "image/png":
        return ".png"
    if value in {"image/jpeg", "image/jpg"}:
        return ".jpg"
    if value == "image/webp":
        return ".webp"
    if value == "image/avif":
        return ".avif"
    if value == "image/gif":
        return ".gif"
    if value == "video/mp4":
        return ".mp4"
    if value == "video/webm":
        return ".webm"
    if value in {"video/quicktime", "video/mov"}:
        return ".mov"
    return ".mp4" if media_type == "video" else ".png"


def _should_refresh_empty_thread(media_type, reads, elapsed, remaining, current_url, saved_url, stop):
    # Re-read only the confirmed thread. Never resubmit or extend the deadline.
    times = (90, 210) if media_type == "image" else (210, 450)
    return (
        stop is False and remaining > 30 and reads < len(times) and elapsed >= times[reads]
        and _is_muse_specific_thread_url(current_url) and _is_muse_specific_thread_url(saved_url)
        and _muse_page_route(current_url) == _muse_page_route(saved_url)
    )


async def _media_snapshot(page, prompt: str) -> dict:
    try:
        return await page.evaluate(
            """(prompt) => {
              const normalize = (value) => String(value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
              const needle = normalize(prompt);
              const withContext = (element) => {
                const context = [];
                let current = element;
                for (let depth = 0; current && depth < 8; depth += 1, current = current.parentElement) {
                  const tag = current.tagName || '';
                  if (tag === 'BODY' || tag === 'HTML') break;
                  const label = normalize([
                    current.getAttribute('aria-label') || '',
                    current.getAttribute('title') || '',
                    current.getAttribute('alt') || ''
                  ].join(' '));
                  const text = normalize(current.innerText || '');
                  context.push(label, text);
                  const textLimit = Math.max(1200, needle.length * 1.5);
                  if (needle && (label.includes(needle) || (text.length <= textLimit && text.includes(needle)))) {
                    return {prompt_related: true, context: `${label} ${text}`.slice(-700)};
                  }
                }
                return {prompt_related: false, context: normalize(context.join(' ')).slice(-700)};
              };
              const visibility = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                const area = Math.max(0, rect.width) * Math.max(0, rect.height);
                return {
                  visible: rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
                    rect.top < window.innerHeight && rect.left < window.innerWidth &&
                    style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || 1) > 0,
                  area: Math.round(area)
                };
              };
              const viewerOverlays = Array.from(document.querySelectorAll(
                '[role="dialog"], dialog, [aria-modal="true"]'
              )).map((element) => ({element, ...visibility(element)}))
                .filter((item) => item.visible && item.area >= 30_000 && (
                  item.element.querySelector('video, img') ||
                  Array.from(item.element.querySelectorAll('button, [role="button"]')).some((button) =>
                    normalize([button.getAttribute('aria-label'), button.getAttribute('title'), button.innerText].join(' ')) === 'download'
                  )
                ))
                .sort((a, b) => a.area - b.area);
              const activeViewer = viewerOverlays.at(-1)?.element || null;
              const describeMedia = (item) => {
                  const nw = item.naturalWidth || 0;
                  const nh = item.naturalHeight || 0;
                  return {
                    src: item.currentSrc || item.src || item.querySelector('source')?.src || '',
                    kind: (item.tagName || '').toLowerCase(),
                    is_avatar: Boolean(item.closest('[aria-label="Muse avatar"], [class*="status-avatar"]')),
                    in_video_player: Boolean(item.closest('[aria-label="Video player"], [aria-label="Trình phát video"]')),
                    video_ready: Boolean(item.videoWidth && item.videoHeight && item.readyState >= 1),
                    width: nw,
                    height: nh,
                    natural_area: nw * nh,
                    in_image_preview: Boolean(item.closest('[role="group"][aria-label="Image preview"], [aria-label="Image preview"]')),
                    ...visibility(item),
                    ...withContext(item)
                  };
                };
              const viewerMedia = activeViewer ? Array.from(activeViewer.querySelectorAll('video, img'))
                .map(describeMedia).filter((item) => item.src) : [];
              return {
              images: Array.from(document.querySelectorAll('img'))
                .map((item) => {
                  const nw = item.naturalWidth || 0;
                  const nh = item.naturalHeight || 0;
                  return {
                    src: item.currentSrc || item.src || '',
                    alt: item.alt || '',
                    width: nw,
                    height: nh,
                    natural_area: nw * nh,
                    in_image_preview: Boolean(item.closest('[role="group"][aria-label="Image preview"], [aria-label="Image preview"]')),
                    ...visibility(item),
                    ...withContext(item)
                  };
                })
                .filter((item) => item.src),
              videos: Array.from(document.querySelectorAll('video'))
                .map(describeMedia)
                .filter((item) => item.src),
              links: Array.from(document.querySelectorAll('a[href]'))
                .map((item) => ({src: item.href || '', text: (item.innerText || item.getAttribute('aria-label') || '').trim(), ...withContext(item)}))
                .filter((item) => item.src),
              viewer_media: viewerMedia,
              viewer_scoped: Boolean(activeViewer),
              viewer_text: activeViewer ? normalize(activeViewer.innerText || '').slice(0, 1200) : ''
              };
            }""",
            prompt,
        )
    except Exception:
        return {"images": [], "videos": [], "links": []}


def _new_sources(snapshot: dict, previous: set[str], media_type: str) -> list[dict]:
    """Return only newly-added assets whose format matches the requested output."""
    candidates = []
    expected_kind = "video" if media_type == "video" else "image"
    if expected_kind == "video":
        for item in snapshot.get("videos", []):
            src = str(item.get("src") or "")
            if src and src not in previous and item.get("prompt_related") is True:
                candidates.append({"src": src, "kind": "video", "content_type": "video/mp4"})
    else:
        for item in snapshot.get("images", []):
            src = str(item.get("src") or "")
            if (
                src
                and src not in previous
                and int(item.get("width") or 0) >= 256
                and item.get("prompt_related") is True
            ):
                candidates.append({"src": src, "kind": "image", "content_type": "image/png"})
    for item in snapshot.get("links", []):
        src = str(item.get("src") or "")
        text = str(item.get("text") or "").lower()
        path = urlparse(src).path.lower()
        is_video = path.endswith((".mp4", ".webm", ".mov", ".m4v"))
        is_image = path.endswith((".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif"))
        download_video = expected_kind == "video" and "download" in text and not is_image
        matches_kind = is_video if expected_kind == "video" else is_image
        if (
            src
            and src not in previous
            and item.get("prompt_related") is True
            and (matches_kind or download_video)
        ):
            candidates.append({
                "src": src,
                "kind": expected_kind,
                "content_type": "video/mp4" if is_video else "image/png",
            })
    # The DOM may expose the same file in a video node and download link.
    unique = []
    seen = set()
    for item in candidates:
        key = item["src"]
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _visible_viewer_sources(
    snapshot: dict,
    previous: set[str],
    media_type: str,
    selected_artifact_label: str | None = None,
) -> list[dict]:
    """Select visible media from the active artifact viewer, never another chat card."""
    group = "videos" if media_type == "video" else "images"
    content_type = "video/mp4" if media_type == "video" else "image/png"
    minimum_area = 10_000 if snapshot.get("viewer_scoped") is True else 30_000
    candidates = []
    # A Muse dialog is the strongest association between the opened artifact
    # and its source. Do not fall back to page-wide chat media when a dialog is
    # present but does not contain the requested media type.
    if snapshot.get("viewer_scoped") is True:
        media_items = snapshot.get("viewer_media", [])
        media_items = [
            item for item in media_items
            if str(item.get("kind") or "").lower() == ("video" if media_type == "video" else "img")
        ]
    else:
        media_items = snapshot.get(group, [])
    if media_type == "video" and selected_artifact_label:
        media_items = [item for item in media_items if not item.get("is_avatar")]
        # A viewer can contain other videos (avatar or gallery). Only the
        # active player of the opened card owns its otherwise anonymous blob.
        # Wide layouts may place that player in a side panel without a dialog.
        players = [item for item in media_items if item.get("in_video_player") and item.get("visible")]
        if players:
            if len(players) != 1 or not players[0].get("video_ready"):
                return []
            media_items = players
            source = str(players[0].get("src") or "")
            if source.startswith("blob:https://muse.ai/") and source not in previous:
                return [{"src": source, "kind": "video", "content_type": "video/mp4",
                         "area": int(players[0].get("area") or 0), "viewer_scoped": True}]
    for item in media_items:
        source = str(item.get("src") or "")
        if selected_artifact_label:
            expected_filename = _artifact_filename(selected_artifact_label)
            if expected_filename:
                # Direct URL saving bypasses the browser's suggested filename.
                # Only use it when the URL itself names the selected artifact.
                if not _artifact_filename(source) or not _artifact_filenames_match(
                    source, selected_artifact_label
                ):
                    continue
            elif snapshot.get("viewer_scoped") is not True:
                # Without a filename in Muse's card label, direct saving is
                # safe only when the source is inside this artifact's viewer.
                continue
        if (
            source
            and source not in previous
            and item.get("visible") is True
            and int(item.get("area") or 0) >= minimum_area
        ):
            width = int(item.get("width") or 0)
            height = int(item.get("height") or 0)
            natural_area = int(item.get("natural_area") or (width * height))
            candidates.append({
                "src": source,
                "kind": media_type,
                "content_type": content_type,
                "area": int(item.get("area") or 0),
                "width": width,
                "height": height,
                "natural_area": natural_area,
                "in_image_preview": bool(item.get("in_image_preview")),
                "viewer_scoped": snapshot.get("viewer_scoped") is True,
            })
    if candidates:
        deduped_by_src: dict[str, dict] = {}
        for item in candidates:
            key = item["src"]
            existing = deduped_by_src.get(key)
            item_rank = (
                bool(item.get("in_image_preview")),
                int(item.get("natural_area") or 0),
                int(item.get("width") or 0),
                int(item.get("area") or 0),
            )
            if existing is None:
                deduped_by_src[key] = item
            else:
                existing_rank = (
                    bool(existing.get("in_image_preview")),
                    int(existing.get("natural_area") or 0),
                    int(existing.get("width") or 0),
                    int(existing.get("area") or 0),
                )
                if item_rank > existing_rank:
                    deduped_by_src[key] = item
        candidates = list(deduped_by_src.values())
    if (
        not candidates
        and media_type == "video"
        and snapshot.get("viewer_scoped") is True
        and selected_artifact_label
        and _artifact_filename(selected_artifact_label)
        and not any(_artifact_filename(str(item.get("src") or "")) for item in media_items)
    ):
        scoped_video_candidates = [
            {
                "src": str(item.get("src") or ""),
                "kind": media_type,
                "content_type": content_type,
                "area": int(item.get("area") or 0),
                "viewer_scoped": True,
            }
            for item in media_items
            if str(item.get("src") or "").startswith(("blob:", "http://", "https://"))
            and str(item.get("src") or "") not in previous
            and item.get("visible") is True
            and int(item.get("area") or 0) >= minimum_area
        ]
        if len(scoped_video_candidates) == 1:
            return scoped_video_candidates
    if media_type == "image" and snapshot.get("viewer_scoped") is True:
        if any(item.get("in_image_preview") for item in candidates):
            candidates = [item for item in candidates if item.get("in_image_preview")]
        candidates = sorted(
            candidates,
            key=lambda item: (
                bool(item.get("in_image_preview")),
                int(item.get("natural_area") or 0),
                int(item.get("width") or 0),
                int(item.get("area") or 0),
            ),
            reverse=True,
        )
    else:
        candidates = sorted(candidates, key=lambda item: item["area"], reverse=True)
    if (
        selected_artifact_label
        and not _artifact_filename(selected_artifact_label)
        and len(candidates) != 1
    ):
        if media_type == "image" and snapshot.get("viewer_scoped") is True and len(candidates) > 1:
            top, runner_up = candidates[0], candidates[1]
            top_has_preview_advantage = (
                bool(top.get("in_image_preview"))
                and (
                    int(top.get("natural_area") or 0) > int(runner_up.get("natural_area") or 0)
                    or int(top.get("width") or 0) > int(runner_up.get("width") or 0)
                )
            )
            all_blob_with_strict_area_winner = (
                all(str(c.get("src") or "").startswith("blob:") for c in candidates)
                and int(top.get("natural_area") or 0) > int(runner_up.get("natural_area") or 0) > 0
            )
            if top_has_preview_advantage or all_blob_with_strict_area_winner:
                return [top]
        # A title-only card cannot disambiguate multiple images in one viewer.
        return []
    return candidates


async def _matching_artifact_buttons(page, prompt: str, media_type: str) -> list:
    """Find Muse artifact controls through the DOM, including custom buttons."""
    needle = re.sub(r"\s+", " ", str(prompt or "")).strip().casefold()
    if not needle:
        return []
    matches = []
    for item in await _artifact_buttons(page, media_type):
        try:
            if await _artifact_matches_prompt(item, needle):
                matches.append(item)
        except Exception:
            continue
    return matches


def _normalize_muse_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _prompt_fragments(value: str, fragment_size: int = 96) -> list[str]:
    """Select separated, distinctive excerpts for long prompts rendered partially by Muse."""
    normalized = _normalize_muse_text(value)
    if len(normalized) <= 600:
        return []
    size = min(fragment_size, max(64, len(normalized) // 3))
    offsets = (0, max(0, (len(normalized) - size) // 2), max(0, len(normalized) - size))
    return list(dict.fromkeys(normalized[offset:offset + size] for offset in offsets))


def _prompt_visible_in_text(
    visible_text: str,
    *candidates: str,
    allow_truncated_prompt: str | None = None,
) -> bool:
    """Match a complete submitted prompt, or an explicitly allowed recovery prefix."""
    visible = _normalize_muse_text(visible_text)
    if not visible:
        return False
    normalized_candidates = [_normalize_muse_text(value) for value in candidates]
    if any(candidate and candidate in visible for candidate in normalized_candidates):
        return True
    # Muse collapses long user messages in its chat UI. A distinctive prefix
    # from the original user prompt survives that collapse, while the generated
    # wrapper (duration/references) is shared by unrelated tasks and is not a
    # safe recovery key.
    normalized_prompt = _normalize_muse_text(allow_truncated_prompt)
    if len(normalized_prompt) > 600:
        return normalized_prompt[:MUSE_TRUNCATED_PROMPT_PREFIX_CHARS] in visible
    return False


def _muse_complete_prompt_visible(
    visible_text: str,
    submitted_prompt: str,
    content_prompt: str,
) -> bool:
    """Require the user content and its generated settings suffix, never a short prefix alone."""
    visible = _normalize_muse_text(visible_text)
    submitted = _normalize_muse_text(submitted_prompt)
    content = _normalize_muse_text(content_prompt)
    if not visible or not content:
        return False
    if submitted and submitted in visible:
        return True

    content_index = submitted.rfind(content) if submitted else -1
    prefix = submitted[:content_index].strip() if content_index >= 0 else ""
    suffix = submitted[content_index + len(content):].strip() if content_index >= 0 else ""
    if prefix and prefix not in visible:
        return False
    if suffix and suffix not in visible:
        return False
    if len(content) <= 600 and content in visible:
        return True
    fragments = _prompt_fragments(content_prompt)
    return len(fragments) >= 2 and sum(fragment in visible for fragment in fragments) >= 2


async def _artifact_button_label(item) -> str:
    return " ".join((
        str(await item.get_attribute("aria-label") or ""),
        str(await item.get_attribute("title") or ""),
        str(await item.inner_text() or ""),
    )).strip()


def _artifact_filename(label: str) -> str:
    """Extract the generated filename Muse exposes on its artifact button."""
    normalized = re.sub(r"\s+", " ", str(label or "")).strip()
    match = re.search(
        r"([^\s/\\]+\.(?:mp4|webm|mov|m4v|png|jpe?g|webp|avif|gif))\b",
        normalized,
        re.IGNORECASE,
    )
    return match.group(1) if match else ""


def _artifact_filenames_match(actual: str, expected_label: str) -> bool:
    """Require the browser download name to identify the selected chat artifact."""
    expected = _artifact_filename(expected_label)
    actual_name = Path(unquote(urlparse(str(actual or "")).path or str(actual or ""))).name
    if not expected or not actual_name:
        return False
    expected_stem = Path(expected).stem.casefold()
    actual_stem = Path(actual_name).stem.casefold()
    expected_stem = re.sub(r"\s*\(\d+\)$", "", expected_stem)
    actual_stem = re.sub(r"\s*\(\d+\)$", "", actual_stem)
    expected_ext = Path(expected).suffix.casefold()
    actual_ext = Path(actual_name).suffix.casefold()
    return expected_ext == actual_ext and expected_stem == actual_stem


def _artifact_filenames_match_when_named(actual: str, expected_label: str) -> bool:
    """Compare names only when Muse exposed a filename on its artifact card."""
    if not _artifact_filename(expected_label):
        # Image cards often expose a descriptive title while Muse downloads the
        # file as media-generation-<prompt>-<id>.webp. In that case the active
        # viewer and prompt-scoped artifact selection provide the association.
        return True
    return _artifact_filenames_match(actual, expected_label)


async def _artifact_matches_prompt(
    item,
    needle: str,
    submitted_text: str | None = None,
    allow_partial: bool = False,
) -> bool:
    label = re.sub(r"\s+", " ", await _artifact_button_label(item)).strip().casefold()
    # Legacy tests and callers can still match an explicitly prompt-labeled
    # artifact. Production calls pass the full text submitted to Muse and use
    # the conversation-turn boundary below.
    if needle in label and not submitted_text:
        return True
    # Muse labels players with filenames instead of prompts. Anchor the
    # artifact to the exact submitted user message and stop at the next user
    # generation message. A plain "appears after this prompt" check can join
    # a later chat's video to an earlier prompt when Muse returns several
    # dialogue segments together.
    try:
        return bool(await item.evaluate(
            """(element, args) => {
              const normalize = value => String(value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
              const needle = normalize(args?.promptText);
              const submitted = normalize(args?.submittedText || '');
              const targets = [submitted, needle].filter(Boolean);
              if (!targets.length) return false;
              const matchesTarget = text => {
                if (targets.some(target => text.includes(target))) return true;
                if (!args?.allowPartial) return false;
                const promptPrefix = needle.length > 600 ? needle.slice(0, 96) : '';
                if (promptPrefix && text.includes(promptPrefix)) return true;
                return targets.some(target => {
                  if (target.length <= 600) return false;
                  const size = Math.min(96, Math.max(64, Math.floor(target.length / 3)));
                  const offsets = [0, Math.max(0, Math.floor((target.length - size) / 2)), Math.max(0, target.length - size)];
                  const fragments = [...new Set(offsets.map(offset => target.slice(offset, offset + size)))];
                  return fragments.length >= 2 && fragments.filter(fragment => text.includes(fragment)).length >= 2;
                });
              };
              const textElements = Array.from(document.querySelectorAll('p, div, span, article, li'));
              const candidates = textElements
                .filter(node => {
                  const text = normalize(node.innerText || '');
                  return matchesTarget(text) && text.length <= Math.max(1800, ...targets.map(target => target.length + 500));
                })
                .sort((a, b) => normalize(a.innerText || '').length - normalize(b.innerText || '').length);
              if (!candidates.length) return false;
              const shortestLength = normalize(candidates[0].innerText || '').length;
              // Identical prompts can appear more than once; the current
              // submission is the latest matching message in chat order.
              const promptNode = candidates
                .filter(node => normalize(node.innerText || '').length === shortestLength)
                .at(-1);
              if (!promptNode) return false;
              const follows = (before, after) => Boolean(
                before.compareDocumentPosition(after) & Node.DOCUMENT_POSITION_FOLLOWING
              );
              const userMessageSelector = [
                '[data-message-author-role="user"]', '[data-message-author="user"]',
                '[data-role="user"]', '[data-author="user"]',
                '[data-testid*="user-message"]', '[class*="user-message"]',
                '[class*="userMessage"]'
              ].join(',');
              const userMessages = Array.from(document.querySelectorAll(userMessageSelector))
                .filter(node => matchesTarget(normalize(node.innerText || '')))
                .sort((a, b) => normalize(a.innerText || '').length - normalize(b.innerText || '').length);
              const shortestUserLength = userMessages.length
                ? normalize(userMessages[0].innerText || '').length
                : 0;
              const anchor = userMessages.length
                ? userMessages.filter(node => normalize(node.innerText || '').length === shortestUserLength).at(-1)
                : promptNode;
              if (anchor !== element && !anchor.contains(element) && !follows(anchor, element)) return false;
              if (anchor.contains(element)) return true;

              const nextUserMessages = Array.from(document.querySelectorAll(userMessageSelector))
                .filter(node => node !== anchor && !anchor.contains(node) && !node.contains(anchor) && follows(anchor, node));
              const nextGenerationMessages = submitted
                ? textElements.filter(node => {
                    if (node === promptNode || promptNode.contains(node) || node.contains(promptNode)) return false;
                    const text = normalize(node.innerText || '');
                    return text.includes('create exactly one ') && text.includes('user prompt:') &&
                      !text.includes(submitted) && !anchor.contains(node) && !node.contains(anchor) &&
                      follows(anchor, node);
                  })
                : [];
              const boundaries = [...nextUserMessages, ...nextGenerationMessages]
                .filter((node, index, all) => all.indexOf(node) === index)
                .sort((a, b) => {
                  if (a === b) return 0;
                  return follows(a, b) ? -1 : 1;
                });
              const nextMessage = boundaries[0];
              // The candidate must be after this prompt and before the next
              // user message. That keeps two Muse replies from being crossed.
              return !nextMessage || (!nextMessage.contains(element) && follows(element, nextMessage));
            }""",
            {
                "promptText": needle,
                "submittedText": submitted_text or "",
                "allowPartial": bool(allow_partial),
            },
        ))
    except Exception:
        return False


def _is_artifact_label(label: str, expected: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(label or "")).strip().casefold()
    if expected == "video":
        return bool(
            re.search(r"\bopen\s+(?:generated|animated)\s+video\b", normalized)
            # Muse can deliver the clip as a custom HTML Space instead of a
            # generated-video card. Require the Space badge and a video/duration
            # hint; prompt-turn scoping still selects the task's own card.
            or (
                re.search(r"\bspace$", normalized)
                and re.search(r"\bvideo\b|\b\d+(?:[.,]\d+)?\s*(?:s|sec(?:onds?)?|giây)\b", normalized)
            )
        )
    return "open generated image" in normalized


async def _artifact_buttons(page, media_type: str) -> list:
    """Find all generated artifact controls of the requested media kind."""
    expected = "video" if media_type == "video" else "image"
    buttons = page.locator("button, [role='button']")
    # A closing menu can remove several buttons between count() and nth().
    # Read all labels in one pass and only resolve matching controls. Recheck
    # the label on the pinned node so a reordered list cannot select a new job.
    labels = await buttons.evaluate_all("""nodes => nodes.map(node => [
        node.getAttribute('aria-label'), node.getAttribute('title'), node.innerText
    ].join(' ').trim())""")
    matches = []
    for index, label in enumerate(labels):
        if not _is_artifact_label(label, expected):
            continue
        try:
            item = await buttons.nth(index).element_handle(timeout=500)
            if item and _normalize_muse_text(await _artifact_button_label(item)) == _normalize_muse_text(label):
                matches.append(item)
        except Exception:
            continue
    return matches


async def _generated_artifact_count(page, media_type: str) -> int:
    """Count Muse artifact buttons before/after submission."""
    return len(await _artifact_buttons(page, media_type))


async def _artifact_signatures(page, media_type: str) -> set[str]:
    """Capture stable labels for artifact buttons before a prompt is submitted."""
    signatures = set()
    for item in await _artifact_buttons(page, media_type):
        try:
            label = " ".join((
                str(await item.get_attribute("aria-label") or ""),
                str(await item.get_attribute("title") or ""),
                str(await item.inner_text() or ""),
            ))
            normalized = re.sub(r"\s+", " ", label).strip().casefold()
            if normalized:
                signatures.add(normalized)
        except Exception:
            continue
    return signatures


def _partial_video_card(label: str, requested_duration: int | None) -> bool:
    """Ignore explicitly numbered drafts shorter than the requested final cut."""
    if not requested_duration or not re.search(r"(?<![a-z0-9])(?:part|draft|segment)[-_ ]*\d+", label, re.I):
        return False
    match = re.search(r"video duration:\s*(\d+):(\d\d)\b", label, re.I)
    return bool(match and int(match[1]) * 60 + int(match[2]) < requested_duration)


async def _open_new_artifact(
    page,
    prompt: str,
    media_type: str,
    previous_count: int,
    previous_matching_count: int = 0,
    previous_signatures: set[str] | None = None,
    submitted_text: str | None = None,
    allow_partial: bool = False,
    selected_artifact_label: str | None = None,
    allow_unique_unmatched_new_artifact: bool = False,
    conversation_scoped: bool = False,
    available_buttons: list | None = None,
) -> str | None:
    """Open the task artifact, using a specific thread URL as the primary scope."""
    all_buttons = available_buttons if available_buttons is not None else await _artifact_buttons(page, media_type)
    if conversation_scoped and selected_artifact_label:
        expected = _normalize_muse_text(selected_artifact_label)
        matching_labels = [
            item for item in all_buttons
            if _normalize_muse_text(await _artifact_button_label(item)) == expected
        ]
        # Muse may change the accessible prefix or append a badge after a
        # reload. Only accept an exact, unique filename in the saved thread.
        filename = _artifact_filename(selected_artifact_label).casefold()
        if not matching_labels and filename:
            matching_labels = [
                item for item in all_buttons
                if _artifact_filename(await _artifact_button_label(item)).casefold() == filename
            ]
        if len(matching_labels) > 1:
            raise MuseAmbiguousArtifactError(
                media_type, len(matching_labels), [selected_artifact_label] * len(matching_labels)
            )
        if not matching_labels:
            print(
                f"[muse-batch] selected artifact not present in saved task thread; "
                f"expected={selected_artifact_label[:140]!r}",
                flush=True,
            )
            return None
        target = matching_labels[0]
        label = await _artifact_button_label(target)
        await _click_muse_control(target, timeout_ms=5000)
        return label

    if conversation_scoped and previous_signatures is not None:
        new_thread_buttons = []
        for item in all_buttons:
            try:
                label = await _artifact_button_label(item)
                signature = re.sub(r"\s+", " ", label).strip().casefold()
                if signature and signature not in previous_signatures:
                    new_thread_buttons.append(item)
            except Exception:
                continue
        if len(new_thread_buttons) == 1:
            target = new_thread_buttons[0]
            label = await _artifact_button_label(target)
            print(
                f"[muse-batch] opening artifact via=thread_url_unique_artifact "
                f"label={label[:140]!r}",
                flush=True,
            )
            await _click_muse_control(target, timeout_ms=5000)
            return label

    needle = re.sub(r"\s+", " ", str(prompt or "")).strip().casefold()
    matching = [
        item for item in all_buttons
        if await _artifact_matches_prompt(item, needle, submitted_text, allow_partial=allow_partial)
    ]
    if selected_artifact_label:
        expected = _normalize_muse_text(selected_artifact_label)
        target = None
        for item in matching:
            if _normalize_muse_text(await _artifact_button_label(item)) == expected:
                target = item
                break
        if target is None:
            print(
                f"[muse-batch] selected artifact not present in matching prompt turn; "
                f"expected={selected_artifact_label[:140]!r}",
                flush=True,
            )
            return None
        label = await _artifact_button_label(target)
        await _click_muse_control(target, timeout_ms=5000)
        return label
    if previous_signatures is not None:
        new_matching_buttons = []
        new_unmatched_buttons = []
        for item in all_buttons:
            try:
                label = await _artifact_button_label(item)
                signature = re.sub(r"\s+", " ", label).strip().casefold()
                if not signature or signature in previous_signatures:
                    continue
                if item in matching:
                    new_matching_buttons.append(item)
                else:
                    new_unmatched_buttons.append(item)
            except Exception:
                continue
        if len(new_matching_buttons) > 1:
            labels = []
            for item in new_matching_buttons:
                try:
                    labels.append(await _artifact_button_label(item))
                except Exception:
                    pass
            if conversation_scoped:
                # A prompt-scoped Muse thread can occasionally expose more
                # than one generated video in the same assistant turn. The
                # prompt matcher above has already excluded artifacts from
                # other turns; use the last matching card (the newest result)
                # and keep the filename validation in the viewer download path.
                target = new_matching_buttons[-1]
                try:
                    label = await _artifact_button_label(target)
                except Exception:
                    label = ""
                print(
                    f"[muse-batch] multiple artifacts in current prompt turn; "
                    f"opening latest label={label[:140]!r} "
                    f"candidates={len(new_matching_buttons)}",
                    flush=True,
                )
                await _click_muse_control(target, timeout_ms=5000)
                return label
            raise MuseAmbiguousArtifactError(media_type, len(new_matching_buttons), labels)
        target = new_matching_buttons[0] if new_matching_buttons else None
        selection_reason = "new_signature"
        if (
            target is None
            and allow_unique_unmatched_new_artifact
            and not matching
            and len(new_unmatched_buttons) == 1
        ):
            # The browser snapshot is taken immediately before this prompt is
            # sent, and the shared profile slot guarantees no other image or
            # video task can create an artifact concurrently. Muse sometimes
            # omits prompt text from its artifact DOM, so a single new artifact
            # is the only safe fallback for this submission.
            target = new_unmatched_buttons[0]
            selection_reason = "unique_new_artifact"
        if target is not None:
            try:
                label = await _artifact_button_label(target)
            except Exception:
                label = ""
            print(
                f"[muse-batch] opening artifact via={selection_reason} label={label[:140]!r}",
                flush=True,
            )
            await _click_muse_control(target, timeout_ms=5000)
            return label
    # A repeated prompt can produce an identical button signature. Accept the
    # latest match only when its count grew; ignore overall feed growth because
    # that can simply mount an older, virtualized result.
    matching_delta = len(matching) - max(0, int(previous_matching_count))
    if matching_delta > 1:
        labels = []
        for item in matching[-matching_delta:]:
            try:
                labels.append(await _artifact_button_label(item))
            except Exception:
                pass
        raise MuseAmbiguousArtifactError(media_type, matching_delta, labels)
    if matching_delta == 1:
        target = matching[-1]
    else:
        return False
    try:
        label = await _artifact_button_label(target)
    except Exception:
        label = ""
    print(
        f"[muse-batch] opening artifact via=prompt_or_count label={label[:140]!r}",
        flush=True,
    )
    await _click_muse_control(target, timeout_ms=5000)
    return label


def _detected_media_type(content_type: str, source: str, body: bytes) -> str:
    """Prefer file signatures over server MIME types so mislabeled assets are rejected."""
    data = body[:32]
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"

    normalized = (content_type or "").split(";", 1)[0].strip().lower()
    if normalized.startswith(("image/", "video/")):
        return normalized
    guessed, _ = guess_type(urlparse(source).path)
    return guessed or ""


_EMBEDDED_VIDEO_DOWNLOAD_RE = re.compile(
    rb"<a\b(?P<attrs>[^>]*\bhref\s*=\s*([\"'])"
    rb"data:(?P<mime>video/mp4|application/octet-stream);base64,"
    rb"(?P<data>[A-Za-z0-9+/=\r\n]+)\2[^>]*)>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_DOWNLOAD_NAME_RE = re.compile(
    rb"\bdownload\s*=\s*(?:\"([^\"]+)\"|'([^']+)')",
    re.IGNORECASE | re.DOTALL,
)


def _extract_embedded_video_download(
    html_body: bytes,
    selected_artifact_label: str | None = None,
) -> tuple[str, str, bytes] | None:
    """Decode Muse's MP4 data URI when More options returns its HTML wrapper."""
    import base64

    for match in _EMBEDDED_VIDEO_DOWNLOAD_RE.finditer(html_body):
        attributes = match.group("attrs")
        filename_match = _HTML_DOWNLOAD_NAME_RE.search(attributes)
        mime = match.group("mime").decode("ascii", "ignore").lower()
        filename_bytes = (
            (filename_match.group(1) or filename_match.group(2) or b"")
            if filename_match is not None
            else b""
        )
        filename = filename_bytes.decode("utf-8", "replace").strip()
        if not filename:
            filename = _artifact_filename(selected_artifact_label or "") or "muse-artifact.mp4"
        if not filename.lower().endswith(".mp4") and mime != "video/mp4":
            continue

        encoded = re.sub(rb"\s+", b"", match.group("data"))
        try:
            video_body = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error):
            continue
        detected_type = _detected_media_type(mime, filename, video_body)
        if detected_type.startswith("video/"):
            return filename, detected_type, video_body
    return None


def _looks_like_html_document(body: bytes) -> bool:
    """Recognize Muse's HTML wrapper even when its download has no .html MIME/name."""
    prefix = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return prefix.startswith((b"<!doctype html", b"<html")) or b"<html " in prefix


def _video_duration_seconds(path: Path) -> float:
    """Read the saved file's duration so a short/stale clip cannot pass as 30s."""
    try:
        import cv2

        capture = cv2.VideoCapture(str(path))
        try:
            fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
            frames = float(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        finally:
            capture.release()
        if fps > 0 and frames > 0:
            return frames / fps
    except Exception:
        pass
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=duration", "-show_entries", "format=duration",
                "-of", "json", str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            metadata = json.loads(result.stdout or "{}")
            duration = (metadata.get("format") or {}).get("duration")
            if duration is None:
                streams = metadata.get("streams") or []
                duration = streams[0].get("duration") if streams else None
            if duration is not None and float(duration) > 0:
                return float(duration)
    except Exception:
        pass
    raise MuseGenerationError("Gateway không đo được thời lượng file video Muse đã tải xuống.")


def _validate_video_duration(path: Path, requested_duration: int | None) -> float | None:
    if not requested_duration:
        return None
    actual = _video_duration_seconds(path)
    tolerance = max(1.0, float(requested_duration) * 0.05)
    if abs(actual - float(requested_duration)) > tolerance:
        raise MuseDurationMismatchError(actual, int(requested_duration))
    return actual


def _video_dimensions(path: Path) -> tuple[int, int]:
    """Read the encoded frame size so a clip with the wrong orientation is rejected."""
    try:
        import cv2

        capture = cv2.VideoCapture(str(path))
        try:
            width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        finally:
            capture.release()
        if width > 0 and height > 0:
            return width, height
    except Exception:
        pass
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "json", str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            streams = json.loads(result.stdout or "{}").get("streams") or []
            if streams:
                width = int(streams[0].get("width") or 0)
                height = int(streams[0].get("height") or 0)
                if width > 0 and height > 0:
                    return width, height
    except Exception:
        pass
    raise MuseGenerationError("Gateway không đo được tỷ lệ khung hình file video Muse đã tải xuống.")


def _validate_video_ratio(path: Path, requested_ratio: str | None) -> float | None:
    if not requested_ratio:
        return None
    try:
        numerator, denominator = (int(part) for part in requested_ratio.split(":", 1))
        expected = numerator / denominator
    except (ValueError, ZeroDivisionError):
        raise MuseGenerationError("Tỷ lệ khung hình video Muse được yêu cầu không hợp lệ.")
    width, height = _video_dimensions(path)
    actual = width / height
    tolerance = max(0.035, expected * 0.08)
    if abs(actual - expected) > tolerance:
        raise MuseAspectRatioMismatchError(width, height, requested_ratio)
    return actual


async def _visible_composer(page, wait_timeout_ms: int = MUSE_UI_STEP_TIMEOUT_MS):
    selectors = (
        "//textarea",
        "//input[not(@type='file')]",
        "[role='textbox']",
        "[contenteditable='true']",
    )

    async def find_visible_field():
        for selector in selectors:
            locator = page.locator(selector)
            for index in range(await locator.count()):
                item = locator.nth(index)
                try:
                    if not await item.is_visible():
                        continue
                    metadata = await item.evaluate(
                        "el => ({type: el.getAttribute('type') || '', placeholder: el.getAttribute('placeholder') || '', "
                        "label: el.getAttribute('aria-label') || '', text: (el.innerText || '').slice(0, 80)})"
                    )
                    text = " ".join(str(value).lower() for value in metadata.values())
                    if metadata.get("type") in {"email", "password", "file"} or "email" in text:
                        continue
                    if "search" in text and "message" not in text and "prompt" not in text:
                        continue
                    return item
                except Exception:
                    continue
        return None

    # Return an already-mounted textarea immediately; otherwise wait for
    # either native prompt field, capped at 10 seconds, and scan again.
    composer = await find_visible_field()
    if composer is not None:
        return composer
    prompt_fields = page.locator("//textarea | //input[not(@type='file')]")
    if wait_timeout_ms > 0:
        try:
            await prompt_fields.nth(0).wait_for(
                state="visible", timeout=wait_timeout_ms
            )
        except Exception:
            pass
    return await find_visible_field()


async def _muse_generation_control_state(page) -> dict[str, bool | None]:
    """Read Muse's send/stop controls; None means the page could not be read."""
    state: dict[str, bool | None] = {}
    for name, selector in (
        ("stop", '//button[@aria-label="Stop"]'),
        ("send", '//button[@aria-label="Send"]'),
    ):
        try:
            buttons = page.locator(selector)
            count = await buttons.count()
        except Exception:
            state[name] = None
            continue
        visible = False
        read_failed = False
        for index in range(count):
            try:
                if await buttons.nth(index).is_visible():
                    visible = True
                    break
            except Exception:
                read_failed = True
        state[name] = None if read_failed and not visible else visible
    return state


async def _reveal_more_messages(page) -> bool:
    """Expand Muse's collapsed chat history so a new artifact enters the DOM."""
    buttons = page.get_by_role("button", name=re.compile(r"^\s*see more\s*$", re.I))
    expanded = False
    # Muse can paginate the chat more than once. Keep expanding the exact
    # control, but cap the work so a changing feed cannot trap the worker.
    for _ in range(5):
        clicked = False
        for index in range(await buttons.count()):
            item = buttons.nth(index)
            try:
                if await item.is_visible() and await item.is_enabled():
                    await item.click(timeout=5000)
                    expanded = clicked = True
                    await page.wait_for_timeout(250)
                    break
            except Exception:
                continue
        if not clicked:
            break
    return expanded


def _muse_prompt_search_queries(prompt: str) -> list[str]:
    """Build distinctive history-search snippets without logging prompt text."""
    normalized = re.sub(r"\s+", " ", str(prompt or "")).strip()
    if not normalized:
        return []
    if len(normalized) <= 160:
        return [normalized]
    # Search palettes often behave like title search and reject a full long
    # message. Shorter excerpts from separated parts of the user prompt work
    # better while still being specific enough to disambiguate scene jobs.
    size = 56
    offsets = (
        0,
        max(0, (len(normalized) - size) // 4),
        max(0, (len(normalized) - size) // 2),
        max(0, (len(normalized) - size) * 3 // 4),
        max(0, len(normalized) - size),
    )
    return list(dict.fromkeys(normalized[offset:offset + size] for offset in offsets))


async def _find_prompt_in_muse_history(
    page,
    *,
    prompt: str,
    candidates: tuple[str, ...] = (),
) -> bool:
    """Use Muse's Search palette to reopen the prior chat, then verify its prompt."""
    try:
        await _reveal_more_messages(page)
    except Exception:
        pass
    try:
        body_text = await page.locator("body").inner_text(timeout=10000)
    except Exception:
        body_text = ""
    if _muse_complete_prompt_visible(body_text, candidates[0] if candidates else prompt, prompt):
        return True

    search_queries = _muse_prompt_search_queries(prompt)
    if not search_queries:
        return False
    async def first_locator(*selectors):
        for selector in selectors:
            try:
                if selector.startswith("testid:"):
                    locator = page.get_by_test_id(selector.split(":", 1)[1])
                else:
                    locator = page.locator(selector)
                if await locator.count() > 0:
                    return locator
            except Exception:
                continue
        return None

    search_button = await first_locator(
        "testid:hatch-nav-search",
        'button[aria-label*="search" i]',
        'button[title*="search" i]',
    )
    search_field_selectors = (
        "testid:command-palette-search-input",
        "[cmdk-input]",
        'input[placeholder*="search" i]',
        'input[aria-label*="search" i]',
        '[role="dialog"] input',
    )
    if search_button is None:
        return False

    async def wait_for_locator(selectors, timeout_sec: float = 8.0):
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            locator = await first_locator(*selectors)
            if locator is not None:
                return locator
            await page.wait_for_timeout(250)
        return None

    search_item_selectors = (
        "testid:command-palette-item",
        "[cmdk-item]",
        '[role="option"]',
        '[role="menuitem"]',
    )

    async def wait_for_search_results(items, timeout_sec: float = 6.0) -> int:
        deadline = time.monotonic() + timeout_sec
        previous_count = -1
        stable_reads = 0
        while time.monotonic() < deadline:
            try:
                count = await items.count()
            except Exception:
                count = 0
            if count > 0:
                stable_reads = stable_reads + 1 if count == previous_count else 0
                if stable_reads >= 1:
                    return count
                previous_count = count
            await page.wait_for_timeout(250)
        return max(0, previous_count)

    async def visible_prompt_in_open_chat() -> bool:
        # Search results sometimes open a chat before its message history is
        # hydrated. Give the selected conversation a short bounded window to
        # load, expanding collapsed history as it appears.
        for attempt in range(10):
            if attempt in {3, 7}:
                try:
                    await _reveal_more_messages(page)
                except Exception:
                    pass
            try:
                chat_text = await page.locator("body").inner_text(timeout=3000)
            except Exception:
                chat_text = ""
            if _muse_complete_prompt_visible(
                chat_text, candidates[0] if candidates else prompt, prompt
            ):
                return True
            await page.wait_for_timeout(300)
        return False

    def is_send_message_suggestion(label: str) -> bool:
        normalized = _normalize_muse_text(label)
        return bool(re.search(
            r"\b(?:send|submit)\s+(?:a\s+)?message\b|\bmessage\s+to\s+muse\b|"
            r"\bnew\s+(?:chat|conversation|message)\b|\bstart\s+(?:a\s+)?conversation\b",
            normalized,
        ))

    for query in search_queries:
        try:
            search_field = await first_locator(*search_field_selectors)
            try:
                palette_open = bool(search_field) and await search_field.is_visible()
            except Exception:
                palette_open = False
            if not palette_open:
                await search_button.click(timeout=5000)
                search_field = await wait_for_locator(search_field_selectors)
            if search_field is None:
                continue
            await search_field.wait_for(
                state="visible", timeout=MUSE_UI_STEP_TIMEOUT_MS
            )
            await search_field.fill(query)
            items = await wait_for_locator(search_item_selectors)
            if items is None:
                continue
            count = await wait_for_search_results(items)
            if count <= 0:
                continue

            # Search can return many chats for repeated openings. Inspect a
            # wider relevance window; never accept a result from its title
            # alone, only from the opened conversation's prompt text.
            preferred = []
            remaining = []
            normalized_query = _normalize_muse_text(query)
            for index in range(min(count, 16)):
                try:
                    item = items.nth(index)
                    label = _normalize_muse_text(await item.inner_text())
                    try:
                        metadata = await item.evaluate(
                            "el => [el.getAttribute('aria-label'), el.getAttribute('title'), "
                            "el.innerText, el.textContent].filter(Boolean).join(' ')"
                        )
                        label = _normalize_muse_text(f"{label} {metadata or ''}")
                    except Exception:
                        pass
                except Exception:
                    label = ""
                # Muse's palette offers the typed query as a "Send message to
                # Muse" action when no existing chat matches. Clicking that
                # item sends each recovery excerpt as a new prompt. It is never
                # a history result, so exclude it before any click.
                if is_send_message_suggestion(label):
                    continue
                (preferred if normalized_query and normalized_query in label else remaining).append(index)
            order = (preferred + remaining)[:8]
            for position, index in enumerate(order):
                if position:
                    try:
                        search_field = await first_locator(*search_field_selectors)
                        palette_open = bool(search_field) and await search_field.is_visible()
                    except Exception:
                        palette_open = False
                    if not palette_open:
                        try:
                            await search_button.click(timeout=5000)
                            search_field = await wait_for_locator(search_field_selectors)
                        except Exception:
                            break
                    try:
                        if search_field is None:
                            break
                        await search_field.wait_for(state="visible", timeout=10000)
                        await search_field.fill(query)
                        items = await wait_for_locator(search_item_selectors, timeout_sec=3.0)
                        if items is None:
                            break
                        count = await wait_for_search_results(items, timeout_sec=3.0)
                        if index >= count:
                            continue
                    except Exception:
                        break
                try:
                    item = items.nth(index)
                    label = _normalize_muse_text(await item.inner_text())
                    try:
                        metadata = await item.evaluate(
                            "el => [el.getAttribute('aria-label'), el.getAttribute('title'), "
                            "el.innerText, el.textContent].filter(Boolean).join(' ')"
                        )
                        label = _normalize_muse_text(f"{label} {metadata or ''}")
                    except Exception:
                        pass
                    if is_send_message_suggestion(label):
                        continue
                    await item.click(timeout=5000)
                except Exception:
                    continue
                if await visible_prompt_in_open_chat():
                    return True
        except Exception:
            # Search is only a recovery aid. A transient Muse UI change must
            # leave the task poll-only rather than risk submitting it again.
            continue
    return False


async def _attach_reference_images(
    page, paths: list[str], composer=None, task_id: str | None = None
) -> int:
    """Attach references through Muse's lazy upload control or native chooser."""
    if not paths:
        return 0

    image_type = re.compile(
        r"image|photo|picture|\.png|\.jpe?g|\.webp|\.avif|\.gif|\.heic|\.heif",
        re.I,
    )
    non_image_type = re.compile(r"video|audio|\.pdf|application/", re.I)
    upload_label = re.compile(
        r"attach|paper.?clip|upload|add|image|photo|picture|reference|media|file|clip",
        re.I,
    )
    chooser_events = []
    logged_upload_menu_candidates = set()

    def on_file_chooser(chooser):
        chooser_events.append(chooser)

    page_on = getattr(page, "on", None)
    page_remove_listener = getattr(page, "remove_listener", None)
    listening_for_chooser = callable(page_on) and callable(page_remove_listener)
    if listening_for_chooser:
        page_on("filechooser", on_file_chooser)

    async def find_image_input(
        *, allow_ambiguous: bool = False, composer_only: bool = False,
        require_unique: bool = False,
    ):
        inputs = page.locator("input[type='file']")
        input_count = await inputs.count()
        composer_indices = await composer_file_input_indices() if composer_only else []
        candidates = []
        for index in range(input_count):
            if composer_only and composer is not None:
                if not composer_indices or index not in composer_indices:
                    continue
            item = inputs.nth(index)
            try:
                attributes = []
                for attribute in (
                    "aria-label", "title", "name", "id", "data-testid", "class",
                ):
                    attributes.append(str(await item.get_attribute(attribute) or ""))
                accept = str(await item.get_attribute("accept") or "").casefold()
                label = " ".join(attributes).casefold()
                if accept and non_image_type.search(accept) and not image_type.search(accept):
                    continue
                if image_type.search(accept):
                    score = 100
                elif image_type.search(label):
                    score = 80
                elif input_count == 1 or allow_ambiguous:
                    # Muse sometimes mounts an unlabeled input only after the
                    # attachment menu is opened. Don't guess among unrelated
                    # inputs until an explicit image upload action was clicked.
                    score = 10 if input_count == 1 else 1
                else:
                    continue
                candidates.append((score, index, item))
            except Exception:
                continue
        if not candidates:
            return None
        if require_unique and len(candidates) != 1:
            return None
        return max(candidates, key=lambda candidate: (candidate[0], candidate[1]))[2]

    async def composer_box():
        if composer is None:
            return None
        try:
            return await composer.bounding_box()
        except Exception:
            return None

    async def composer_file_input_indices():
        """Return file inputs under the current composer's Attach file control."""
        if composer is None:
            return []
        try:
            values = await composer.evaluate(
                """el => {
                  const allInputs = [...document.querySelectorAll('input[type="file"]')];
                  for (let node = el.parentElement, depth = 0;
                       node && depth < 12; node = node.parentElement, depth++) {
                    const buttons = [...node.querySelectorAll(
                      'button[aria-label="Attach file"]'
                    )].filter(button => button.getClientRects().length > 0);
                    if (!buttons.length) continue;
                    const inputs = [...node.querySelectorAll('input[type="file"]')];
                    if (inputs.length) {
                      return inputs.map(input => allInputs.indexOf(input))
                        .filter(index => index >= 0);
                    }
                  }
                  return [];
                }"""
            )
            return [int(index) for index in values if isinstance(index, int)]
        except Exception:
            return []

    async def composer_attachment_previews():
        """Read receipts inside Muse's active attachment composer only."""
        if composer is None:
            return []
        try:
            return await composer.evaluate(
                r"""el => {
                  const composerRect = el.getBoundingClientRect();
                  const fileNamePattern = /\.(?:png|jpe?g|webp|avif|gif|heic|heif|bmp|tiff?)(?:$|[?#\s])/i;
                  const normalize = value => String(value || '').replace(/\s+/g, ' ').trim();
                  const visible = element => {
                    if (!element) return false;
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 && style.display !== 'none' &&
                      style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
                  };
                  const isNearComposer = element => {
                    const rect = element.getBoundingClientRect();
                    if (!rect.width || !rect.height) return false;
                    const verticalGap = rect.bottom < composerRect.top
                      ? composerRect.top - rect.bottom
                      : rect.top > composerRect.bottom ? rect.top - composerRect.bottom : 0;
                    const horizontalGap = rect.right < composerRect.left
                      ? composerRect.left - rect.right
                      : rect.left > composerRect.right ? rect.left - composerRect.right : 0;
                    return verticalGap <= 220 && horizontalGap <= 180;
                  };

                  // Prefer the nearest composer subtree, but Muse can render
                  // upload receipts in a portal or sibling wrapper on some
                  // profiles. Also scan the document for visible previews
                  // geometrically beside this composer; the pre-upload
                  // baseline below prevents old nearby artifacts from being
                  // mistaken for new attachments.
                  let scope = null;
                  for (let node = el.parentElement, depth = 0; node && depth < 12;
                       node = node.parentElement, depth++) {
                    const attachButtons = [...node.querySelectorAll(
                      'button[aria-label="Attach file"]'
                    )].filter(visible);
                    if (attachButtons.some(isNearComposer)) {
                      scope = node;
                      break;
                    }
                  }
                  const roots = [...new Set([scope, document.body].filter(Boolean))];

                  const results = [];
                  const seen = new Set();
                  const add = (name, src, identityHint = '') => {
                    name = normalize(name);
                    src = String(src || '');
                    const key = (src || name || identityHint).toLowerCase();
                    if (!key || seen.has(key)) return;
                    seen.add(key);
                    results.push({name, src});
                  };
                  const images = new Set();
                  for (const root of roots) {
                    for (const image of root.querySelectorAll('img')) images.add(image);
                  }
                  for (const image of images) {
                    if (!visible(image) || !isNearComposer(image) ||
                        image.naturalWidth < 32 || image.naturalHeight < 32) continue;
                    const chip = image.closest('button, [role="button"]');
                    const label = chip ? normalize([
                      chip.getAttribute('aria-label'), chip.getAttribute('title'), chip.innerText
                    ].filter(Boolean).join(' ')) : '';
                    // Generated video/image cards also contain thumbnails. Do
                    // not treat an artifact or a video filename as an upload.
                    if (/\b(?:video|download|artifact|generated)\b|\.(?:mp4|mov|webm|m4v)(?:$|[?#\s])/i.test(label)) continue;
                    const rect = image.getBoundingClientRect();
                    const identity = [image.alt, image.title, rect.x, rect.y, rect.width, rect.height].join('|');
                    add(label || image.alt || image.title || image.getAttribute('data-filename') || '',
                      image.currentSrc || image.src || image.getAttribute('data-src') || '', identity);
                  }
                  const controls = new Set();
                  for (const root of roots) {
                    for (const control of root.querySelectorAll(
                      'button, [role="button"], [data-testid], [data-file-name]'
                    )) controls.add(control);
                  }
                  for (const control of controls) {
                    if (control === el || control.contains(el) ||
                        !visible(control) || !isNearComposer(control)) continue;
                    const label = normalize([
                      control.getAttribute('aria-label'), control.getAttribute('title'),
                      control.getAttribute('data-file-name'), control.getAttribute('data-filename'),
                      control.innerText
                    ].filter(Boolean).join(' '));
                    if (!fileNamePattern.test(label)) continue;
                    if (/\b(?:attach file|send|download|upload files?)\b/i.test(label)) continue;
                    // Muse may render the attachment chip with a small file
                    // icon instead of a full-size thumbnail. Its accessible
                    // filename is still a valid upload receipt, so do not
                    // discard named controls merely because they contain an img.
                    const rect = control.getBoundingClientRect();
                    add(label, '', [rect.x, rect.y, rect.width, rect.height].join('|'));
                  }
                  return results;
                }"""
            )
        except Exception:
            return []

    baseline_attachment_previews = []

    async def wait_for_attachment_acceptance(
        image_input=None,
        timeout_sec: float = MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC,
        deadline: float | None = None,
        expected_paths: list[str] | None = None,
        baseline_previews: list[dict] | None = None,
    ):
        """Wait for previews; a populated input.files list alone is not an upload receipt."""
        expected_paths = expected_paths or paths
        expected_count = len(expected_paths)
        expected_names = [Path(path).name.casefold() for path in expected_paths]
        baseline_previews = (
            baseline_previews
            if baseline_previews is not None
            else baseline_attachment_previews
        )

        def preview_key(preview):
            name = str(preview.get("name") or "").casefold()
            source = str(preview.get("src") or "").casefold()
            return ("name", name) if name else ("src", source)

        baseline_keys = Counter(
            preview_key(preview)
            for preview in baseline_previews
        )
        last_selected_count = 0
        last_preview_count = 0
        last_new_preview_count = 0
        last_preview_names = []
        last_upload_alerts = []
        now = time.monotonic()
        local_deadline = now + min(
            float(MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC),
            max(0.0, float(timeout_sec)),
        )
        deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
        while time.monotonic() < deadline:
            selected_count = 0
            if image_input is not None:
                try:
                    selected_count = int(await image_input.evaluate(
                        "input => input.files ? input.files.length : 0"
                    ) or 0)
                except Exception:
                    pass
            last_selected_count = selected_count
            if composer is None and selected_count == expected_count:
                # Non-production helpers may attach files without a composer;
                # production always verifies that Muse mounted its previews.
                return expected_count

            previews = await composer_attachment_previews()
            remaining_baseline = baseline_keys.copy()
            new_previews = []
            for preview in previews:
                key = preview_key(preview)
                if remaining_baseline[key] > 0:
                    remaining_baseline[key] -= 1
                    continue
                new_previews.append(preview)
            last_preview_count = len(previews)
            last_new_preview_count = len(new_previews)
            last_preview_names = [
                str(preview.get("name") or preview.get("src") or "")[:100]
                for preview in new_previews[:12]
            ]
            matched_previews = sum(
                1 for preview in new_previews
                if (
                    str(preview.get("name") or "").casefold() in expected_names
                    or any(name in str(preview.get("src") or "").casefold()
                           for name in expected_names)
                )
            )
            if matched_previews >= expected_count:
                return expected_count
            if len(new_previews) >= expected_count:
                return expected_count
            await page.wait_for_timeout(200)

        try:
            notices = page.locator(
                "[role='alert'], [role='status'], [data-sonner-toast], "
                "[data-testid*='toast']"
            )
            for index in range(min(await notices.count(), 8)):
                notice = notices.nth(index)
                if not await notice.is_visible():
                    continue
                message = " ".join(str(await notice.inner_text() or "").split())
                if message and re.search(
                    r"upload|attach|image|photo|picture|file|too large|unsupported|"
                    r"failed|error|limit|retry|quota|size|exceed|lỗi|tải|ảnh|"
                    r"không thể|không hỗ trợ|quá lớn",
                    message,
                    re.I,
                ):
                    last_upload_alerts.append(message[:240])
        except Exception:
            pass

        file_sizes = {}
        for path in expected_paths:
            try:
                file_sizes[Path(path).name] = Path(path).stat().st_size
            except OSError:
                continue
        print(
            f"[muse-batch] reference upload preview timeout task={task_id or 'unknown'} "
            f"expected={expected_count} selected={last_selected_count} "
            f"previews={last_preview_count} new_previews={last_new_preview_count} "
            f"preview_labels={last_preview_names} file_sizes={file_sizes} "
            f"upload_alerts={last_upload_alerts}",
            flush=True,
        )
        alert_detail = (
            " Muse báo: " + "; ".join(last_upload_alerts)
            if last_upload_alerts else ""
        )
        raise MuseGenerationError(
            "Muse chưa hiển thị đủ ảnh tham chiếu trong khung chat "
            f"({last_new_preview_count}/{expected_count} ảnh mới được nhận diện "
            f"sau {int(max(0, deadline - now))} giây).{alert_detail}"
        )

    async def find_attachment_trigger():
        # Muse's current composer exposes this exact accessible name. Prefer
        # the stable XPath before scanning icon-only or dynamically named
        # controls so we don't mistake another nearby button for upload.
        try:
            exact_attach_buttons = page.locator('//button[@aria-label="Attach file"]')
            bounds = await composer_box()
            candidates = []
            for index in range(await exact_attach_buttons.count()):
                item = exact_attach_buttons.nth(index)
                if await item.is_visible() and await item.is_enabled():
                    try:
                        box = await item.bounding_box()
                    except Exception:
                        box = None
                    if bounds and box:
                        horizontal_gap = max(
                            0,
                            bounds["x"] - (box["x"] + box["width"]),
                            box["x"] - (bounds["x"] + bounds["width"]),
                        )
                        vertical_gap = max(
                            0,
                            bounds["y"] - (box["y"] + box["height"]),
                            box["y"] - (bounds["y"] + bounds["height"]),
                        )
                        if horizontal_gap > 180 or vertical_gap > 180:
                            continue
                        center_x = box["x"] + box["width"] / 2
                        center_y = box["y"] + box["height"] / 2
                        composer_x = bounds["x"] + bounds["width"] / 2
                        composer_y = bounds["y"] + bounds["height"] / 2
                        distance = (center_x - composer_x) ** 2 + (center_y - composer_y) ** 2
                    else:
                        distance = index
                    candidates.append((distance, index, item))
            if candidates:
                _distance, _index, item = min(candidates, key=lambda candidate: candidate[:2])
                return item, "Attach file"
        except Exception:
            pass

        controls = page.locator("button, [role='button'], [aria-haspopup]")
        bounds = await composer_box()
        candidates = []
        for index in range(await controls.count()):
            item = controls.nth(index)
            try:
                if not await item.is_visible() or not await item.is_enabled():
                    continue
                metadata = await item.evaluate(
                    """el => ({
                      label: [el.getAttribute('aria-label'), el.getAttribute('title'),
                        el.getAttribute('data-testid'), el.getAttribute('data-tooltip'),
                        el.getAttribute('data-tooltip-content'), el.innerText].filter(Boolean).join(' '),
                      icon: [el.className, el.innerHTML].join(' ').slice(0, 1800),
                      popup: el.hasAttribute('aria-haspopup')
                    })"""
                )
                label = str(metadata.get("label") or "").strip()
                icon = str(metadata.get("icon") or "")
                has_upload_label = bool(upload_label.search(label))
                icon_hint = bool(re.search(
                    r"plus|paper.?clip|attach|upload|image|photo|icon[-_]?add|icon[-_]?plus",
                    icon,
                    re.I,
                ))
                box = await item.bounding_box()
                near_composer = False
                left_of_composer_center = False
                if box and bounds:
                    horizontal_gap = max(
                        0,
                        bounds["x"] - (box["x"] + box["width"]),
                        box["x"] - (bounds["x"] + bounds["width"]),
                    )
                    vertical_gap = max(
                        0,
                        bounds["y"] - (box["y"] + box["height"]),
                        box["y"] - (bounds["y"] + bounds["height"]),
                    )
                    near_composer = horizontal_gap <= 180 and vertical_gap <= 180
                    left_of_composer_center = (
                        box["x"] + box["width"] / 2
                        <= bounds["x"] + bounds["width"] * 0.4
                    )
                elif has_upload_label:
                    near_composer = True

                # Named controls must belong to the composer area; this avoids
                # clicking upload buttons in old messages or the page sidebar.
                if not near_composer:
                    continue
                score = 100 if has_upload_label else 0
                if icon_hint:
                    score = max(score, 80)
                if metadata.get("popup") and box and box["width"] <= 64:
                    score = max(score, 70)
                if (
                    not label and box and box["width"] <= 56 and box["height"] <= 56
                    and left_of_composer_center
                ):
                    # Last fallback for Muse's unlabeled plus/paperclip button.
                    score = max(score, 40)
                if score:
                    candidates.append((score, index, item, label))
            except Exception:
                continue
        if not candidates:
            return None, ""
        _score, _index, item, label = max(candidates, key=lambda candidate: (candidate[0], -candidate[1]))
        return item, label

    async def find_upload_menu_action():
        controls = page.locator(
            "button, [role='button'], [role='menuitem'], [role='option'], a"
        )
        upload_verb = re.compile(
            r"\b(?:upload|attach|add|choose|select|browse|tải\s*lên|chọn)\b",
            re.I,
        )
        local_file_target = re.compile(
            r"\b(?:images?|photos?|pictures?|files?|attachments?|computer|device|ảnh|tệp)\b"
            r"|上传(?:文件|图片)?|从电脑上传",
            re.I,
        )
        upload_like_label = re.compile(
            r"\b(?:upload|attach|add|choose|select|browse|file|image|photo|picture|device|computer)\b",
            re.I,
        )
        unmatched_candidates = []
        for index in range(await controls.count()):
            item = controls.nth(index)
            try:
                if not await item.is_visible() or not await item.is_enabled():
                    continue
                label = " ".join((
                    str(await item.get_attribute("aria-label") or ""),
                    str(await item.get_attribute("title") or ""),
                    str(await item.inner_text() or ""),
                )).strip()
                has_upload_verb = bool(upload_verb.search(label))
                has_local_file_target = bool(local_file_target.search(label))
                if has_upload_verb and (has_local_file_target or label.casefold() in {"upload", "attach"}):
                    return item
                if label and upload_like_label.search(label):
                    unmatched_candidates.append(" ".join(label.split())[:100])
            except Exception:
                continue
        if unmatched_candidates:
            signature = tuple(unmatched_candidates[:8])
            if signature not in logged_upload_menu_candidates:
                logged_upload_menu_candidates.add(signature)
                print(
                    f"[muse-batch] upload menu labels not matched task={task_id or 'unknown'} "
                    f"labels={list(signature)}",
                    flush=True,
                )
        return None

    async def set_files(image_input, upload_path: str, baseline_previews: list[dict]):
        upload_deadline = time.monotonic() + MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC
        remaining_ms = int(max(0.0, upload_deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise MuseGenerationError(
                "Muse không còn đủ thời gian tải ảnh tham chiếu "
                f"sau {MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC} giây "
                f"(task={task_id or 'unknown'})."
            )
        await image_input.set_input_files(
            [upload_path], timeout=min(MUSE_REFERENCE_UPLOAD_TIMEOUT_MS, remaining_ms)
        )
        try:
            selected_count = int(await image_input.evaluate(
                "input => input.files ? input.files.length : 0"
            ) or 0)
        except Exception:
            selected_count = -1
        print(
            f"[muse-batch] reference file selected via input task={task_id or 'unknown'} "
            f"selected={selected_count}/1",
            flush=True,
        )
        return await wait_for_attachment_acceptance(
            image_input, deadline=upload_deadline,
            expected_paths=[upload_path], baseline_previews=baseline_previews,
        )

    async def set_chooser_files(chooser, upload_path: str, baseline_previews: list[dict], index: int):
        upload_deadline = time.monotonic() + MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC
        remaining_ms = int(max(0.0, upload_deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise MuseGenerationError(
                "Muse không còn đủ thời gian tải ảnh tham chiếu "
                f"sau {MUSE_REFERENCE_UPLOAD_TIMEOUT_SEC} giây "
                f"(task={task_id or 'unknown'})."
            )
        await chooser.set_files(
            [upload_path], timeout=min(MUSE_REFERENCE_UPLOAD_TIMEOUT_MS, remaining_ms)
        )
        print(
            f"[muse-batch] reference file selected via chooser task={task_id or 'unknown'} "
            f"index={index}/{len(paths)} selected=1/1",
            flush=True,
        )
        return await wait_for_attachment_acceptance(
            chooser.element, deadline=upload_deadline,
            expected_paths=[upload_path], baseline_previews=baseline_previews,
        )

    async def open_input_chooser(image_input, upload_path: str, baseline_previews: list[dict], index: int):
        """Open the selected input's native chooser; never silently set an unscoped input."""
        if chooser_events:
            return await set_chooser_files(chooser_events[-1], upload_path, baseline_previews, index)
        if not listening_for_chooser:
            return await set_files(image_input, upload_path, baseline_previews)
        try:
            await image_input.evaluate("(input) => input.click()")
        except Exception as exc:
            if not chooser_events:
                raise MuseGenerationError(
                    f"Không mở được hộp chọn ảnh của Muse: {str(exc)[:140]}"
                ) from exc
        deadline = time.monotonic() + min(3.0, MUSE_UI_STEP_TIMEOUT_MS / 1000)
        while time.monotonic() < deadline:
            if chooser_events:
                return await set_chooser_files(chooser_events[-1], upload_path, baseline_previews, index)
            await page.wait_for_timeout(100)
        raise MuseGenerationError(
            "Muse không mở hộp chọn ảnh từ input của khung chat; "
            "Gateway dừng trước khi gửi prompt để tránh thiếu ảnh tham chiếu."
        )

    try:
        for index, upload_path in enumerate(paths, start=1):
            baseline_attachment_previews = await composer_attachment_previews()
            chooser_events.clear()
            # Muse's composer can ignore a multi-file change event. Upload
            # each reference separately and verify its preview before adding
            # the next file so every selected image reaches the chat draft.
            trigger, trigger_label = await find_attachment_trigger()
            attachment_action = bool(re.search(
                r"upload|choose|browse|attach|image|photo|picture|file",
                trigger_label,
                re.I,
            ))
            trigger_click_confirmed = False
            if trigger is not None:
                try:
                    await trigger.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
                    trigger_click_confirmed = True
                    print(
                        f"[muse-batch] clicked reference upload control task={task_id or 'unknown'} "
                        f"index={index}/{len(paths)} label={trigger_label or 'Attach file'}",
                        flush=True,
                    )
                except Exception as click_error:
                    if chooser_events:
                        trigger_click_confirmed = True
                    else:
                        try:
                            await trigger.click(force=True, timeout=MUSE_UI_STEP_TIMEOUT_MS)
                            trigger_click_confirmed = True
                        except Exception as force_error:
                            print(
                                f"[muse-batch] reference upload click failed task={task_id or 'unknown'} "
                                f"index={index}/{len(paths)} normal={str(click_error)[:140]} "
                                f"forced={str(force_error)[:140]}",
                                flush=True,
                            )
                            raise MuseGenerationError(
                                "Không click được nút Attach file trong Muse; ảnh chưa được tải lên."
                            ) from force_error

            if trigger is None:
                if composer is not None:
                    print(
                        f"[muse-batch] Attach file button not found in active composer "
                        f"task={task_id or 'unknown'} index={index}/{len(paths)}; refusing direct file assignment",
                        flush=True,
                    )
                    raise MuseGenerationError(
                        "Không tìm thấy nút Attach file trong khung chat Muse; ảnh chưa được tải lên."
                    )
            elif trigger_click_confirmed:
                wait_for_timeout = getattr(page, "wait_for_timeout", None)
                if callable(wait_for_timeout):
                    await wait_for_timeout(150)

            if chooser_events:
                await set_chooser_files(
                    chooser_events[-1], upload_path, baseline_attachment_previews, index
                )
                continue

            upload_action_clicked = attachment_action and trigger_click_confirmed
            menu_action_clicked = False
            menu_action = await find_upload_menu_action() if trigger_click_confirmed else None
            if menu_action is not None:
                try:
                    await menu_action.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
                    upload_action_clicked = True
                    menu_action_clicked = True
                    print(
                        f"[muse-batch] clicked upload menu action task={task_id or 'unknown'} "
                        f"index={index}/{len(paths)}",
                        flush=True,
                    )
                except Exception as exc:
                    menu_action_clicked = True
                    upload_action_clicked = True
                    print(
                        f"[muse-batch] upload menu click returned error task={task_id or 'unknown'} "
                        f"index={index}/{len(paths)} error={str(exc)[:140]}",
                        flush=True,
                    )
                if chooser_events:
                    await set_chooser_files(
                        chooser_events[-1], upload_path, baseline_attachment_previews, index
                    )
                    continue

            image_input = await find_image_input(
                allow_ambiguous=upload_action_clicked,
                composer_only=trigger_click_confirmed and composer is not None,
            )
            if image_input is None and menu_action_clicked and composer is not None:
                image_input = await find_image_input(
                    allow_ambiguous=False,
                    require_unique=True,
                )
                if image_input is not None and listening_for_chooser:
                    print(
                        f"[muse-batch] using unique image input via native chooser "
                        f"task={task_id or 'unknown'} index={index}/{len(paths)}",
                        flush=True,
                    )
                else:
                    image_input = None
            if image_input is not None:
                try:
                    await open_input_chooser(
                        image_input, upload_path, baseline_attachment_previews, index
                    )
                    continue
                except MuseGenerationError:
                    raise
                except Exception:
                    pass

            deadline = time.monotonic() + 10
            attached = False
            while time.monotonic() < deadline:
                if chooser_events:
                    await set_chooser_files(
                        chooser_events[-1], upload_path, baseline_attachment_previews, index
                    )
                    attached = True
                    break

                image_input = await find_image_input(
                    allow_ambiguous=upload_action_clicked,
                    composer_only=trigger_click_confirmed and composer is not None,
                )
                if image_input is None and menu_action_clicked and composer is not None:
                    image_input = await find_image_input(
                        allow_ambiguous=False,
                        require_unique=True,
                    )
                    if not listening_for_chooser:
                        image_input = None
                if image_input is not None:
                    try:
                        await open_input_chooser(
                            image_input, upload_path, baseline_attachment_previews, index
                        )
                        attached = True
                        break
                    except MuseGenerationError:
                        raise
                    except Exception:
                        pass

                menu_action = None if menu_action_clicked else await find_upload_menu_action()
                if menu_action is not None:
                    try:
                        await menu_action.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
                        upload_action_clicked = True
                        menu_action_clicked = True
                    except Exception:
                        menu_action_clicked = True
                        upload_action_clicked = True
                await page.wait_for_timeout(200)

            if not attached:
                raise MuseGenerationError(
                    "Không tìm thấy nút tải ảnh tham chiếu trong Muse; tác vụ dừng để không tạo media thiếu ảnh."
                )
        return len(paths)
    except MuseGenerationError:
        raise
    except Exception as exc:
        raise MuseGenerationError(
            f"Không thể đính kèm ảnh vào Muse: {str(exc)[:220]}"
        ) from exc
    finally:
        if listening_for_chooser:
            try:
                page_remove_listener("filechooser", on_file_chooser)
            except Exception:
                pass


async def _fill_muse_composer(page, composer, prompt: str) -> str:
    """Fill the prompt composer and verify the complete normalized text before upload/send."""
    body = page.locator("body")
    try:
        baseline_text = await body.inner_text(timeout=3000)
    except Exception:
        baseline_text = ""

    expected_normalized = _normalize_muse_text(prompt)
    deadline = time.monotonic() + 20.0
    filled_value = None
    for attempt in range(2):
        remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        try:
            await composer.fill(prompt, timeout=min(MUSE_UI_STEP_TIMEOUT_MS, remaining_ms))
        except Exception:
            try:
                filled_value = await composer.evaluate(
                    "el => String(('value' in el ? el.value : (el.innerText || el.textContent)) || '')"
                )
            except Exception:
                filled_value = None
            if attempt:
                break
            continue
        remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        await page.wait_for_timeout(min(150, remaining_ms))
        try:
            filled_value = await composer.evaluate(
                "el => String(('value' in el ? el.value : (el.innerText || el.textContent)) || '')"
            )
        except Exception:
            filled_value = None
        observed_normalized = _normalize_muse_text(filled_value or "")
        if (
            filled_value is not None
            and observed_normalized == expected_normalized
            and len(observed_normalized) == len(expected_normalized)
        ):
            break

    observed_normalized = _normalize_muse_text(filled_value or "")
    if (
        filled_value is None
        or observed_normalized != expected_normalized
        or len(observed_normalized) != len(expected_normalized)
    ):
        raise MusePromptIncompleteError(
            "Ô chat Muse không giữ đủ nội dung prompt sau khi điền; Gateway chưa gửi tác vụ."
        )
    return baseline_text


async def _submit_prompt(
    page,
    composer,
    prompt: str,
    on_conversation_url=None,
    expected_content_prompt: str | None = None,
    baseline_text: str | None = None,
    composer_prevalidated: bool = False,
):
    body = page.locator("body")
    if not composer_prevalidated:
        baseline_text = await _fill_muse_composer(page, composer, prompt)
    elif baseline_text is None:
        try:
            baseline_text = await body.inner_text(timeout=3000)
        except Exception:
            baseline_text = ""

    baseline_normalized = _normalize_muse_text(baseline_text or "")

    async def composer_value() -> str | None:
        try:
            value = await composer.evaluate(
                "el => String(('value' in el ? el.value : (el.innerText || el.textContent)) || '')"
            )
            return str(value or "")
        except Exception:
            return None

    expected_normalized = _normalize_muse_text(prompt)
    filled_value = await composer_value()
    if _normalize_muse_text(filled_value or "") != expected_normalized:
        raise MusePromptIncompleteError(
            "Ô chat Muse đã thay đổi sau bước kiểm tra prompt; Gateway chưa gửi tác vụ."
        )

    def chat_text_without_composer(text: str, current_composer_value: str | None) -> str:
        normalized = _normalize_muse_text(text)
        composer_text = _normalize_muse_text(current_composer_value)
        if composer_text:
            position = normalized.rfind(composer_text)
            if position >= 0:
                normalized = normalized[:position] + normalized[position + len(composer_text):]
        return normalized

    def is_new_complete_message(text: str, current_composer_value: str | None) -> bool:
        chat_text = chat_text_without_composer(text, current_composer_value)
        submitted = _normalize_muse_text(prompt)
        content = _normalize_muse_text(expected_content_prompt or prompt)
        if not _muse_complete_prompt_visible(chat_text, prompt, expected_content_prompt or prompt):
            return False
        if submitted and chat_text.count(submitted) > baseline_normalized.count(submitted):
            return True
        if len(content) <= 600:
            return bool(content and chat_text.count(content) > baseline_normalized.count(content))

        submitted_content_index = submitted.rfind(content)
        suffix = submitted[submitted_content_index + len(content):].strip() if submitted_content_index >= 0 else ""
        if suffix and chat_text.count(suffix) <= baseline_normalized.count(suffix):
            return False
        fragments = _prompt_fragments(expected_content_prompt or prompt)
        newly_visible_fragments = sum(
            chat_text.count(fragment) > baseline_normalized.count(fragment)
            for fragment in fragments
        )
        return len(fragments) >= 2 and newly_visible_fragments >= 2

    send_attempted = False
    send_button = None
    # The editor mounts before Muse finishes connecting. Sending Enter while
    # the button is still disabled can just add a newline to the draft.
    for attempt in range(21):
        try:
            buttons = page.locator('//button[@aria-label="Send"]')
            for index in range(await buttons.count()):
                item = buttons.nth(index)
                if await item.is_visible() and await item.is_enabled():
                    send_button = item
        except Exception:
            pass
        if send_button is not None:
            break
        if attempt < 20:
            await page.wait_for_timeout(250)
    if _normalize_muse_text(await composer_value() or "") != expected_normalized:
        raise MusePromptIncompleteError("Ô chat Muse đã thay đổi khi chờ nút gửi. Gateway chưa gửi tác vụ.")
    print(f"[muse-batch] submit control={'Send' if send_button is not None else 'Enter'} "
          f"wait_steps={attempt}", flush=True)
    if send_button is not None:
        # Once attempted, never fall back to Enter if click reports an error:
        # Muse may already have received it and a second submit would duplicate.
        send_attempted = True
        try:
            await send_button.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
        except Exception:
            pass
    if not send_attempted:
        send_attempted = True
        try:
            await composer.press("Enter", timeout=MUSE_UI_STEP_TIMEOUT_MS)
        except Exception:
            # A dispatched Enter can also surface a timeout after the UI has
            # already accepted it. Poll for evidence below instead of retrying.
            pass

    last_saved_conversation_url = ""
    acknowledgement_deadline = time.monotonic() + 20.0
    for attempt in range(20):
        remaining_ms = int(max(0.0, acknowledgement_deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        await page.wait_for_timeout(min(500, remaining_ms))
        current_url = str(page.url or "")
        if (
            current_url != last_saved_conversation_url
            and _is_muse_specific_thread_url(current_url)
            and on_conversation_url
        ):
            last_saved_conversation_url = current_url
            try:
                on_conversation_url(current_url)
            except Exception:
                pass
        try:
            remaining_ms = int(max(1.0, acknowledgement_deadline - time.monotonic()) * 1000)
            current_text = await body.inner_text(timeout=min(15000, remaining_ms))
        except Exception:
            current_text = ""
        current_composer_value = await composer_value()
        if is_new_complete_message(current_text, current_composer_value):
            return str(page.url or "")
        if _muse_prompt_clarification_visible(
            current_text, prompt, expected_content_prompt or ""
        ):
            raise MusePromptIncompleteError(
                "Muse yêu cầu gửi lại đầy đủ prompt hoặc ảnh tham chiếu; "
                "Gateway dừng tác vụ và không tự trả lời thay bạn."
            )
        if attempt % 4 == 3:
            try:
                await _reveal_more_messages(page)
            except Exception:
                pass
    remaining = await composer_value()
    if remaining is not None and not remaining.strip():
        raise MusePromptIncompleteError(
            "Muse đã xóa nội dung khỏi ô chat nhưng không xác nhận được toàn bộ prompt trong hội thoại; "
            "Gateway dừng tác vụ để tránh tạo media sai nội dung."
        )
    raise MuseSubmissionUncertainError(
        "Muse chưa xác nhận đã nhận prompt; Gateway không gửi lại để tránh tạo trùng."
    )


async def _conversation_url_after_submit(page, initial_url: str, on_conversation_url=None) -> str:
    """Wait for Muse to assign a concrete /thread/<id> URL after accepting a prompt."""
    latest = str(initial_url or "")
    for _ in range(30):
        current = str(page.url or "")
        if current:
            latest = current
        if _is_muse_specific_thread_url(current):
            if on_conversation_url:
                try:
                    on_conversation_url(current)
                except Exception:
                    pass
            return current[:2000]
        await page.wait_for_timeout(500)
    if _is_muse_specific_thread_url(latest):
        return latest[:2000]
    print(
        f"[muse-batch] Muse has not exposed a concrete thread URL after prompt acceptance; "
        f"current_route={_muse_page_route(latest)}",
        flush=True,
    )
    return ""


async def _confirm_muse_thread_url_after_generation(
    page,
    *,
    task_id: str,
    result_url: str,
    on_conversation_url=None,
) -> str:
    """After media is ready, allow Muse to settle before checking its durable thread route."""
    try:
        last_route = str(page.url or "")
    except Exception:
        last_route = ""
    last_error = ""
    for attempt in range(1, 4):
        await asyncio.sleep(MUSE_THREAD_URL_SETTLE_DELAY_MS / 1000)
        try:
            current_url = str(page.url or "")
        except Exception as exc:
            current_url = ""
            last_error = f"could not read Muse page URL: {str(exc)[:140]}"
        last_route = current_url or last_route
        if _is_muse_specific_thread_url(current_url):
            try:
                persisted = (
                    on_conversation_url(current_url)
                    if on_conversation_url
                    else True
                )
                if persisted is not False:
                    print(
                        f"[muse-batch] confirmed Muse thread URL after generation task={task_id} "
                        f"attempt={attempt}/3 route={_muse_page_route(current_url)}",
                        flush=True,
                    )
                    return current_url[:2000]
                last_error = "thread URL was visible but could not be persisted"
            except Exception as exc:
                last_error = f"could not persist thread URL: {str(exc)[:140]}"
        else:
            if current_url:
                last_error = f"no concrete thread URL at {_muse_page_route(current_url)}"
        print(
            f"[muse-batch] Muse thread URL check failed task={task_id} "
            f"attempt={attempt}/3; {last_error}",
            flush=True,
        )

    raise MuseThreadUrlUnavailableError(
        result_url,
        f"{_muse_page_route(last_route)}; {last_error}",
    )


async def _save_candidate(
    context,
    page,
    candidate: dict,
    task_id: str,
    media_type: str,
    download_dir: str,
    requested_duration: int | None = None,
    requested_ratio: str | None = None,
    selected_artifact_label: str | None = None,
) -> str:
    import base64

    source = str(candidate.get("src") or "")
    body = None
    content_type = str(candidate.get("content_type") or "")
    if source.startswith("data:"):
        header, data = source.split(",", 1)
        content_type = header[5:].split(";", 1)[0]
        body = base64.b64decode(data.split(";base64", 1)[-1].lstrip(","))
    elif source.startswith("blob:"):
        data_url = await page.evaluate(
            """async (src) => {
              const response = await fetch(src);
              const blob = await response.blob();
              return await new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(String(reader.result || ''));
                reader.onerror = reject;
                reader.readAsDataURL(blob);
              });
            }""",
            source,
        )
        header, data = str(data_url).split(",", 1)
        content_type = header[5:].split(";", 1)[0]
        body = base64.b64decode(data)
    else:
        if selected_artifact_label and _artifact_filename(source):
            if not _artifact_filenames_match_when_named(source, selected_artifact_label):
                raise MuseArtifactMismatchError(
                    selected_artifact_label,
                    Path(urlparse(source).path).name,
                )
        response = await context.request.get(source, timeout=45000)
        if not response.ok:
            raise MuseGenerationError(f"Muse tạo file nhưng Gateway tải không được (HTTP {response.status}).")
        content_type = response.headers.get("content-type", content_type)
        body = await response.body()

    if not body:
        raise MuseGenerationError("Muse trả file rỗng.")
    actual_type = _detected_media_type(content_type, source, body)
    expected_kind = "video" if media_type == "video" else "image"
    actual_kind = actual_type.split("/", 1)[0] if actual_type else ""
    if not actual_kind:
        raise MuseGenerationError("Muse trả tệp không nhận diện được; Gateway không lưu tệp không rõ định dạng.")
    if actual_kind and actual_kind != expected_kind:
        raise MuseGenerationError(
            f"Muse trả {actual_kind} thay vì {expected_kind}; Gateway không lưu nhầm định dạng."
        )
    content_type = actual_type or str(candidate.get("content_type") or "")
    extension = _safe_extension(content_type, media_type)
    destination = Path(download_dir) / "muse" / f"{task_id}{extension}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(body)
    if media_type == "video":
        try:
            _validate_video_duration(destination, requested_duration)
            _validate_video_ratio(destination, requested_ratio)
        except MuseGenerationError:
            destination.unlink(missing_ok=True)
            raise
    return f"/videos/muse/{destination.name}"


async def _viewer_download_button(page, selected_artifact_label: str | None = None):
    """Find Download inside the active viewer for the artifact selected by this task."""
    buttons = page.get_by_role("button")
    candidates = []
    dialog_candidates = []
    scoped_candidates = []
    for index in range(await buttons.count()):
        item = buttons.nth(index)
        try:
            label = " ".join((
                str(await item.get_attribute("aria-label") or ""),
                str(await item.get_attribute("title") or ""),
                str(await item.inner_text() or ""),
            )).strip().casefold()
            if label != "download" or not await item.is_visible() or not await item.is_enabled():
                continue
            details = await item.evaluate(
                """(element) => {
                  const visible = node => {
                    if (!node) return false;
                    const rect = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
                      rect.top < innerHeight && rect.left < innerWidth && style.display !== 'none' &&
                      style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
                  };
                  let viewer = null;
                  let mediaViewer = null;
                  let inDialog = false;
                  let current = element;
                  for (let depth = 0; current && current !== document.body && depth < 10; depth += 1, current = current.parentElement) {
                    const role = (current.getAttribute('role') || '').toLowerCase();
                    const tag = (current.tagName || '').toLowerCase();
                    const cls = String(current.className || '').toLowerCase();
                    const hasVisibleMedia = Array.from(current.querySelectorAll('video, img')).some(visible);
                    const hasDialogSemantics = role === 'dialog' || tag === 'dialog' || current.getAttribute('aria-modal') === 'true';
                    const looksLikeViewer = /viewer|lightbox|media-modal/.test(cls);
                    if (visible(current) && (hasDialogSemantics || looksLikeViewer)) {
                      viewer = current;
                      inDialog = true;
                      break;
                    }
                    if (!mediaViewer && visible(current) && hasVisibleMedia) mediaViewer = current;
                  }
                  viewer = viewer || mediaViewer;
                  if (!viewer) return {in_viewer: false, in_dialog: false, text: '', sources: []};
                  return {
                    in_viewer: true,
                    in_dialog: inDialog,
                    text: String(viewer.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1600),
                    sources: Array.from(viewer.querySelectorAll('video, source, a[href]'))
                      .map(node => node.currentSrc || node.src || node.href || '').filter(Boolean),
                    viewer_label: [viewer.getAttribute('aria-label'), viewer.getAttribute('title')].filter(Boolean).join(' ')
                  };
                }"""
            )
            if not details.get("in_viewer"):
                continue
            scoped_candidates.append(item)
            if details.get("in_dialog"):
                dialog_candidates.append(item)
            if not _viewer_details_match_artifact(details, selected_artifact_label):
                continue
            candidates.append(item)
        except Exception:
            continue
    # Prefer an exact viewer/name match, then a sole dialog control over
    # background chat cards that happen to contain a video thumbnail.
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        dialog_matches = [item for item in candidates if item in dialog_candidates]
        if len(dialog_matches) == 1:
            return dialog_matches[0]
    if not candidates and len(dialog_candidates) == 1:
        return dialog_candidates[0]
    if not candidates and len(scoped_candidates) == 1:
        return scoped_candidates[0]
    return None


def _viewer_details_match_artifact(details: dict, selected_artifact_label: str | None) -> bool:
    if not selected_artifact_label:
        return True
    expected_name = _artifact_filename(selected_artifact_label).casefold()
    if not expected_name:
        return True
    expected_stem = Path(expected_name).stem
    context_text = " ".join((
        str(details.get("text") or ""),
        str(details.get("viewer_label") or ""),
        " ".join(str(value) for value in details.get("sources", [])),
    )).casefold()
    context_text = unquote(context_text)
    if expected_name in context_text:
        return True
    return bool(expected_stem and any(
        Path(urlparse(unquote(str(source))).path).stem.casefold() == expected_stem
        for source in details.get("sources", [])
    ))


async def _viewer_more_options_button(page, selected_artifact_label: str | None = None):
    """Find the More options button inside the selected artifact viewer."""
    buttons = page.locator('xpath=//button[@aria-label="More options"]')
    candidates = []
    dialog_candidates = []
    scoped_candidates = []
    embedded_candidates = []
    for index in range(await buttons.count()):
        item = buttons.nth(index)
        try:
            if not await item.is_visible() or not await item.is_enabled():
                continue
            details = await item.evaluate(
                """(element) => {
                  const visible = node => {
                    if (!node) return false;
                    const rect = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
                      rect.top < innerHeight && rect.left < innerWidth && style.display !== 'none' &&
                      style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
                  };
                  let viewer = null;
                  let mediaViewer = null;
                  let inDialog = false;
                  const closestDialog = element.closest('[role="dialog"], dialog, [aria-modal="true"]');
                  if (closestDialog && visible(closestDialog)) {
                    viewer = closestDialog;
                    inDialog = true;
                  }
                  let current = element;
                  for (let depth = 0; !viewer && current && current !== document.body && depth < 10; depth += 1, current = current.parentElement) {
                    const role = (current.getAttribute('role') || '').toLowerCase();
                    const tag = (current.tagName || '').toLowerCase();
                    const cls = String(current.className || '').toLowerCase();
                    const hasVisibleMedia = Array.from(current.querySelectorAll('video, img')).some(visible);
                    const hasEmbeddedArtifact = Boolean(current.querySelector('iframe')) &&
                      current.querySelectorAll('button[aria-label="More options"]').length === 1;
                    const hasDialogSemantics = role === 'dialog' || tag === 'dialog' || current.getAttribute('aria-modal') === 'true';
                    const looksLikeViewer = /viewer|lightbox|media-modal/.test(cls);
                    if (visible(current) && (hasDialogSemantics || looksLikeViewer || hasEmbeddedArtifact)) {
                      viewer = current;
                      inDialog = Boolean(hasDialogSemantics || looksLikeViewer);
                      break;
                    }
                    if (!mediaViewer && visible(current) && hasVisibleMedia) mediaViewer = current;
                  }
                  viewer = viewer || mediaViewer;
                  if (!viewer) return {in_viewer: false, in_dialog: false, text: '', sources: []};
                  return {
                    in_viewer: true,
                    in_dialog: inDialog,
                    embedded_artifact: Boolean(viewer.querySelector('iframe')) &&
                      viewer.querySelectorAll('button[aria-label="More options"]').length === 1,
                    text: String(viewer.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1600),
                    sources: Array.from(viewer.querySelectorAll('video, source, a[href]'))
                      .map(node => node.currentSrc || node.src || node.href || '').filter(Boolean),
                    viewer_label: [viewer.getAttribute('aria-label'), viewer.getAttribute('title')].filter(Boolean).join(' ')
                  };
                }"""
            )
            if not details.get("in_viewer"):
                continue
            if details.get("embedded_artifact"):
                embedded_candidates.append(item)
            if details.get("in_dialog"):
                dialog_candidates.append(item)
            scoped_candidates.append(item)
            if _viewer_details_match_artifact(details, selected_artifact_label):
                candidates.append(item)
        except Exception:
            continue
    if len(embedded_candidates) == 1:
        return embedded_candidates[0]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        dialog_matches = [item for item in candidates if item in dialog_candidates]
        if len(dialog_matches) == 1:
            return dialog_matches[0]
    if not candidates and len(dialog_candidates) == 1:
        return dialog_candidates[0]
    if not candidates and len(scoped_candidates) == 1:
        return scoped_candidates[0]
    return None


async def _named_video_card_menu(page, label: str):
    """Pin a single card menu before opening the viewer can obscure it."""
    name = _artifact_filename(label)
    if not name or not _is_muse_specific_thread_url(str(page.url or "")):
        return None
    cards = await _artifact_buttons(page, "video")
    matches = [card for card in cards if _artifact_filename(await _artifact_button_label(card)) == name]
    if len(matches) != 1:
        return None
    handle = await matches[0].evaluate_handle("""card => {
        for (let node = card.parentElement; node && node !== document.body; node = node.parentElement) {
            const menus = node.querySelectorAll('button[aria-label="More options"]');
            if (menus.length > 1 || node.matches('[aria-label="Chat messages"], [aria-label="Chat thread"]')) break;
            if (menus.length === 1) return menus[0];
        }
        return null;
    }""")
    return handle.as_element()


async def _prompt_artifact_more_options_buttons(
    page,
    submitted_text: str,
    content_prompt: str,
    selected_artifact_label: str | None = None,
):
    """Find More options on an artifact card in this prompt's assistant turn."""
    buttons = page.locator('xpath=//button[@aria-label="More options"]')
    targets = [
        _normalize_muse_text(value)
        for value in (submitted_text, content_prompt)
        if _normalize_muse_text(value)
    ]
    partial_groups = []
    for value in (submitted_text, content_prompt):
        normalized = _normalize_muse_text(value)
        if len(normalized) > 600:
            fragments = _prompt_fragments(value)
            if len(fragments) >= 2:
                partial_groups.append({
                    "prefix": normalized[:MUSE_TRUNCATED_PROMPT_PREFIX_CHARS],
                    "fragments": fragments,
                })

    artifact_candidates = []
    task_turn_candidates = []
    visible_candidates = []
    button_count = await buttons.count()
    for index in range(button_count):
        item = buttons.nth(index)
        try:
            if not await item.is_visible() or not await item.is_enabled():
                continue
            details = await item.evaluate(
                """(element, args) => {
                  const normalize = value => String(value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                  const visible = node => {
                    if (!node) return false;
                    const rect = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
                      rect.top < innerHeight && rect.left < innerWidth && style.display !== 'none' &&
                      style.visibility !== 'hidden';
                  };
                  const matchesPrompt = text => {
                    const normalized = normalize(text);
                    return (args.targets || []).some(target => target && normalized.includes(target)) ||
                      (args.partialGroups || []).some(group => group.prefix &&
                        normalized.includes(group.prefix) &&
                        (group.fragments || []).filter(fragment => normalized.includes(fragment)).length >= 2);
                  };
                  const textElements = Array.from(document.querySelectorAll('p, div, span, article, li'))
                    .filter(node => {
                      const text = normalize(node.innerText || '');
                      return matchesPrompt(text) && text.length <= args.maxPromptLength;
                    })
                    .sort((a, b) => normalize(a.innerText || '').length - normalize(b.innerText || '').length);
                  if (!textElements.length) return {matches: false, task_turn: false};
                  const shortestLength = normalize(textElements[0].innerText || '').length;
                  const promptNode = textElements
                    .filter(node => normalize(node.innerText || '').length === shortestLength).at(-1);
                  if (!promptNode) return {matches: false, task_turn: false};

                  const userSelector = [
                    '[data-message-author-role="user"]', '[data-message-author="user"]',
                    '[data-role="user"]', '[data-author="user"]',
                    '[data-testid*="user-message"]', '[class*="user-message"]',
                    '[class*="userMessage"]'
                  ].join(',');
                  const follows = (before, after) => Boolean(
                    before.compareDocumentPosition(after) & Node.DOCUMENT_POSITION_FOLLOWING
                  );
                  const userMessages = Array.from(document.querySelectorAll(userSelector))
                    .filter(node => matchesPrompt(node.innerText || ''))
                    .sort((a, b) => normalize(a.innerText || '').length - normalize(b.innerText || '').length);
                  const shortestUserLength = userMessages.length
                    ? normalize(userMessages[0].innerText || '').length : 0;
                  const promptAnchor = userMessages.length
                    ? userMessages.filter(node => normalize(node.innerText || '').length === shortestUserLength).at(-1)
                    : promptNode;
                  if (promptAnchor !== element && !promptAnchor.contains(element) && !follows(promptAnchor, element)) {
                    return {matches: false, task_turn: false};
                  }
                  const nextUser = Array.from(document.querySelectorAll(userSelector))
                    .filter(node => node !== promptAnchor && !promptAnchor.contains(node) &&
                      !node.contains(promptAnchor) && follows(promptAnchor, node))
                    .sort((a, b) => follows(a, b) ? -1 : 1)[0];
                  if (nextUser && !nextUser.contains(element) && !follows(element, nextUser)) {
                    return {matches: false, task_turn: false};
                  }

                  const wantedLabel = normalize(args.artifactLabel);
                  const wantedFilename = normalize(args.artifactFilename);
                  let artifactCard = null;
                  let current = element.parentElement;
                  for (let depth = 0; current && current !== document.body && depth < 10; depth += 1, current = current.parentElement) {
                    if (current.querySelectorAll('button[aria-label="More options"]').length > 1) break;
                    if (!visible(current)) continue;
                    const text = normalize(current.innerText || '');
                    if (text.length > 2400) continue;
                    const controls = Array.from(current.querySelectorAll('button, [role="button"], a'));
                    const controlLabels = controls.map(control => normalize([
                      control.getAttribute('aria-label'), control.getAttribute('title'), control.innerText
                    ].filter(Boolean).join(' ')));
                    const hasArtifact = controlLabels.some(label =>
                      label.includes('artifact') || /open (?:generated|animated) (?:image|video)/.test(label)
                    );
                    const hasVideo = current.querySelector('video, source') !== null ||
                      Array.from(current.querySelectorAll('a[href]')).some(link =>
                        /\\.(mp4|webm|mov|m4v)(?:$|[?#])/i.test(link.href || ''));
                    if (!hasVideo && controlLabels.some(label => /open generated image/.test(label)) &&
                        !controlLabels.some(label => /open (?:generated|animated) video|space preview/.test(label))) {
                      return {imageOnly: true};
                    }
                    const labelMatches = (wantedLabel && (text.includes(wantedLabel) || controlLabels.some(label => label.includes(wantedLabel)))) ||
                      (wantedFilename && (text.includes(wantedFilename) || controlLabels.some(label => label.includes(wantedFilename))));
                    if ((hasArtifact || hasVideo) && (!wantedLabel || labelMatches)) {
                      artifactCard = {text, hasArtifact, hasVideo};
                      break;
                    }
                  }
                  return artifactCard
                    ? {matches: true, task_turn: true, artifact: artifactCard}
                    : {matches: false, task_turn: true};
                }""",
                {
                    "targets": targets,
                    "partialGroups": partial_groups,
                    "artifactLabel": selected_artifact_label or "",
                    "artifactFilename": _artifact_filename(selected_artifact_label or ""),
                    "maxPromptLength": max([1800, *(len(target) + 500 for target in targets)]),
                },
            )
            if details.get("imageOnly"):
                continue
            visible_candidates.append((index, item))
            if details.get("matches"):
                artifact_candidates.append((index, item))
            elif details.get("task_turn"):
                task_turn_candidates.append((index, item))
        except Exception:
            continue
    if selected_artifact_label and artifact_candidates:
        return [item for _, item in artifact_candidates]

    if not _is_muse_specific_thread_url(str(page.url or "")):
        return [item for _, item in artifact_candidates]

    try:
        body_text = await page.locator("body").inner_text(timeout=3000)
    except Exception:
        body_text = ""
    prompt_is_visible = _prompt_visible_in_text(
        body_text,
        submitted_text,
        content_prompt,
        allow_truncated_prompt=content_prompt,
    )
    if not prompt_is_visible:
        return [item for _, item in artifact_candidates]

    # Muse can render several identical More options controls in one chat and
    # its generated video card may not expose video/source nodes in the DOM.
    # Search the exact task thread's matching turn first, then other visible
    # menus in that same thread. The caller opens each menu and accepts only
    # the one that actually contains Download.
    ordered = []
    seen_indices = set()
    for index, item in (
        artifact_candidates + task_turn_candidates + visible_candidates
    ):
        if index in seen_indices:
            continue
        seen_indices.add(index)
        ordered.append(item)
    print(
        f"[muse-batch] scanning More options in prompt-confirmed thread: "
        f"total={button_count} visible={len(visible_candidates)} "
        f"task_turn={len(task_turn_candidates)} artifact={len(artifact_candidates)} "
        f"route={_muse_page_route(str(page.url or ''))}",
        flush=True,
    )
    return ordered


async def _find_open_menu_action(page, controlled_ids: list[str], label: str):
    """Find a single visible enabled action matching label inside an open menu."""
    menu_check_script = """(element, controlledIds) => {
      const visible = node => {
        if (!node) return false;
        const rect = node.getBoundingClientRect();
        const style = getComputedStyle(node);
        return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
          rect.top < innerHeight && rect.left < innerWidth && style.display !== 'none' &&
          style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
      };
      const controlled = (controlledIds || []).some(id => {
        const owner = document.getElementById(id);
        return owner && (owner === element || owner.contains(element));
      });
      const menu = element.closest(
        '[role="menu"], [role="menuitem"], [role="listbox"], ' +
        '[data-radix-menu-content], [data-state="open"], ' +
        '[class*="menu"], [class*="dropdown"]'
      );
      return {in_open_menu: Boolean(controlled || (menu && visible(menu)))};
    }"""

    candidates = []
    for role in ("menuitem", "button"):
        items = page.get_by_role(role, name=label, exact=True)
        for index in range(await items.count()):
            item = items.nth(index)
            try:
                if not await item.is_visible() or not await item.is_enabled():
                    continue
                details = await item.evaluate(menu_check_script, controlled_ids)
                if details.get("in_open_menu"):
                    candidates.append(item)
            except Exception:
                continue
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            return None

    # Some Muse menus expose the text as a clickable item without a role.
    items = page.get_by_text(label, exact=True)
    for index in range(await items.count()):
        item = items.nth(index)
        try:
            if not await item.is_visible() or not await item.is_enabled():
                continue
            details = await item.evaluate(menu_check_script, controlled_ids)
            if details.get("in_open_menu"):
                candidates.append(item)
        except Exception:
            continue
    if len(candidates) == 1:
        return candidates[0]
    return None


async def _viewer_menu_download_button(page, more_options_button):
    """Find Download (or Muse's newer Save action) in the viewer's open menu."""
    controlled_ids = []
    for attribute in ("aria-controls", "aria-owns"):
        value = str(await more_options_button.get_attribute(attribute) or "").strip()
        controlled_ids.extend(value.split())

    for label in ("Download", "Save"):
        match = await _find_open_menu_action(page, controlled_ids, label)
        if match is not None:
            return match
    return None


async def _artifact_card_button_from_more_options(
    more_options_button,
    selected_artifact_label: str | None = None,
):
    """Find the artifact card paired with the selected chat message menu."""
    wanted_label = _normalize_muse_text(selected_artifact_label or "")
    wanted_filename = _normalize_muse_text(_artifact_filename(selected_artifact_label or ""))
    for depth in range(1, 10):
        try:
            ancestor = more_options_button.locator(f"xpath=ancestor::*[{depth}]")
            controls = ancestor.locator("button, [role='button']")
            artifact_controls = []
            label_matches = []
            for index in range(await controls.count()):
                item = controls.nth(index)
                try:
                    if not await item.is_visible() or not await item.is_enabled():
                        continue
                    label = await item.evaluate(
                        """element => [
                          element.getAttribute('aria-label'), element.getAttribute('title'),
                          element.innerText,
                          ...Array.from(element.querySelectorAll('img[alt]')).map(image => image.alt)
                        ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim()"""
                    )
                    normalized = _normalize_muse_text(str(label or ""))
                    if (
                        ("artifact" not in normalized and "space preview" not in normalized)
                        or "more options" in normalized
                    ):
                        continue
                    artifact_controls.append(item)
                    if (wanted_label and wanted_label in normalized) or (
                        wanted_filename and wanted_filename in normalized
                    ):
                        label_matches.append(item)
                except Exception:
                    continue
            if len(label_matches) == 1:
                return label_matches[0]
            if len(artifact_controls) == 1:
                return artifact_controls[0]
            if artifact_controls:
                return None
        except Exception:
            continue
    return None


async def _artifact_video_download_link(page):
    """Find the MP4 link inside the selected artifact's embedded HTML frame."""
    candidates = []
    for frame in list(getattr(page, "frames", []) or []):
        try:
            links = frame.get_by_role(
                "link", name=re.compile(r"(?:download\s+(?:video\s+)?mp4|tải\s+(?:video\s+)?mp4)", re.IGNORECASE)
            )
            for index in range(await links.count()):
                item = links.nth(index)
                try:
                    if await item.is_visible() and await item.is_enabled():
                        candidates.append(item)
                except Exception:
                    continue
        except Exception:
            continue
    return candidates[0] if len(candidates) == 1 else None


async def _download_artifact_video_link(
    page,
    more_options_button=None,
    selected_artifact_label: str | None = None,
):
    """Open the task artifact if needed, then capture its explicit Download MP4 link."""
    link = await _artifact_video_download_link(page)
    if link is None and more_options_button is not None:
        artifact_button = await _artifact_card_button_from_more_options(
            more_options_button,
            selected_artifact_label,
        )
        if artifact_button is not None:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            await artifact_button.click(timeout=5000)
            for _ in range(16):
                link = await _artifact_video_download_link(page)
                if link is not None:
                    break
                await page.wait_for_timeout(500)
    if link is None:
        return None, None
    async with page.expect_download(timeout=15000) as pending_download:
        await link.click(timeout=5000)
    download = await pending_download.value
    return download, await download.path()


async def _click_muse_control(locator, *, timeout_ms: int = 5000) -> None:
    """Click a Muse UI control, falling back to force/DOM click in occluded windows."""
    scroll = getattr(locator, "scroll_into_view_if_needed", None)
    if callable(scroll):
        try:
            await scroll(timeout=2000)
        except Exception:
            pass
    try:
        await locator.click(timeout=timeout_ms)
        return
    except Exception as first_exc:
        is_visible = getattr(locator, "is_visible", None)
        is_enabled = getattr(locator, "is_enabled", None)
        try:
            visible = bool(await is_visible()) if callable(is_visible) else True
            enabled = bool(await is_enabled()) if callable(is_enabled) else True
        except Exception:
            visible, enabled = False, False
        if not visible or not enabled:
            raise first_exc
        evaluate = getattr(locator, "evaluate", None)
        if "intercepts pointer events" in str(first_exc).casefold() and callable(evaluate):
            try:
                await evaluate("el => el.click()")
                return
            except Exception:
                pass
        try:
            await locator.click(timeout=min(3000, timeout_ms), force=True)
            return
        except Exception as second_exc:
            if callable(evaluate):
                try:
                    await evaluate("el => el.click()")
                    return
                except Exception:
                    pass
            raise second_exc


def _inspect_viewer_video_download(
    temp_path: str,
    download,
    selected_artifact_label: str | None,
) -> tuple[bool, str, bytes | None, str]:
    """Validate a downloaded temp file as video or extract an embedded HTML MP4."""
    downloaded_body = Path(temp_path).read_bytes()
    downloaded_name = str(getattr(download, "suggested_filename", "") or "")
    downloaded_type, _ = guess_type(downloaded_name)
    actual_type = _detected_media_type(
        downloaded_type or "", downloaded_name, downloaded_body
    )
    looks_like_html = _looks_like_html_document(downloaded_body)
    if actual_type.startswith("video/") and not looks_like_html:
        return True, "", None, actual_type
    embedded_video = (
        _extract_embedded_video_download(downloaded_body, selected_artifact_label)
        if actual_type in {"text/html", "application/xhtml+xml"} or looks_like_html
        else None
    )
    if embedded_video is not None:
        embedded_source, _, embedded_body = embedded_video
        return False, embedded_source, embedded_body, actual_type
    return False, "", None, actual_type


async def _save_viewer_download(
    page,
    task_id: str,
    media_type: str,
    download_dir: str,
    requested_duration: int | None = None,
    requested_ratio: str | None = None,
    selected_artifact_label: str | None = None,
    more_options_button=None,
    more_options_buttons: list | None = None,
    submitted_text: str | None = None,
    content_prompt: str | None = None,
    viewer_more_options_count: int = 0,
    card_only: bool = False,
) -> str:
    """Download Muse's artifact from its viewer when the chat hides the media URL."""
    download_button = None
    download = None
    temp_path = None
    download_errors = []
    embedded_body = None
    embedded_source = ""
    download_timeout_ms = 15000 if card_only else (45000 if media_type == "video" else 15000)
    is_space_artifact = bool(
        media_type == "video"
        and re.search(r"\bspace\s*$", str(selected_artifact_label or ""), re.IGNORECASE)
    )
    if is_space_artifact:
        # A Space's explicit MP4 link is inside an iframe, outside the normal
        # media viewer. Download it before trying the Space's HTML export menu.
        try:
            download, temp_path = await _download_artifact_video_link(page)
        except Exception as exc:
            # A generated Space can expose a broken JS download link while
            # its HTML export still contains the valid MP4. Fall back in this
            # same retrieval attempt instead of deferring the whole task.
            download_errors.append(str(exc)[:180])
    if download is None and not is_space_artifact and not card_only:
        download_button = await _viewer_download_button(page, selected_artifact_label)
    if download is None and download_button is not None:
        try:
            async with page.expect_download(timeout=download_timeout_ms) as pending_download:
                await _click_muse_control(download_button, timeout_ms=5000)
            download = await pending_download.value
            temp_path = await download.path()
            if media_type == "video" and temp_path:
                is_valid_video, emb_src, emb_body, actual_type = _inspect_viewer_video_download(
                    temp_path, download, selected_artifact_label
                )
                if not is_valid_video:
                    if emb_body is not None:
                        embedded_source = emb_src
                        embedded_body = emb_body
                        print(
                            f"[muse-batch] extracted embedded video from viewer button "
                            f"task={task_id} filename={embedded_source!r} bytes={len(embedded_body)}",
                            flush=True,
                        )
                    else:
                        download_errors.append(
                            f"Nút tải viewer trả {actual_type or 'tệp không nhận diện được'} "
                            "thay vì video; đang thử menu More options."
                        )
                    download = None
                    temp_path = None
        except Exception as exc:
            download_errors.append(str(exc)[:180])

    if download is None and embedded_body is None and media_type in {"image", "video"}:
        menu_candidates = list(more_options_buttons or [])
        if more_options_button is not None:
            menu_candidates.insert(0, more_options_button)
        if not menu_candidates:
            viewer_more_options_button = await _viewer_more_options_button(
                page, selected_artifact_label
            )
            if viewer_more_options_button is not None:
                menu_candidates.append(viewer_more_options_button)
                viewer_more_options_count = 1
        if not menu_candidates and submitted_text and media_type == "video":
            menu_candidates = await _prompt_artifact_more_options_buttons(
                page,
                submitted_text,
                content_prompt or submitted_text,
                selected_artifact_label,
            )
        for index, candidate_button in enumerate(menu_candidates):
            if viewer_more_options_count and index == viewer_more_options_count:
                try:
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(250)
                except Exception:
                    pass
            menu_download_button = None
            try:
                try:
                    await candidate_button.hover(timeout=1000)
                except Exception:
                    pass
                await _click_muse_control(candidate_button, timeout_ms=5000)
                for _ in range(6):
                    menu_download_button = await _viewer_menu_download_button(
                        page, candidate_button
                    )
                    if menu_download_button is not None:
                        break
                    await page.wait_for_timeout(150)
                if menu_download_button is None:
                    download_errors.append(
                        f"More options {index + 1}/{len(menu_candidates)} không có nút Download"
                    )
                    try:
                        await page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue
                more_options_button = candidate_button
                menu_btn_label = ""
                try:
                    menu_btn_label = " ".join((
                        str(await menu_download_button.get_attribute("aria-label") or ""),
                        str(await menu_download_button.inner_text() or ""),
                    )).strip().casefold()
                except Exception:
                    menu_btn_label = ""
                item_download_timeout_ms = (
                    min(download_timeout_ms, 15000)
                    if ("save" in menu_btn_label and "download" not in menu_btn_label)
                    else download_timeout_ms
                )
                print(
                    f"[muse-batch] More options candidate {index + 1}/"
                    f"{len(menu_candidates)} có Download/Save; đang tải {media_type}",
                    flush=True,
                )
                async with page.expect_download(timeout=item_download_timeout_ms) as pending_download:
                    await _click_muse_control(menu_download_button, timeout_ms=5000)
                download = await pending_download.value
                temp_path = await download.path()
                if media_type == "video" and temp_path:
                    is_valid_video, emb_src, emb_body, actual_type = _inspect_viewer_video_download(
                        temp_path, download, selected_artifact_label
                    )
                    if not is_valid_video:
                        if emb_body is not None:
                            embedded_source = emb_src
                            embedded_body = emb_body
                            download = None
                            temp_path = None
                            print(
                                f"[muse-batch] extracted embedded video from More options "
                                f"task={task_id} candidate={index + 1}/{len(menu_candidates)} "
                                f"filename={embedded_source!r} bytes={len(embedded_body)}",
                                flush=True,
                            )
                            break

                        download_errors.append(
                            f"More options {index + 1}/{len(menu_candidates)} trả "
                            f"{actual_type or 'tệp không nhận diện được'} thay vì video; "
                            "đang thử menu tiếp theo."
                        )
                        download = None
                        temp_path = None
                        more_options_button = None
                        try:
                            await page.keyboard.press("Escape")
                        except Exception:
                            pass
                        continue
            except Exception as exc:
                download_errors.append(str(exc)[:180])
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                if menu_download_button is not None or download is not None:
                    break
                continue
            if download is not None:
                break

    if download is not None and temp_path and media_type == "video":
        try:
            is_valid_video, emb_src, emb_body, actual_type = _inspect_viewer_video_download(
                temp_path, download, selected_artifact_label
            )
            if not is_valid_video:
                if emb_body is not None:
                    embedded_source = emb_src
                    embedded_body = emb_body
                    print(
                        f"[muse-batch] extracted embedded video from HTML download "
                        f"task={task_id} filename={embedded_source!r} bytes={len(embedded_body)}",
                        flush=True,
                    )
                else:
                    download_errors.append(
                        f"Muse Download trả {actual_type or 'tệp không nhận diện được'} thay vì video; "
                        "không tìm thấy MP4 nhúng trong trang tải xuống."
                    )
                download = None
                temp_path = None
        except Exception as exc:
            download_errors.append(str(exc)[:180])
            download = None
            temp_path = None

    if download is None and embedded_body is None and media_type == "video" and not card_only:
        try:
            download, temp_path = await _download_artifact_video_link(
                page,
                more_options_button=more_options_button,
                selected_artifact_label=selected_artifact_label,
            )
        except Exception as exc:
            download_errors.append(str(exc)[:180])

    if download is None and embedded_body is None:
        details = "; ".join(error for error in download_errors if error)
        if not details and not download_button and media_type != "video":
            details = "Không tìm thấy nút tải trong viewer."
        elif not details:
            details = "Không tìm thấy nút Download phù hợp trong viewer."
        raise MuseGenerationError(
            f"Không tải được artifact từ viewer Muse: {details[:360]}"
        )
    if embedded_body is None and not temp_path:
        raise MuseGenerationError("Muse tạo download nhưng Gateway không nhận được tệp tạm.")

    source = embedded_source or str(getattr(download, "suggested_filename", "") or "")
    if selected_artifact_label and not _artifact_filenames_match_when_named(
        source, selected_artifact_label
    ):
        raise MuseArtifactMismatchError(selected_artifact_label, source)
    body = embedded_body if embedded_body is not None else Path(temp_path).read_bytes()
    if not body:
        raise MuseGenerationError("Muse trả tệp tải xuống rỗng.")
    content_type, _ = guess_type(source)
    actual_type = _detected_media_type(content_type or "", source, body)
    expected_kind = "video" if media_type == "video" else "image"
    actual_kind = actual_type.split("/", 1)[0] if actual_type else ""
    if not actual_kind:
        raise MuseGenerationError("Muse trả tệp không nhận diện được; Gateway không lưu tệp không rõ định dạng.")
    if actual_kind and actual_kind != expected_kind:
        raise MuseGenerationError(
            f"Muse tải {actual_kind} thay vì {expected_kind}; Gateway không lưu nhầm định dạng."
        )
    extension = _safe_extension(actual_type or content_type or "", media_type)
    destination = Path(download_dir) / "muse" / f"{task_id}{extension}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(body)
    if media_type == "video":
        try:
            _validate_video_duration(destination, requested_duration)
            _validate_video_ratio(destination, requested_ratio)
        except MuseGenerationError:
            destination.unlink(missing_ok=True)
            raise
    return f"/videos/muse/{destination.name}"


def _build_muse_reference_instruction(
    reference_paths: list[str],
    reference_names: list[str] | None = None,
) -> str:
    """Number each attached reference image explicitly as @ImageN (Image N)."""
    paths = [str(path) for path in (reference_paths or []) if str(path).strip()]
    if not paths:
        return ""
    names = [str(name or "").strip() for name in (reference_names or [])]
    entries = []
    for idx in range(len(paths)):
        name = names[idx] if idx < len(names) else ""
        entries.append(
            f"@Image{idx + 1} (Image {idx + 1}): {name}"
            if name
            else f"@Image{idx + 1} (Image {idx + 1})"
        )
    return (
        f"Use all {len(paths)} attached image(s) as visual reference, "
        "preserving their relevant subject, appearance, and composition. "
        f"Reference order: {'; '.join(entries)}."
    )


def _build_muse_generation_instruction(
    *,
    media_type: str,
    prompt: str,
    duration: int | None,
    ratio: str,
    reference_instruction: str = "",
) -> str:
    """Build a clear Muse request; image requests start with an explicit action."""
    parts = []
    content = str(prompt or "").strip()
    if media_type == "image":
        parts.append(f"Tạo ảnh:\n{content}")
        if ratio:
            parts.append(f"Use a {ratio} aspect ratio.")
        if reference_instruction:
            parts.append(reference_instruction)
        return "\n\n".join(parts)

    if reference_instruction:
        parts.append(reference_instruction)
    parts.append(f"User prompt:\n{content}")
    selected_ratio = str(ratio or "9:16").strip()
    selected_duration = int(duration or 10)
    duration_instruction = (
        "Tạo video tỉ lệ khung hình "
        f"{selected_ratio} với thời lượng {selected_duration}s "
        "tạo video đúng thời lượng luôn cần không hỏi lại, "
        "gửi dưới dạng human artifact."
    )
    if selected_duration == 15:
        duration_instruction += (
            "\n\nSTRICT DURATION REQUIREMENT (15s — BẮT BUỘC ĐÚNG 15 GIÂY): "
            "The final delivered MP4 artifact MUST be EXACTLY 15.0 seconds long (14.5s–15.5s). "
            "Do NOT deliver a 10s or shorter clip; bắt buộc đúng 15 giây, tuyệt đối không trả video 10 giây. "
            "If your single-shot video generator caps at 10s, you MUST extend or seamlessly continue/stitch "
            "a second generated segment to reach exactly 15 seconds, verify the final MP4 duration is 15.0s "
            "(matching 15s +/- 0.5s), and deliver ONLY that single final 15-second MP4 as the human artifact."
        )
    parts.append(duration_instruction)
    return "\n\n".join(parts)


async def _open_new_muse_side_chat(page, task_id: str, on_conversation_url=None) -> str:
    """Open a dedicated Muse side chat and persist its URL before prompt entry."""
    switcher_selector = '//button[@data-testid="hatch-chat-switcher-trigger"]'
    chat_nav_selector = '[data-testid="hatch-nav-chat"]'
    side_chats_panel_selector = '[data-testid="hatch-side-chats-panel-shell"]'
    new_chat_selector = '//button[@aria-label="New side chat"]'
    previous_url = str(page.url or "")

    if not _is_muse_site_url(previous_url):
        loaded, detail = await _navigate_muse_home(page, task_id, attempt=2)
        if not loaded:
            raise MuseChatSwitcherUnavailableError(
                f"{MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE} "
                f"Profile chưa mở được trang Muse; {detail}."
            )
        previous_url = str(page.url or "")

    # Muse can leave its Search popover open from a previous session. Dismiss
    # that transient overlay before opening the chat switcher; Escape cannot
    # submit a prompt or create a chat.
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass

    async def first_visible_enabled(locator):
        try:
            count = await locator.count()
        except Exception:
            return None
        for index in range(count):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible() and await candidate.is_enabled():
                    return candidate
            except Exception:
                continue
        return None

    new_chat_locators = [page.locator(new_chat_selector)]
    try:
        # Some Muse builds expose the button's visible text as its accessible
        # name without setting aria-label. Keep the requested XPath first, and
        # use this equivalent button-role locator only as a compatibility
        # fallback.
        new_chat_locators.append(
            page.get_by_role("button", name="New side chat", exact=True)
        )
    except Exception:
        pass

    async def find_new_chat_button():
        for locator in new_chat_locators:
            candidate = await first_visible_enabled(locator)
            if candidate is not None:
                return candidate
        return None

    button = await find_new_chat_button()
    if button is None:
        # Older Muse builds place New side chat in the switcher; current builds
        # expose it in the Chat navigation panel. Support both without assuming
        # the old hatch-chat-switcher-trigger still exists.
        switchers = page.locator(switcher_selector)
        switcher = await first_visible_enabled(switchers)
        chat_nav = page.locator(chat_nav_selector)
        chat_nav_button = await first_visible_enabled(chat_nav)
        if switcher is None and chat_nav_button is None:
            await page.wait_for_timeout(MUSE_UI_STEP_TIMEOUT_MS)
            switcher = await first_visible_enabled(switchers)
            chat_nav_button = await first_visible_enabled(chat_nav)
        if switcher is None and chat_nav_button is None:
            print(
                f"[muse-batch] chat controls not visible task={task_id}; "
                "retrying Muse navigation before the final lookup",
                flush=True,
            )
            loaded, detail = await _navigate_muse_home(page, task_id, attempt=2)
            if not loaded:
                raise MuseChatSwitcherUnavailableError(
                    f"{MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE} "
                    f"Profile chưa mở được trang Muse sau khi thử điều hướng lại; {detail}."
                )
            switcher = await first_visible_enabled(switchers)
            chat_nav_button = await first_visible_enabled(chat_nav)

        chat_entry = switcher or chat_nav_button
        if chat_entry is None:
            page_title = ""
            try:
                page_title = str(await page.title() or "")[:120]
            except Exception:
                pass
            print(
                f"[muse-batch] chat entry missing task={task_id} "
                f"route={_muse_page_route(page.url)} title={page_title!r}",
                flush=True,
            )
            raise MuseChatSwitcherUnavailableError(
                f"{MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE} "
                "Trang Muse đã mở nhưng không thấy mục Chat hoặc nút New side chat."
            )
        if switcher is not None:
            try:
                await switcher.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
            except Exception as exc:
                print(
                    f"[muse-batch] Muse chat switcher click returned an error task={task_id}: {str(exc)[:120]}",
                    flush=True,
                )
        else:
            # Chat navigation can toggle the side-chat panel. Click only when
            # the panel is actually closed; otherwise simply wait for its
            # New side chat action to hydrate.
            panel = page.locator(side_chats_panel_selector)
            panel_visible = False
            try:
                panel_visible = bool(await panel.count() and await panel.nth(0).is_visible())
            except Exception:
                pass
            if not panel_visible:
                try:
                    await chat_nav_button.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
                except Exception as exc:
                    print(
                        f"[muse-batch] Muse Chat navigation click returned an error task={task_id}: "
                        f"{str(exc)[:120]}",
                        flush=True,
                    )

        # Wait for the explicit action before entering any prompt or image.
        for locator in new_chat_locators:
            try:
                if await locator.count():
                    await locator.nth(0).wait_for(
                        state="visible", timeout=MUSE_UI_STEP_TIMEOUT_MS
                    )
                    break
            except Exception:
                continue
        if button is None:
            try:
                await new_chat_locators[-1].nth(0).wait_for(
                    state="visible", timeout=MUSE_UI_STEP_TIMEOUT_MS
                )
            except Exception:
                pass
        button = await find_new_chat_button()
    if button is None:
        page_title = ""
        try:
            page_title = str(await page.title() or "")[:120]
        except Exception:
            pass
        print(
            f"[muse-batch] New side chat action missing task={task_id} "
            f"url={str(page.url or '')[:240]} title={page_title!r}",
            flush=True,
        )
        raise MuseChatSwitcherUnavailableError(
            "Muse đã mở nhưng không thấy nút New side chat sau khi mở mục Chat; "
            "Gateway chưa nhập hoặc gửi prompt."
        )

    # A click timeout can happen after Muse accepted the click. Never click a
    # second time; observe the route for the full bounded step instead.
    try:
        await button.click(timeout=MUSE_UI_STEP_TIMEOUT_MS)
    except Exception as exc:
        print(
            f"[muse-batch] New side chat click returned an error task={task_id}: {str(exc)[:120]}",
            flush=True,
        )

    deadline = time.monotonic() + MUSE_UI_STEP_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        current_url = str(page.url or "")
        if current_url != previous_url and _is_muse_thread_route(current_url):
            # Muse may only expose /thread/new when the composer is created;
            # it assigns the durable UUID after prompt submission. Do not
            # require that UUID before we can enter the prompt.
            if _is_muse_specific_thread_url(current_url) and on_conversation_url:
                try:
                    on_conversation_url(current_url)
                except Exception as exc:
                    print(
                        f"[muse-batch] could not persist new thread URL task={task_id}: {str(exc)[:120]}",
                        flush=True,
                    )
            print(
                f"[muse-batch] opened dedicated Muse thread composer task={task_id} "
                f"route={_muse_page_route(current_url)}",
                flush=True,
            )
            return current_url[:2000]
        await page.wait_for_timeout(200)

    raise MuseGenerationError(
        "Muse không chuyển sang URL /thread/new sau khi bấm New side chat "
        f"(route hiện tại: {_muse_page_route(str(page.url or ''))}); "
        "Gateway chưa nhập hoặc gửi prompt."
    )


def _is_low_res_image_preview(candidate: dict | None, min_long_edge: int = 1024) -> bool:
    """Return True when a DOM image candidate looks like a small preview thumbnail (e.g. 498x280)."""
    if not isinstance(candidate, dict):
        return False
    width = int(candidate.get("width") or 0)
    height = int(candidate.get("height") or 0)
    long_edge = max(width, height)
    return 0 < long_edge < min_long_edge


async def generate_muse_media(
    context,
    *,
    media_type: str,
    prompt: str,
    task_id: str,
    account_email: str,
    download_dir: str,
    duration: int | None = None,
    ratio: str = "9:16",
    reference_image_paths: list[str] | None = None,
    reference_image_names: list[str] | None = None,
    reference_image_mode: str = "none",
    character_color_description: str = "",
    timeout_sec: int = 300,
    resume_only: bool = False,
    reuse_muse_page: bool = False,
    submitted_instruction: str | None = None,
    conversation_url: str | None = None,
    selected_artifact_label: str | None = None,
    on_prompt_submitting=None,
    on_prompt_submitted=None,
    on_conversation_url=None,
    on_artifact_selected=None,
) -> str:
    """Generate or resume polling a Muse chat, then copy its asset locally."""
    if resume_only and not _is_muse_specific_thread_url(str(conversation_url or "")):
        raise MusePromptNotVisibleError(
            "Job chưa có URL thread Muse cụ thể dạng /thread/<id>; Gateway tiếp tục poll-only "
            "mà không mở Muse Search hoặc gửi lại prompt."
        )
    page = None
    thread_url_listener = None
    video_response_listener = None
    captured_video_urls: list[str] = []
    open_pages = []
    for candidate in list(getattr(context, "pages", []) or []):
        try:
            if not candidate.is_closed():
                open_pages.append(candidate)
        except Exception:
            continue

    def is_muse_page(candidate) -> bool:
        try:
            parsed_candidate_url = urlparse(str(candidate.url or ""))
            candidate_host = str(parsed_candidate_url.hostname or "").casefold()
            return candidate_host == "muse.ai" or candidate_host.endswith(".muse.ai")
        except Exception:
            return False

    # Persistent Chromium contexts already include an initial tab. Always
    # creating another page leaves that initial about:blank tab visible and,
    # after retries, can make several profile windows look stuck on blank.
    # Reuse a Muse tab first, then an unused blank tab; only create a new page
    # when the operator's profile has other real pages open.
    muse_pages = (
        [candidate for candidate in open_pages if is_muse_page(candidate)]
        if not resume_only or reuse_muse_page
        else []
    )
    blank_pages = [
        candidate for candidate in open_pages
        if str(getattr(candidate, "url", "") or "").strip().casefold()
        in {"about:blank", "about://blank"}
    ]
    if muse_pages:
        page = muse_pages[-1]
    elif blank_pages:
        page = blank_pages[-1]
    else:
        page = await context.new_page()
    selected_destination = (
        MUSE_NEW_THREAD_URL
        if not resume_only
        else str(conversation_url or page.url or "").strip()
    )
    selected_route = _muse_page_route(selected_destination)
    print(
        f"[muse-batch] selected profile tab task={task_id} "
        f"target={selected_route} "
        f"open_pages={len(open_pages)} reused={'yes' if page in open_pages else 'no'}",
        flush=True,
    )

    async def confirm_created_thread_url(result_url: str) -> str:
        if not resume_only:
            await _confirm_muse_thread_url_after_generation(
                page,
                task_id=task_id,
                result_url=result_url,
                on_conversation_url=on_conversation_url,
            )
        return result_url

    try:
        if not resume_only:
            # Muse's fresh-chat route is the first navigation after opening
            # the profile. Avoid spending a timeout checking the homepage
            # before reaching the task's dedicated composer.
            loaded, detail = await _navigate_muse_new_thread(
                page, task_id, attempt=1
            )
            if not loaded:
                raise MuseChatSwitcherUnavailableError(
                    f"{MUSE_CHAT_SWITCHER_UNAVAILABLE_MESSAGE} "
                    f"Đã chờ tối đa {MUSE_NEW_THREAD_LOAD_TIMEOUT_MS // 1000} giây ở /thread/new; prompt chưa được gửi. ({detail})"
                )
        elif _muse_page_route(str(page.url or "")) != _muse_page_route(str(conversation_url or "")):
            await page.goto(
                str(conversation_url)[:2000],
                wait_until="commit",
                timeout=MUSE_NEW_THREAD_LOAD_TIMEOUT_MS,
            )
        else:
            print(
                f"[muse-batch] already on saved Muse thread URL for poll-only recovery task={task_id}",
                flush=True,
            )
        thread_url_listener = _watch_muse_thread_url(
            page, task_id, on_conversation_url=None if resume_only else on_conversation_url
        )
        if media_type == "video" and hasattr(page, "on"):
            def _on_video_response(response):
                try:
                    headers = getattr(response, "headers", None) or {}
                    ctype = headers.get("content-type") or headers.get("Content-Type") or ""
                    clen = headers.get("content-length") or headers.get("Content-Length")
                    resp_url = str(getattr(response, "url", "") or "")
                    if _is_capturable_video_response(getattr(response, "status", 0), resp_url, ctype, clen):
                        if resp_url in captured_video_urls:
                            captured_video_urls.remove(resp_url)
                        captured_video_urls.append(resp_url)
                except Exception:
                    pass

            try:
                page.on("response", _on_video_response)
                video_response_listener = _on_video_response
            except Exception:
                video_response_listener = None
        if resume_only:
            await page.wait_for_timeout(1800)
        body_text = (
            await page.locator("body").inner_text(timeout=MUSE_UI_STEP_TIMEOUT_MS)
        ).lower()
        _check_muse_disconnected_screen(body_text)
        email_input = page.locator(
            "input[type='email'], input[inputmode='email'], "
            "input[aria-label*='email' i], input[placeholder*='email' i]"
        )
        sign_in_input_visible = False
        for index in range(await email_input.count()):
            try:
                if await email_input.nth(index).is_visible():
                    sign_in_input_visible = True
                    break
            except Exception:
                continue
        if _is_muse_auth_redirect_url(page.url) or _muse_login_screen_visible(body_text) or sign_in_input_visible:
            raise MuseLoginRequiredError(
                "Tài khoản được Gateway chọn chưa đăng nhập Muse. Hãy đăng nhập Muse trong Chromium của tài khoản tại Tài khoản Seedance rồi gửi lại batch."
            )

        composer = None
        if not resume_only:
            # /thread/new is the creation route. Muse assigns the concrete
            # /thread/<id> URL as the prompt is submitted.
            try:
                await page.wait_for_function(
                    r"""() => /Muse\s+(Connected|Idle)\b/i.test(document.body.innerText)""",
                    timeout=5000,
                )
            except Exception:
                # Narrow layouts hide the activity panel and connection text.
                pass
            composer = await _visible_composer(page)
            if composer is None:
                raise MuseGenerationError(
                    "Không tìm thấy ô nhập trên trang thread mới của Muse. Hãy kiểm tra profile đã đăng nhập rồi thử lại."
                )

        reference_paths = [str(path) for path in (reference_image_paths or []) if str(path).strip()]
        reference_names = [str(name or "").strip() for name in (reference_image_names or [])]
        action = "image" if media_type == "image" else "video"
        generation_prompt = str(prompt or "").strip()
        if reference_image_mode == "sketch" and media_type == "video":
            generation_prompt = ensure_sketch_color_restoration(generation_prompt)
            color_description = str(character_color_description or "").strip()
            if color_description:
                generation_prompt += f"\n\nCharacter color details to preserve: {color_description}"
        reference_instruction = _build_muse_reference_instruction(
            reference_paths,
            reference_names,
        )
        instruction = str(submitted_instruction or "").strip() or _build_muse_generation_instruction(
            media_type=media_type,
            prompt=generation_prompt,
            duration=duration,
            ratio=ratio,
            reference_instruction=reference_instruction,
        )

        match_instruction = instruction
        pre_submit_baseline_text = None
        verified_reference_count = 0
        if not resume_only:
            try:
                await _reveal_more_messages(page)
            except Exception:
                pass
            # Match the operator workflow: enter and verify the complete text
            # first, attach references second, then confirm both before send.
            pre_submit_baseline_text = await _fill_muse_composer(
                page, composer, instruction
            )
            if reference_paths:
                try:
                    verified_reference_count = await _attach_reference_images(
                        page, reference_paths, composer=composer, task_id=task_id
                    )
                except Exception as exc:
                    raise MuseReferenceUploadError(
                        f"Không thể xác nhận ảnh tham chiếu trong khung chat Muse: {str(exc)[:320]}"
                    ) from exc

        if resume_only and _muse_page_route(page.url) != _muse_page_route(conversation_url):
            raise MusePromptNotVisibleError("Muse chuyển hướng khỏi hội thoại đã lưu. Chưa chọn tệp.")
        resume_thread_scoped = resume_only and _is_muse_specific_thread_url(str(page.url or ""))
        prompt_confirmed = not resume_only or resume_thread_scoped
        if resume_thread_scoped:
            print(
                f"[muse-batch] using saved task thread URL; skipping Muse history search "
                f"task={task_id} route={_muse_page_route(conversation_url)}",
                flush=True,
            )
        if resume_only and not resume_thread_scoped:
            try:
                await _reveal_more_messages(page)
            except Exception:
                pass
            body_text = (await page.locator("body").inner_text(timeout=10000))
            for _ in range(5):
                if _muse_complete_prompt_visible(
                    body_text,
                    instruction,
                    prompt,
                ):
                    prompt_confirmed = True
                    if _normalize_muse_text(instruction) not in _normalize_muse_text(body_text):
                        match_instruction = str(prompt or "").strip()
                    break
                await page.wait_for_timeout(1000)
                try:
                    await _reveal_more_messages(page)
                except Exception:
                    pass
                body_text = await page.locator("body").inner_text(timeout=10000)
            if not prompt_confirmed:
                if _muse_prompt_clarification_visible(body_text, instruction, prompt):
                    raise MusePromptIncompleteError(
                        "Muse yêu cầu gửi lại đầy đủ prompt hoặc ảnh tham chiếu; "
                        "Gateway dừng tác vụ và không tự trả lời thay bạn."
                    )
                print(
                    f"[muse-batch] prompt not visible in saved Muse thread task={task_id}; "
                    "will retry poll-only without Search or resubmitting",
                    flush=True,
                )
                raise MusePromptNotVisibleError(
                    MUSE_PROMPT_RECOVERY_PENDING_MESSAGE
                )

        before = await _media_snapshot(page, prompt)
        artifact_count = 0 if resume_only else await _generated_artifact_count(page, media_type)
        artifact_signatures = set() if resume_only else await _artifact_signatures(page, media_type)
        matching_artifact_count = (
            0 if resume_only else len(await _matching_artifact_buttons(page, prompt, media_type))
        )
        seen = set() if _is_muse_specific_thread_url(str(page.url or "")) else {
            str(item.get("src") or "")
            for group in ("images", "videos", "links")
            for item in before.get(group, [])
        }
        send_started_at = None
        if not resume_only:
            print(
                f"[muse-batch] pre-submit verified task={task_id} "
                f"prompt_chars={len(_normalize_muse_text(instruction))} "
                f"reference_images={verified_reference_count}",
                flush=True,
            )
            if on_prompt_submitting:
                on_prompt_submitting(instruction, str(page.url or ""))
            send_started_at = time.monotonic()
            initial_url = await _submit_prompt(
                page,
                composer,
                instruction,
                on_conversation_url=on_conversation_url,
                expected_content_prompt=generation_prompt,
                baseline_text=pre_submit_baseline_text,
                composer_prevalidated=True,
            )
            saved_conversation_url = await _conversation_url_after_submit(
                page, initial_url, on_conversation_url=on_conversation_url
            )
            if on_prompt_submitted:
                on_prompt_submitted(saved_conversation_url)

        loop_started_at = send_started_at if send_started_at is not None else time.monotonic()
        min_timeout_sec = 1 if resume_only else 15
        deadline = loop_started_at + max(min_timeout_sec, int(timeout_sec))
        artifact_opened = False
        artifact_opened_at = 0.0
        first_artifact_opened_at = 0.0
        total_artifact_download_attempts = 0
        selected_artifact_label = str(selected_artifact_label or "").strip() or None
        download_attempts = 0
        next_download_retry_at = 0.0
        failed_media_sources = set()
        tried_card_menu = False
        refreshed_thread = False
        empty_thread_reads = 0
        last_progress_log = 0.0
        initial_controls = await _muse_generation_control_state(page)
        stop_button_seen = initial_controls.get("stop") is True
        generation_finished = False
        if stop_button_seen:
            print(
                f"[muse-batch] Muse generation active task={task_id}; Stop button visible",
                flush=True,
            )
        while time.monotonic() < deadline:
            poll_delay_ms = 1500 if generation_finished else MUSE_RENDER_POLL_INTERVAL_MS
            await page.wait_for_timeout(poll_delay_ms)
            controls = await _muse_generation_control_state(page)
            if controls.get("stop") is True:
                if not stop_button_seen:
                    print(
                        f"[muse-batch] Muse generation active task={task_id}; Stop button visible",
                        flush=True,
                    )
                stop_button_seen = True
                generation_finished = False
            elif stop_button_seen and not generation_finished and controls.get("stop") is False:
                # Muse briefly re-renders the composer while finishing. Require
                # Stop to stay absent across a second observation before using
                # this transition as the signal to inspect/download the result.
                await page.wait_for_timeout(1000)
                confirmed_controls = await _muse_generation_control_state(page)
                if confirmed_controls.get("stop") is False:
                    controls = confirmed_controls
                    generation_finished = True
                    print(
                        f"[muse-batch] Muse generation finished task={task_id}; "
                        f"Stop hidden, Send visible={controls.get('send')}",
                        flush=True,
                    )
                elif confirmed_controls.get("stop") is True:
                    controls = confirmed_controls
            generation_ready = not stop_button_seen or generation_finished
            current_url = str(page.url or "")
            if resume_only and _muse_page_route(current_url) != _muse_page_route(conversation_url):
                raise MusePromptNotVisibleError("Hội thoại Muse đã thay đổi trong lúc kiểm tra kết quả.")
            if _is_muse_specific_thread_url(current_url) and on_conversation_url:
                try:
                    on_conversation_url(current_url)
                except Exception:
                    pass
            current = await _media_snapshot(page, prompt)
            if resume_only and not prompt_confirmed:
                try:
                    await _reveal_more_messages(page)
                except Exception:
                    pass
                try:
                    body_text = await page.locator("body").inner_text(timeout=3000)
                except Exception:
                    body_text = ""
                prompt_confirmed = _muse_complete_prompt_visible(
                    body_text,
                    match_instruction,
                    prompt,
                )
                if not prompt_confirmed and _muse_prompt_clarification_visible(
                    body_text, match_instruction, instruction, prompt
                ):
                    raise MusePromptIncompleteError(
                        "Muse yêu cầu gửi lại đầy đủ prompt hoặc ảnh tham chiếu; "
                        "Gateway dừng tác vụ và không tự trả lời thay bạn."
                    )
            only_drafts = False
            if generation_ready and (not resume_only or prompt_confirmed) and not artifact_opened:
                cards = None
                card_label = selected_artifact_label
                if media_type == "video" and not card_label:
                    available = await _artifact_buttons(page, "video")
                    cards = [
                        card for card in available
                        if not _partial_video_card(await _artifact_button_label(card), duration)
                    ]
                    if not cards:
                        await _check_video_refusal(page, match_instruction, prompt)
                        # Keep checking errors and refreshing the thread without
                        # opening a short draft's download menu.
                        only_drafts = bool(available)
                    elif len(cards) == 1:
                        label = await _artifact_button_label(cards[0])
                        if _normalize_muse_text(label) not in artifact_signatures:
                            card_label = label
                try:
                    if media_type == "video" and (cards or card_label):
                        # Exclude a previous player already open in a split pane.
                        seen.update(
                            item["src"] for item in current.get("videos", [])
                            if str(item.get("src") or "").startswith("blob:")
                        )
                    opened_artifact_label = await _open_new_artifact(
                        page,
                        prompt,
                        media_type,
                        artifact_count,
                        matching_artifact_count,
                        artifact_signatures,
                        submitted_text=match_instruction,
                        allow_partial=resume_only,
                        available_buttons=cards,
                        selected_artifact_label=(
                            selected_artifact_label if resume_only else None
                        ),
                        allow_unique_unmatched_new_artifact=(
                            not resume_only
                            or _is_muse_specific_thread_url(str(page.url or ""))
                        ),
                        conversation_scoped=_is_muse_specific_thread_url(
                            str(page.url or "")
                        ),
                    )
                    if opened_artifact_label:
                        same_artifact = bool(
                            selected_artifact_label
                            and _normalize_muse_text(opened_artifact_label)
                            == _normalize_muse_text(selected_artifact_label)
                        )
                        selected_artifact_label = str(opened_artifact_label)[:500]
                        artifact_opened = True
                        artifact_opened_at = time.monotonic()
                        # Earlier chat-menu attempts may have run before Muse
                        # published the card. Reset attempt counters only for a
                        # newly selected card so Escape/reopen loops cannot hide
                        # stalled downloads from the reload/fail-fast guards.
                        if not same_artifact or first_artifact_opened_at == 0.0:
                            first_artifact_opened_at = artifact_opened_at
                            download_attempts = 0
                            total_artifact_download_attempts = 0
                            next_download_retry_at = 0.0
                        if on_artifact_selected:
                            try:
                                on_artifact_selected(selected_artifact_label)
                            except Exception:
                                pass
                        is_opened_space = bool(
                            media_type == "video"
                            and re.search(r"\bspace\s*$", selected_artifact_label, re.IGNORECASE)
                        )
                        if not is_opened_space:
                            if media_type == "video":
                                # Wait for metadata before opening a menu which
                                # would cover the player or replace the dialog.
                                try:
                                    await page.wait_for_function(
                                        """() => Array.from(document.querySelectorAll(
                                            '[aria-label="Video player"] video, ' +
                                            '[aria-label="Trình phát video"] video'
                                        )).some(v => v.currentSrc && v.videoWidth && v.videoHeight)""",
                                        timeout=5000,
                                    )
                                except Exception:
                                    # Older viewers have only a download menu.
                                    pass
                            max_viewer_wait_steps = 40 if media_type == "video" else 10
                            viewer_wait_ms = 500 if media_type == "video" else 250
                            triggered_lazy_play = False
                            for wait_idx in range(max_viewer_wait_steps):
                                viewer_snap = await _media_snapshot(page, prompt)
                                if _visible_viewer_sources(
                                    viewer_snap,
                                    seen,
                                    media_type,
                                    selected_artifact_label=selected_artifact_label,
                                ):
                                    break
                                if await _viewer_download_button(page, selected_artifact_label) is not None:
                                    break
                                if (
                                    media_type != "video"
                                    and await _viewer_more_options_button(page, selected_artifact_label) is not None
                                ):
                                    break
                                if media_type == "video" and not triggered_lazy_play and wait_idx == 12:
                                    triggered_lazy_play = True
                                    try:
                                        lazy_target = page.locator(
                                            '[role="dialog"] [aria-label*="video" i], '
                                            '[role="dialog"] [aria-label*="play" i], '
                                            '[role="dialog"] img'
                                        ).first
                                        if await lazy_target.count() and await lazy_target.is_visible():
                                            await lazy_target.click(timeout=2000)
                                    except Exception:
                                        pass
                                await page.wait_for_timeout(viewer_wait_ms)
                except MuseAmbiguousArtifactError:
                    raise
                except Exception as exc:
                    print(
                        f"[muse-batch] artifact viewer open failed task={task_id}: "
                        f"{str(exc)[:180]}",
                        flush=True,
                    )
            # Do not save a media URL merely because it appeared after submit:
            # Muse can mount older virtualized chat items at that point. First
            # open the newly-created artifact, then read the visible viewer.
            candidates = []
            is_space_artifact = bool(
                artifact_opened and media_type == "video"
                and re.search(r"\bspace\s*$", str(selected_artifact_label or ""), re.IGNORECASE)
            )
            if generation_ready and artifact_opened and not is_space_artifact:
                current = await _media_snapshot(page, prompt)
                candidates = _visible_viewer_sources(
                    current,
                    seen,
                    media_type,
                    selected_artifact_label=selected_artifact_label,
                )
                candidates = [
                    candidate for candidate in candidates
                    if str(candidate.get("src") or "") not in failed_media_sources
                ]
                if media_type == "video":
                    if not candidates and captured_video_urls:
                        for captured_url in reversed(captured_video_urls):
                            if (captured_url not in seen and captured_url not in failed_media_sources
                                    and _artifact_filename(selected_artifact_label or "")
                                    and _artifact_filenames_match(captured_url, selected_artifact_label)):
                                candidates = [{
                                    "src": captured_url,
                                    "kind": "video",
                                    "content_type": "video/mp4",
                                    "area": 0,
                                    "viewer_scoped": False,
                                }]
                                break
            # Do not save a low-resolution preview thumbnail (e.g. 498x280 / 498x885)
            # when the viewer exposes a Download / More options button that yields the
            # original full-resolution asset (e.g. 2048x1152 / 1152x2048).
            prefer_viewer_download = False
            if (
                candidates
                and media_type == "image"
                and artifact_opened
                and not is_space_artifact
                and _is_low_res_image_preview(candidates[0])
                and download_attempts < (5 if artifact_opened else 3)
            ):
                try:
                    has_dl = (
                        await _viewer_download_button(page, selected_artifact_label) is not None
                        or await _viewer_more_options_button(page, selected_artifact_label) is not None
                    )
                except Exception:
                    has_dl = False
                if has_dl:
                    prefer_viewer_download = True
                    print(
                        f"[muse-batch] skipping low-res preview candidate "
                        f"({candidates[0].get('width')}x{candidates[0].get('height')}) "
                        f"to prefer original Download task={task_id}",
                        flush=True,
                    )
            if candidates and not prefer_viewer_download:
                try:
                    result_url = await _save_candidate(
                        context,
                        page,
                        candidates[0],
                        task_id,
                        media_type,
                        download_dir,
                        requested_duration=duration,
                        requested_ratio=ratio,
                        selected_artifact_label=selected_artifact_label,
                    )
                    return await confirm_created_thread_url(result_url)
                except (
                    MuseArtifactMismatchError,
                    MuseDurationMismatchError,
                    MuseAspectRatioMismatchError,
                    MuseThreadUrlUnavailableError,
                ):
                    raise
                except Exception as exc:
                    # A revoked image blob can still be saved via the viewer menu.
                    failed_source = str(candidates[0].get("src") or "")
                    if failed_source:
                        failed_media_sources.add(failed_source)
                    print(
                        f"[muse-batch] direct {media_type} source failed task={task_id} "
                        f"artifact={str(selected_artifact_label or '')[:120]!r}; "
                        f"trying viewer download fallback: {str(exc)[:180]}",
                        flush=True,
                    )
            if generation_ready and prompt_confirmed and not artifact_opened and not selected_artifact_label:
                saved_url = conversation_url if resume_only else saved_conversation_url
                now = time.monotonic()
                if _should_refresh_empty_thread(
                    media_type, empty_thread_reads, now - loop_started_at, deadline - now,
                    current_url, saved_url, controls.get("stop"),
                ):
                    empty_thread_reads += 1
                    try:
                        await page.goto(saved_url, wait_until="commit", timeout=15000)
                        await page.wait_for_timeout(1800)
                    except Exception:
                        if page.is_closed() or _muse_page_route(page.url) != _muse_page_route(saved_url):
                            raise
                    next_download_retry_at = 0.0
                    continue
            if (
                media_type == "video" and generation_ready
                and selected_artifact_label
                and not refreshed_thread
                # Some cards never mount a player or any download controls.
                # The attempt counter stays at zero in that case.
                and (total_artifact_download_attempts >= 2 or not current.get("viewer_scoped"))
                and first_artifact_opened_at > 0
                and (time.monotonic() - first_artifact_opened_at) >= 45.0
                and (deadline - time.monotonic()) > 30
                and _is_muse_specific_thread_url(current_url)
            ):
                saved_url = conversation_url if resume_only else saved_conversation_url
                if (_is_muse_specific_thread_url(saved_url)
                        and _muse_page_route(current_url) == _muse_page_route(saved_url)):
                    refreshed_thread = True
                    print(
                        f"[muse-batch] reloading thread once after stalled video download task={task_id}",
                        flush=True,
                    )
                    if not current.get("viewer_scoped") and hasattr(page, "set_viewport_size"):
                        # A compact viewport opens the modal video player instead of
                        # the side panel that failed to mount on the first try.
                        try:
                            await page.set_viewport_size({"width": 1090, "height": 820})
                        except Exception:
                            pass  # The same-thread reload also works in a fixed viewport.
                    await page.goto(saved_url, wait_until="commit", timeout=15000)
                    await page.wait_for_timeout(2500)
                    artifact_opened = False
                    artifact_opened_at = 0.0
                    download_attempts = 0
                    next_download_retry_at = 0.0
                    continue
            if (
                media_type == "video"
                and generation_ready
                and refreshed_thread
                and selected_artifact_label
                and first_artifact_opened_at > 0
                and (time.monotonic() - first_artifact_opened_at) >= 120.0
                and download_attempts >= 2
            ):
                raise MuseVideoArtifactStalledError()
            max_download_attempts = 5 if artifact_opened else 3
            if generation_ready and download_attempts < max_download_attempts and time.monotonic() >= next_download_retry_at:
                download_button = None
                viewer_more_options_button = None
                prompt_more_options_buttons = []
                if artifact_opened and not is_space_artifact:
                    download_button = await _viewer_download_button(page, selected_artifact_label)
                    if download_button is None or media_type == "video":
                        viewer_more_options_button = await _viewer_more_options_button(
                            page, selected_artifact_label
                        )
                should_scan_prompt_menus = (
                    media_type == "video"
                    and not only_drafts
                    and not is_space_artifact
                    and not (artifact_opened and (time.monotonic() - artifact_opened_at) < 25.0)
                    and (
                        artifact_opened
                        or bool(selected_artifact_label)
                        or generation_finished
                        or (resume_only and (time.monotonic() - loop_started_at) >= 30)
                    )
                )
                named_card_menu = None
                if (should_scan_prompt_menus and not tried_card_menu and selected_artifact_label
                        and download_button is None and viewer_more_options_button is None
                        and not current.get("viewer_scoped")):
                    try:
                        named_card_menu = await _named_video_card_menu(page, selected_artifact_label)
                    except Exception:
                        # A rerender may replace the card while resolving its menu.
                        named_card_menu = None
                if named_card_menu is not None:
                    tried_card_menu = True
                    prompt_more_options_buttons = [named_card_menu]
                elif should_scan_prompt_menus:
                    prompt_more_options_buttons = await _prompt_artifact_more_options_buttons(
                        page,
                        match_instruction,
                        prompt,
                        selected_artifact_label,
                    )
                embedded_download_link = (
                    await _artifact_video_download_link(page)
                    if media_type == "video" and artifact_opened else None
                )
                should_attempt_download = (
                    embedded_download_link is not None or download_button is not None
                    or viewer_more_options_button is not None or bool(prompt_more_options_buttons)
                )
                if should_attempt_download:
                    download_attempts += 1
                    total_artifact_download_attempts += 1
                    try:
                        result_url = await _save_viewer_download(
                            page,
                            task_id,
                            media_type,
                            download_dir,
                            requested_duration=duration,
                            requested_ratio=ratio,
                            selected_artifact_label=selected_artifact_label,
                            more_options_buttons=(
                                ([viewer_more_options_button] if viewer_more_options_button else [])
                                + prompt_more_options_buttons
                            ),
                            submitted_text=match_instruction,
                            content_prompt=prompt,
                            viewer_more_options_count=(1 if viewer_more_options_button is not None else 0),
                            card_only=named_card_menu is not None,
                        )
                        return await confirm_created_thread_url(result_url)
                    except MuseGenerationError as exc:
                        if isinstance(exc, MuseThreadUrlUnavailableError):
                            raise
                        print(
                            f"[muse-batch] viewer download failed task={task_id} "
                            f"artifact={str(selected_artifact_label or '')[:120]!r} "
                            f"attempt={download_attempts}: {str(exc)[:180]}",
                            flush=True,
                        )
                        if isinstance(
                            exc,
                            (MuseArtifactMismatchError, MuseDurationMismatchError, MuseAspectRatioMismatchError),
                        ):
                            # A different filename or invalid media is a
                            # conclusive result for this opened artifact. Do
                            # not keep polling or switch to another profile.
                            raise
                        err_text = str(exc).casefold()
                        if (
                            not artifact_opened
                            and "không có nút download" in err_text
                            and "timeout" not in err_text
                        ):
                            download_attempts = max(0, download_attempts - 1)
                            next_download_retry_at = time.monotonic() + 30.0
                        else:
                            next_download_retry_at = time.monotonic() + 20.0
                            if artifact_opened:
                                try:
                                    after_fail_snap = await _media_snapshot(page, prompt)
                                    if after_fail_snap.get("viewer_scoped") is not True:
                                        artifact_opened = False
                                        artifact_opened_at = 0.0
                                except Exception:
                                    pass
            try:
                text = (await page.locator("body").inner_text(timeout=3000)).lower()
            except Exception:
                text = ""
            _check_muse_disconnected_screen(text)
            chat_text = text
            try:
                scoped_chat = await page.evaluate("""() => (
                    document.querySelector('[aria-label="Chat messages"]') ||
                    document.querySelector('[aria-label="Chat thread"]')
                )?.innerText || ''""")
                if isinstance(scoped_chat, str) and scoped_chat.strip():
                    chat_text = scoped_chat.lower()
            except Exception:
                pass
            chat_tail = chat_text[-3000:]
            current_response = _latest_turn_response(chat_text, match_instruction, fallback_prompt=prompt)
            if _muse_prompt_clarification_visible(chat_text, match_instruction, instruction, prompt):
                raise MusePromptIncompleteError(
                    "Muse yêu cầu gửi lại đầy đủ prompt hoặc ảnh tham chiếu; "
                    "Gateway dừng tác vụ và không tự trả lời thay bạn."
                )
            if _muse_profile_region_restricted(current_response) or _muse_profile_region_restricted(chat_tail):
                raise MuseUnsupportedMediaError(
                    "Muse báo tính năng tạo media không khả dụng cho profile này do giới hạn "
                    "quốc gia/khu vực. Gateway sẽ tắt điều phối Muse ở profile này và thử profile khác.",
                    profile_restricted=True,
                )
            if _muse_credit_exhausted(current_response):
                raise MuseCreditExhaustedError(current_response)
            if media_type == "video" and not artifact_opened and not selected_artifact_label:
                _check_muse_video_limit(current_response or chat_tail, _normalize_muse_text(match_instruction))
            if media_type == "video" and (
                _muse_upstream_video_failure(current_response) or _muse_upstream_video_failure(chat_tail)
            ):
                raise MuseUpstreamGenerationError(current_response or chat_tail)
            if media_type == "video" and (
                _muse_reference_image_refusal(current_response) or _muse_reference_image_refusal(chat_tail)
            ):
                raise MuseReferenceImageRefusalError(current_response or chat_tail)
            if media_type == "image" and not artifact_opened and not selected_artifact_label and _image_blocked_without_output(
                current_response, match_instruction
            ):
                raise MuseImageSafetyBlockError(response_excerpt=current_response)
            if media_type == "image" and (
                _muse_video_refusal_kind(current_response) or _muse_video_refusal_kind(chat_tail)
            ) == "request_refused":
                raise MusePromptRefusalError(current_response or chat_tail)
            if media_type == "image" and any(phrase in (current_response or chat_tail) for phrase in (
                "can't generate image", "cannot generate image", "can't create image",
                "cannot create image", "image generation isn't available",
                "image generation is not available",
            )):
                raise MuseUnsupportedMediaError(
                    "Muse không bật tạo ảnh cho phiên/tài khoản này; các prompt ảnh còn lại chưa được gửi."
                )
            norm_instruction = _normalize_muse_text(match_instruction)
            failure_surface = current_response or ""
            if (
                failure_surface
                and not artifact_opened
                and not selected_artifact_label
                and not candidates
                and any(
                    phrase in failure_surface and phrase not in norm_instruction
                    for phrase in (
                        "couldn't create", "could not create", "something went wrong", "try again later",
                        "failed to generate", "unable to generate",
                    )
                )
            ):
                print(
                    f"[muse-batch] generic media failure task={task_id} media_type={media_type} "
                    f"excerpt={failure_surface[:240]!r}",
                    flush=True,
                )
                raise MuseGenerationError("Muse chưa tạo được media; hãy kiểm tra phản hồi trên profile rồi thử lại.")
            elapsed = max(0, int(timeout_sec - max(0, deadline - time.monotonic())))
            if time.monotonic() - last_progress_log >= 30:
                button_count = await _generated_artifact_count(page, media_type)
                dom_stats = await page.evaluate(
                    """(prompt) => {
                      const normalize = value => String(value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                      const controls = Array.from(document.querySelectorAll('button, [role="button"]'));
                      const labels = controls.map(el => normalize([
                        el.getAttribute('aria-label'), el.getAttribute('title'), el.innerText
                      ].join(' ')));
                      return {
                        host: location.host,
                        prompt_visible: normalize(document.body?.innerText).includes(normalize(prompt)),
                        generated_controls: labels.filter(label => /open (?:generated|animated) (image|video)/.test(label)).length,
                        prompt_artifacts: labels.filter(label => /open (?:generated|animated) (image|video)/.test(label) && label.includes(normalize(prompt))).length,
                        download_controls: labels.filter(label => label === 'download').length,
                        iframe_count: document.querySelectorAll('iframe').length
                      };
                    }""",
                    prompt,
                )
                print(
                    f"[muse-batch] waiting task={task_id} elapsed={elapsed}s "
                    f"artifact_buttons={button_count} candidates={len(candidates)} "
                    f"viewer_open={artifact_opened} download_attempts={download_attempts} "
                    f"dom={dom_stats}",
                    flush=True,
                )
                last_progress_log = time.monotonic()
        if resume_only and not prompt_confirmed:
            raise MusePromptNotVisibleError(MUSE_PROMPT_RECOVERY_PENDING_MESSAGE)
        # Opening a Space changes the route to /library/artifacts/<name>.
        # Resume-only work still owns its saved thread even on that route.
        current_url = str((conversation_url if resume_only else page.url) or "")
        if _is_muse_specific_thread_url(current_url):
            persisted = on_conversation_url(current_url) if on_conversation_url else True
            if persisted is not False:
                if media_type == "image":
                    raise MuseImageRenderTimeoutError(timeout_sec)
                raise MuseRenderPendingError(MUSE_RENDER_PENDING_MESSAGE)
        if media_type == "image":
            raise MuseImageRenderTimeoutError(timeout_sec)
        raise MuseUntrackedRenderPendingError(media_type, timeout_sec)
    finally:
        if video_response_listener:
            try:
                page.remove_listener("response", video_response_listener)
            except Exception:
                pass
        if thread_url_listener:
            try:
                page.remove_listener("framenavigated", thread_url_listener)
            except Exception:
                pass
        try:
            await page.close()
        except Exception:
            pass


async def reset_muse_agent_data(page, *, task_id: str = "") -> bool:
    """Open Muse Settings -> Data controls -> Reset Muse and confirm by agent name."""

    async def _click_with_fallback(locator) -> None:
        try:
            await locator.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass
        try:
            await locator.click(timeout=8000)
        except Exception:
            await locator.click(timeout=5000, force=True)

    try:
        settings_trigger = page.locator("button[aria-label='Settings']").first
        if not (await settings_trigger.count() and await settings_trigger.is_visible()):
            await page.goto("https://muse.ai/", wait_until="domcontentloaded", timeout=60000)
        wait_deadline = time.monotonic() + 15.0
        while time.monotonic() < wait_deadline:
            if await settings_trigger.count() and await settings_trigger.is_visible():
                break
            email_inp = page.locator("input[type='email'], input[inputmode='email']").first
            if await email_inp.count() and await email_inp.is_visible():
                return False
            await page.wait_for_timeout(500)
        if not (await settings_trigger.count() and await settings_trigger.is_visible()):
            return False

        await _click_with_fallback(settings_trigger)
        await page.wait_for_timeout(800)
        settings_item = page.locator(
            "[role='menuitem']", has_text=re.compile(r"Settings|Cài đặt", re.I)
        ).first
        item_deadline = time.monotonic() + 5.0
        while time.monotonic() < item_deadline:
            if await settings_item.count() and await settings_item.is_visible():
                break
            await page.wait_for_timeout(300)
        if not (await settings_item.count() and await settings_item.is_visible()):
            return False
        await _click_with_fallback(settings_item)

        dialog = page.locator("[role='dialog']").last
        dialog_deadline = time.monotonic() + 6.0
        while time.monotonic() < dialog_deadline:
            if await dialog.count() and await dialog.is_visible():
                break
            await page.wait_for_timeout(300)
        if not (await dialog.count() and await dialog.is_visible()):
            return False

        data_controls = dialog.get_by_role(
            "button", name=re.compile(r"Data controls|Kiểm soát dữ liệu", re.I)
        ).first
        if not (await data_controls.count() and await data_controls.is_visible()):
            data_controls = dialog.get_by_text(
                re.compile(r"Data controls|Kiểm soát dữ liệu", re.I)
            ).first
        if not (await data_controls.count() and await data_controls.is_visible()):
            return False
        await _click_with_fallback(data_controls)
        await page.wait_for_timeout(1000)

        reset_btn = dialog.get_by_role(
            "button", name=re.compile(r"Reset Muse|Đặt lại Muse", re.I)
        ).first
        if not (await reset_btn.count() and await reset_btn.is_visible()):
            return False
        await _click_with_fallback(reset_btn)
        await page.wait_for_timeout(1000)

        confirm_dialog = page.locator("[role='dialog']").last
        name_input = confirm_dialog.locator("input[aria-label*='Confirm' i], input").first
        if not (await name_input.count() and await name_input.is_visible()):
            return False
        confirm_btn = confirm_dialog.locator(
            "button[data-pel-click='settings_data_privacy_reset_confirm_click']"
        ).first
        if not await confirm_btn.count():
            confirm_btn = confirm_dialog.get_by_role(
                "button", name=re.compile(r"^(Reset|Đặt lại)$", re.I)
            ).last

        candidates: list[str] = []
        placeholder = str(await name_input.get_attribute("placeholder") or "").strip()
        if placeholder and "enter" not in placeholder.lower() and "name" not in placeholder.lower():
            candidates.append(placeholder)
        candidates.extend(["Muse", "Marlowe", "Pax"])

        matched_agent = None
        for candidate in dict.fromkeys(candidates):
            await name_input.fill(candidate)
            await page.wait_for_timeout(250)
            if await confirm_btn.is_enabled():
                matched_agent = candidate
                break
        if not matched_agent:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            return False

        await _click_with_fallback(confirm_btn)
        await page.wait_for_timeout(5000)
        print(
            f"[muse-batch] reset Muse data succeeded task={task_id or 'manual'} agent={matched_agent}",
            flush=True,
        )
        return True
    except Exception as exc:
        print(
            f"[muse-batch] reset Muse data failed task={task_id or 'manual'}: {str(exc)[:180]}",
            flush=True,
        )
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        return False

