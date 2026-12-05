import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { getAdminOwnerLabels } from "@/lib/owner-directory";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";
import {
  commitSeedanceVideoCredits,
  releaseSeedanceVideoCredits,
} from "@/lib/maivideo-seedance-credit";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

async function settleFlowVideoCredit(job, request, access) {
  const billing = job?.billing;
  const status = String(job?.status || "").toLowerCase();
  if (!billing?.reservation_id) return job;

  const units = Math.max(1, Number(billing.quantity) || 1);
  const chargeable = billing.chargeable !== false;
  const settledStatus = String(billing.status || "").toLowerCase();
  if (["committed", "released"].includes(settledStatus)) {
    job.seedance_credit = { status: settledStatus, units, chargeable };
    delete job.billing;
    return job;
  }

  // Admin queue views can include other owners' jobs. Only the user's own
  // MaiVideo session may settle the reservation created under that owner.
  if (!access.ownerId || String(billing.owner_id || "") !== access.ownerId) {
    delete job.billing;
    return job;
  }

  const shouldCommit = status === "completed" && Boolean(String(job.result_url || "").trim());
  const shouldRelease = ["failed", "cancelled"].includes(status)
    || (status === "completed" && !String(job.result_url || "").trim());
  if (!shouldCommit && !shouldRelease) {
    delete job.billing;
    return job;
  }

  const reservation = {
    reservationId: String(billing.reservation_id),
    billingJobId: String(billing.job_id || ""),
    quantity: units,
  };
  const nextStatus = shouldCommit ? "committed" : "released";
  try {
    if (shouldCommit) {
      await commitSeedanceVideoCredits({ request, reservation });
    } else {
      await releaseSeedanceVideoCredits({
        request,
        reservation,
        reason: String(job.error || job.failure_code || "Flow không trả về video thành công").slice(0, 300),
      });
    }
  } catch (error) {
    job.seedance_credit = {
      status: shouldCommit ? "commit_pending" : "release_pending",
      units,
      chargeable,
      warning: error?.message || "MaiVideo chưa xác nhận quyết toán credit.",
    };
    delete job.billing;
    return job;
  }

  let persistenceWarning = "";
  try {
    const response = await fetch(gatewayEndpoint(
      `/api/admin/flow/videos/jobs/${encodeURIComponent(String(job.id))}/credit-settlement`
    ), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(String(billing.owner_id), request),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ status: nextStatus }),
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) persistenceWarning = "Không lưu được trạng thái quyết toán vào job Flow; hệ thống sẽ đối chiếu lại ở lần poll tiếp theo.";
  } catch {
    persistenceWarning = "Không lưu được trạng thái quyết toán vào job Flow; hệ thống sẽ đối chiếu lại ở lần poll tiếp theo.";
  }

  job.seedance_credit = {
    status: nextStatus,
    units,
    chargeable,
    ...(persistenceWarning ? { warning: persistenceWarning } : {}),
  };
  delete job.billing;
  return job;
}

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const requestUrl = new URL(request.url);
  const requestedLimit = Number(requestUrl.searchParams.get("limit") || 100);
  const limit = String(Math.min(Math.max(Number.isFinite(requestedLimit) ? requestedLimit : 100, 1), 200));
  const requestedOwner = requestUrl.searchParams.get("owner_id");
  let ownerId = access.ownerId;
  if (access.isAdmin && requestedOwner !== null) {
    if (requestedOwner === "all") ownerId = "";
    else if (requestedOwner === "me") ownerId = access.ownerId;
    else if (/^[a-f0-9]{64}$/i.test(requestedOwner)) ownerId = requestedOwner.toLowerCase();
    else return NextResponse.json({ error: "Người dùng không hợp lệ" }, { status: 400 });
  }

  try {
    const gatewayPath = `/api/admin/flow/videos/jobs?limit=${limit}${access.isAdmin ? "&include_owners=true" : ""}`;
    const [response, ownerLabels] = await Promise.all([
      fetch(gatewayEndpoint(gatewayPath), {
        cache: "no-store",
        headers: {
          ...taskOwnerHeaders(ownerId, request),
          ...gatewayAdminHeaders(request),
        },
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
      const settleCandidates = enrichedInput.filter((job) => {
        const status = String(job?.status || "").toLowerCase();
        return job?.billing?.reservation_id
          && String(job.billing.status || "").toLowerCase() === "reserved"
          && String(job.billing.owner_id || "") === access.ownerId
          && (["completed", "failed", "cancelled"].includes(status));
      }).slice(0, 5);
      const settledJobs = await Promise.all(settleCandidates.map((job) => settleFlowVideoCredit(job, request, access)));
      const settledById = new Map(settledJobs.map((job) => [String(job.id), job]));
      payload.jobs = enrichedInput.map((job) => {
        const settled = settledById.get(String(job?.id));
        const nextJob = settled ? { ...settled } : { ...job };
        if (!settled && nextJob?.billing) {
          nextJob.seedance_credit = {
            status: nextJob.billing.status || "reserved",
            units: Math.max(1, Number(nextJob.billing.quantity) || 1),
            chargeable: nextJob.billing.chargeable !== false,
          };
          delete nextJob.billing;
        }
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
