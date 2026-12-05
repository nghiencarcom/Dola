import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const NO_CACHE = { "Cache-Control": "no-store" };

export async function POST(request) {
  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400, headers: NO_CACHE });
  }

  const legacyPrompts = Array.isArray(body?.prompts) ? body.prompts : null;
  if (legacyPrompts?.length > 1) {
    return NextResponse.json({ error: "Mỗi request Flow chỉ tạo một ảnh; hãy gửi từng prompt riêng." }, { status: 422, headers: NO_CACHE });
  }
  const prompt = String(body?.prompt ?? legacyPrompts?.[0] ?? "").trim();
  if (!prompt) {
    return NextResponse.json({ error: "Hãy nhập một prompt để tạo ảnh Flow." }, { status: 422, headers: NO_CACHE });
  }
  if (prompt.length > 12000) {
    return NextResponse.json({ error: "Prompt Flow tối đa 12.000 ký tự." }, { status: 422, headers: NO_CACHE });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  const forwardBody = { ...body, prompt };
  delete forwardBody.prompts;
  delete forwardBody.billing_reservation_id;
  delete forwardBody.billing_job_id;
  delete forwardBody.billing_quantity;
  delete forwardBody.billing_chargeable;

  try {
    const response = await fetch(gatewayEndpoint("/api/admin/flow/images/generations"), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.ownerId, request, String(access.user?.email || "").trim().toLowerCase()),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: JSON.stringify(forwardBody),
      signal: AbortSignal.timeout(20000),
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
        { error: payload.detail || payload.error || "Không thể gửi yêu cầu ảnh Google Flow" },
        { status: response.status, headers: NO_CACHE },
      );
    }
    return NextResponse.json(payload, { status: response.status, headers: NO_CACHE });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Gateway không phản hồi kịp thời"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503, headers: NO_CACHE },
    );
  }
}
