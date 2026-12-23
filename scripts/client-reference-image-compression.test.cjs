const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

function loadCompressionModule(globals = {}) {
  const filePath = path.join(__dirname, "..", "lib", "client-reference-image-compression.js");
  const source = fs.readFileSync(filePath, "utf8");
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      allowJs: true,
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  });
  const exports = {};
  vm.runInNewContext(outputText, { exports, ...globals });
  return exports;
}

const {
  buildCompressedFileName,
  compressReferenceImageFiles,
  resolveCompressionPlan,
  resolveEffectiveMaxEdge,
  shouldSkipClientCompression,
} = loadCompressionModule();

(async () => {
  const flowSingle = resolveCompressionPlan("flow", 1);
  assert.equal(flowSingle.profileKey, "flow");
  assert.equal(flowSingle.initialMaxEdge, undefined);
  assert.equal(flowSingle.perImageMaxBytes, 2_000_000);

  const flowMulti = resolveCompressionPlan("flow", 10);
  assert.deepEqual(flowMulti, flowSingle);
  assert.equal(flowMulti.batchMaxBytes, undefined);
  const draws = [];
  const browser = loadCompressionModule({
    File: require("node:buffer").File,
    createImageBitmap: async (file) => ({ width: file.width, height: file.height }),
    document: {
      createElement: () => ({
        getContext: () => ({ fillRect() {}, drawImage() {} }),
        toBlob(callback, type, quality) {
          draws.push([this.width, this.height, type, quality]);
          callback(new Blob([new Uint8Array(this.width > 7000 ? 3_000_000 : 2_000_000)]));
        },
      }),
    },
  });
  const jpeg = { name: "a.jpg", type: "image/jpeg", size: 2_000_000, width: 8000, height: 4000 };
  const png = { name: "b.png", type: "image/png", size: 500_000, width: 6500, height: 3250 };
  const large = { ...jpeg, size: 3_000_000 };
  const result = await browser.compressReferenceImageFiles([jpeg, png, large], "flow");
  assert.equal(result.files[0], jpeg);
  assert.equal(result.files[1].name, "b.jpg");
  assert.deepEqual(draws[0], [6500, 3250, "image/jpeg", 0.98]);
  assert.equal(draws[1][0], 8000);
  assert.ok(draws[2][0] > 1280 && draws[2][0] < 8000);
  assert.ok(draws.slice(1).every((draw) => draw[3] === 0.84));

  draws.length = 0;
  const oversizedPng = { ...png, width: 8000, height: 4000 };
  const converted = await browser.compressReferenceImageFiles([oversizedPng], "flow");
  assert.equal(draws.length, 2);
  assert.deepEqual(draws[0], [8000, 4000, "image/jpeg", 0.98]);
  assert.ok(draws[1][0] < 8000);
  assert.equal(draws[1][3], 0.98);
  assert.equal(converted.files[0].size, 2_000_000);

  draws.length = 0;
  const webp = { name: "small.webp", type: "image/webp", size: 1000, width: 600, height: 400 };
  const muse = await browser.compressReferenceImageFiles([webp, png, large], "muse");
  assert.ok(draws.length > 3);
  assert.ok(draws.every((draw) => draw[2] === "image/jpeg" && draw[3] === 0.98));
  assert.ok(muse.files.every((file) => file.type === "image/jpeg" && file.name.endsWith(".jpg")));

  const museSingle = resolveCompressionPlan("muse", 2);
  assert.equal(museSingle.profileKey, "muse");
  assert.equal(museSingle.initialMaxEdge, 1536);

  const museMulti = resolveCompressionPlan("muse", 4);
  assert.equal(museMulti.initialMaxEdge, 1280);
  assert.ok(museMulti.tiers.every((tier) => tier.maxEdge <= 1280));

  // Short-edge floor of 300px is preserved on panoramic images.
  assert.equal(resolveEffectiveMaxEdge(2520, 1080, 1024), 1024);
  assert.equal(resolveEffectiveMaxEdge(2500, 400, 1024), 1875);
  assert.equal(resolveEffectiveMaxEdge(8000, 4000, 1536), 1536);

  // Unicode NFC stem preservation + edge-case filenames.
  assert.equal(
    buildCompressedFileName("Character - O\u0302ng Tu\u031b Ba\u0309nh.png"),
    "Character - Ông Tư Bảnh.jpg",
  );
  assert.equal(buildCompressedFileName("my.scene.v2.webp"), "my.scene.v2.jpg");
  assert.equal(buildCompressedFileName("no-extension"), "no-extension.jpg");
  assert.equal(buildCompressedFileName(""), "reference-image.jpg");

  assert.equal(shouldSkipClientCompression({ type: "image/gif", name: "anim.gif" }), true);
  assert.equal(shouldSkipClientCompression({ type: "image/png", name: "frame.png" }), false);
  assert.equal(shouldSkipClientCompression({ type: "text/plain", name: "notes.txt" }), true);

  // Non-browser environment returns inputs cleanly.
  const mockFiles = [{ name: "a.png", size: 1234, type: "image/png" }];
  const fallback = await compressReferenceImageFiles(mockFiles, "flow");
  assert.equal(fallback.files.length, 1);
  assert.equal(fallback.compressedCount, 0);
  assert.equal(fallback.originalBytes, 1234);
  assert.equal(fallback.compressedBytes, 1234);

  console.log("Passed client reference image compression tests.");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
