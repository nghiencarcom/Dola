import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request, { params }) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const { taskId } = await params;
  if (!/^muse_[a-f0-9]{32}$/i.test(String(taskId || ""))) {
    return NextResponse.json({ error: "Mã tác vụ Muse không hợp lệ" }, { status: 422 });
  }

  try {
    const response = await fetch(
      gatewayEndpoint(`/api/admin/muse/jobs/${encodeURIComponent(taskId)}/details`),
      {
        cache: "no-store",
        headers: gatewayAdminHeaders(request),
        signal: AbortSignal.timeout(15000),
      },
    );
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { detail: raw.slice(0, 300) };
    }
    if (!response.ok) {
      return NextResponse.json(
        { error: payload.detail || payload.error || "Gateway từ chối tải cấu hình tác vụ Muse" },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    if (!access.isAdmin && (!payload.owner_id || payload.owner_id !== access.ownerId)) {
      return NextResponse.json({ error: "Không tìm thấy tác vụ Muse." }, { status: 404, headers: { "Cache-Control": "no-store" } });
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Gateway không phản hồi kịp thời"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
