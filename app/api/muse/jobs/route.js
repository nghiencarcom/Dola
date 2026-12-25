import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { getAdminOwnerLabels } from "@/lib/owner-directory";
import { resolveTaskAccess, taskAccessErrorResponse } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const requestUrl = new URL(request.url);
  const params = new URLSearchParams();
  if (requestUrl.searchParams.get("limit")) params.set("limit", requestUrl.searchParams.get("limit"));
  if (requestUrl.searchParams.get("offset")) params.set("offset", requestUrl.searchParams.get("offset"));
  if (requestUrl.searchParams.get("batch_id")) params.set("batch_id", requestUrl.searchParams.get("batch_id"));
  if (!access.isAdmin) params.set("owner_id", access.ownerId);
  else {
    const requestedOwner = String(requestUrl.searchParams.get("owner_id") || "").trim().toLowerCase();
    if (requestedOwner && requestedOwner !== "all") {
      if (requestedOwner === "me") params.set("owner_id", access.ownerId);
      else if (requestedOwner === "unassigned" || /^[a-f0-9]{64}$/.test(requestedOwner)) {
        params.set("owner_id", requestedOwner);
      } else {
        return NextResponse.json({ error: "Người dùng không hợp lệ" }, { status: 400 });
      }
    }
  }
  if (["image", "video"].includes(requestUrl.searchParams.get("media_type"))) {
    params.set("media_type", requestUrl.searchParams.get("media_type"));
  }
  const requestedStatus = String(requestUrl.searchParams.get("status") || "").trim().toLowerCase();
  if (["all", "processing", "completed", "cancelled", "failed", "queued", "submitting", "active"].includes(requestedStatus) && requestedStatus !== "all") {
    params.set("status", requestedStatus);
  }
  const dateFrom = String(requestUrl.searchParams.get("date_from") || "").trim();
  const dateTo = String(requestUrl.searchParams.get("date_to") || "").trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(dateFrom)) params.set("date_from", dateFrom);
  if (/^\d{4}-\d{2}-\d{2}$/.test(dateTo)) params.set("date_to", dateTo);
  const search = String(requestUrl.searchParams.get("search") || "").trim().slice(0, 200);
  if (search) params.set("search", search);
  const compact = requestUrl.searchParams.get("compact") === "1"
    || requestUrl.searchParams.get("compact") === "true";
  if (compact) params.set("compact", "true");
  const includeOwners = access.isAdmin && (requestUrl.searchParams.get("include_owners") === "1"
    || requestUrl.searchParams.get("include_owners") === "true");
  if (includeOwners) params.set("include_owners", "true");
  try {
    const [response, ownerLabels] = await Promise.all([
      fetch(gatewayEndpoint("/api/admin/muse/jobs" + (params.size ? "?" + params.toString() : "")), {
        cache: "no-store",
        headers: gatewayAdminHeaders(request),
        signal: AbortSignal.timeout(15000),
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
      owners,
      jobs: jobs.map((job) => {
        const ownerId = String(job?.owner_id || "").trim().toLowerCase();
        const safeJob = { ...job };
        delete safeJob.billing;
        delete safeJob.image_credit;
        delete safeJob.seedance_credit;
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
