import {
  commitImageCredits,
  releaseImageCredits,
} from "@/lib/maivideo-image-credit";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { taskOwnerHeaders } from "@/lib/task-access";

const settlementInFlight = new Set();

async function readGatewayPayload(path, request, ownerId) {
  const response = await fetch(gatewayEndpoint(path), {
    cache: "no-store",
    headers: {
      ...taskOwnerHeaders(ownerId, request),
      ...gatewayAdminHeaders(request),
    },
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error("Gateway không trả được danh sách billing ảnh đang chờ.");
  return response.json();
}

async function persistSettlement(kind, job, request, ownerId, status) {
  const path = kind === "muse"
    ? "/api/admin/muse/jobs/credit-settlement"
    : `/api/admin/flow/images/jobs/${encodeURIComponent(String(job.id))}/credit-settlement`;
  const body = kind === "muse"
    ? { billing_job_id: job.billing.job_id, status }
    : { status };
  const response = await fetch(gatewayEndpoint(path), {
    method: "POST",
    cache: "no-store",
    headers: {
      ...taskOwnerHeaders(ownerId, request),
      ...gatewayAdminHeaders(request),
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error("Gateway chưa lưu trạng thái billing ảnh.");
}

async function settleReservation({ kind, jobs, request, access }) {
  const rows = Array.isArray(jobs) ? jobs : [];
  const first = rows[0];
  const billing = kind === "muse" ? first?.billing : first?.billing;
  if (!first || !billing?.reservation_id || !billing?.job_id) return false;
  if (!access.ownerId || String(billing.owner_id || first.owner_id || "") !== access.ownerId) return false;

  const terminalStatuses = new Set(["completed", "failed", "cancelled"]);
  if (rows.some((job) => !terminalStatuses.has(String(job?.status || "").toLowerCase()))) return false;

  const successUnits = rows.reduce((count, job) => (
    count + (String(job?.status || "").toLowerCase() === "completed" && String(job?.result_url || "").trim() ? 1 : 0)
  ), 0);
  const nextStatus = successUnits > 0 ? "committed" : "released";
  const reservationKey = `${kind}:${billing.job_id}`;
  if (settlementInFlight.has(reservationKey)) return false;
  settlementInFlight.add(reservationKey);

  const reservation = {
    reservationId: String(billing.reservation_id),
    billingJobId: String(billing.job_id),
    quantity: Math.max(1, Number(billing.quantity) || rows.length || 1),
  };
  try {
    if (successUnits > 0) {
      await commitImageCredits({ request, reservation, successfulUnits: successUnits });
    } else {
      const reason = rows.find((job) => job?.error)?.error || "Không có ảnh nào được tạo thành công.";
      await releaseImageCredits({ request, reservation, reason });
    }
    await persistSettlement(kind, first, request, access.ownerId, nextStatus);
    return true;
  } catch {
    // Keep the reservation pending in Gateway. The next image history poll
    // retries the same idempotent commit/release operation.
    return false;
  } finally {
    settlementInFlight.delete(reservationKey);
  }
}

export async function settlePendingImageCredits(request, access) {
  if (!access?.ownerId) return;
  const owner = encodeURIComponent(access.ownerId);
  const [musePayload, flowPayload] = await Promise.allSettled([
    readGatewayPayload(`/api/admin/muse/jobs/billing-pending?media_type=image&owner_id=${owner}&limit=40`, request, access.ownerId),
    readGatewayPayload("/api/admin/flow/images/jobs/billing-pending?limit=200", request, access.ownerId),
  ]);

  const museGroups = musePayload.status === "fulfilled" && Array.isArray(musePayload.value?.groups)
    ? musePayload.value.groups
    : [];
  const flowJobs = flowPayload.status === "fulfilled" && Array.isArray(flowPayload.value?.jobs)
    ? flowPayload.value.jobs
    : [];
  const candidates = [
    ...museGroups.filter((group) => Array.isArray(group) && group.length && group.every((job) =>
      ["completed", "failed", "cancelled"].includes(String(job?.status || "").toLowerCase())
    )).slice(0, 3).map((jobs) => ({ kind: "muse", jobs })),
    ...flowJobs.filter((job) => ["completed", "failed", "cancelled"].includes(String(job?.status || "").toLowerCase()))
      .slice(0, 5).map((job) => ({ kind: "flow", jobs: [job] })),
  ].slice(0, 5);
  const results = await Promise.all(candidates.map(({ kind, jobs }) => settleReservation({ kind, jobs, request, access })));
  return results.filter(Boolean).length;
}
