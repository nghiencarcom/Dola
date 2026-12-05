import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request, context) {
  const { id } = await context.params;
  try {
    const response = await fetch(gatewayEndpoint("/api/admin/proxies/" + encodeURIComponent(id) + "/test"), {
      method: "POST", cache: "no-store", headers: gatewayAdminHeaders(request), signal: AbortSignal.timeout(30000)
    });
    const raw = await response.text();
    let payload = {}; try { payload = raw ? JSON.parse(raw) : {}; } catch { payload = { detail: raw.slice(0, 300) }; }
    if (!response.ok) return NextResponse.json({ error: payload.detail || payload.error || "Không kiểm tra được proxy" }, { status: response.status });
    return NextResponse.json(payload, { status: response.status, headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    return NextResponse.json({ error: error?.name === "TimeoutError" ? "Kiểm tra proxy quá thời gian chờ" : "Không kết nối được Dola Gateway ở cổng 8200" }, { status: 503 });
  }
}
