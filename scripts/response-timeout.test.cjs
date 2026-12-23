const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const timeout = () => new DOMException("The operation was aborted due to timeout", "TimeoutError");

async function load(entry, fetch) {
  const context = vm.createContext({ fetch, AbortSignal, process: { env: {} } });
  const stubs = {
    "node:crypto": { default: require("node:crypto") },
    "next/server": { NextResponse: { json: (body, options = {}) => ({ body, status: options.status || 200 }) } },
    "@/lib/config": {
      appConfig: { gatewayApiKey: "test-key" },
      gatewayHeaders: () => ({}),
      gatewayAdminHeaders: () => ({}),
      gatewayEndpoint: (path) => "http://gateway.test" + path,
      maivideoEndpoint: (path) => "http://maivideo.test" + path,
      maivideoHeaders: () => ({}),
    },
  };
  const sourceModule = new vm.SourceTextModule(fs.readFileSync(path.join(root, entry), "utf8"), { context });
  await sourceModule.link(async (id) => {
    const exports = stubs[id];
    assert.ok(exports, `Unexpected dependency ${id}`);
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [name, value] of Object.entries(exports)) this.setExport(name, value);
    }, { context });
  });
  await sourceModule.evaluate();
  return sourceModule.namespace;
}

test("MaiVideo timeout while reading the body is returned as an access error", async () => {
  const api = await load("lib/task-access.js", async () => ({
    ok: true,
    text: async () => { throw timeout(); },
  }));
  const result = await api.resolveTaskAccess({});
  assert.equal(result.ok, false);
  assert.equal(result.status, 503);
  assert.match(result.error, /không phản hồi kịp thời/);
});

test("MaiVideo timeout before response headers is returned as an access error", async () => {
  const api = await load("lib/task-access.js", async () => { throw timeout(); });
  const result = await api.resolveTaskAccess({});
  assert.equal(result.ok, false);
  assert.equal(result.status, 503);
});

test("a valid MaiVideo response still resolves the current user", async () => {
  const api = await load("lib/task-access.js", async () => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({ user: { id: "user-1", role: "user" } }),
  }));
  const result = await api.resolveTaskAccess({});
  assert.equal(result.ok, true);
  assert.match(result.ownerId, /^[a-f0-9]{64}$/);
  assert.equal(result.isAdmin, false);
});

test("account GET and POST catch a timeout while reading the Gateway body", async () => {
  const api = await load("app/api/accounts/route.js", async () => ({
    ok: true,
    status: 200,
    text: async () => { throw timeout(); },
  }));
  for (const result of [
    await api.GET({}),
    await api.POST({ json: async () => ({ email: "test@example.com", password: "test" }) }),
  ]) {
    assert.equal(result.status, 503);
    assert.match(result.body.error, /Gateway không phản hồi kịp thời/);
  }
});

test("successful account responses keep their original status and payload", async () => {
  const api = await load("app/api/accounts/route.js", async () => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({ accounts: [{ name: "profile" }] }),
  }));
  const result = await api.GET({});
  assert.equal(result.status, 200);
  assert.equal(result.body.accounts[0].name, "profile");
});

test("account PATCH grants 180s verification timeout for flow_enabled=true", async () => {
  const seenTimeouts = [];
  const originalTimeout = AbortSignal.timeout;
  AbortSignal.timeout = (ms) => {
    seenTimeouts.push(ms);
    return originalTimeout.call(AbortSignal, ms);
  };
  try {
    const api = await load("app/api/accounts/[name]/route.js", async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ ok: true }),
    }));
    const flowResult = await api.PATCH(
      { json: async () => ({ flow_enabled: true }) },
      { params: Promise.resolve({ name: "profile-1" }) }
    );
    const noteResult = await api.PATCH(
      { json: async () => ({ note: "hello" }) },
      { params: Promise.resolve({ name: "profile-1" }) }
    );
    assert.equal(flowResult.status, 200);
    assert.equal(noteResult.status, 200);
    assert.deepEqual(seenTimeouts, [180000, 15000]);
  } finally {
    AbortSignal.timeout = originalTimeout;
  }
});
