import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint, maivideoEndpoint, maivideoHeaders } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders, taskOwnerIdsForUser } from "@/lib/task-access";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

let ownerDirectoryCache = { expiresAt: 0, labels: new Map() };

async function ownerLabels(request) {
  if (ownerDirectoryCache.expiresAt > Date.now()) return ownerDirectoryCache.labels;
  try {
    const response = await fetch(maivideoEndpoint("/api/admin/users"), {
      cache: "no-store", headers: maivideoHeaders(request), signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error("MaiVideo user directory unavailable");
    const payload = await response.json();
    const labels = new Map();
    for (const user of Array.isArray(payload?.items) ? payload.items : []) {
      const email = String(user?.email || "").trim();
      if (email) for (const id of taskOwnerIdsForUser(user)) labels.set(id.toLowerCase(), email);
    }
    ownerDirectoryCache = { expiresAt: Date.now() + 60_000, labels };
  } catch {
    ownerDirectoryCache = { ...ownerDirectoryCache, expiresAt: Date.now() + 10_000 };
  }
  return ownerDirectoryCache.labels;
}

async function addOwnerEmails(payload, access, request) {
  if (!access.isAdmin || !Array.isArray(payload.items)) return payload;
  const labels = new Map(await ownerLabels(request));
  if (payload?.owner_emails && typeof payload.owner_emails === "object") {
    for (const [rawId, rawEmail] of Object.entries(payload.owner_emails)) {
      const ownerId = String(rawId || "").trim().toLowerCase();
      const email = String(rawEmail || "").trim().toLowerCase();
      if (/^[a-f0-9]{64}$/.test(ownerId) && email && !labels.has(ownerId)) {
        labels.set(ownerId, email);
      }
    }
  }
  const rest = { ...payload };
  delete rest.owner_emails;
  const owners = (Array.isArray(payload.owners) ? payload.owners : []).map((owner) => {
    const ownerId = String(owner.owner_id || "").trim().toLowerCase();
    const email = ownerId ? labels.get(ownerId) || "" : "";
    return { ownerId: ownerId || "unassigned", count: Number(owner.count) || 0,
      email, label: email || (ownerId ? "Email chưa xác định" : "Chưa gán người dùng") };
  });
  return { ...rest, owners, items: payload.items.map((item) => {
    const ownerId = String(item.job?.owner_id || "").trim().toLowerCase();
    const explicitEmail = String(item.job?.owner_email || "").trim().toLowerCase();
    return {
      ...item,
      job: { ...item.job, owner_email: explicitEmail || (ownerId ? labels.get(ownerId) || "" : "") },
    };
  }) };
}

export async function GET(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);
  const query = new URL(request.url).searchParams;
  const limit = Math.min(200, Math.max(1, Number.parseInt(query.get("limit"), 10) || 40));
  const offset = Math.max(0, Number.parseInt(query.get("offset"), 10) || 0);
  const ownerFilter = access.isAdmin ? String(query.get("owner_id") || "all").trim().toLowerCase() : "all";
  if (access.isAdmin && ownerFilter !== "all" && ownerFilter !== "unassigned" && !/^[a-f0-9]{64}$/.test(ownerFilter)) {
    return NextResponse.json({ error: "Người dùng không hợp lệ" }, { status: 400 });
  }
  const provider = String(query.get("provider") || "all").trim().toLowerCase();
  const status = String(query.get("status") || "all").trim().toLowerCase();
  const search = String(query.get("search") || "").trim().slice(0, 200);
  if (!["all", "muse", "flow"].includes(provider)) {
    return NextResponse.json({ error: "Nguồn lọc ảnh không hợp lệ" }, { status: 400 });
  }
  if (!["all", "active", "completed", "failed", "cancelled"].includes(status)) {
    return NextResponse.json({ error: "Trạng thái lọc ảnh không hợp lệ" }, { status: 400 });
  }
  const gatewayParams = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (provider !== "all") gatewayParams.set("provider", provider);
  if (status !== "all") gatewayParams.set("status", status);
  if (search) gatewayParams.set("search", search);
  if (access.isAdmin) {
    gatewayParams.set("admin_scope", "true");
    if (ownerFilter !== "all") gatewayParams.set("owner_filter", ownerFilter);
  }
  try {
    const response = await fetch(gatewayEndpoint(`/api/admin/images/history?${gatewayParams}`), {
      cache: "no-store",
      headers: { ...taskOwnerHeaders(access.ownerId, request), ...gatewayAdminHeaders(request) },
      signal: AbortSignal.timeout(10000),
    });
    if (response.status === 404) return NextResponse.json({ error: "Gateway cần được cập nhật để bảo vệ lịch sử theo người dùng." }, { status: 503 });
    const payload = await response.json();
    if (!response.ok) {
      return NextResponse.json({ error: payload.detail || "Không tải được lịch sử tạo ảnh" }, { status: response.status });
    }
    if (payload.scope_version !== 2) return NextResponse.json({ error: "Gateway cần khởi động lại để áp dụng quyền xem lịch sử theo người dùng." }, { status: 503 });
    // Existing Gateways cap each response at 100. Fetch the remainder from
    // the same API until they can be restarted with the larger limit.
    if (Array.isArray(payload.items)) {
      const items = [...payload.items];
      const total = Math.max(0, Number(payload.total) || 0);
      while (items.length < limit && offset + items.length < total) {
        gatewayParams.set("limit", String(limit - items.length));
        gatewayParams.set("offset", String(offset + items.length));
        const next = await fetch(gatewayEndpoint(`/api/admin/images/history?${gatewayParams}`), {
          cache: "no-store",
          headers: { ...taskOwnerHeaders(access.ownerId, request), ...gatewayAdminHeaders(request) },
          signal: AbortSignal.timeout(10000),
        });
        const nextPayload = await next.json();
        if (!next.ok || nextPayload.scope_version !== 2 || !Array.isArray(nextPayload.items)) throw new Error("Không tải đủ lịch sử tạo ảnh");
        if (!nextPayload.items.length) break;
        items.push(...nextPayload.items);
      }
      return NextResponse.json(await addOwnerEmails({
        ...payload,
        items,
        limit,
      }, access, request), { headers: { "Cache-Control": "no-store" } });
    }
    return NextResponse.json(payload, { headers: { "Cache-Control": "no-store" } });
  } catch {
    return NextResponse.json({ error: "Không kết nối được Dola Gateway để tải lịch sử ảnh." }, { status: 503 });
  }
}
