import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { getAdminOwnerLabels } from "@/lib/owner-directory";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const requestUrl = new URL(request.url);
  const requestedLimit = Number(requestUrl.searchParams.get("limit") || 100);
  const limit = String(Math.min(Math.max(Number.isFinite(requestedLimit) ? requestedLimit : 100, 1), 500));
  const requestedOffset = Number(requestUrl.searchParams.get("offset") || 0);
  const offset = String(Math.max(Number.isFinite(requestedOffset) ? Math.floor(requestedOffset) : 0, 0));
  const requestedOwner = requestUrl.searchParams.get("owner_id");
  let ownerId = access.ownerId;
  if (access.isAdmin && requestedOwner !== null) {
    if (requestedOwner === "all") ownerId = "";
    else if (requestedOwner === "me") ownerId = access.ownerId;
    else if (/^[a-f0-9]{64}$/i.test(requestedOwner)) ownerId = requestedOwner.toLowerCase();
    else return NextResponse.json({ error: "Người dùng không hợp lệ" }, { status: 400 });
  }

  try {
    const compact = requestUrl.searchParams.get("compact") === "1"
      || requestUrl.searchParams.get("compact") === "true";
    const includeOwners = access.isAdmin && requestUrl.searchParams.get("include_owners") !== "0"
      && requestUrl.searchParams.get("include_owners") !== "false";
    const gatewayParams = new URLSearchParams({ limit, offset });
    const requestedStatus = String(requestUrl.searchParams.get("status") || "").trim().toLowerCase();
    if (["all", "processing", "completed", "cancelled", "failed", "queued", "submitting", "active"].includes(requestedStatus) && requestedStatus !== "all") {
      gatewayParams.set("status", requestedStatus);
    }
    const dateFrom = String(requestUrl.searchParams.get("date_from") || "").trim();
    const dateTo = String(requestUrl.searchParams.get("date_to") || "").trim();
    if (/^\d{4}-\d{2}-\d{2}$/.test(dateFrom)) gatewayParams.set("date_from", dateFrom);
    if (/^\d{4}-\d{2}-\d{2}$/.test(dateTo)) gatewayParams.set("date_to", dateTo);
    const search = String(requestUrl.searchParams.get("search") || "").trim().slice(0, 200);
    if (search) gatewayParams.set("search", search);
    if (includeOwners) gatewayParams.set("include_owners", "true");
    if (compact) gatewayParams.set("compact", "true");
    const gatewayPath = `/api/admin/flow/videos/jobs?${gatewayParams.toString()}`;
    const [response, ownerLabels] = await Promise.all([
      fetch(gatewayEndpoint(gatewayPath), {
        cache: "no-store",
        headers: {
          ...taskOwnerHeaders(ownerId, request),
          ...gatewayAdminHeaders(request),
        },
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
      const message = payload.detail || payload.error || "Không tải được hàng đợi video Google Flow";
      return NextResponse.json({ error: message }, { status: response.status });
    }
    const adminSelfEmail = String(access.user?.email || "").trim().toLowerCase();
    const resolveFlowOwnerEmail = (rowOwnerId, rowOwnerEmail = "") => {
      const normalizedId = String(rowOwnerId || "").trim().toLowerCase();
      const explicitEmail = String(rowOwnerEmail || "").trim().toLowerCase();
      if (explicitEmail) return explicitEmail;
      if (normalizedId && ownerLabels.has(normalizedId)) return ownerLabels.get(normalizedId);
      if (normalizedId && normalizedId === access.ownerId && adminSelfEmail) return adminSelfEmail;
      return "";
    };
    if (Array.isArray(payload.jobs)) {
      const enrichedInput = payload.jobs.map((job) => ({
        ...job,
        ...(access.isAdmin ? {
          owner_id: String(job?.owner_id || job?.billing?.owner_id || "").trim().toLowerCase(),
          owner_email: resolveFlowOwnerEmail(
            job?.owner_id || job?.billing?.owner_id || "",
            job?.owner_email
          ),
        } : {}),
      }));
      payload.jobs = enrichedInput.map((job) => {
        const nextJob = { ...job };
        delete nextJob.billing;
        delete nextJob.seedance_credit;
        if (!access.isAdmin) {
          delete nextJob.owner_id;
          delete nextJob.owner_email;
        }
        return nextJob;
      });
    }
    if (access.isAdmin && Array.isArray(payload.owners)) {
      payload.owners = payload.owners
        .filter((owner) => /^[a-f0-9]{64}$/i.test(String(owner?.owner_id || "")))
        .map((owner) => {
          const id = String(owner.owner_id).trim().toLowerCase();
          const email = resolveFlowOwnerEmail(id, owner?.owner_email);
          return {
            ownerId: id,
            count: Math.max(0, Number(owner?.count) || 0),
            email,
            label: email || "User · " + id.slice(0, 8),
          };
        });
    } else {
      delete payload.owners;
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch {
    return NextResponse.json({ error: "Không kết nối được Dola Gateway ở cổng 8200" }, { status: 503 });
  }
}
