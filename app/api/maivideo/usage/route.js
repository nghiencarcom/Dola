import { NextResponse } from "next/server";
import { maivideoEndpoint } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function sessionHeaders(request) {
  const token = request.headers.get("x-maivideo-auth-token")?.trim()
    || request.headers.get("x-auth-token")?.trim()
    || request.cookies.get("dola-maivideo-auth")?.value?.trim()
    || request.cookies.get("maivideo_auth")?.value?.trim();
  if (!token) return null;

  return {
    Accept: "application/json",
    Authorization: "Bearer " + token,
    "X-Auth-Token": token,
  };
}

function payloadMessage(payload, status) {
  return payload?.detail || payload?.error || payload?.message
    || `MaiVideo trả về HTTP ${status}`;
}

export async function GET(request) {
  const headers = sessionHeaders(request);
  if (!headers) {
    return NextResponse.json(
      { error: "Chưa có phiên đăng nhập MaiVideo." },
      { status: 401, headers: { "Cache-Control": "no-store" } },
    );
  }

  try {
    const response = await fetch(maivideoEndpoint("/api/account/usage"), {
      cache: "no-store",
      headers,
      signal: AbortSignal.timeout(20_000),
    });
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { detail: raw.slice(0, 300) };
    }

    if (!response.ok) {
      return NextResponse.json(
        { error: payloadMessage(payload, response.status) },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }

    return NextResponse.json({
      billing_enabled: Boolean(payload.billing_enabled),
      plan: payload.plan || null,
      images: payload.images || null,
      videos: payload.videos || null,
      seedance_credits: payload.seedance_credits || null,
      period_start: payload.period_start || null,
    }, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "MaiVideo quá thời gian trả số dư credit."
          : "Không kết nối được MaiVideo để tải số dư credit.",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
