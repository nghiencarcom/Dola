import crypto from "node:crypto";
import {
  appConfig,
  gatewayHeaders,
  maivideoEndpoint,
  maivideoHeaders
} from "@/lib/config";

const OWNER_HEADER = "X-Dola-Owner";

function accessError(status, message) {
  return { ok: false, status, error: message };
}

function stableUserIdentities(user) {
  const candidates = [
    user?.id,
    user?.user_id,
    user?.email,
    user?.session_id
  ];
  return [...new Set(candidates
    .map((value) => String(value || "").trim().toLowerCase())
    .filter(Boolean))];
}

function stableUserIdentity(user) {
  return stableUserIdentities(user)[0] || "";
}

function taskOwnerIdForIdentity(identity) {
  if (!identity) return "";
  return crypto
    .createHmac("sha256", ownerSecret())
    .update("maivideo:" + identity)
    .digest("hex");
}

export function taskOwnerIdsForUser(user) {
  return stableUserIdentities(user).map(taskOwnerIdForIdentity);
}

export function taskOwnerIdForUser(user) {
  return taskOwnerIdsForUser(user)[0] || "";
}

function ownerSecret() {
  // The secret never leaves the Studio server. Reusing the internal Gateway
  // API key keeps existing local setups working; deployments can override it
  // with a dedicated DOLA_TASK_OWNER_SECRET.
  return String(
    process.env.DOLA_TASK_OWNER_SECRET
      || appConfig.gatewayApiKey
      || appConfig.gatewayAdminKey
      || "dola-task-owner-v1"
  );
}

export function taskOwnerHeaders(ownerId, request, ownerEmail = "") {
  const headers = { ...gatewayHeaders(request) };
  if (ownerId) {
    headers[OWNER_HEADER] = ownerId;
    const normalizedEmail = String(ownerEmail || "").trim().toLowerCase();
    if (normalizedEmail) {
      headers["X-Dola-Owner-Email"] = normalizedEmail;
    }
    const internalSecret = String(
      appConfig.gatewayAdminKey
        || appConfig.gatewayApiKey
        || process.env.DOLA_TASK_OWNER_SECRET
        || ""
    ).trim();
    if (internalSecret) {
      headers["X-Dola-Internal-Signature"] = crypto
        .createHmac("sha256", internalSecret)
        .update("dola-studio-owner:" + ownerId)
        .digest("hex");
    }
  }
  return headers;
}

const TASK_ACCESS_CACHE_TTL_MS = 15_000;
const TASK_ACCESS_CACHE_MAX_ENTRIES = 200;
const taskAccessCache = new Map();
const taskAccessInFlight = new Map();

function taskAccessCacheKey(request) {
  const token = String(request?.headers?.get?.("x-maivideo-auth-token") || "").trim();
  const sessionId = String(request?.headers?.get?.("x-maivideo-session-id") || "").trim();
  const auth = String(request?.headers?.get?.("authorization") || "").trim();
  const cookie = String(request?.headers?.get?.("cookie") || "").trim();
  const raw = `${token}|${sessionId}|${auth}|${cookie}`;
  if (raw === "|||") return "";
  return crypto.createHash("sha256").update(raw).digest("hex");
}

function pruneTaskAccessCache(now = Date.now()) {
  for (const [key, entry] of taskAccessCache.entries()) {
    if (entry.expiresAt <= now) taskAccessCache.delete(key);
  }
  while (taskAccessCache.size > TASK_ACCESS_CACHE_MAX_ENTRIES) {
    const oldest = taskAccessCache.keys().next().value;
    if (!oldest) break;
    taskAccessCache.delete(oldest);
  }
}

export function invalidateTaskAccessCache(request) {
  const key = taskAccessCacheKey(request);
  if (key) taskAccessCache.delete(key);
}

export async function resolveTaskAccess(request) {
  const cacheKey = taskAccessCacheKey(request);
  const now = Date.now();
  if (cacheKey) {
    const cached = taskAccessCache.get(cacheKey);
    if (cached && cached.expiresAt > now) {
      return cached.value;
    }
    const existing = taskAccessInFlight.get(cacheKey);
    if (existing) {
      return existing;
    }
  }

  const runLookup = async () => {
    let response;
    let raw;
    try {
      response = await fetch(maivideoEndpoint("/api/auth/me"), {
        cache: "no-store",
        headers: maivideoHeaders(request),
        // MaiVideo can take several seconds under load; a short auth timeout
        // rejects Muse submissions before credit reservation or Gateway intake.
        signal: AbortSignal.timeout(20_000)
      });
      // The response headers can arrive before its body. Keep reading inside
      // this try block so an abort while streaming is handled like fetch errors.
      raw = await response.text();
    } catch (error) {
      return accessError(
        503,
        error?.name === "TimeoutError"
          ? "MaiVideo không phản hồi kịp thời"
          : "Không kết nối được MaiVideo để xác định người dùng"
      );
    }

    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = {};
    }
    if (!response.ok || !payload?.user) {
      return accessError(
        response.status === 401 ? 401 : response.status || 503,
        response.status === 401
          ? "Vui lòng đăng nhập MaiVideo để xem hàng đợi"
          : "Không xác định được phiên MaiVideo"
      );
    }

    const user = payload.user;
    const identity = stableUserIdentity(user);
    if (!identity) return accessError(401, "Phiên MaiVideo không có định danh người dùng");

    const ownerId = taskOwnerIdForUser(user);
    const result = {
      ok: true,
      user,
      ownerId,
      isAdmin: String(user.role || "").trim().toLowerCase() === "admin"
    };
    if (cacheKey) {
      pruneTaskAccessCache();
      taskAccessCache.set(cacheKey, {
        expiresAt: Date.now() + TASK_ACCESS_CACHE_TTL_MS,
        value: result,
      });
    }
    return result;
  };

  if (!cacheKey) return runLookup();
  const promise = runLookup().finally(() => {
    taskAccessInFlight.delete(cacheKey);
  });
  taskAccessInFlight.set(cacheKey, promise);
  return promise;
}

export function taskAccessErrorResponse(NextResponse, access) {
  return NextResponse.json(
    { error: access?.error || "Không xác định được quyền truy cập hàng đợi" },
    { status: access?.status || 401, headers: { "Cache-Control": "no-store" } }
  );
}
