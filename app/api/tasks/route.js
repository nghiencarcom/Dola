import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { getAdminOwnerLabels } from "@/lib/owner-directory";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const GATEWAY_QUEUE_TIMEOUT_MS = 12_000;

function toIsoTimestamp(value) {
  const numeric = Number(value);
  const date = Number.isFinite(numeric) && numeric > 0
    ? new Date(numeric < 1e12 ? numeric * 1000 : numeric)
    : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

function decodeMetadata(value) {
  if (!value) return null;
  if (typeof value === "object") return value;
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function decodeReferences(value) {
  if (!value) return [];
  const values = Array.isArray(value)
    ? value
    : typeof value === "string"
      ? (() => {
          try {
            const parsed = JSON.parse(value);
            return Array.isArray(parsed) ? parsed : [];
          } catch {
            return [];
          }
        })()
      : [];
  return values
    .map((item) => String(item || "").trim())
    .filter((item) => /^https?:\/\//i.test(item))
    .slice(0, 30);
}

function decodeReferenceNames(value) {
  if (!value) return [];
  const values = Array.isArray(value)
    ? value
    : typeof value === "string"
      ? (() => {
          try {
            const parsed = JSON.parse(value);
            return Array.isArray(parsed) ? parsed : [];
          } catch {
            return [];
          }
        })()
      : [];
  return values.map((item) => String(item || "").trim()).slice(0, 30);
}

function normalizeTask(row, includeOwnerId = false, ownerEmailsById = null) {
  const status = String(row?.status || "unknown");
  const ratio = String(row?.ratio || "").trim();
  // A completed task has a valid output; older Gateway rows may still carry
  // the transient "still processing" message from the last poll window.
  const error = status === "completed" && (row?.video_url || row?.videoUrl)
    ? null
    : row?.error || null;
  const explicitFailureCode = row?.failure_code || row?.failureCode || null;
  const retryCount = Math.max(0, Number(row?.retry_count || row?.retryCount || 0) || 0);
  const rawReferenceMode = String(row?.reference_image_mode || row?.referenceImageMode || "").trim().toLowerCase();
  const referenceImageMode = rawReferenceMode === "sketch"
    || String(row?.prompt || "").toLowerCase().includes("[color restoration]")
    ? "sketch"
    : "none";
  const ownerId = includeOwnerId ? String(row?.owner_id || row?.ownerId || "").trim().toLowerCase() : "";
  const ownerEmail = includeOwnerId && ownerId && ownerEmailsById ? ownerEmailsById.get(ownerId) || "" : "";
  const conversationId = String(row?.conversation_id || row?.conversationId || "").trim();
  const validConversationId = /^\d{6,80}$/.test(conversationId) ? conversationId : null;
  return {
    id: String(row?.id || ""),
    status,
    model: row?.model || null,
    duration: Number(row?.duration || 0) || null,
    account: row?.account || null,
    ratio: ratio && ratio !== "default" ? ratio : null,
    prompt: row?.prompt || "",
    submittedAt: toIsoTimestamp(row?.submittedAt || row?.last_retry_at || row?.created_at || row?.createdAt),
    createdAt: toIsoTimestamp(row?.created_at || row?.createdAt),
    startedAt: toIsoTimestamp(row?.started_at || row?.startedAt),
    finishedAt: toIsoTimestamp(row?.finished_at || row?.finishedAt),
    updatedAt: toIsoTimestamp(row?.updated_at || row?.updatedAt),
    videoUrl: row?.video_url || row?.videoUrl || null,
    conversationId: validConversationId,
    chatUrl: row?.chat_url || row?.chatUrl || (validConversationId ? `https://www.dola.com/chat/${validConversationId}` : null),
    error,
    // Older Gateway rows recorded a polling timeout without a failure code;
    // classify that known error so the queue explains why recreate is useful.
    failureCode: explicitFailureCode || (typeof error === "string" && /No video generated within/i.test(error)
      ? "RENDER_TIMEOUT"
      : null),
    timings: decodeMetadata(row?.timings_json || row?.timings),
    retryOf: row?.retry_of || row?.retryOf || null,
    retryCount,
    videoMetadata: decodeMetadata(row?.video_metadata || row?.videoMetadata),
    referenceImages: decodeReferences(row?.reference_images || row?.referenceImages),
    referenceImageNames: decodeReferenceNames(row?.reference_image_names || row?.referenceImageNames),
    referenceImageMode,
    ...(includeOwnerId ? { ownerId: ownerId || null, ownerEmail: ownerEmail || null } : {}),
    provider: "gateway"
  };
}

function gatewayError(error) {
  const message = error?.name === "TimeoutError"
    ? "Gateway không phản hồi kịp thời"
    : "Không kết nối được Dola Gateway ở cổng 8200";
  return NextResponse.json({ error: message }, { status: 503 });
}

export async function GET(request) {
  const searchParams = new URL(request.url).searchParams;
  const rawLimit = Number(searchParams.get("limit") || 100);
  const limit = Math.min(Math.max(Number.isFinite(rawLimit) ? rawLimit : 100, 1), 500);
  const rawOffset = Number(searchParams.get("offset") || 0);
  const offset = Math.max(Number.isFinite(rawOffset) ? rawOffset : 0, 0);
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const scope = access.isAdmin ? "admin" : "user";
  const requestedOwner = String(searchParams.get("owner") || "me").trim();
  if (access.isAdmin && requestedOwner !== "me" && requestedOwner !== "all"
    && !/^[a-f0-9]{64}$/i.test(requestedOwner)) {
    return NextResponse.json(
      { error: "Bộ lọc user không hợp lệ" },
      { status: 400, headers: { "Cache-Control": "no-store" } }
    );
  }
  const ownerSelection = access.isAdmin ? requestedOwner.toLowerCase() : "me";
  const gatewayParams = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (access.isAdmin) {
    if (ownerSelection !== "all") {
      gatewayParams.set("owner_id", ownerSelection === "me" ? access.ownerId : ownerSelection);
    }
    if (offset === 0) gatewayParams.set("include_owners", "true");
  }
  const endpoint = access.isAdmin
    ? "/api/admin/tasks?" + gatewayParams.toString()
    : "/api/tasks?limit=" + limit + "&offset=" + offset;
  const headers = access.isAdmin
    ? gatewayAdminHeaders(request)
    : taskOwnerHeaders(access.ownerId, request);

  try {
    const [response, ownerLabels] = await Promise.all([
      fetch(gatewayEndpoint(endpoint), {
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(GATEWAY_QUEUE_TIMEOUT_MS)
      }),
      access.isAdmin
        ? getAdminOwnerLabels(request)
        : Promise.resolve(new Map())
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
        { error: payload.detail || payload.error || "Không đọc được hàng đợi từ Gateway" },
        { status: response.status, headers: { "Cache-Control": "no-store" } }
      );
    }
    const rows = Array.isArray(payload.tasks)
      ? payload.tasks
      : Array.isArray(payload.jobs)
        ? payload.jobs
        : null;
    if (!rows) {
      const receivedKeys = payload && typeof payload === "object"
        ? Object.keys(payload).slice(0, 8).join(", ")
        : typeof payload;
      return NextResponse.json(
        { error: `Gateway trả payload hàng đợi sai định dạng (nhận: ${receivedKeys || "rỗng"})` },
        { status: 502, headers: { "Cache-Control": "no-store" } }
      );
    }
    const totalValue = Number(payload.total);
    const total = Number.isFinite(totalValue) && totalValue >= 0
      ? totalValue
      : offset + rows.length;
    const hasMore = typeof payload.has_more === "boolean"
      ? payload.has_more
      : typeof payload.hasMore === "boolean"
        ? payload.hasMore
        : offset + rows.length < total;
    const mergedEmailByOwnerId = new Map(ownerLabels);
    if (access.isAdmin && payload?.owner_emails && typeof payload.owner_emails === "object") {
      for (const [rawId, rawEmail] of Object.entries(payload.owner_emails)) {
        const id = String(rawId || "").trim().toLowerCase();
        const email = String(rawEmail || "").trim().toLowerCase();
        if (/^[a-f0-9]{64}$/.test(id) && email && !mergedEmailByOwnerId.has(id)) {
          mergedEmailByOwnerId.set(id, email);
        }
      }
    }
    if (access.isAdmin && access.ownerId && access.user?.email && !mergedEmailByOwnerId.has(access.ownerId)) {
      mergedEmailByOwnerId.set(access.ownerId, String(access.user.email).trim().toLowerCase());
    }
    const ownersById = new Map();
    const ensureOwnerEntry = (rawOwnerId) => {
      const id = String(rawOwnerId || "").trim().toLowerCase();
      if (!/^[a-f0-9]{64}$/.test(id)) return null;
      let entry = ownersById.get(id);
      if (!entry) {
        entry = { ownerId: id, count: 0, flowCount: 0, museCount: 0 };
        ownersById.set(id, entry);
      }
      return entry;
    };
    for (const owner of Array.isArray(payload.owners) ? payload.owners : []) {
      const entry = ensureOwnerEntry(owner?.owner_id);
      if (entry) entry.count = Math.max(0, Number(owner?.count) || 0);
    }
    for (const owner of Array.isArray(payload.flow_owners) ? payload.flow_owners : []) {
      const entry = ensureOwnerEntry(owner?.owner_id);
      if (!entry) continue;
      entry.flowCount = Math.max(0, Number(owner?.count) || 0);
      const flowEmail = String(owner?.owner_email || "").trim().toLowerCase();
      if (flowEmail && !mergedEmailByOwnerId.has(entry.ownerId)) {
        mergedEmailByOwnerId.set(entry.ownerId, flowEmail);
      }
    }
    for (const owner of Array.isArray(payload.muse_owners) ? payload.muse_owners : []) {
      const entry = ensureOwnerEntry(owner?.owner_id);
      if (entry) entry.museCount = Math.max(0, Number(owner?.count) || 0);
    }
    if (access.isAdmin && !ownersById.has(access.ownerId)) {
      ownersById.set(access.ownerId, { ownerId: access.ownerId, count: 0, flowCount: 0, museCount: 0 });
    }
    const owners = access.isAdmin
      ? Array.from(ownersById.values())
          .map((owner) => {
            const email = mergedEmailByOwnerId.get(owner.ownerId) || "";
            const totalCount = owner.count + owner.flowCount + owner.museCount;
            return {
              ...owner,
              totalCount,
              email,
              label: email
                || (owner.ownerId === access.ownerId
                  ? String(access.user?.email || "Tôi (admin)")
                  : "User · " + owner.ownerId.slice(0, 8)),
            };
          })
          .sort((left, right) => right.totalCount - left.totalCount || left.label.localeCompare(right.label))
      : [];
    return NextResponse.json(
      {
        scope,
        ownerSelection,
        currentOwnerId: access.isAdmin ? access.ownerId : null,
        owners,
        jobs: rows.map((row) => normalizeTask(row, access.isAdmin, mergedEmailByOwnerId)).filter((job) => job.id),
        total,
        limit,
        offset,
        hasMore,
      },
      { headers: { "Cache-Control": "no-store, max-age=0" } }
    );
  } catch (error) {
    return gatewayError(error);
  }
}
