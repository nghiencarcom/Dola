import { maivideoEndpoint, maivideoHeaders } from "@/lib/config";
import { taskOwnerIdsForUser } from "@/lib/task-access";

const OWNER_DIRECTORY_CACHE_MS = 60_000;
let ownerDirectoryCache = { expiresAt: 0, labels: new Map() };
let ownerDirectoryRequest = null;

export function getAdminOwnerLabels(request) {
  if (ownerDirectoryCache.expiresAt > Date.now()) {
    return Promise.resolve(ownerDirectoryCache.labels);
  }
  if (ownerDirectoryRequest) return ownerDirectoryRequest;

  ownerDirectoryRequest = (async () => {
    try {
      const response = await fetch(maivideoEndpoint("/api/admin/users"), {
        cache: "no-store",
        headers: maivideoHeaders(request),
        signal: AbortSignal.timeout(5000),
      });
      if (!response.ok) throw new Error("MaiVideo user directory unavailable");
      const payload = await response.json();
      const users = Array.isArray(payload?.items) ? payload.items : [];
      const labels = new Map();
      for (const user of users) {
        const email = String(user?.email || "").trim().toLowerCase();
        if (!email) continue;
        for (const ownerId of taskOwnerIdsForUser(user).map((value) => value.toLowerCase())) {
          if (/^[a-f0-9]{64}$/.test(ownerId)) labels.set(ownerId, email);
        }
      }
      ownerDirectoryCache = { expiresAt: Date.now() + OWNER_DIRECTORY_CACHE_MS, labels };
      return labels;
    } catch {
      // Keep the last successful mapping so a temporary MaiVideo outage does
      // not turn the admin's owner filter back into opaque hashes.
      ownerDirectoryCache = {
        expiresAt: Date.now() + 10_000,
        labels: ownerDirectoryCache.labels,
      };
      return ownerDirectoryCache.labels;
    } finally {
      ownerDirectoryRequest = null;
    }
  })();
  return ownerDirectoryRequest;
}
