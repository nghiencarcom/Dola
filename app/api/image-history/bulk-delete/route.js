import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ." }, { status: 400 });
  }

  const provider = String(body?.provider || "all").trim().toLowerCase();
  const status = String(body?.status || "all").trim().toLowerCase();
  const search = String(body?.search || "").trim().slice(0, 200);
  const rawOwnerId = access.isAdmin ? String(body?.owner_id || "all").trim().toLowerCase() : "all";

  if (!["all", "muse", "flow"].includes(provider)) {
    return NextResponse.json({ error: "Nguồn lọc ảnh không hợp lệ." }, { status: 422 });
  }
  if (!["all", "completed", "failed", "cancelled"].includes(status)) {
    return NextResponse.json({ error: "Trạng thái xoá ảnh không hợp lệ." }, { status: 422 });
  }
  if (access.isAdmin && rawOwnerId !== "all" && rawOwnerId !== "unassigned" && !/^[a-f0-9]{64}$/.test(rawOwnerId)) {
    return NextResponse.json({ error: "Người dùng lọc không hợp lệ." }, { status: 422 });
  }

  try {
    const response = await fetch(gatewayEndpoint("/api/admin/images/bulk-delete"), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.ownerId, request),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        provider,
        status,
        search,
        owner_filter: access.isAdmin && rawOwnerId !== "all" ? rawOwnerId : "",
        admin_scope: Boolean(access.isAdmin),
      }),
      signal: AbortSignal.timeout(120000),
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
        { error: payload.detail || payload.error || "Không thể xoá hàng loạt ảnh." },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    return NextResponse.json(payload, { headers: { "Cache-Control": "no-store" } });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Gateway đang xoá số lượng lớn ảnh, hãy tải lại lịch sử để kiểm tra tiến độ."
          : "Không kết nối được Dola Gateway để xoá hàng loạt ảnh.",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
