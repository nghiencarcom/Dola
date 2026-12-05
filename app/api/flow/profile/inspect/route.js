import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request) {
  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400 });
  }

  const accountEmail = String(body?.account_email || "").trim();
  if (!/^\S+@\S+\.\S+$/.test(accountEmail)) {
    return NextResponse.json({ error: "Email profile Google không hợp lệ" }, { status: 422 });
  }
  const projectId = String(body?.project_id || "").trim();
  if (projectId && !/^[a-f0-9-]{20,40}$/i.test(projectId)) {
    return NextResponse.json({ error: "Mã dự án Google Flow không hợp lệ" }, { status: 422 });
  }

  try {
    const response = await fetch(gatewayEndpoint("/api/admin/flow/profile/inspect"), {
      method: "POST",
      cache: "no-store",
      headers: { ...gatewayAdminHeaders(request), "Content-Type": "application/json" },
      body: JSON.stringify({
        account_email: accountEmail,
        ...(projectId ? { project_id: projectId } : {}),
      }),
      signal: AbortSignal.timeout(90000),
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
        { error: payload.detail || payload.error || "Google Flow chưa sẵn sàng" },
        { status: response.status },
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
          ? "Đọc Google Flow quá thời gian chờ"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503 },
    );
  }
}
