import {
  commitSeedanceVideoCredits,
  releaseSeedanceVideoCredits,
} from "@/lib/maivideo-seedance-credit";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { taskOwnerHeaders } from "@/lib/task-access";

const settlementInFlight = new Set();
const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);

async function readPendingMuseVideoGroups(request, ownerId) {
  const owner = encodeURIComponent(ownerId);
  const response = await fetch(
    gatewayEndpoint(`/api/admin/muse/jobs/billing-pending?media_type=video&owner_id=${owner}&limit=40`),
    {
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(ownerId, request),
        ...gatewayAdminHeaders(request),
      },
      signal: AbortSignal.timeout(10000),
    },
  );
  if (!response.ok) throw new Error("Gateway không trả được danh sách credit video Muse đang chờ.");
  const payload = await response.json();
  return Array.isArray(payload?.groups) ? payload.groups : [];
}

async function persistMuseVideoSettlement({ request, ownerId, billingJobId, status }) {
  const response = await fetch(gatewayEndpoint("/api/admin/muse/jobs/credit-settlement"), {
    method: "POST",
    cache: "no-store",
    headers: {
      ...taskOwnerHeaders(ownerId, request),
      ...gatewayAdminHeaders(request),
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ billing_job_id: billingJobId, status, media_type: "video" }),
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error("Gateway chưa lưu trạng thái credit video Muse.");
}

async function settleMuseVideoGroup({ jobs, request, access }) {
  const rows = Array.isArray(jobs) ? jobs : [];
  const first = rows[0];
  const billing = first?.billing;
  if (!first || !billing?.reservation_id || !billing?.job_id) return false;
  if (!access.ownerId || String(billing.owner_id || first.owner_id || "") !== access.ownerId) return false;
  if (rows.some((job) => !TERMINAL_STATUSES.has(String(job?.status || "").toLowerCase()))) return false;

  const successfulUnits = rows.reduce((count, job) => (
    count + (
      String(job?.status || "").toLowerCase() === "completed"
      && String(job?.result_url || "").trim()
        ? 1
        : 0
    )
  ), 0);
  const nextStatus = successfulUnits > 0 ? "committed" : "released";
  const reservationKey = `muse-video:${billing.job_id}`;
  if (settlementInFlight.has(reservationKey)) return false;
  settlementInFlight.add(reservationKey);

  const reservation = {
    reservationId: String(billing.reservation_id),
    billingJobId: String(billing.job_id),
    quantity: Math.max(1, Number(billing.quantity) || rows.length || 1),
  };
  try {
    if (successfulUnits > 0) {
      await commitSeedanceVideoCredits({ request, reservation, successfulUnits });
    } else {
      const reason = rows.find((job) => job?.error)?.error || "Không có video Muse nào có file kết quả.";
      await releaseSeedanceVideoCredits({ request, reservation, reason });
    }
    await persistMuseVideoSettlement({
      request,
      ownerId: access.ownerId,
      billingJobId: reservation.billingJobId,
      status: nextStatus,
    });
    return true;
  } catch {
    // Leave Gateway billing reserved so a later queue poll retries the
    // idempotent commit or release using the same reservation.
    return false;
  } finally {
    settlementInFlight.delete(reservationKey);
  }
}

export async function settlePendingMuseVideoCredits(request, access) {
  if (!access?.ownerId) return 0;
  let groups;
  try {
    groups = await readPendingMuseVideoGroups(request, access.ownerId);
  } catch {
    return 0;
  }
  const candidates = groups
    .filter((group) => Array.isArray(group) && group.length && group.every((job) =>
      TERMINAL_STATUSES.has(String(job?.status || "").toLowerCase())
    ))
    .slice(0, 5);
  const results = await Promise.all(candidates.map((jobs) => settleMuseVideoGroup({ jobs, request, access })));
  return results.filter(Boolean).length;
}
