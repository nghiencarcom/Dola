import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

async function forward(request, path) {
  try {
    const response = await fetch(gatewayEndpoint(path), {
      method: "POST",
      cache: "no-store",
      headers: { ...gatewayAdminHeaders(request), "Content-Type": "application/json" },
      body: JSON.stringify(await request.json()),
      signal: AbortSignal.timeout(path.endsWith("/bulk") ? 120000 : 30000)
    });
    const raw = await response.text();
    let payload = {};
    try { payload = raw ? JSON.parse(raw) : {}; } catch { payload = { detail: raw.slice(0, 300) }; }
    if (!response.ok) {
      return NextResponse.json(
        { error: payload.detail || payload.error || "Gateway từ chối thao tác ProxyFB" },
        { status: response.status }
      );
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" }
    });
  } catch (error) {
    return NextResponse.json({
      error: error?.name === "TimeoutError"
        ? "ProxyFB không phản hồi kịp thời"
        : "Không kết nối được Dola Gateway ở cổng 8200"
    }, { status: 503 });
  }
}

export async function POST(request) {
  return forward(request, "/api/admin/proxies/proxyfb");
}
