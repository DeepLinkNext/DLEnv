import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";
import ts from "typescript";
const compiled = ts.transpileModule(fs.readFileSync("src/domain.ts", "utf8"), {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
    esModuleInterop: true,
  },
}).outputText;
const context = {
  structuredClone,
  exports: {},
  require: (id) => {
    assert.equal(id, "./generated/source.json");
    return JSON.parse(fs.readFileSync("src/generated/source.json", "utf8"));
  },
};
vm.runInNewContext(compiled, context);
const d = context.exports;
const resource = { kind: "tool", id: "tools/arithmetic", version: "1.0.2" };
const original = d.initialWorkers[0];
const enabled = d.enableResource(original, resource);
assert.equal(enabled.components.length, original.components.length + 1);
assert.equal(enabled.capacity, original.capacity);
assert.equal(enabled.available, original.available);
assert.deepEqual(enabled.components.slice(0, -1), original.components);
assert.equal(
  d.enableResource(enabled, resource),
  enabled,
  "repeated enable must be idempotent",
);
assert.equal(
  d.enableResource(d.initialWorkers[3], resource),
  d.initialWorkers[3],
  "unready worker must not change",
);
assert.equal(
  d.hasResource(d.initialWorkers[2], resource),
  true,
  "legacy arithmetic must be recognized",
);
assert.equal(d.hasResource(enabled, { ...resource, version: "2.0.0" }), false);
assert.equal(d.hasResource(enabled, { ...resource, kind: "agent" }), false);
const dataset = d.datasetResource(d.datasets[0]);
const withData = d.enableResource(enabled, dataset);
assert.equal(d.hasResource(withData, dataset), true);
assert.equal(
  d.hasResource(withData, {
    ...dataset,
    data: { ...dataset.data, split: "different" },
  }),
  false,
);
assert.equal(
  d.hasResource(withData, {
    ...dataset,
    data: { ...dataset.data, revision: "different" },
  }),
  false,
);
const published = {
  kind: "dataset",
  id: "datasets/custom",
  version: "0.1.0",
  data: { id: "custom", revision: "demo-1", split: "test", subset: "" },
};
assert.equal(d.legacyResource("custom@demo-1/test", [published]), published);
assert.equal(d.legacyResource("plain").kind, "agent");
assert.equal(d.legacyResource("gsm8k").kind, "dataset");
assert.equal(
  d.legacyResource("gsm8k").data,
  undefined,
  "legacy alias must not invent a data revision",
);
assert.equal(d.legacyResource("unrecognized").id, "unrecognized");
assert.equal(d.legacyResource("unrecognized").kind, "unknown");
console.log(
  "PASS: enable persistence payload, idempotence, readiness, version/partition identity, legacy resource classification and preservation",
);
