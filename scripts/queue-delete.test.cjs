const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../components/studio-shell.js"), "utf8");
function functionSource(start, end) {
  return source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
}

function harness(jobs, fetch) {
  const state = { jobs, keys: jobs.map((job) => `${job.source}:${job.id}`), notice: "", error: "", busy: false };
  const updateJobs = (provider) => (update) => {
    state.jobs = state.jobs.filter((job) => job.source !== provider)
      .concat(update(state.jobs.filter((job) => job.source === provider)));
  };
  const context = vm.createContext({
    AbortSignal, fetch,
    window: { confirm: () => true },
    accountAdminKey: "admin-test",
    mediaHeaders: () => ({ Accept: "application/json", "Content-Type": "application/json", "X-MaiVideo-Auth-Token": "token-test", "X-MaiVideo-Session-ID": "session-test" }),
    jobsBulkDeleting: false, jobsCancelling: false, selectedQueueJobs: jobs,
    isActiveJobStatus: (status) => ["queued", "processing", "submitting"].includes(status),
    setJobsBulkDeleting: (value) => { state.busy = value; },
    setNotice: (value) => { state.notice = value; },
    setError: (value) => { state.error = value; },
    setJobs: updateJobs("dola"), setMuseQueueJobs: updateJobs("muse"), setFlowVideoJobs: updateJobs("flow"),
    setSelectedJobIds: () => {},
    setSelectedQueueJobKeys: (update) => { state.keys = update(state.keys); },
    readJsonResponse: async (response) => JSON.parse(await response.text()),
  });
  vm.runInContext(
    functionSource("function isQueueJobBulkSelectable(", "function isProviderRejectedJob(")
    + functionSource("  async function postTaskIdsInChunks(", "  async function deleteSelectedJobs(")
    + functionSource("  async function deleteSelectedQueueJobs(", "  async function cancelSelectedJobs("), context);
  return { state, context };
}
function response(payload, ok = true) {
  return { ok, text: async () => JSON.stringify(payload) };
}

test("Seedance deletion and cancellation send the current MaiVideo session", async () => {
  const calls = [];
  const { context } = harness([], async (url, options) => {
    calls.push({ url, options });
    return response({ deleted: ["seedance-1"], cancelled: ["seedance-1"] });
  });
  for (const url of ["/api/tasks/bulk-delete", "/api/tasks/cancel"]) {
    await context.postTaskIdsInChunks(url, ["seedance-1"], "Đang xử lý");
  }
  assert.equal(calls.length, 2);
  for (const { options } of calls) {
    assert.equal(options.headers["X-MaiVideo-Auth-Token"], "token-test");
    assert.equal(options.headers["X-MaiVideo-Session-ID"], "session-test");
    assert.equal(options.headers["X-Gateway-Admin-Key"], "admin-test");
  }
});

for (const provider of ["muse", "flow"]) {
  test(`${provider}: deleting 450 selected jobs respects the API limit`, async () => {
    const jobs = Array.from({ length: 450 }, (_, index) => ({ source: provider, id: `${provider}-${index}`, status: "failed" }));
    const batches = [];
    const { context, state } = harness(jobs, async (url, options) => {
      assert.equal(url, `/api/${provider === "muse" ? "muse" : "flow/videos"}/jobs/bulk-delete`);
      const body = JSON.parse(options.body);
      if (provider === "muse") assert.equal(body.media_type, "video");
      const ids = body[provider === "muse" ? "task_ids" : "ids"];
      batches.push(ids);
      return response({ deleted: ids });
    });
    await context.deleteSelectedQueueJobs();
    assert.deepEqual(batches.map((ids) => ids.length), [200, 200, 50]);
    assert.deepEqual(batches.flat(), jobs.map((job) => job.id));
    assert.equal(state.jobs.length, 0);
    assert.equal(state.keys.length, 0);
    assert.equal(state.error, "");
    assert.equal(state.busy, false);
  });
}

test("partial failure keeps undeleted jobs selected and continues with the next provider", async () => {
  const jobs = [
    ...Array.from({ length: 450 }, (_, index) => ({ source: "muse", id: `muse-${index}`, status: "failed" })),
    { source: "flow", id: "flow-1", status: "completed" },
    { source: "muse", id: "active", status: "processing" },
  ];
  let museCalls = 0;
  const { context, state } = harness(jobs, async (url, options) => {
    const body = JSON.parse(options.body);
    if (url.includes("/muse/")) {
      museCalls++;
      if (museCalls === 2) return response({ error: "Gateway unavailable" }, false);
    }
    return response({ deleted: body.task_ids || body.ids });
  });
  await context.deleteSelectedQueueJobs();
  assert.equal(museCalls, 2);
  assert.equal(state.jobs.length, 251);
  assert.equal(state.keys.length, 251);
  assert.ok(state.jobs.some((job) => job.id === "active"));
  assert.ok(!state.jobs.some((job) => job.id === "flow-1"));
  assert.match(state.error, /Gateway unavailable/);
  assert.match(state.notice, /201\/451/);
  assert.equal(state.busy, false);
});
