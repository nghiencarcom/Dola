import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request, { params }) {
  const { taskId } = await params;
  if (!/^muse_[a-f0-9]{32}$/i.test(String(taskId || ""))) {
    return NextResponse.json({ error: "Mã tác vụ Muse không hợp lệ" }, { status: 422 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const headers = access.isAdmin
    ? gatewayAdminHeaders(request)
    : { ...taskOwnerHeaders(access.ownerId, request), ...gatewayAdminHeaders(request) };

  try {
    const response = await fetch(
      gatewayEndpoint(`/api/admin/muse/jobs/${encodeURIComponent(taskId)}/open-chat`),
      {
        method: "POST",
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(180000),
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
        { error: payload.detail || payload.error || "Gateway không mở được hội thoại Muse" },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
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
          ? "Gateway không mở được hội thoại Muse trong thời gian chờ"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
