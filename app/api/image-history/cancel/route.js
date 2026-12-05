import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  if (!access.isAdmin) return NextResponse.json({ error: "Chỉ quản trị viên được dừng hàng loạt." }, { status: 403 });
  let body;
  try { body = await request.json(); } catch { return NextResponse.json({ error: "Body JSON không hợp lệ." }, { status: 400 }); }
  const museIds = Array.isArray(body?.muse_ids) ? [...new Set(body.muse_ids)] : [];
  const flowIds = Array.isArray(body?.flow_ids) ? [...new Set(body.flow_ids)] : [];
  if (!museIds.length && !flowIds.length || museIds.length + flowIds.length > 200
    || museIds.some((id) => typeof id !== "string" || !/^muse_[a-f0-9]{32}$/i.test(id))
    || flowIds.some((id) => typeof id !== "string" || !/^[a-f0-9]{32}$/i.test(id))) {
    return NextResponse.json({ error: "Danh sách job ảnh không hợp lệ." }, { status: 422 });
  }
  try {
    const response = await fetch(gatewayEndpoint("/api/admin/images/cancel"), {
      method: "POST", cache: "no-store", headers: { ...gatewayAdminHeaders(request), "Content-Type": "application/json" },
      body: JSON.stringify({ muse_ids: museIds, flow_ids: flowIds }), signal: AbortSignal.timeout(60000),
    });
    const payload = await response.json();
    if (!response.ok) return NextResponse.json({ error: payload.detail || "Không thể dừng các job ảnh." }, { status: response.status });
    return NextResponse.json(payload, { headers: { "Cache-Control": "no-store" } });
  } catch {
    return NextResponse.json({ error: "Không kết nối được Gateway. Hãy làm mới để kiểm tra trạng thái job." }, { status: 503 });
  }
}
