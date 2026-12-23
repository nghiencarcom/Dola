import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint, maivideoSessionToken } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request) {
  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400 });
  }

  const ids = Array.isArray(body?.ids)
    ? Array.from(new Set(body.ids.map((value) => String(value || "").trim()).filter(Boolean)))
    : [];
  if (!ids.length) {
    return NextResponse.json({ error: "Hãy chọn ít nhất một video Flow" }, { status: 422 });
  }
  if (ids.length > 200) {
    return NextResponse.json({ error: "Mỗi lần chỉ có thể xoá tối đa 200 video Flow" }, { status: 422 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  try {
    const response = await fetch(gatewayEndpoint("/api/admin/flow/videos/jobs/bulk-delete"), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.isAdmin ? "" : access.ownerId, request),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
        "X-MaiVideo-Auth-Token": maivideoSessionToken(request) || "",
      },
      body: JSON.stringify({ ids }),
      signal: AbortSignal.timeout(30000),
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
        { error: payload.detail || payload.error || "Gateway từ chối xoá video Flow" },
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
