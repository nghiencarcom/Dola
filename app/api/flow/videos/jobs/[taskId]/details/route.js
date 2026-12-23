import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request, { params }) {
  const { taskId } = await params;
  if (!/^[a-f0-9]{32}$/i.test(String(taskId || ""))) {
    return NextResponse.json({ error: "Job video Flow không hợp lệ" }, { status: 400 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  try {
    const response = await fetch(gatewayEndpoint(`/api/admin/flow/videos/jobs/${encodeURIComponent(taskId)}/details`), {
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.isAdmin ? "" : access.ownerId, request),
        ...gatewayAdminHeaders(request),
      },
      signal: AbortSignal.timeout(15000),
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
        { error: payload.detail || payload.error || "Gateway từ chối đọc thông tin video Flow" },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    return NextResponse.json(payload, { headers: { "Cache-Control": "no-store" } });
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
