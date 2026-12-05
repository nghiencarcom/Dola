import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const PROVIDERS = new Set(["dola", "flow", "muse"]);

export async function POST(request, { params }) {
  const { provider: rawProvider, taskId: rawTaskId } = await params;
  const provider = String(rawProvider || "").trim().toLowerCase();
  const taskId = String(rawTaskId || "").trim();
  if (!PROVIDERS.has(provider) || !taskId) {
    return NextResponse.json({ error: "Luồng hoặc mã job không hợp lệ" }, { status: 422 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const ownerHeaders = access.isAdmin ? {} : taskOwnerHeaders(access.ownerId, request);

  try {
    const response = await fetch(
      gatewayEndpoint(`/api/admin/render-queue/${encodeURIComponent(provider)}/${encodeURIComponent(taskId)}/open-chat`),
      {
        method: "POST",
        cache: "no-store",
        headers: { ...ownerHeaders, ...gatewayAdminHeaders(request) },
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
        { error: payload.detail || payload.error || "Gateway không mở được URL chat trong profile của job" },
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
          ? "Mở profile và URL chat quá thời gian chờ"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
