const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

async function coordinator() {
  const file = path.join(__dirname, "../lib/history-request-coordinator.js");
  const source = new vm.SourceTextModule(fs.readFileSync(file, "utf8"));
  await source.link(() => { throw new Error("Unexpected import"); });
  await source.evaluate();
  return source.namespace.createHistoryRequestCoordinator();
}

test("slow initial history remains current across background polling ticks", async () => {
  const requests = await coordinator();
  const first = requests.begin(false);
  assert.equal(requests.begin(true), null);
  assert.equal(requests.begin(true), null);
  assert.equal(requests.isCurrent(first), true);
  requests.finish();
  const refresh = requests.begin(true);
  assert.notEqual(refresh, null);
  assert.equal(requests.isCurrent(refresh), true);
  requests.finish();
});

test("changing the filter supersedes an older request without later poll interference", async () => {
  const requests = await coordinator();
  const original = requests.begin(false);
  const filtered = requests.begin(false);
  assert.equal(requests.begin(true), null);
  assert.equal(requests.isCurrent(original), false);
  assert.equal(requests.isCurrent(filtered), true);
  requests.finish();
  assert.equal(requests.begin(true), null);
  requests.finish();
  assert.notEqual(requests.begin(true), null);
});

test("failed requests release the background polling slot", async () => {
  const requests = await coordinator();
  requests.begin(false);
  requests.finish();
  const retry = requests.begin(true);
  assert.notEqual(retry, null);
  assert.equal(requests.isCurrent(retry), true);
  requests.finish();
});
