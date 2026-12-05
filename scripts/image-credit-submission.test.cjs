const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const flowRoute = "app/api/flow/images/generations/route.js";
const retryRoute = "app/api/muse/jobs/[taskId]/retry/route.js";
const taskId = "muse_" + "a".repeat(32);
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });
const request = (body, authenticated = true) => ({
  json: async () => body,
  headers: { get: (name) => authenticated && name === "x-maivideo-auth-token" ? "user-session" : null },
});

// Execute the actual server routes and billing adapter with mocked external
// services. No real account, credit balance, or generation job is modified.
async function loadModule(entry, fetch) {
  const context = vm.createContext({ fetch, AbortSignal, setTimeout });
  const cache = new Map();
  const stubs = {
    "next/server": { NextResponse: { json: (body, options = {}) => ({ body, status: options.status || 200 }) } },
    "node:crypto": { default: require("node:crypto") },
    "@/lib/config": {
      gatewayEndpoint: (url) => "https://gateway.test" + url,
      maivideoEndpoint: (url) => "https://billing.test" + url,
      gatewayAdminHeaders: () => ({}),
    },
    "@/lib/task-access": {
      resolveTaskAccess: async () => ({ ok: true, ownerId: "owner", user: {}, isAdmin: false }),
      taskAccessErrorResponse: () => { throw new Error("Unexpected access rejection"); },
      taskOwnerHeaders: () => ({ "X-Dola-Owner": "owner" }),
    },
    "@/lib/maivideo-image-generation": {
      createPencilSketches: async () => [],
      MaiVideoImageGenerationError: class extends Error {},
    },
  };
  async function moduleFor(id) {
    if (cache.has(id)) return cache.get(id);
    let mod;
    if (stubs[id]) {
      const exports = stubs[id];
      mod = new vm.SyntheticModule(Object.keys(exports), function () {
        for (const [name, value] of Object.entries(exports)) this.setExport(name, value);
      }, { context });
    } else {
      const file = id.startsWith("@/") ? id.slice(2) + ".js" : id;
      mod = new vm.SourceTextModule(fs.readFileSync(path.join(root, file), "utf8"), { context });
    }
    cache.set(id, mod);
    await mod.link(moduleFor);
    return mod;
  }
  const mod = await moduleFor(entry);
  await mod.evaluate();
  return mod.namespace;
}

function services(overrides = {}) {
  const calls = [];
  const fetch = async (url, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({ url, body, method: options.method });
    if (url.endsWith("/reserve")) {
      if (overrides.reserve) return overrides.reserve(body, options);
      assert.equal(options.headers.Authorization, "Bearer user-session");
      return json({ reservation_id: "hold-1", status: "reserved" });
    }
    if (url.endsWith("/commit")) return overrides.commit?.() || json({ status: "committed" });
    if (url.endsWith("/release")) return overrides.release?.() || json({ status: "released" });
    if (url.endsWith("/details")) return json({ media_type: overrides.mediaType || "image", ratio: "1:1" });
    if (overrides.gateway) return overrides.gateway();
    return json({ id: "new-job", summary: { accepted: 2 } }, 202);
  };
  return { calls, fetch };
}

test("Flow image rejects multi-prompt batch and empty prompt before Gateway", async () => {
  const service = services();
  const route = await loadModule(flowRoute, service.fetch);
  assert.equal((await route.POST(request({ prompts: ["one", "two"] }))).status, 422);
  assert.equal((await route.POST(request({ prompt: "" }))).status, 422);
  assert.equal(service.calls.length, 0);
});

test("Flow image submission skips credit reserve and strips billing fields", async () => {
  const service = services();
  const route = await loadModule(flowRoute, service.fetch);
  const result = await route.POST(
    request({
      prompt: "A quiet lake at sunrise",
      ratio: "1:1",
      billing_reservation_id: "spoofed",
      billing_job_id: "spoofed-job",
      billing_quantity: 5,
      billing_chargeable: true,
    }, false),
  );
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 1);
  assert.equal(service.calls[0].url, "https://gateway.test/api/admin/flow/images/generations");
  assert.equal(service.calls[0].body.prompt, "A quiet lake at sunrise");
  assert.equal(service.calls[0].body.billing_reservation_id, undefined);
  assert.equal(service.calls[0].body.billing_job_id, undefined);
  assert.equal(service.calls[0].body.billing_quantity, undefined);
  assert.equal(service.calls[0].body.billing_chargeable, undefined);
  assert.equal(result.body.image_credit, undefined);
});

test("Flow image submission propagates Gateway error and returns 503 on outage", async () => {
  const rejected = services({ gateway: () => json({ detail: "No available profiles" }, 409) });
  const rejectedRoute = await loadModule(flowRoute, rejected.fetch);
  const rejectedResult = await rejectedRoute.POST(request({ prompt: "image" }, false));
  assert.equal(rejectedResult.status, 409);
  assert.equal(rejected.calls.length, 1);
  assert.equal(rejectedResult.body.image_credit, undefined);

  const offline = services({ gateway: () => { throw new Error("response lost"); } });
  const offlineRoute = await loadModule(flowRoute, offline.fetch);
  const offlineResult = await offlineRoute.POST(request({ prompt: "image" }, false));
  assert.equal(offlineResult.status, 503);
  assert.equal(offline.calls.length, 1);
  assert.equal(offlineResult.body.image_credit, undefined);
});

test("Muse image recreation skips credit reserve and retries directly on Gateway", async () => {
  const service = services({ mediaType: "image" });
  const route = await loadModule(retryRoute, service.fetch);
  const result = await route.POST(request({}, false), { params: Promise.resolve({ taskId }) });
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 2);
  assert.ok(service.calls[0].url.endsWith("/details"));
  assert.ok(service.calls[1].url.endsWith("/retry"));
  assert.equal(result.body.image_credit, undefined);
});

test("Muse video recreation does not consume image credit", async () => {
  const service = services({ mediaType: "video" });
  const route = await loadModule(retryRoute, service.fetch);
  const result = await route.POST(request({}, false), { params: Promise.resolve({ taskId }) });
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 2);
  assert.ok(service.calls[1].url.endsWith("/retry"));
});

test("Muse original image submission skips credit reserve and sends directly to Gateway", async () => {
  const service = services();
  const submission = await loadModule("lib/muse-submission.js", service.fetch);
  const result = await submission.handleMuseSubmission(
    request({ media_type: "image", prompt: "A glass greenhouse", ratio: "1:1" }, false),
    { single: true },
  );
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 1);
  assert.equal(service.calls[0].url, "https://gateway.test/api/admin/muse/generations");
  assert.equal(service.calls[0].body.billing_reservation_id, undefined);
  assert.equal(result.body.image_credit, undefined);
});

test("Muse original image submission returns 503 on Gateway outage without credit hold", async () => {
  const service = services({ gateway: () => { throw new Error("response lost"); } });
  const submission = await loadModule("lib/muse-submission.js", service.fetch);
  const result = await submission.handleMuseSubmission(
    request({ media_type: "image", prompt: "image" }, false),
    { single: true },
  );
  assert.equal(result.status, 503);
  assert.equal(result.body.image_credit, undefined);
  assert.equal(service.calls.length, 1);
});

test("Muse video submission skips credit reserve and sends directly to Gateway", async () => {
  const service = services();
  const submission = await loadModule("lib/muse-submission.js", service.fetch);
  const result = await submission.handleMuseSubmission(
    request({ media_type: "video", prompt: "A misty mountain lake", duration: 10, ratio: "16:9" }, false),
    { single: true },
  );
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 1);
  assert.equal(service.calls[0].url, "https://gateway.test/api/admin/muse/generations");
  assert.equal(service.calls[0].body.billing_reservation_id, undefined);
  assert.equal(result.body.seedance_credit, undefined);
});

test("Flow video submission skips credit reserve and sends directly to Gateway", async () => {
  const service = services();
  const route = await loadModule("app/api/flow/videos/generations/route.js", service.fetch);
  const result = await route.POST(
    request({ prompt: "A misty mountain lake", duration: 8, resolution: "720p", ratio: "16:9" }, false),
  );
  assert.equal(result.status, 202);
  assert.equal(service.calls.length, 1);
  assert.equal(service.calls[0].url, "https://gateway.test/api/admin/flow/videos/generations");
  assert.equal(service.calls[0].body.billing_reservation_id, undefined);
  assert.equal(result.body.seedance_credit, undefined);
});
