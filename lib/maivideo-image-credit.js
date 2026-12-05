import crypto from "node:crypto";
import { maivideoEndpoint } from "@/lib/config";

const IMAGE_CREDIT_TIMEOUT_MS = 10000;

export class MaiVideoImageCreditError extends Error {
  constructor(message, status = 502) {
    super(message);
    this.name = "MaiVideoImageCreditError";
    this.status = status;
  }
}

function userSessionHeaders(request, includeJson = false) {
  const headers = { Accept: "application/json" };
  if (includeJson) headers["Content-Type"] = "application/json";

  // Billing must use the current user's login session. Never fall back to the
  // server-wide MaiVideo token or API key, which could charge another account.
  const token = request?.headers?.get("x-maivideo-auth-token")?.trim()
    || request?.headers?.get("x-auth-token")?.trim()
    || request?.cookies?.get?.("dola-maivideo-auth")?.value?.trim()
    || request?.cookies?.get?.("maivideo_auth")?.value?.trim();
  if (!token) {
    throw new MaiVideoImageCreditError(
      "Không tìm thấy phiên đăng nhập MaiVideo của người dùng để tính credit ảnh.",
      401
    );
  }
  headers.Authorization = "Bearer " + token;
  headers["X-Auth-Token"] = token;

  const sessionId = request?.headers?.get("x-maivideo-session-id")?.trim()
    || request?.headers?.get("x-session-id")?.trim();
  if (sessionId) headers["X-Session-ID"] = sessionId;
  return headers;
}

async function requestImageCredit(path, request, { method = "POST", body, idempotencyKey } = {}) {
  let response;
  let raw;
  try {
    response = await fetch(maivideoEndpoint(path), {
      method,
      cache: "no-store",
      headers: {
        ...userSessionHeaders(request, body !== undefined),
        ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(IMAGE_CREDIT_TIMEOUT_MS),
    });
    raw = await response.text();
  } catch (error) {
    if (error instanceof MaiVideoImageCreditError) throw error;
    throw new MaiVideoImageCreditError(
      error?.name === "TimeoutError"
        ? "MaiVideo không phản hồi khi giữ credit ảnh."
        : "Không kết nối được MaiVideo để giữ credit ảnh.",
      503
    );
  }

  let payload = {};
  try {
    payload = raw ? JSON.parse(raw) : {};
  } catch {
    payload = { detail: raw.slice(0, 300) };
  }
  if (!response.ok || payload?.success === false || payload?.ok === false) {
    const message = payload?.detail || payload?.error || payload?.message
      || `MaiVideo từ chối thao tác credit ảnh (HTTP ${response.status}).`;
    throw new MaiVideoImageCreditError(message, response.status || 502);
  }
  return payload;
}

export async function reserveImageCredits({ request, quantity, ratio, provider = "muse" }) {
  const units = Number(quantity);
  if (!Number.isInteger(units) || units < 1 || units > 100) {
    throw new MaiVideoImageCreditError("Số lượng credit ảnh cần giữ không hợp lệ.", 422);
  }

  if (!["muse", "flow"].includes(provider)) {
    throw new MaiVideoImageCreditError("Nguồn tạo ảnh không hợp lệ.", 422);
  }
  const billingJobId = `dola_${provider}_image_` + crypto.randomUUID();
  const idempotencyKey = `dola-${provider}-image:` + crypto.randomUUID();
  const reservation = await requestImageCredit("/api/v1/image-credit/reserve", request, {
    method: "POST",
    idempotencyKey,
    body: {
      operation: `dola_${provider}_image_generation`,
      provider: provider === "flow" ? "google-flow" : "muse.ai",
      job_id: billingJobId,
      quantity: units,
      aspect_ratio: String(ratio || ""),
    },
  });
  const reservationId = String(reservation?.reservation_id || "").trim();
  if (!reservationId || !["reserved", "committed"].includes(String(reservation?.status || "").toLowerCase())) {
    throw new MaiVideoImageCreditError("MaiVideo chưa xác nhận giữ credit ảnh.", 502);
  }
  return {
    reservationId,
    billingJobId,
    quantity: units,
    reservation,
  };
}

export async function commitImageCredits({ request, reservation, successfulUnits = reservation?.quantity }) {
  if (!reservation?.reservationId) {
    throw new MaiVideoImageCreditError("Thiếu reservation credit ảnh.", 422);
  }
  const path = `/api/v1/image-credit/${encodeURIComponent(reservation.reservationId)}/commit`;
  const options = {
    body: {
      job_id: reservation.billingJobId,
      outcome: "succeeded",
      successful_units: Math.max(0, Math.min(Number(reservation.quantity) || 0, Number(successfulUnits) || 0)),
    },
  };
  let lastError;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const result = await requestImageCredit(path, request, options);
      if (result.status !== "committed") {
        throw new MaiVideoImageCreditError("MaiVideo chưa xác nhận commit credit ảnh.", 502);
      }
      return result;
    } catch (error) {
      lastError = error;
      if (attempt < 2) await new Promise((resolve) => setTimeout(resolve, 250 * (attempt + 1)));
    }
  }
  throw lastError;
}

export async function releaseImageCredits({ request, reservation, reason }) {
  if (!reservation?.reservationId) return null;
  const result = await requestImageCredit(
    `/api/v1/image-credit/${encodeURIComponent(reservation.reservationId)}/release`,
    request,
    {
      body: {
        job_id: reservation.billingJobId,
        reason: String(reason || "Gateway không nhận tác vụ tạo ảnh").slice(0, 300),
      },
    }
  );
  if (result.status !== "released") {
    throw new MaiVideoImageCreditError("MaiVideo chưa xác nhận hoàn credit ảnh.", 502);
  }
  return result;
}

export const reserveMuseImageCredits = (options) => reserveImageCredits({ ...options, provider: "muse" });
export const commitMuseImageCredits = commitImageCredits;
export const releaseMuseImageCredits = releaseImageCredits;
