"""Bill public provider image requests against the API key owner's MaiVideo session."""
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
                raise HTTPException(response.status if response.status >= 400 else 502,
                                    payload.get("detail") or payload.get("error") or "MaiVideo từ chối credit ảnh.")
            return payload
    except HTTPException:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise HTTPException(503, "Không kết nối được MaiVideo để xác minh credit ảnh.") from exc


async def submit_image_with_credit(
    *, token, owner_id, owner_secret, base_url, quantity, ratio, submit,
    provider="muse.ai", defer_commit=False,
):
    if not token or not owner_id or not owner_secret:
        raise HTTPException(401, "Cần API key cá nhân và X-MaiVideo-Auth-Token của chủ tài khoản để tính credit ảnh.")
    headers = {"Authorization": "Bearer " + token, "X-Auth-Token": token, "Accept": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        me = await _request(session, "GET", base_url + "/api/auth/me", headers=headers)
        user = me.get("user") or {}
        identities = (user.get("id"), user.get("user_id"), user.get("email"), user.get("session_id")) if isinstance(user, dict) else ()
        candidates = [hmac.new(owner_secret.encode(), ("maivideo:" + str(value).strip().lower()).encode(), hashlib.sha256).hexdigest()
                      for value in identities if value and str(value).strip()]
        if not any(hmac.compare_digest(owner_id, candidate) for candidate in candidates):
            raise HTTPException(403, "Phiên MaiVideo không thuộc chủ API key.")
        user_email = str(user.get("email") or "").strip().lower() if isinstance(user, dict) else ""
        provider_slug = "flow" if provider == "google-flow" else "muse"
        billing_job = f"dola_{provider_slug}_image_" + uuid.uuid4().hex
        reservation = await _request(session, "POST", base_url + "/api/v1/image-credit/reserve",
            headers={**headers, "Idempotency-Key": f"dola-{provider_slug}-image:" + uuid.uuid4().hex},
            body={"operation": f"dola_{provider_slug}_image_generation", "provider": provider, "job_id": billing_job,
                  "quantity": quantity, "aspect_ratio": ratio})
        reservation_id = str(reservation.get("reservation_id") or "").strip()
        if not reservation_id or reservation.get("status") not in ("reserved", "committed"):
            raise HTTPException(502, "MaiVideo chưa xác nhận giữ credit ảnh.")
        reservation["_dola_billing_job_id"] = billing_job
        reservation["_dola_owner_email"] = user_email
        try:
            result = await (submit(reservation) if defer_commit else submit())
        except HTTPException as exc:
            if exc.status_code < 500:
                try:
                    await _request(session, "POST", base_url + f"/api/v1/image-credit/{reservation_id}/release",
                                   headers=headers, body={"job_id": billing_job, "reason": "Gateway từ chối job"})
                except HTTPException:
                    pass
            raise
        if defer_commit:
            return {**result, "image_credit": {
                "status": "reserved",
                "units": quantity,
                "chargeable": reservation.get("chargeable") is not False,
                "warning": "Credit chỉ trừ khi ảnh hoàn tất và file kết quả được trả về.",
            }}
        try:
            committed = await _request(session, "POST", base_url + f"/api/v1/image-credit/{reservation_id}/commit",
                headers=headers, body={"job_id": billing_job, "outcome": "succeeded", "successful_units": quantity})
            status = "committed" if committed.get("status") == "committed" else "commit_pending"
        except HTTPException:
            status = "commit_pending"
        return {**result, "image_credit": {"status": status, "units": quantity,
            "warning": "Credit đang được giữ, MaiVideo chưa xác nhận commit; không gửi lại job." if status != "committed" else ""}}


async def settle_image_credit(
    *, token, reservation_id, billing_job_id, quantity, successful_units=0,
    base_url, outcome, reason="",
):
    normalized = str(outcome or "").strip().lower()
    if normalized not in {"succeeded", "failed"}:
        raise HTTPException(422, "Kết quả quyết toán credit ảnh không hợp lệ.")
    reservation = str(reservation_id or "").strip()
    if not token or not reservation:
        raise HTTPException(401, "Thiếu phiên MaiVideo hoặc reservation credit ảnh.")
    action = "commit" if normalized == "succeeded" else "release"
    expected_status = "committed" if normalized == "succeeded" else "released"
    body = {"job_id": str(billing_job_id or ""), "outcome": normalized}
    if normalized == "succeeded":
        body["successful_units"] = max(1, min(int(quantity or 1), int(successful_units or 1)))
    else:
        body["reason"] = str(reason or "Không có ảnh nào được tạo thành công.")[:300]
    token_value = str(token).strip()
    headers = {
        "Authorization": "Bearer " + token_value,
        "X-Auth-Token": token_value,
        "Accept": "application/json",
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        result = await _request(
            session,
            "POST",
            str(base_url or "").rstrip("/")
            + f"/api/v1/image-credit/{quote(reservation, safe='')}/{action}",
            headers=headers,
            body=body,
        )
    if result.get("status") != expected_status:
        raise HTTPException(502, "MaiVideo chưa xác nhận quyết toán credit ảnh.")
    return result
