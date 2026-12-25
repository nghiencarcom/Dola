"""Remail.best pickup-URL OTP resolver and Muse.ai login runner."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote, urlparse, urlunparse
from urllib.request import Request, urlopen

from patchright.async_api import async_playwright

from browser import launch_account_context
from browser_pool import BrowserPool
import config
from muse_batch import _visible_composer


REMAIL_CAPTCHA_RE = re.compile(
    r"captcha|verify you are human|are you a robot|i['\u2019]m not a robot|turnstile|recaptcha|hcaptcha|security check",
    re.IGNORECASE,
)


def generated_profile_name(email: str) -> str:
    normalized = str(email or "").strip().lower()
    local = normalized.split("@", 1)[0]
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", local).strip("-_") or "account"
    suffix = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    max_base_length = 32 - len(suffix) - 1
    return base[:max_base_length] + "-" + suffix


def remail_pickup_api_url(pickup_url: str) -> str:
    """Validate an https remail pickup URL and rewrite /pickup -> /v1/pickup."""
    raw = str(pickup_url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"Invalid pickup URL (must be https): {raw[:120]}")
    path = parsed.path or ""
    if path.rstrip("/") == "/v1/pickup":
        api_path = "/v1/pickup"
    elif path.rstrip("/") == "/pickup":
        api_path = "/v1/pickup"
    else:
        raise ValueError(f"Unsupported pickup URL path: {path!r}")
    return urlunparse((parsed.scheme, parsed.netloc, api_path, "", parsed.query, ""))


def _is_tempmail_plus(pickup_url: str) -> bool:
    raw = str(pickup_url or "").strip().lower()
    if raw.startswith("tempmail:"):
        return True
    try:
        return urlparse(raw).netloc.endswith("tempmail.plus")
    except Exception:
        return False


def fetch_tempmail_items(
    email: str,
    *,
    fetch_bodies_for_new: set | None = None,
    timeout_sec: float = 15.0,
) -> list[dict]:
    """Fetch mailbox items from tempmail.plus public API."""
    addr = str(email or "").strip()
    if not addr:
        raise ValueError("Missing email for tempmail.plus lookup")
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    list_url = f"https://tempmail.plus/api/mails?email={quote(addr)}&limit=20&epin="
    req = Request(list_url, headers=headers)
    with urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw_list = data.get("mail_list") if isinstance(data, dict) else None
    if not isinstance(raw_list, list):
        return []
    normalized: list[dict] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        mail_id = item.get("mail_id")
        sender = f"{item.get('from_name') or ''} {item.get('from_mail') or ''}".strip()
        subject = str(item.get("subject") or "")
        received_at = str(item.get("time") or "")
        body_preview = ""
        if fetch_bodies_for_new is not None and mail_id not in fetch_bodies_for_new:
            try:
                detail_url = f"https://tempmail.plus/api/mails/{mail_id}?email={quote(addr)}&epin="
                dreq = Request(detail_url, headers=headers)
                with urlopen(dreq, timeout=timeout_sec) as dresp:
                    detail = json.loads(dresp.read().decode("utf-8"))
                if isinstance(detail, dict):
                    body_preview = f"{detail.get('text') or ''} {detail.get('html') or ''}"[:4000]
            except Exception:
                pass
        normalized.append({
            "id": mail_id,
            "sender": sender,
            "subject": subject,
            "bodyPreview": body_preview,
            "receivedAt": received_at,
        })
    return normalized


def fetch_remail_items(
    pickup_url: str,
    timeout_sec: float = 15.0,
    *,
    email: str = "",
    baseline_ids: set | None = None,
) -> list[dict]:
    """Fetch mailbox items from a remail.best /v1/pickup or tempmail.plus endpoint."""
    if _is_tempmail_plus(pickup_url):
        return fetch_tempmail_items(
            email,
            fetch_bodies_for_new=baseline_ids,
            timeout_sec=timeout_sec,
        )
    api_url = remail_pickup_api_url(pickup_url)
    req = Request(api_url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def extract_code_from_item(item: dict) -> str | None:
    """Extract a 6-digit verification code from a remail item."""
    direct = str(item.get("verificationCode") or "").strip()
    if re.fullmatch(r"\d{6}", direct):
        return direct
    text = f"{item.get('subject') or ''} {item.get('bodyPreview') or ''}"
    match = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return match.group(1) if match else None


async def _click_resend_code(page) -> bool:
    """Click a visible 'Resend code' button/link if available."""
    try:
        clicked = await _click_button_matching(page, r"resend\s*(code)?")
        if clicked:
            return True
    except Exception:
        pass
    try:
        target = page.get_by_text(re.compile(r"^\s*resend\s+code\s*$", re.IGNORECASE)).first
        if await target.count() > 0 and await target.is_visible():
            await target.click(timeout=5000)
            return True
    except Exception:
        pass
    return False


async def poll_remail_verification_code(
    pickup_url: str,
    baseline_ids: set,
    *,
    timeout_sec: float = 90.0,
    interval_sec: float = 3.0,
) -> str | None:
    """Poll remail.best until a fresh Meta/Muse 6-digit verification code arrives."""
    return await poll_remail_verification_code_with_resend(
        None,
        "remail",
        pickup_url,
        baseline_ids,
        timeout_sec=timeout_sec,
        resend_after_sec=timeout_sec + 1.0,
        interval_sec=interval_sec,
    )


async def poll_remail_verification_code_with_resend(
    page,
    name: str,
    pickup_url: str,
    baseline_ids: set,
    *,
    email: str = "",
    timeout_sec: float = 150.0,
    resend_after_sec: float = 60.0,
    interval_sec: float = 3.0,
) -> str | None:
    """Poll remail.best/tempmail.plus and optionally click 'Resend code' once if delayed."""
    start = time.monotonic()
    deadline = start + max(5.0, float(timeout_sec))
    resent = False
    while time.monotonic() < deadline:
        try:
            items = await asyncio.to_thread(
                fetch_remail_items,
                pickup_url,
                email=email,
                baseline_ids=baseline_ids,
            )
        except Exception as exc:
            print(f"[muse-remail] {name}: pickup fetch error: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
            await asyncio.sleep(interval_sec)
            continue

        new_items = [item for item in items if item.get("id") not in baseline_ids]
        new_items.sort(
            key=lambda item: (
                str(item.get("receivedAt") or ""),
                int(item.get("id") or 0) if str(item.get("id") or "").isdigit() else 0,
            ),
            reverse=True,
        )
        for item in new_items:
            blob = f"{item.get('sender') or ''} {item.get('subject') or ''} {item.get('bodyPreview') or ''}".lower()
            if "meta" in blob or "muse" in blob:
                code = extract_code_from_item(item)
                if code:
                    return code
        for item in new_items:
            code = extract_code_from_item(item)
            if code:
                return code

        if not resent and page is not None and (time.monotonic() - start) >= resend_after_sec:
            resent = True
            if await _click_resend_code(page):
                print(f"[muse-remail] {name}: no OTP after {int(resend_after_sec)}s, clicked 'Resend code'", flush=True)
            else:
                print(f"[muse-remail] {name}: no OTP after {int(resend_after_sec)}s (no Resend button found)", flush=True)

        await asyncio.sleep(interval_sec)
    return None


async def _find_code_inputs(page):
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
            if metadata.get("type") in {"email", "password", "search", "hidden", "submit", "checkbox", "radio"}:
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


async def _find_password_input(page):
    inputs = page.locator("input[type='password']")
    for index in range(await inputs.count()):
        item = inputs.nth(index)
        try:
            if await item.is_visible() and await item.is_enabled():
                return item
        except Exception:
            continue
    return None


async def _find_email_input(page):
    inputs = page.locator("input[type='email'], input[inputmode='email'], input")
    for index in range(await inputs.count()):
        item = inputs.nth(index)
        try:
            if not await item.is_visible() or not await item.is_enabled():
                continue
            metadata = await item.evaluate(
                """el => ({
                  type: (el.getAttribute('type') || '').toLowerCase(),
                  mode: (el.getAttribute('inputmode') || '').toLowerCase(),
                  autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
                  name: el.getAttribute('name') || '',
                  label: el.getAttribute('aria-label') || '',
                  placeholder: el.getAttribute('placeholder') || '',
                  labelledby: (el.getAttribute('aria-labelledby') || '').split(/\\s+/)
                    .map(id => document.getElementById(id)?.innerText || '').join(' '),
                  labels: Array.from(el.labels || []).map(item => item.innerText || '').join(' ')
                })"""
            )
            if metadata.get("type") in {"password", "search", "hidden", "submit", "checkbox", "radio"}:
                continue
            searchable = " ".join(str(value or "") for value in metadata.values()).lower()
            if (
                metadata.get("type") == "email"
                or metadata.get("mode") == "email"
                or metadata.get("autocomplete") == "email"
                or re.search(r"email|mobile number|phone number", searchable)
            ):
                return item
        except Exception:
            continue
    return None


async def _is_captcha_present(page) -> bool:
    try:
        body_text = await page.locator("body").inner_text(timeout=3000)
        if REMAIL_CAPTCHA_RE.search(body_text or ""):
            return True
    except Exception:
        pass
    try:
        frames = page.frames
        for frame in frames:
            furl = str(frame.url or "").lower()
            if any(k in furl for k in ("turnstile", "recaptcha", "hcaptcha", "arkoselabs", "funcaptcha")):
                return True
    except Exception:
        pass
    return False


async def _is_authenticated(page) -> bool:
    if await _find_code_inputs(page):
        return False
    if await _find_email_input(page) is not None:
        return False
    return await _visible_composer(page) is not None


async def _click_button_matching(page, pattern: str) -> str | None:
    buttons = page.get_by_role("button")
    for index in range(await buttons.count()):
        button = buttons.nth(index)
        try:
            if not await button.is_visible() or not await button.is_enabled():
                continue
            label = " ".join([
                str(await button.get_attribute("aria-label") or ""),
                str(await button.get_attribute("title") or ""),
                str(await button.inner_text() or ""),
            ]).strip()
            if re.search(pattern, label, re.IGNORECASE):
                await button.click(timeout=10000)
                return label
        except Exception:
            continue
    return None


async def _click_form_submit(page, input_locator, pattern: str, timeout_sec: float = 5.0) -> str | None:
    """Wait for and click the submit button inside the same <form> as input_locator."""
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while time.monotonic() < deadline:
        try:
            form = input_locator.locator("xpath=ancestor::form[1]")
            if await form.count() > 0:
                submit_btn = form.locator("button[type='submit'], input[type='submit']").first
                if await submit_btn.count() > 0 and await submit_btn.is_visible() and await submit_btn.is_enabled():
                    label = str((await submit_btn.inner_text()) or (await submit_btn.get_attribute("value")) or "submit").strip()
                    await submit_btn.click(timeout=10000)
                    return label
                btn = await _click_button_matching(form, pattern)
                if btn:
                    return btn
        except Exception:
            pass
        await page.wait_for_timeout(250)
    return await _click_button_matching(page, pattern)


async def _submit_code(page, code: str) -> bool:
    fields = await _find_code_inputs(page)
    if not fields:
        return False
    if len(fields) >= len(code) and all(max_length == 1 for _, max_length in fields[:len(code)]):
        for (field, _), digit in zip(fields, code):
            await field.fill(digit)
    else:
        await fields[0][0].fill(code)
    await page.wait_for_timeout(400)
    clicked = await _click_form_submit(page, fields[0][0], r"verify|continue|next|confirm|submit")
    if not clicked:
        try:
            await fields[0][0].press("Enter", timeout=3000)
        except Exception:
            pass
    return True


async def _wait_after_submit(page, timeout_sec: int = 30) -> tuple[bool, str]:
    deadline = time.monotonic() + max(5, timeout_sec)
    clicked_onboarding = 0
    while time.monotonic() < deadline:
        if await _is_captcha_present(page):
            return False, "blocked_captcha"
        if await _is_authenticated(page):
            return True, "authenticated"
        # Handle simple post-OTP welcome/onboarding buttons (non-CAPTCHA)
        if clicked_onboarding < 3:
            btn = await _click_button_matching(
                page,
                r"^(continue|agree|accept|get started|next|done|ok|got it|allow|skip)$",
            )
            if btn:
                clicked_onboarding += 1
                print(f"[muse-remail] clicked onboarding button: {btn!r}", flush=True)
                await page.wait_for_timeout(1500)
                continue
        await page.wait_for_timeout(1000)
    return False, "not_authenticated"


async def _page_diag(page) -> str:
    try:
        text = await page.locator("body").inner_text(timeout=3000)
        snippet = re.sub(r"\s+", " ", text or "").strip()[:600]
        return f"url={page.url} text={snippet!r}"
    except Exception as exc:
        return f"url={page.url} diag_err={exc}"


def _pick_least_used_muse_proxy_id(pool: BrowserPool) -> str | None:
    """Return the enabled proxy id assigned to the fewest muse_enabled accounts."""
    enabled_proxies = [p for p in pool.proxy_manager.list_public() if p.get("enabled")]
    if not enabled_proxies:
        return None
    counts = {p["id"]: 0 for p in enabled_proxies}
    for acc in pool.list_accounts():
        if not acc.get("muse_enabled"):
            continue
        pid = pool.proxy_manager.account_public(acc["name"]).get("proxy_id")
        if pid in counts:
            counts[pid] += 1
    return min(enabled_proxies, key=lambda p: counts[p["id"]])["id"]


async def login_muse_profile_with_pickup(
    pool: BrowserPool,
    name: str,
    email: str,
    pickup_url: str,
    *,
    password: str = "",
    headless: bool = False,
) -> dict:
    """Ensure profile & proxy exist, sign in to muse.ai using remail.best OTP."""
    result = {"name": name, "email": email, "ok": False, "status": "unknown", "detail": ""}
    if not pool.has_account(name):
        pool.create_manual_profile(name, email, dola_enabled=False, muse_enabled=True, flow_enabled=False)
    else:
        pool.set_email(name, email)
        pool.set_muse_enabled(name, True)

    proxy_pub = pool.proxy_manager.account_public(name)
    if not proxy_pub.get("proxy_id"):
        proxy_id = _pick_least_used_muse_proxy_id(pool)
        if proxy_id:
            pool.set_proxy(name, proxy_id)
            proxy_pub = pool.proxy_manager.account_public(name)
    proxy = await asyncio.to_thread(pool.proxy_for_account, name)

    try:
        baseline_items = await asyncio.to_thread(fetch_remail_items, pickup_url, email=email)
    except Exception as exc:
        result.update(status="remail_error", detail=f"Không đọc được mailbox API: {type(exc).__name__}: {str(exc)[:180]}")
        return result
    baseline_ids = {item.get("id") for item in baseline_items}

    manager = None
    context = None
    try:
        manager = await async_playwright().start()
        context = await launch_account_context(
            manager,
            name,
            headless=headless,
            use_extension=False,
            proxy=proxy,
            hide_window=True,
            minimize_window=True,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://muse.ai/", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(2000)

        if await _is_captcha_present(page):
            result.update(status="blocked_captcha", detail=await _page_diag(page))
            return result

        if await _is_authenticated(page):
            pool.set_muse_login_status(name, True)
            result.update(ok=True, status="already_authenticated", detail=f"proxy={proxy_pub.get('proxy_name')}")
            return result

        email_input = await _find_email_input(page)
        if email_input is None:
            clicked = await _click_button_matching(
                page, r"use another account|log in|sign in|continue with email|use email|get started"
            )
            if clicked:
                print(f"[muse-remail] {name}: clicked entry button {clicked!r}", flush=True)
                await page.wait_for_timeout(1500)
            email_input = await _find_email_input(page)

        if email_input is None:
            result.update(status="no_email_input", detail=await _page_diag(page))
            return result

        await email_input.fill(email)
        await page.wait_for_timeout(300)
        try:
            current_val = (await email_input.input_value(timeout=2000)).strip()
        except Exception:
            current_val = ""
        if current_val.lower() != email.lower():
            await email_input.click(timeout=3000)
            await email_input.fill("")
            await email_input.type(email, delay=20)
            await page.wait_for_timeout(300)
        clicked_submit = await _click_form_submit(page, email_input, r"continue|next|send code|submit")
        if not clicked_submit:
            try:
                await email_input.press("Enter", timeout=3000)
                clicked_submit = "Enter"
            except Exception:
                pass
        print(f"[muse-remail] {name}: submitted email={email} (btn={clicked_submit!r})", flush=True)

        # Wait for password, OTP input, auth, or captcha; retry submit if form stays visible.
        state = "unknown"
        submit_start = time.monotonic()
        deadline = submit_start + 35
        submit_retries = 0
        next_retry_at = submit_start + 8
        password_submitted = False
        while time.monotonic() < deadline:
            if await _is_captcha_present(page):
                state = "blocked_captcha"
                break
            if await _find_code_inputs(page):
                state = "code"
                break
            if await _is_authenticated(page):
                state = "authenticated"
                break
            if password and not password_submitted:
                pwd_input = await _find_password_input(page)
                if pwd_input is not None:
                    await pwd_input.fill(password)
                    await page.wait_for_timeout(300)
                    clicked_pwd = await _click_form_submit(
                        page, pwd_input, r"log in|sign in|continue|next|submit"
                    )
                    if not clicked_pwd:
                        try:
                            await pwd_input.press("Enter", timeout=3000)
                        except Exception:
                            pass
                    password_submitted = True
                    deadline = time.monotonic() + 35
                    print(f"[muse-remail] {name}: submitted password", flush=True)
                    await page.wait_for_timeout(1000)
                    continue
            if not password_submitted and submit_retries < 2 and time.monotonic() >= next_retry_at:
                retry_input = await _find_email_input(page)
                if retry_input is not None:
                    try:
                        cur = (await retry_input.input_value(timeout=2000)).strip()
                    except Exception:
                        cur = ""
                    if cur.lower() != email.lower():
                        await retry_input.click(timeout=3000)
                        await retry_input.fill("")
                        await retry_input.type(email, delay=20)
                        await page.wait_for_timeout(300)
                    retry_btn = await _click_form_submit(page, retry_input, r"continue|next|send code|submit")
                    submit_retries += 1
                    next_retry_at = time.monotonic() + 10
                    print(f"[muse-remail] {name}: retry #{submit_retries} submit email (btn={retry_btn!r})", flush=True)
            await page.wait_for_timeout(800)

        if state == "blocked_captcha":
            result.update(status="blocked_captcha", detail=await _page_diag(page))
            return result
        if state == "authenticated":
            pool.set_muse_login_status(name, True)
            result.update(ok=True, status="authenticated", detail=f"proxy={proxy_pub.get('proxy_name')}")
            return result
        if state != "code":
            result.update(status="awaiting_code_timeout", detail=await _page_diag(page))
            return result

        print(f"[muse-remail] {name}: OTP screen detected, polling mailbox (150s)...", flush=True)
        code = await poll_remail_verification_code_with_resend(
            page, name, pickup_url, baseline_ids, email=email, timeout_sec=150, resend_after_sec=60, interval_sec=3
        )
        if not code:
            result.update(status="otp_timeout", detail="Không nhận được mã OTP mới từ mailbox trong 150s")
            return result

        print(f"[muse-remail] {name}: got OTP code ({len(code)} digits), submitting...", flush=True)
        submitted = await _submit_code(page, code)
        if not submitted:
            result.update(status="otp_submit_failed", detail=await _page_diag(page))
            return result

        ok, after_status = await _wait_after_submit(page, timeout_sec=30)
        if ok:
            pool.set_muse_login_status(name, True)
            result.update(ok=True, status="authenticated", detail=f"proxy={proxy_pub.get('proxy_name')}")
        else:
            result.update(status=after_status, detail=await _page_diag(page))
        return result
    except Exception as exc:
        result.update(status="error", detail=f"{type(exc).__name__}: {str(exc)[:240]}")
        return result
    finally:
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


def parse_cookie_header(cookie_str: str) -> list[dict]:
    """Parse a Cookie header string into Playwright cookie dicts for muse.ai."""
    cookies: list[dict] = []
    for chunk in str(cookie_str or "").split(";"):
        pair = chunk.strip()
        if not pair or "=" not in pair:
            continue
        cname, cvalue = pair.split("=", 1)
        cname = cname.strip()
        cvalue = cvalue.strip()
        if not cname:
            continue
        if cname.startswith("__Host-"):
            cookies.append({
                "name": cname,
                "value": cvalue,
                "url": "https://muse.ai/",
                "secure": True,
            })
        else:
            cookies.append({
                "name": cname,
                "value": cvalue,
                "domain": ".muse.ai",
                "path": "/",
                "secure": True,
            })
    return cookies


async def login_muse_profile_with_cookies(
    pool: BrowserPool,
    name: str,
    email: str,
    cookie_header: str,
    *,
    headless: bool = False,
) -> dict:
    """Ensure profile & proxy exist, inject muse.ai session cookies, and verify login."""
    result = {"name": name, "email": email, "ok": False, "status": "unknown", "detail": ""}
    if not pool.has_account(name):
        pool.create_manual_profile(name, email, dola_enabled=False, muse_enabled=True, flow_enabled=False)
    else:
        pool.set_email(name, email)
        pool.set_muse_enabled(name, True)

    proxy_pub = pool.proxy_manager.account_public(name)
    if not proxy_pub.get("proxy_id"):
        proxy_id = _pick_least_used_muse_proxy_id(pool)
        if proxy_id:
            pool.set_proxy(name, proxy_id)
            proxy_pub = pool.proxy_manager.account_public(name)
    proxy = await asyncio.to_thread(pool.proxy_for_account, name)

    cookies = parse_cookie_header(cookie_header)
    if not cookies:
        result.update(status="no_cookies", detail="Không phân tích được cookie nào cho muse.ai")
        return result

    manager = None
    context = None
    try:
        manager = await async_playwright().start()
        context = await launch_account_context(
            manager,
            name,
            headless=headless,
            use_extension=False,
            proxy=proxy,
            hide_window=True,
            minimize_window=True,
        )
        await context.add_cookies(cookies)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://muse.ai/", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(2000)
        ok, status = await _wait_after_submit(page, timeout_sec=25)
        if ok:
            pool.set_muse_login_status(name, True)
            result.update(ok=True, status="authenticated_cookie", detail=f"proxy={proxy_pub.get('proxy_name')}")
        else:
            result.update(status=status, detail=await _page_diag(page))
        return result
    except Exception as exc:
        result.update(status="error", detail=f"{type(exc).__name__}: {str(exc)[:240]}")
        return result
    finally:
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


def parse_accounts_file(path: Path) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "----" in line:
            email, pickup_url = line.split("----", 1)
            email = email.strip()
            pickup_url = pickup_url.strip()
            if email and pickup_url:
                rows.append((email, pickup_url, ""))
        elif "|" in line:
            parts = [part.strip() for part in line.split("|")]
            email = parts[0] if len(parts) >= 1 else ""
            if len(parts) >= 5 and "=" in parts[4]:
                if email:
                    rows.append((email, "cookie:" + parts[4], ""))
            elif len(parts) == 2 and parts[1].startswith(("http://", "https://")):
                password = ""
                pickup_url = parts[1]
                if email and pickup_url:
                    rows.append((email, pickup_url, password))
            else:
                password = parts[1] if len(parts) >= 2 else ""
                pickup_url = parts[2] if len(parts) >= 3 and parts[2] else "https://tempmail.plus/"
                if email and pickup_url:
                    rows.append((email, pickup_url, password))
    return rows


async def _run_cli(args: argparse.Namespace) -> int:
    rows = parse_accounts_file(Path(args.file))
    if args.limit and args.limit > 0:
        rows = rows[: args.limit]
    pool = BrowserPool(accounts_dir=config.ACCOUNTS_DIR if hasattr(config, "ACCOUNTS_DIR") else "accounts")
    existing_by_email = {
        str(a.get("email") or "").strip().lower(): a
        for a in pool.list_accounts()
        if a.get("email")
    }

    # Sequentially ensure profiles exist and assign balanced proxies before concurrent logins.
    for email, _pickup_url, _password in rows:
        existing = existing_by_email.get(email.lower())
        name = existing["name"] if existing else generated_profile_name(email)
        if not pool.has_account(name):
            pool.create_manual_profile(name, email, dola_enabled=False, muse_enabled=True, flow_enabled=False)
        else:
            pool.set_email(name, email)
            pool.set_muse_enabled(name, True)
        if not pool.proxy_manager.account_public(name).get("proxy_id"):
            proxy_id = _pick_least_used_muse_proxy_id(pool)
            if proxy_id:
                pool.set_proxy(name, proxy_id)
        if not existing:
            existing_by_email[email.lower()] = {"name": name, "email": email, "muse_login_ok": False}

    sem = asyncio.Semaphore(max(1, int(args.concurrency)))
    results: list[dict] = []

    async def run_one(idx: int, email: str, pickup_url: str, password: str):
        async with sem:
            existing = existing_by_email.get(email.lower())
            name = existing["name"] if existing else generated_profile_name(email)
            if existing and existing.get("muse_login_ok") is True and not args.force:
                print(f"[{idx}/{len(rows)}] SKIP {name} ({email}): already logged in", flush=True)
                results.append({"name": name, "email": email, "ok": True, "status": "skipped_already_ok", "detail": ""})
                return
            print(f"[{idx}/{len(rows)}] START {name} ({email})", flush=True)
            if pickup_url.startswith("cookie:"):
                res = await login_muse_profile_with_cookies(
                    pool, name, email, pickup_url[len("cookie:"):], headless=args.headless
                )
            else:
                res = await login_muse_profile_with_pickup(
                    pool, name, email, pickup_url, password=password, headless=args.headless
                )
            results.append(res)
            print(f"[{idx}/{len(rows)}] DONE {name}: ok={res['ok']} status={res['status']} {res['detail'][:160]}", flush=True)

    await asyncio.gather(*(run_one(i, e, u, p) for i, (e, u, p) in enumerate(rows, 1)))
    ok_count = sum(1 for r in results if r["ok"])
    print(f"\nSUMMARY: {ok_count}/{len(results)} OK", flush=True)
    for r in results:
        if not r["ok"]:
            print(f"  FAIL {r['name']} ({r['email']}): {r['status']} — {r['detail'][:200]}", flush=True)
    return 0 if ok_count == len(results) else 1


def main():
    parser = argparse.ArgumentParser(description="Login Muse.ai profiles using remail.best pickup URLs")
    parser.add_argument("--file", required=True, help="File with email----pickup_url lines")
    parser.add_argument("--limit", type=int, default=0, help="Process only first N accounts")
    parser.add_argument("--concurrency", type=int, default=2, help="Max concurrent Chromium windows")
    parser.add_argument("--headless", action="store_true", help="Run Chromium headless")
    parser.add_argument("--force", action="store_true", help="Re-login even if muse_login_ok=True")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
