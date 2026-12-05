import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { getAdminOwnerLabels } from "@/lib/owner-directory";
import { resolveTaskAccess, taskAccessErrorResponse } from "@/lib/task-access";
import { settlePendingImageCredits } from "@/lib/image-credit-settlement";
import { settlePendingMuseVideoCredits } from "@/lib/seedance-video-credit-settlement";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const requestUrl = new URL(request.url);
  const params = new URLSearchParams();
  if (requestUrl.searchParams.get("limit")) params.set("limit", requestUrl.searchParams.get("limit"));
  if (requestUrl.searchParams.get("batch_id")) params.set("batch_id", requestUrl.searchParams.get("batch_id"));
  if (!access.isAdmin) params.set("owner_id", access.ownerId);
  else if (requestUrl.searchParams.get("owner_id")) params.set("owner_id", requestUrl.searchParams.get("owner_id"));
  if (["image", "video"].includes(requestUrl.searchParams.get("media_type"))) {
    params.set("media_type", requestUrl.searchParams.get("media_type"));
  }
  const includeOwners = access.isAdmin && (requestUrl.searchParams.get("include_owners") === "1"
    || requestUrl.searchParams.get("include_owners") === "true");
  const imageCreditsSettled = params.get("media_type") === "image"
    ? await settlePendingImageCredits(request, access)
    : 0;
  const seedanceCreditsSettled = params.get("media_type") === "video"
    ? await settlePendingMuseVideoCredits(request, access)
    : 0;
  if (includeOwners) params.set("include_owners", "true");
  try {
    const [response, ownerLabels] = await Promise.all([
      fetch(gatewayEndpoint("/api/admin/muse/jobs" + (params.size ? "?" + params.toString() : "")), {
        cache: "no-store",
        headers: gatewayAdminHeaders(request),
        signal: AbortSignal.timeout(10000),
      }),
      access.isAdmin ? getAdminOwnerLabels(request) : Promise.resolve(new Map()),
    ]);
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { detail: raw.slice(0, 300) };
    }
    if (!response.ok) {
      return NextResponse.json(
        { error: payload.detail || payload.error || "Không tải được hàng đợi Muse" },
        { status: response.status },
      );
    }
    const resolvedOwnerLabels = new Map(ownerLabels);
    if (access.isAdmin && payload?.owner_emails && typeof payload.owner_emails === "object") {
      for (const [rawId, rawEmail] of Object.entries(payload.owner_emails)) {
        const ownerId = String(rawId || "").trim().toLowerCase();
        const email = String(rawEmail || "").trim().toLowerCase();
        if (/^[a-f0-9]{64}$/.test(ownerId) && email && !resolvedOwnerLabels.has(ownerId)) {
          resolvedOwnerLabels.set(ownerId, email);
        }
      }
    }
    delete payload.owner_emails;
    const owners = access.isAdmin && Array.isArray(payload.owners)
      ? payload.owners.map((owner) => {
          const ownerId = String(owner?.owner_id || "").trim().toLowerCase();
          const count = Math.max(0, Number(owner?.count) || 0);
          const email = ownerId ? resolvedOwnerLabels.get(ownerId) || "" : "";
          return {
            ownerId: ownerId || "unassigned",
            count,
            email,
            label: email || (ownerId ? "Email chưa xác định" : "Chưa gán người dùng"),
          };
        })
      : [];
    const ownerLabelsById = new Map(owners.map((owner) => [owner.ownerId, owner.email || owner.label]));
    const jobs = (Array.isArray(payload.jobs) ? payload.jobs : []).filter((job) => access.isAdmin || job.owner_id === access.ownerId);
    return NextResponse.json({
      ...payload,
      image_credits_settled: imageCreditsSettled,
      seedance_credits_settled: seedanceCreditsSettled,
      owners,
      jobs: jobs.map((job) => {
        const ownerId = String(job?.owner_id || "").trim().toLowerCase();
        const safeJob = job?.billing ? {
          ...job,
          [job.media_type === "video" ? "seedance_credit" : "image_credit"]: {
            status: job.billing.status || "reserved",
            units: Math.max(1, Number(job.billing.quantity) || 1),
            chargeable: job.billing.chargeable !== false,
          },
        } : { ...job };
        delete safeJob.billing;
        if (!access.isAdmin) {
          delete safeJob.owner_id;
          delete safeJob.owner_email;
          return safeJob;
        }
        return {
          ...safeJob,
          owner_id: ownerId || "",
          owner_email: resolvedOwnerLabels.get(ownerId) || ownerLabelsById.get(ownerId || "unassigned") || "",
        };
      }),
    }, {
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
