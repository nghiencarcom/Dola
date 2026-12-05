import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request, { params }) {
  const { taskId } = await params;
  if (!/^[a-f0-9]{32}$/i.test(String(taskId || ""))) {
    return NextResponse.json({ error: "Job ảnh Flow không hợp lệ" }, { status: 400 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  try {
    const response = await fetch(gatewayEndpoint(`/api/admin/flow/images/jobs/${encodeURIComponent(taskId)}/recover-preview`), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.isAdmin ? "" : access.ownerId, request),
        ...gatewayAdminHeaders(request),
      },
      signal: AbortSignal.timeout(190000),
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
        { error: payload.detail || payload.error || "Gateway không khôi phục được ảnh Flow" },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    return NextResponse.json(payload, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Khôi phục ảnh Flow quá thời gian chờ"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
