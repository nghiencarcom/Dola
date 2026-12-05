import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

async function proxy(request, method) {
  let body;
  if (method === "POST") {
    try {
      body = await request.json();
    } catch {
      return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400 });
    }
  }
  try {
    const response = await fetch(gatewayEndpoint("/api/admin/muse/profile/open"), {
      method,
      cache: "no-store",
      headers: {
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: method === "POST" ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(180000),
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
        { error: payload.detail || payload.error || "Gateway từ chối mở profile Muse" },
        { status: response.status },
      );
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Mở profile Muse quá thời gian chờ"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503 },
    );
  }
}

export async function POST(request) {
  return proxy(request, "POST");
}
