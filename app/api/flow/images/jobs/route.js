import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";
import { settlePendingImageCredits } from "@/lib/image-credit-settlement";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const requestedLimit = Number(new URL(request.url).searchParams.get("limit") || 100);
  const limit = String(Math.min(Math.max(Number.isFinite(requestedLimit) ? requestedLimit : 100, 1), 200));

  try {
    const response = await fetch(gatewayEndpoint(`/api/admin/flow/images/jobs?limit=${limit}`), {
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.ownerId, request),
        ...gatewayAdminHeaders(request),
      },
      signal: AbortSignal.timeout(10000),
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
        { error: payload.detail || payload.error || "Không tải được hàng đợi Google Flow" },
        { status: response.status },
      );
    }
    const imageCreditsSettled = await settlePendingImageCredits(request, access);
    payload.image_credits_settled = imageCreditsSettled;
    if (Array.isArray(payload.jobs)) {
      payload.jobs = payload.jobs.map((job) => {
        if (!job?.billing) return job;
        const safeJob = {
          ...job,
          image_credit: {
            status: job.billing.status || "reserved",
            units: Math.max(1, Number(job.billing.quantity) || 1),
            chargeable: job.billing.chargeable !== false,
          },
        };
        delete safeJob.billing;
        return safeJob;
      });
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch {
    return NextResponse.json(
      { error: "Không kết nối được Dola Gateway ở cổng 8200" },
      { status: 503 },
    );
  }
}
