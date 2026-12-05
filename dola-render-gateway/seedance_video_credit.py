"""Bill Muse.ai and Google Flow video jobs against MaiVideo Seedance credits."""
import hashlib
import hmac
import uuid
from urllib.parse import quote

import aiohttp
from fastapi import HTTPException


async def _request(session, method, url, *, headers, body=None):
    try:
        async with session.request(method, url, headers=headers, json=body) as response:
            try:
                payload = await response.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if response.status >= 400 or payload.get("success") is False or payload.get("ok") is False:
                raise HTTPException(
                    response.status if response.status >= 400 else 502,
                    payload.get("detail") or payload.get("error") or "MaiVideo từ chối credit Seedance.",
                )
            return payload
    except HTTPException:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise HTTPException(503, "Không kết nối được MaiVideo để xác minh credit Seedance.") from exc


async def submit_video_with_seedance_credit(
    *, token, owner_id, owner_secret, base_url, quantity, submit, provider="muse.ai",
    defer_commit=False,
):
    if not token or not owner_id or not owner_secret:
        raise HTTPException(
            401,
            "Cần API key cá nhân và X-MaiVideo-Auth-Token của chủ tài khoản để tính credit Seedance.",
        )

    provider_slug = "flow" if provider == "google-flow" else "muse"
    operation = f"dola_{provider_slug}_video_generation"
    headers = {
        "Authorization": "Bearer " + token,
        "X-Auth-Token": token,
        "Accept": "application/json",
    }
    api_base = base_url.rstrip("/")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        me = await _request(session, "GET", api_base + "/api/auth/me", headers=headers)
        user = me.get("user") or {}
        identities = (
            user.get("id"), user.get("user_id"), user.get("email"), user.get("session_id")
        ) if isinstance(user, dict) else ()
        candidates = [
            hmac.new(
                owner_secret.encode(),
                ("maivideo:" + str(value).strip().lower()).encode(),
                hashlib.sha256,
            ).hexdigest()
            for value in identities
            if value and str(value).strip()
        ]
        if not any(hmac.compare_digest(owner_id, candidate) for candidate in candidates):
            raise HTTPException(
                403,
                "Phiên MaiVideo không thuộc chủ API key. Kiểm tra DOLA_TASK_OWNER_SECRET có cùng giá trị trong Dola Studio và Gateway.",
            )

        user_email = str(user.get("email") or "").strip().lower() if isinstance(user, dict) else ""

        billing_job = f"dola_{provider_slug}_video_{uuid.uuid4().hex}"
        reservation = await _request(
            session,
            "POST",
            api_base + "/api/v1/seedance-credit/reserve",
            headers={
                **headers,
                "Idempotency-Key": f"dola-{provider_slug}-video:{uuid.uuid4().hex}",
            },
            body={
                "operation": operation,
                "provider": provider,
                "job_id": billing_job,
                "quantity": quantity,
            },
        )
        reservation_id = str(reservation.get("reservation_id") or "").strip()
        if not reservation_id or reservation.get("status") not in ("reserved", "committed"):
            raise HTTPException(502, "MaiVideo chưa xác nhận giữ credit Seedance.")
        reservation["_dola_billing_job_id"] = billing_job
        reservation["_dola_owner_email"] = user_email

        try:
            result = await (submit(reservation) if defer_commit else submit())
        except HTTPException as exc:
            # A clear validation or capacity rejection means Dola did not
            # accept the task. Retain the hold for 5xx responses because the
            # Gateway may have accepted a job before its response was lost.
            if exc.status_code < 500:
                try:
                    await _request(
                        session,
                        "POST",
                        api_base + f"/api/v1/seedance-credit/{reservation_id}/release",
                        headers=headers,
                        body={"job_id": billing_job, "reason": "Gateway từ chối job video"},
                    )
                except HTTPException:
                    pass
            raise

        if defer_commit:
            return {
                **result,
                "seedance_credit": {
                    "status": "reserved",
                    "units": quantity,
                    "chargeable": reservation.get("chargeable") is not False,
                    "warning": "Credit chỉ được trừ khi file video tải về thành công.",
                },
            }

        warning = ""
        try:
            committed = await _request(
                session,
                "POST",
                api_base + f"/api/v1/seedance-credit/{reservation_id}/commit",
                headers=headers,
                body={
                    "job_id": billing_job,
                    "outcome": "succeeded",
                    "successful_units": quantity,
                },
            )
            status = "committed" if committed.get("status") == "committed" else "commit_pending"
        except HTTPException:
            status = "commit_pending"
        if status != "committed":
            warning = "Job đã được Gateway nhận nhưng MaiVideo chưa xác nhận commit credit Seedance. Credit vẫn đang được giữ; hãy kiểm tra job trước khi gửi lại."
        return {
            **result,
            "seedance_credit": {
                "status": status,
                "units": quantity,
                "chargeable": reservation.get("chargeable") is not False,
                "warning": warning,
            },
        }


async def settle_seedance_video_credit(
    *, token, reservation_id, billing_job_id, quantity, successful_units=None,
    base_url, outcome, reason=""
):
    normalized_outcome = str(outcome or "").strip().lower()
    if normalized_outcome not in {"succeeded", "failed"}:
        raise HTTPException(422, "Kết quả quyết toán credit Seedance không hợp lệ.")
    reservation = str(reservation_id or "").strip()
    if not token or not reservation:
        raise HTTPException(401, "Thiếu phiên MaiVideo hoặc reservation credit Seedance.")
    path_action = "commit" if normalized_outcome == "succeeded" else "release"
    expected_status = "committed" if normalized_outcome == "succeeded" else "released"
    api_base = str(base_url or "").rstrip("/")
    headers = {
        "Authorization": "Bearer " + str(token).strip(),
        "X-Auth-Token": str(token).strip(),
        "Accept": "application/json",
    }
    body = {"job_id": str(billing_job_id or ""), "outcome": normalized_outcome}
    if normalized_outcome == "succeeded":
        requested_units = quantity if successful_units is None else successful_units
        body["successful_units"] = max(1, min(int(quantity or 1), int(requested_units or 0)))
    else:
        body["reason"] = str(reason or "Google Flow không trả về file video thành công")[:300]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        result = await _request(
            session,
            "POST",
            api_base + f"/api/v1/seedance-credit/{quote(reservation, safe='')}/{path_action}",
            headers=headers,
            body=body,
        )
    if result.get("status") != expected_status:
        raise HTTPException(502, "MaiVideo chưa xác nhận quyết toán credit Seedance.")
    return result
