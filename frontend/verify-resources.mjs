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
assert.equal(d.sources.templates, undefined, "web editor projects are no longer bundled");
for (const name of [
  "initialWorkers",
  "initialRuns",
  "initialTraining",
  "enableResource",
  "hasResource",
  "importedPublications",
  "mergePublications",
])
  assert.equal(
    d[name],
    undefined,
    name + " must not remain a production business-state path",
  );
for (const [id, example] of Object.entries(d.sources.examples)) {
  for (const purpose of ["evaluation", "trajectory_collection", "training"]) {
    const cfg = d.makeConfig(id, purpose);
    assert.equal(cfg.purpose, purpose);
    assert.equal(
      cfg.dataset.revision,
      "",
      "templates do not invent published revisions",
    );
    assert.equal(cfg.model.credential_ref, "");
    assert.equal(d.configShapeErrors(cfg).length, 0);
    cfg.limits.total_timeout_ms = 1;
    assert.notEqual(
      d.makeConfig(id, purpose).limits.total_timeout_ms,
      1,
      "each draft owns its copy",
    );
  }
}
for (const value of [null, [], { tools: {} }])
  assert.ok(d.configShapeErrors(value).length);
const files = [
  "store.tsx",
  "Runs.tsx",
  "Training.tsx",
  "Resources.tsx",
  "ResourceDelivery.tsx",
  "main.tsx",
];
for (const file of files) {
  const src = fs.readFileSync("src/" + file, "utf8");
  assert.ok(
    !/演示新增|启动演示|发布到 Hub（演示）|在 Worker 启用（演示）|initialRuns|initialWorkers|initialTraining/.test(
      src,
    ),
    file,
  );
}
assert.ok(!fs.existsSync("src/Workflows.tsx"));
assert.ok(!fs.existsSync("src/Workers.tsx"));
console.log(
  "PASS: configuration examples are separate from published inventories; web editor projects are not bundled; fake task, publication, training and Worker mutation paths are removed.",
);
