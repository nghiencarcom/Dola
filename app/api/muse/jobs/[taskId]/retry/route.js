import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

async function readSubmissionPayload(response) {
  const raw = await response.text();
  if (!raw) return {};
  try {
    return JSON.parse(raw);
  } catch {
    return { detail: raw.slice(0, 300) };
  }
}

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
    const detailsResponse = await fetch(
      gatewayEndpoint(`/api/admin/muse/jobs/${encodeURIComponent(taskId)}/details`),
      { cache: "no-store", headers, signal: AbortSignal.timeout(15000) },
    );
    const details = await readSubmissionPayload(detailsResponse);
    if (!detailsResponse.ok) {
      return NextResponse.json(
        { error: details.detail || details.error || "Không đọc được tác vụ Muse." },
        { status: detailsResponse.status },
      );
    }
    if (!["image", "video"].includes(details.media_type)) {
      return NextResponse.json({ error: "Không xác định được loại tác vụ Muse." }, { status: 502 });
    }
    const response = await fetch(
      gatewayEndpoint(`/api/admin/muse/jobs/${encodeURIComponent(taskId)}/retry`),
      {
        method: "POST",
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(30000),
      },
    );
    const payload = await readSubmissionPayload(response);
    if (!response.ok) {
      return NextResponse.json(
        { error: payload.detail || payload.error || "Gateway từ chối tạo lại job Muse" },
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
          ? "Gateway không phản hồi kịp thời"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
