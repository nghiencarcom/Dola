import crypto from "node:crypto";
import { maivideoEndpoint } from "@/lib/config";

const SEEDANCE_CREDIT_TIMEOUT_MS = 10000;

export class MaiVideoSeedanceCreditError extends Error {
  constructor(message, status = 502) {
    super(message);
    this.name = "MaiVideoSeedanceCreditError";
    this.status = status;
  }
}

function userSessionHeaders(request, includeJson = false) {
  const headers = { Accept: "application/json" };
  if (includeJson) headers["Content-Type"] = "application/json";

  // Billing must use the current user's MaiVideo session, never a server-wide
  // token or API key that could charge another account.
  const token = request?.headers?.get("x-maivideo-auth-token")?.trim()
    || request?.headers?.get("x-auth-token")?.trim()
    || request?.cookies?.get?.("dola-maivideo-auth")?.value?.trim()
    || request?.cookies?.get?.("maivideo_auth")?.value?.trim();
  if (!token) {
    throw new MaiVideoSeedanceCreditError(
      "Không tìm thấy phiên đăng nhập MaiVideo của người dùng để tính credit Seedance.",
      401,
    );
  }
  headers.Authorization = "Bearer " + token;
  headers["X-Auth-Token"] = token;

  const sessionId = request?.headers?.get("x-maivideo-session-id")?.trim()
    || request?.headers?.get("x-session-id")?.trim();
  if (sessionId) headers["X-Session-ID"] = sessionId;
  return headers;
}

async function requestSeedanceCredit(path, request, { method = "POST", body, idempotencyKey } = {}) {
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
      signal: AbortSignal.timeout(SEEDANCE_CREDIT_TIMEOUT_MS),
    });
    raw = await response.text();
  } catch (error) {
    if (error instanceof MaiVideoSeedanceCreditError) throw error;
    throw new MaiVideoSeedanceCreditError(
      error?.name === "TimeoutError"
        ? "MaiVideo không phản hồi khi giữ credit Seedance."
        : "Không kết nối được MaiVideo để giữ credit Seedance.",
      503,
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
      || `MaiVideo từ chối thao tác credit Seedance (HTTP ${response.status}).`;
    throw new MaiVideoSeedanceCreditError(message, response.status || 502);
  }
  return payload;
}

export async function reserveSeedanceVideoCredits({ request, quantity, provider = "muse" }) {
  const units = Number(quantity);
  if (!Number.isInteger(units) || units < 1 || units > 100) {
    throw new MaiVideoSeedanceCreditError("Số lượng credit Seedance cần giữ không hợp lệ.", 422);
  }
  if (!["muse", "flow"].includes(provider)) {
    throw new MaiVideoSeedanceCreditError("Nguồn tạo video không hợp lệ.", 422);
  }

  const providerName = provider === "flow" ? "google-flow" : "muse.ai";
  const billingJobId = `dola_${provider}_video_` + crypto.randomUUID();
  const reservation = await requestSeedanceCredit("/api/v1/seedance-credit/reserve", request, {
    idempotencyKey: `dola-${provider}-video:` + crypto.randomUUID(),
    body: {
      operation: `dola_${provider}_video_generation`,
      provider: providerName,
      job_id: billingJobId,
      quantity: units,
    },
  });
  const reservationId = String(reservation?.reservation_id || "").trim();
  if (!reservationId || !["reserved", "committed"].includes(String(reservation?.status || "").toLowerCase())) {
    throw new MaiVideoSeedanceCreditError("MaiVideo chưa xác nhận giữ credit Seedance.", 502);
  }
  return {
    reservationId,
    billingJobId,
    quantity: units,
    reservation,
  };
}

export async function commitSeedanceVideoCredits({ request, reservation, successfulUnits = reservation?.quantity }) {
  if (!reservation?.reservationId) {
    throw new MaiVideoSeedanceCreditError("Thiếu reservation credit Seedance.", 422);
  }
  const path = `/api/v1/seedance-credit/${encodeURIComponent(reservation.reservationId)}/commit`;
  const result = await requestSeedanceCredit(path, request, {
    body: {
      job_id: reservation.billingJobId,
      outcome: "succeeded",
      successful_units: Math.max(
        0,
        Math.min(Number(reservation.quantity) || 0, Number(successfulUnits) || 0),
      ),
    },
  });
  if (result.status !== "committed") {
    throw new MaiVideoSeedanceCreditError("MaiVideo chưa xác nhận commit credit Seedance.", 502);
  }
  return result;
}

export async function releaseSeedanceVideoCredits({ request, reservation, reason }) {
  if (!reservation?.reservationId) return null;
  const result = await requestSeedanceCredit(
    `/api/v1/seedance-credit/${encodeURIComponent(reservation.reservationId)}/release`,
    request,
    {
      body: {
        job_id: reservation.billingJobId,
        reason: String(reason || "Gateway không nhận tác vụ tạo video").slice(0, 300),
      },
    },
  );
  if (result.status !== "released") {
    throw new MaiVideoSeedanceCreditError("MaiVideo chưa xác nhận hoàn credit Seedance.", 502);
  }
  return result;
}
