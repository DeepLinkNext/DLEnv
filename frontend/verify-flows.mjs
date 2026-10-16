import fs from "node:fs";
import vm from "node:vm";
import path from "node:path";
import assert from "node:assert/strict";
import ts from "typescript";
import { randomFillSync } from "node:crypto";
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const cache = new Map();
let slots = [],
  cursor = 0;
let state = {
  publications: [],
  runs: [],
  training: [],
  workers: [],
  operations: [],
};
const notices = [];
const storage = new Map();
const location = { origin: "https://uenv.example", hash: "#/runs/new?purpose=evaluation" };
let effectsEnabled = false;
let effects = [];
const React = {
  useState(initial) {
    const i = cursor++;
    if (!(i in slots))
      slots[i] = typeof initial === "function" ? initial() : initial;
    return [
      slots[i],
      (v) => (slots[i] = typeof v === "function" ? v(slots[i]) : v),
    ];
  },
  useRef(initial) {
    const i = cursor++;
    if (!(i in slots)) slots[i] = { current: initial };
    return slots[i];
  },
  useEffect(action, dependencies) {
    if (!effectsEnabled) return;
    const i = cursor++,
      previous = slots[i];
    if (
      !previous ||
      dependencies.some((value, j) => value !== previous.dependencies[j])
    ) {
      effects.push(() => {
        previous?.cleanup?.();
        slots[i] = { dependencies, cleanup: action() };
      });
    }
  },
  useMemo(fn) {
    return fn();
  },
};
const context = {
  ...state,
  capabilities: {},
  notify: (m) => notices.push(m),
  operate: (_title, _steps, _detail, done) => {
    done?.();
    return "test-operation";
  },
};
for (const [key, setter] of [
  ["publications", "setPublications"],
  ["runs", "setRuns"],
  ["training", "setTraining"],
  ["workers", "setWorkers"],
])
  context[setter] = (update) => {
    state[key] = typeof update === "function" ? update(state[key]) : update;
    context[key] = state[key];
  };
const jsx = (type, props) => ({ type, props: props || {} });
function load(name) {
  const file = path.resolve("src", name);
  if (cache.has(file)) return cache.get(file).exports;
  const module = { exports: {} };
  cache.set(file, module);
  const code = ts.transpileModule(fs.readFileSync(file, "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
  }).outputText;
  const resolve = (id) => {
    if (id === "react") return { ...React, default: React };
    if (id === "react/jsx-runtime")
      return { jsx, jsxs: jsx, Fragment: "Fragment" };
    if (id === "lucide-react" || id === "./ui")
      return new Proxy({}, { get: (_t, k) => String(k) });
    if (id === "./store") return { useStore: () => context };
    if (id.endsWith(".json"))
      return JSON.parse(
        fs.readFileSync(path.resolve(path.dirname(file), id), "utf8"),
      );
    if (id.startsWith(".")) {
      const base = path.resolve(path.dirname(file), id);
      const ext = fs.existsSync(base + ".tsx") ? ".tsx" : ".ts";
      return load(path.relative(path.resolve("src"), base + ext));
    }
    return require(id);
  };
  vm.runInNewContext(code, {
    module,
    exports: module.exports,
    require: resolve,
    structuredClone,
    crypto: { getRandomValues: (bytes) => randomFillSync(bytes) },
    URL,
    URLSearchParams,
    Error,
    DOMException,
    location,
    localStorage: {
      getItem: (k) => storage.get(k) || null,
      setItem: (k, v) => storage.set(k, v),
      removeItem: (k) => storage.delete(k),
    },
    window: { scrollTo() {}, setTimeout, clearTimeout },
    console,
    AbortController,
    setTimeout,
    clearTimeout,
    Date,
  });
  return module.exports;
}
function nodes(tree, predicate) {
  const result = [];
  const visit = (n) => {
    if (!n) return;
    if (Array.isArray(n)) {
      n.forEach(visit);
      return;
    }
    if (typeof n !== "object") return;
    if (predicate(n)) result.push(n);
    Object.values(n.props || {}).forEach(visit);
  };
  visit(tree);
  return result;
}
const text = (n) =>
  typeof n === "string"
    ? n
    : Array.isArray(n)
      ? n.map(text).join("")
      : n && typeof n === "object"
        ? text(n.props?.children)
        : "";
function render(component, props = {}) {
  cursor = 0;
  const tree = component(props);
  const pending = effects;
  effects = [];
  pending.forEach((run) => run());
  return tree;
}
function reset() {
  for (const slot of slots) slot?.cleanup?.();
  effects = [];
  slots = [];
  cursor = 0;
}
function button(tree, label) {
  const n = nodes(
    tree,
    (n) => n.type === "Button" && text(n).includes(label),
  )[0];
  assert.ok(n, `button ${label}`);
  return n.props;
}
function field(tree, label) {
  const n = nodes(
    tree,
    (n) => n.type === "Field" && n.props?.label === label,
  )[0];
  assert.ok(n, `field ${label}`);
  return n.props.children.props;
}
const d = load("domain.ts");
const downloads = [];
d.download = (name, body, mime) => downloads.push({name, body, mime});
const parseYaml = require("yaml").parse;
const runs = load("Runs.tsx"),
  resources = load("Resources.tsx"),
  training = load("Training.tsx");
let tree;
const other = d.makeConfig("pubmedqa", "evaluation");
other.dataset = {
  id: "pubmedqa-real",
  revision: "sha256:" + "e".repeat(64),
  split: "test",
  subset: "",
};
other.agent.implementation = { id: "agents/plain", version: "1.0.0" };
other.model.model_id = "test-model";
// The production store has no authority to create tasks, publish or enable nodes.
context.operate = () => {
  throw Error("Offline operation path must not be used");
};
for (const name of ["setRuns", "setTraining", "setWorkers", "setPublications"])
  context[name] = () => {
    throw Error("Business state must come from the backend");
  };
context.tokenRevision = 0;
const runApi = load("api.ts");
const publishedDataset = {
  id: "new-live-data",
  revision: "sha256:" + "d".repeat(64),
  split: "test",
  subset: "subset-a",
};
const datasetPackage = {
  id: "datasets/new-live-data",
  version: "0.1.0",
  digest: "sha256:" + "c".repeat(64),
};
let checkedInputs = [],
  sentInputs = [],
  remoteSubmission,
  finishSubmit;
runApi.listDatasets = async () => ({
  datasets: [{ dataset: publishedDataset, sample_count: 8 }],
});
runApi.getDatasetManifest = async (selected) => ({
  dataset: selected,
  dataset_package: datasetPackage,
});
runApi.validateRun = async (run) => {
  checkedInputs.push(structuredClone(run));
  return { ...run, run_id: "resolved-preview-id" };
};
runApi.getSubmission = async (key) => {
  if (!remoteSubmission) throw new runApi.ApiError("not found", 404);
  assert.equal(key, remoteSubmission.id);
  return remoteSubmission;
};
runApi.submitRun = (run, name, key) => {
  const persisted = JSON.parse(storage.get("uenv-live-run-submission-v1"));
  assert.equal(
    persisted.id,
    key,
    "identity must be persisted before network submission",
  );
  sentInputs.push({ run: structuredClone(run), name, key });
  remoteSubmission = { id: key, name, state: "submitting", created_at_ms: 1 };
  return new Promise((resolve) => {
    finishSubmit = () => {
      remoteSubmission = {
        ...remoteSubmission,
        state: "accepted",
        run_id: "real-run",
        receipt: { batch_id: "real-batch", episode_ids: ["real-episode"] },
      };
      resolve(remoteSubmission);
    };
  });
};
const settle = () => new Promise((resolve) => setImmediate(resolve));
effectsEnabled = true;
reset();
tree = render(runs.RunWizard);
await settle();
tree = render(runs.RunWizard);
field(tree, "运行名称").onChange({ target: { value: "Live test" } });
await nodes(tree, n => n.props?.label === "评测与采集数据")[0].props.onSelect({ dataset: publishedDataset, sample_count: 8 });
await settle();
tree = render(runs.RunWizard);
assert.equal(
  runApi.datasetKey(nodes(tree, n => n.props?.label === "评测与采集数据")[0].props.selected),
  runApi.datasetKey(publishedDataset),
);
button(tree, "下一步").onClick();
tree = render(runs.RunWizard);
const liveAgent = {
  id: "agents/custom",
  version: "0.1.0",
  digest: "sha256:" + "a".repeat(64),
};
const liveTool = {
  id: "tools/custom",
  version: "0.2.0",
  digest: "sha256:" + "b".repeat(64),
};
let pickerNode = nodes(tree, (n) => n.props?.label === "选择智能体发布")[0];
pickerNode.props.onSelect(liveAgent, {
  entrypoints: { agent: "custom.agent:Runner" },
});
tree = render(runs.RunWizard);
assert.equal(nodes(tree, (n) => n.props?.label === "选择智能体发布")[0].props.selected.version, liveAgent.version);
pickerNode = nodes(tree, (n) => n.props?.label === "选择工具包发布")[0];
pickerNode.props.onSelect(liveTool, {
  provided_tools: [
    { implementation: { id: "tools/custom/tools/greet", version: "0.2.0" } },
  ],
});
tree = render(runs.RunWizard);
assert.equal(nodes(tree, (n) => n.props?.label === "选择工具包发布")[0].props.selected.digest, liveTool.digest);
field(tree, "包内工具名称").onChange({ target: { value: "greet" } });
tree = render(runs.RunWizard);
button(tree, "添加工具").onClick();
tree = render(runs.RunWizard);
let bindings = nodes(
  tree,
  (n) => n.type === "ConfigEditor" && n.props.path === "tools",
)[0].props.value;
assert.equal(bindings[0].implementation.id, "tools/custom/tools/greet");
assert.equal(bindings[0].implementation.digest, liveTool.digest);
button(tree, "下一步").onClick();
tree = render(runs.RunWizard);
let modelEditor = nodes(
  tree,
  (n) => n.type === "ConfigEditor" && n.props.path === "model",
)[0];
modelEditor.props.onChange({
  ...modelEditor.props.value,
  endpoint: "https://model.example/v1",
  model_id: "test-model",
  credential_ref: "registered-credential",
});
tree = render(runs.RunWizard);
for (let i = 0; i < 2; i++) {
  button(tree, "下一步").onClick();
  tree = render(runs.RunWizard);
}
assert.equal(
  button(tree, "下载任务 YAML").disabled,
  true,
  "validation is required before submission",
);
// Incomplete model drafts remain editable, but cannot be marked executable,
// even when the mocked backend accepts every submitted configuration.
let modelYaml;
for (const [patch, expected] of [
  [{ endpoint: "", model_id: "test-model" }, "请填写模型服务地址"],
  [{ endpoint: "   ", model_id: "test-model" }, "请填写模型服务地址"],
  [{ endpoint: "https://model.example/v1", model_id: "" }, "请填写模型名称"],
  [{ endpoint: "https://model.example/v1", model_id: "  " }, "请填写模型名称"],
  [{ endpoint: "not-a-url", model_id: "test-model" }, "完整的 HTTP 或 HTTPS"],
  [{ endpoint: "file:///model", model_id: "test-model" }, "完整的 HTTP 或 HTTPS"],
]) {
  button(tree, "配置 YAML").onClick();
  tree = render(runs.RunWizard);
  modelYaml = nodes(tree, n => n.type === "YamlView" && n.props.editable)[0];
  modelYaml.props.onApply({ ...modelYaml.props.value,
    model: { ...modelYaml.props.value.model, ...patch } });
  tree = render(runs.RunWizard);
  button(tree, "校验配置与发布版本").onClick();
  await settle();
  tree = render(runs.RunWizard);
  assert.ok(text(tree).includes(expected));
  assert.equal(checkedInputs.length, 0, "invalid model must fail before validation RPC");
  assert.equal(sentInputs.length, 0, "invalid model must not create an episode");
  assert.equal(button(tree, "下载任务 YAML").disabled, true);
}
button(tree, "配置 YAML").onClick();
tree = render(runs.RunWizard);
modelYaml = nodes(tree, n => n.type === "YamlView" && n.props.editable)[0];
modelYaml.props.onApply({ ...modelYaml.props.value,
  model: { ...modelYaml.props.value.model,
    endpoint: "https://model.example/v1", model_id: "test-model" } });
tree = render(runs.RunWizard);
button(tree, "校验配置与发布版本").onClick();
await settle();
tree = render(runs.RunWizard);
assert.equal(checkedInputs.length, 1);
assert.equal(button(tree, "下载任务 YAML").disabled, false);
const beforeRuns = state.runs.length;
button(tree, "下载任务 YAML").onClick();
button(tree, "下载任务 YAML").onClick();
await settle();
assert.equal(sentInputs.length, 0, "configuration download never submits work");
assert.equal(downloads.length, 2);
assert.equal(downloads[0].name, "evaluate.yaml");
const downloadedRun = parseYaml(downloads[0].body);
assert.equal(downloadedRun.dataset.revision, publishedDataset.revision);
assert.equal(downloadedRun.agent.implementation.digest, liveAgent.digest);
assert.equal(downloadedRun.tools[0].implementation.digest, liveTool.digest);
assert.equal(downloadedRun.model.credential_ref, "registered-credential");
assert.equal(state.runs.length, beforeRuns, "download cannot fabricate acceptance");
assert.equal(storage.has("uenv-live-run-submission-v1"), false);
reset();
tree = render(runs.RunWizard);
await settle();
assert.equal(sentInputs.length, 0, "reload must not submit a saved draft");
reset();
effectsEnabled = false;

// YAML applies a new dataset identity even when it is outside the current page,
// while shape errors / inline secrets leave the last valid input unchanged.
storage.set("uenv-live-run-draft-v1", JSON.stringify({
  ...JSON.parse(storage.get("uenv-live-run-draft-v1")), step: 0,
}));
location.hash = "#/runs/new?purpose=evaluation";
effectsEnabled = true;
reset();
tree = render(runs.RunWizard);
await settle();
tree = render(runs.RunWizard);
button(tree, "配置 YAML").onClick();
tree = render(runs.RunWizard);
let yaml = nodes(tree, (n) => n.type === "YamlView" && n.props.editable)[0];
yaml.props.onApply(other);
tree = render(runs.RunWizard);
assert.equal(
  runApi.datasetKey(nodes(tree, n => n.props?.label === "评测与采集数据")[0].props.selected),
  runApi.datasetKey(other.dataset),
);
assert.equal(
  nodes(tree, (n) => n.type === "YamlView" && n.props.editable).length,
  0,
);
button(tree, "配置 YAML").onClick();
tree = render(runs.RunWizard);
yaml = nodes(tree, (n) => n.type === "YamlView" && n.props.editable)[0];
yaml.props.onApply({ ...other, tools: {} });
tree = render(runs.RunWizard);
assert.equal(
  runApi.datasetKey(nodes(tree, n => n.props?.label === "评测与采集数据")[0].props.selected),
  runApi.datasetKey(other.dataset),
);
assert.ok(text(tree).includes("tools"));
yaml.props.onApply({
  ...other,
  model: { ...other.model, api_key: "never-save-this-secret" },
});
tree = render(runs.RunWizard);
assert.ok(text(tree).includes("credential_ref"));
assert.ok(
  !storage.get("uenv-live-run-draft-v1").includes("never-save-this-secret"),
);
// Rejected validation must not enable the real submission action.
runApi.validateRun = async () => {
  throw new runApi.ApiError("invalid live config", 400);
};
for (let i = 0; i < 4; i++) {
  button(tree, "下一步").onClick();
  tree = render(runs.RunWizard);
}
button(tree, "校验配置与发布版本").onClick();
await settle();
tree = render(runs.RunWizard);
assert.equal(button(tree, "下载任务 YAML").disabled, true);
assert.ok(text(tree).includes("invalid live config"));
reset();
effectsEnabled = false;

// Publication becomes enableable only after a confirmed Hub result.
const delivery = load("ResourceDelivery.tsx");
effectsEnabled = true;
const authored = {
  kind: "agent",
  id: "agents/custom",
  version: "1.0.0",
  files: { "agent.py": "original source" },
};
let remoteOperation,
  publishInputs = [],
  enableInputs = [];
runApi.publishPackage = async (input, key) => {
  publishInputs.push({ input: structuredClone(input), key });
  remoteOperation = {
    id: key,
    kind: "package_publish",
    state: "running",
    stage: "building",
    created_at_ms: 1,
    updated_at_ms: 1,
  };
  return remoteOperation;
};
runApi.getOperation = async (id) => {
  assert.equal(id, remoteOperation.id);
  return remoteOperation;
};
let targetReads = 0;
runApi.getDeploymentTargets = async () => { targetReads++; return ({
  workers: [{ worker_id: "worker-1", node: "one", process_profiles: [] }],
  server: "http://server",
  hub: "http://hub",
}); };
reset();
context.capabilities = { platform: true, deployment: false };
tree = render(delivery.ResourceDelivery, { resource: authored, component: liveAgent, onClose() {} });
await settle();
assert.equal(targetReads, 0, "users without deployment permission do not query managed nodes");
assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("启用所选固定版本")).length, 0);
context.capabilities = { management: true, deployment: true };
tree = render(delivery.ResourceDelivery, { resource: authored, component: liveAgent, onClose() {} });
await settle();
assert.equal(targetReads, 1, "existing deployment capability enables the original node query");
context.capabilities = { platform: true, deployment: false };
tree = render(delivery.ResourceDelivery, { resource: authored, component: liveAgent, onClose() {} });
assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("启用所选固定版本")).length, 0, "a capability change hides previously loaded deployment controls");
assert.equal(targetReads, 1);
context.capabilities = { management: true, deployment: true };
reset();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
const publishButton = button(tree, "构建并发布代码");
publishButton.onClick();
publishButton.onClick();
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
assert.equal(publishInputs.length, 1);
assert.equal(publishInputs[0].input.files["agent.py"], "original source");
assert.equal(
  nodes(
    tree,
    (n) => n.type === "Button" && text(n).includes("启用所选固定版本"),
  ).length,
  0,
);
remoteOperation = {
  ...remoteOperation,
  state: "succeeded",
  result: { component: liveAgent, role: "agent", published: true },
};
const statusNode = nodes(tree, (n) => n.props?.operation)[0];
statusNode.props.onRefresh();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
assert.ok(button(tree, "启用所选固定版本").disabled);
nodes(
  tree,
  (n) => n.type === "input" && n.props.type === "checkbox",
)[0].props.onChange({ target: { checked: true } });
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
runApi.enableResource = async (input, key) => {
  enableInputs.push(structuredClone(input));
  return (remoteOperation = {
    id: key,
    kind: "resource_enable",
    state: "running",
    stage: "applying_configuration",
    created_at_ms: 1,
    updated_at_ms: 1,
  });
};
button(tree, "启用所选固定版本").onClick();
await settle();
assert.equal(enableInputs.length, 1);
assert.deepEqual(
  JSON.parse(JSON.stringify(enableInputs[0].component)),
  liveAgent,
);
assert.deepEqual(Array.from(enableInputs[0].worker_ids), ["worker-1"]);
reset();
const partial = {
  id: "partial-operation",
  kind: "resource_enable",
  state: "partial_failed",
  stage: "finished",
  created_at_ms: 1,
  updated_at_ms: 1,
  result: {
    workers: [{ worker_id: "worker-1", state: "failed", error: "CONFLICT" }],
  },
};
tree = render(delivery.OperationStatus, { operation: partial, onRefresh() {} });
assert.ok(text(tree).includes("CONFLICT"));
assert.ok(button(tree, "核对并重试原操作"));

// Training submits real edited configs once and never declares the Ray job done.
reset();
runApi.getTrainingTemplate = async () => structuredClone(d.sources.verl.sync);
let trainingInputs = [];
const trainingChecks = [];
runApi.validateTraining = async input => { trainingChecks.push(structuredClone(input)); };
runApi.createTraining = async (input, key) => {
  trainingInputs.push({ input: structuredClone(input), key });
  return {
    id: key,
    kind: "training",
    state: "running",
    stage: "received",
    created_at_ms: 1,
    updated_at_ms: 1,
  };
};
location.hash = "#/runs/training/new";
tree = render(training.TrainingNew);
await settle();
tree = render(training.TrainingNew);
field(tree, "训练模型路径").onChange({ target: { value: "/shared/model" } });
tree = render(training.TrainingNew);
let runEditor = nodes(
  tree,
  (n) => n.type === "YamlView" && n.props.value?.purpose === "training",
)[0];
const updated = structuredClone(runEditor.props.value);
updated.limits.total_timeout_ms = 987654;
updated.dataset = publishedDataset;
updated.agent.implementation = liveAgent;
runEditor.props.onApply(updated);
assert.equal(
  JSON.parse(storage.get("uenv-training-run-draft")).limits.total_timeout_ms,
  987654,
);
tree = render(training.TrainingNew);
const trainingAgentPicker = nodes(tree, (n) => n.props?.label === "训练智能体")[0];
assert.equal(trainingAgentPicker.props.selected.version, liveAgent.version);
assert.ok(text(tree).includes(liveAgent.id + " @ " + liveAgent.version));
const selectedTrainingAgent = { ...liveAgent, version: "1.0.5", digest: "sha256:" + "f".repeat(64) };
trainingAgentPicker.props.onSelect(selectedTrainingAgent, {});
tree = render(training.TrainingNew);
assert.equal(nodes(tree, (n) => n.props?.label === "训练智能体")[0].props.selected.version, "1.0.5");
assert.equal(nodes(tree, (n) => n.type === "YamlView" && n.props.value?.purpose === "training")[0].props.value.agent.implementation.digest, selectedTrainingAgent.digest);
runEditor = nodes(
  tree,
  (n) => n.type === "YamlView" && n.props.value?.purpose === "training",
)[0];
runEditor.props.onApply({ ...updated, purpose: "evaluation" });
assert.equal(
  JSON.parse(storage.get("uenv-training-run-draft")).purpose,
  "training",
);
tree = render(training.TrainingNew);
assert.equal(
  nodes(
    tree,
    (n) => n.type === "YamlView" && n.props.value?.purpose === "training",
  )[0].props.value.purpose,
  "training",
);
for (let i = 0; i < 3; i++) {
  button(tree, "下一步").onClick();
  tree = render(training.TrainingNew);
}
runEditor.props.onDirtyChange(true);
tree = render(training.TrainingNew);
assert.ok(button(tree, "下一步").disabled);
button(tree, "上一步").onClick();
tree = render(training.TrainingNew);
assert.equal(field(tree, "训练模型路径").value, "/shared/model");
button(tree, "下一步").onClick();
tree = render(training.TrainingNew);
assert.ok(
  button(tree, "下一步").disabled,
  "returning to parameters retains unapplied edits",
);
runEditor.props.onDirtyChange(false);
tree = render(training.TrainingNew);
button(tree, "下一步").onClick();
tree = render(training.TrainingNew);
runEditor.props.onDirtyChange(true);
tree = render(training.TrainingNew);
assert.ok(button(tree, "下载两份 YAML").disabled);
button(tree, "下载两份 YAML").onClick();
assert.equal(trainingInputs.length, 0);
runEditor.props.onDirtyChange(false);
tree = render(training.TrainingNew);
// Missing validation fails locally and never creates a training operation.
button(tree, "下载两份 YAML").onClick();
await settle();
tree = render(training.TrainingNew);
assert.ok(text(tree).includes("请选择独立验证集"));
assert.equal(trainingInputs.length, 0);
assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("重新读取配方")).length, 0);
// The real Hub partition selection carries its package and preserves all settings.
const heldoutDataset = { ...publishedDataset, split: "validation" };
await nodes(tree, n => n.props?.label === "独立验证集")[0].props.onSelect({ dataset: heldoutDataset, sample_count: 5 });
tree = render(training.TrainingNew);
const start = button(tree, "下载两份 YAML");
start.onClick();
start.onClick();
await settle();
assert.equal(trainingInputs.length, 0, "downloads never start a training job");
assert.equal(trainingChecks.length, 2, "each download validates the actual pair through Web");
const taskDownload = downloads.findLast(item => item.name === "train.yaml");
const recipeDownload = downloads.findLast(item => item.name === "trainer.yaml");
const taskDocument = parseYaml(taskDownload.body), recipeDocument = parseYaml(recipeDownload.body);
assert.equal(taskDocument.limits.total_timeout_ms, 987654);
assert.equal(recipeDocument.uenv.validation_run.dataset.split, "validation");
assert.equal(recipeDocument.uenv.validation_run.limits.total_timeout_ms, 987654);
assert.deepEqual(recipeDocument.uenv.validation_run.model, taskDocument.model);
assert.equal(recipeDocument.actor_rollout_ref.model.path, "/shared/model");
assert.deepEqual(trainingChecks[0].trainer.uenv.validation_run, recipeDocument.uenv.validation_run);
tree = render(training.TrainingNew);
const finalRecipe = nodes(tree, n => n.type === "YamlView" && !n.props.editable && n.props.name === "trainer.yaml")[0];
assert.deepEqual(JSON.parse(JSON.stringify(finalRecipe.props.value)), recipeDocument,
  "individual download and paired download must contain the same held-out input");
const downloadedBeforeFailure = downloads.length;
runApi.validateTraining = async () => { throw new Error("独立验证输入不可用"); };
await button(tree, "下载两份 YAML").onClick();
await settle();
tree = render(training.TrainingNew);
assert.ok(text(tree).includes("独立验证输入不可用"));
assert.equal(downloads.length, downloadedBeforeFailure, "failed validation must not download a runnable pair");
assert.equal(trainingInputs.length, 0);
assert.equal(storage.has("uenv-pending-training-v1"), false);
reset();
tree = render(training.TrainingNew);
await settle();
assert.equal(trainingInputs.length, 0, "reloading a configuration must not launch training");
reset();
const job = {
  submission_id: "real-training",
  state: "RUNNING",
  start_time_ms: 1,
  end_time_ms: null,
};
const detail = {
  name: "Live training",
  mode: "sync",
  run: updated,
  trainer: d.sources.verl.sync,
  execution_config: {
    source: "saved_launch_recipe",
    trainer: d.sources.verl.sync,
  },
  operation: {
    id: "real-training",
    kind: "training",
    state: "succeeded",
    stage: "submitted",
    created_at_ms: 1,
    updated_at_ms: 1,
    result: job,
  },
  job,
};
runApi.getTraining = async () => detail;
runApi.getTrainingOutput = async () => ({
  records: [],
  next_offset: 0,
  reset: false,
  has_more: false,
});
runApi.getTrainingCheckpoints = async () => [];
let stopCalls = [];
runApi.stopTraining = async (id, flag) => {
  stopCalls.push({ id, flag });
  return { ...job, stop_requested: true };
};
tree = render(training.TrainingDetail, { id: "real-training" });
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.equal(
  nodes(tree, (n) => n.type === "Trend").length,
  0,
  "missing metrics must not create a chart",
);
button(tree, "停止训练").onClick();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.equal(
  stopCalls.length,
  0,
  "opening the stop dialog does not stop a job",
);
button(tree, "确认停止").onClick();
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.deepEqual(stopCalls, [{ id: "real-training", flag: true }]);
assert.ok(
  nodes(
    tree,
    (n) =>
      n.type === "Badge" &&
      n.props.value === "cancel_requested" &&
      n.props.label === "停止中",
  ).length,
);
assert.ok(button(tree, "停止中…").disabled);
reset();
let overviewMetricReads = 0,
  checkpointReads = 0;
runApi.getTraining = async () => ({
  ...detail,
  job: { ...job, state: "SUCCEEDED", end_time_ms: 120001 },
});
runApi.getTrainingOutput = async (_id, kind) => {
  if (kind === "logs")
    return {
      records: ["actual log"],
      next_offset: 1,
      reset: false,
      has_more: false,
    };
  overviewMetricReads++;
  return {
    records: [
      { step: 3, data: { "critic/rewards/mean": 0.2, "actor/loss": 0.1 } },
      { step: 20, data: { "critic/rewards/mean": 0.5, "actor/loss": 0.02 } },
    ],
    next_offset: 2,
    reset: false,
    has_more: false,
  };
};
runApi.getTrainingCheckpoints = async () => {
  checkpointReads++;
  return [{ step: 20, path: "/shared/checkpoint-20" }];
};
tree = render(training.TrainingDetail, { id: "real-training" });
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.equal(
  nodes(tree, (n) => n.type === "Button" && text(n) === "停止训练").length,
  0,
  "completed training has no stop action",
);
const overviewProgress = nodes(
  tree,
  (n) => n.type === "Metric" && n.props.label === "训练进度",
)[0].props.value;
assert.ok(overviewProgress.includes("20"));
assert.equal(
  nodes(tree, (n) => n.type === "Metric" && n.props.label === "最新检查点")[0]
    .props.value,
  "第 20 步",
);
const tabs = nodes(tree, (n) => n.type === "Tabs")[0];
tabs.props.onChange("logs");
tree = render(training.TrainingDetail, { id: "real-training" });
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.equal(
  nodes(tree, (n) => n.type === "Metric" && n.props.label === "训练进度")[0]
    .props.value,
  overviewProgress,
  "switching tabs preserves summary metrics",
);
assert.equal(
  overviewMetricReads,
  1,
  "tab switches do not restart metric history reads",
);
assert.equal(checkpointReads, 1, "checkpoints are independent of tabs");
assert.ok(text(tree).includes("actual log"));
reset();
const segments = training.metricSegments(
  [
    { step: 1, data: { reward: 0 } },
    { step: 7, data: { reward: 1 } },
    { step: 8, data: {} },
    { step: 20, data: { reward: 0.5 } },
  ],
  "reward",
);
assert.equal(segments.length, 2, "missing values break the curve");
assert.deepEqual(
  Array.from(segments[0], (p) => p.step),
  [1, 7],
);
tree = render(training.TrainingChart, {
  records: [
    { step: 1, data: { reward: 0 } },
    { step: 7, data: { reward: 1 } },
    { step: 20, data: { reward: 0.5 } },
  ],
  name: "reward",
});
const circles = nodes(tree, (n) => n.type === "circle");
assert.equal(circles.length, 3);
assert.ok(
  Math.abs(
    (circles[1].props.cx - circles[0].props.cx) /
      (circles[2].props.cx - circles[0].props.cx) -
      6 / 19,
  ) < 0.001,
  "chart positions use actual steps, not record indices",
);
assert.ok(
  nodes(tree, (n) => n.type === "title").some(
    (n) => n.props.children.flat().join("") === "第 7 步：1",
  ),
);
assert.equal(training.durationText(1000, 121000), "0 小时 2 分 0 秒");
assert.equal(training.durationText(1000, null), "未记录");
reset();
// One presentation reads real training state, folds only proven children, then
// filters/sorts the complete metadata set before UI pagination.
const runList = load("RunList.tsx");
context.capabilities = { training: true };
context.tokenPresent = true;
location.hash = "#/runs";
tree = render(runs.Runs);
assert.equal(nodes(tree, (n) => n.type === runList.RunList).length, 1);
assert.deepEqual(
  Array.from(nodes(tree, (n) => n.type === "Tabs")[0].props.items, (x) => x.id),
  ["runs", "submissions"],
);
button(tree, "创建运行").onClick();
tree = render(runs.Runs);
const guide = load("CommandGuide.tsx");
assert.equal(nodes(tree, n => n.type === guide.CommandGuide).length, 1);
reset();
context.capabilities = { training: false };
tree = render(runs.Runs);
button(tree, "创建运行").onClick();
tree = render(runs.Runs);
assert.equal(nodes(tree, n => n.type === guide.CommandGuide).length, 1);
reset();
tree = render(guide.CommandGuide);
assert.ok(text(tree).includes("managed-client.yaml"));
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.startsWith("uenv login")).length, 0, "internal mode uses the existing client config rather than platform login");
nodes(tree, n => n.type === "Tabs")[0].props.onChange("training");
tree = render(guide.CommandGuide);
assert.ok(text(tree).includes("本机训练接入尚未开放"));
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.includes("--execution local")).length, 0);
button(tree, "打开配置助手").onClick();
assert.ok(location.hash.endsWith("/runs/new?purpose=training"));
reset();
context.capabilities = {platform:true,local_training:true,submissions:true,environment_publication:true};
tree = render(guide.CommandGuide, {initialPurpose:"training", trainingId:"launch-001"});
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.includes("--execution local --id launch-001")).length, 1);
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.includes("managed-client.yaml")).length, 0);
reset();
tree = render(guide.PublicationGuide);
button(tree, "通过 CLI 发布环境").onClick();
tree = render(guide.PublicationGuide);
assert.ok(nodes(tree, n => n.props?.command === "uenv hub namespace").length);
assert.ok(nodes(tree, n => n.props?.command === "uenv data publish ./prepared-data --prepared --package component.json").length);
reset();

const listedTraining = {
  name: "GSM8K training",
  mode: "sync",
  operation: {
    id: "train-main",
    kind: "training",
    state: "succeeded",
    stage: "submitted",
    created_at_ms: 100,
    updated_at_ms: 100,
  },
};
const trainingDetail = {
  ...listedTraining,
  run: { purpose: "training", dataset: publishedDataset },
  trainer: { trainer: { total_training_steps: 20 } },
  execution_config: {
    source: "saved_launch_recipe",
    trainer: { trainer: { total_training_steps: 20 } },
  },
  job: {
    submission_id: "train-main",
    state: "SUCCEEDED",
    start_time_ms: 100,
    end_time_ms: 200,
  },
};
assert.equal(d.trainingStatus(trainingDetail).status, "completed");
assert.equal(
  d.trainingStatus({ ...trainingDetail, job: undefined }).status,
  "unknown",
  "accepted is not completed",
);
assert.equal(
  d.trainingStatus({ ...trainingDetail, status_error: "Ray unavailable" })
    .status,
  "unknown",
  "stale job must not mask a failed status read",
);
assert.equal(
  d.trainingStatus({
    ...trainingDetail,
    job: { ...trainingDetail.job, state: "RUNNING", stop_requested: true },
  }).status,
  "cancel_requested",
);

const statusFor = (id) => ({
  run_id: id,
  cancellation_requested: false,
  counts: [{ state: "completed", episode_count: 1 }],
});
const resultFor = (id, success = false) => ({
  sequence: 1,
  result: {
    run_id: id,
    episode_id: id + "-episode",
    attempt_id: 1,
    dataset: publishedDataset,
    sample_id: id,
    execution_status: "completed",
    finished_at_ms: 300,
    score: { status: "ok", reward: 0, success },
    document: {},
  },
});
// The list projects one Server page, without reading Ray, metrics or per-run results.
const commonCatalog = {
  purpose: "training",
  state: "completed",
  accepted: 0,
  ended: 0,
  sampling_runs: 64,
  stale: false,
  results: {
    scored: 0,
    judged: 0,
    passed: 0,
    score_errors: 0,
    trajectories: 0,
  },
  record: {
    target: { kind: "training", id: "train-main" },
    training: {
      name: "GSM8K training",
      mode: "sync",
      total_steps: 20,
      datasets: [publishedDataset],
      dataset_package: { id: "datasets/gsm8k", version: "1.0.4" },
    },
    created_at_ms: 100,
    observation: {
      state: "completed",
      metrics: { step: 20, mean_reward: 0.4688 },
      finished_at_ms: 300,
    },
  },
};
const actualTraining = runList.catalogItem(commonCatalog);
assert.equal(actualTraining.progress.value, 20);
assert.equal(actualTraining.progress.total, 20);
assert.equal(actualTraining.status, "completed");
assert.ok(actualTraining.outcome.includes("0.4688"));
assert.equal(actualTraining.timeLabel, "结束");
const staleTraining = runList.catalogItem({ ...commonCatalog, stale: true });
assert.equal(staleTraining.status, "completed");
assert.ok(staleTraining.attention.includes("状态暂未更新"));
const evalCatalog = {
  ...commonCatalog,
  purpose: "evaluation",
  accepted: 100,
  ended: 100,
  sampling_runs: 0,
  results: {
    scored: 100,
    judged: 100,
    passed: 80,
    score_errors: 0,
    trajectories: 100,
  },
  record: {
    target: { kind: "run", id: "eval-run" },
    run: {
      name: "GSM8K evaluation",
      purpose: "evaluation",
      planned_episodes: 100,
      datasets: [publishedDataset],
      dataset_package: { id: "datasets/gsm8k", version: "1.0.4" },
    },
  },
};
const evalItem = runList.catalogItem(evalCatalog);
assert.ok(evalItem.outcome.includes("80 / 100"));
assert.equal(evalItem.time, undefined, "missing history time is not invented");
const orphanItem = runList.catalogItem({
  ...evalCatalog,
  purpose: "training",
  record: {
    ...evalCatalog.record,
    target: { kind: "run", id: "orphan-run" },
    run: { ...evalCatalog.record.run, purpose: "training" },
  },
});
const catalogue = { items: [actualTraining, evalItem, orphanItem] };
const retry = resultFor("retry", true);
retry.sequence = 2;
retry.result.attempt_id = 2;
assert.ok(
  d
    .summarizeResults([resultFor("retry", false), retry], "evaluation")
    .outcome.includes("1 / 1"),
  "retry result is counted once",
);
assert.equal(
  d.summarizeResults(
    [{ ...retry, result: { ...retry.result, score: undefined } }],
    "evaluation",
  ).outcome,
  "暂无正常评分",
);

tree = render(runList.RunListRow, { item: actualTraining });
assert.equal(nodes(tree, (n) => n.type === "td").length, 8);
assert.equal(
  nodes(tree, (n) => n.type === "Badge")[0].props.value,
  "completed",
);
assert.equal(
  nodes(tree, (n) => n.type === "Progress")[0].props.label,
  false,
  "progress count must appear once",
);
assert.ok(
  nodes(tree, (n) => n.type === "a").some((n) =>
    n.props.href.endsWith("?tab=runs"),
  ),
);
reset();
tree = render(runList.RunListRow, {
  item: {
    ...evalItem,
    config: {
      purpose: "evaluation",
      dataset_package: { id: "datasets/gsm8k", version: "1.0.4" },
    },
  },
});
assert.ok(text(tree).includes("数据版本未记录"));
assert.ok(text(tree).includes("仅保存了数据集包"));
reset();
tree = render(runList.RunListRow, {
  item: catalogue.items.find((x) => x.id === "orphan-run"),
});
assert.ok(text(tree).includes("未关联训练作业"));
reset();
// Progress stages remain separate from termination reasons and grading.
const progressText = (node) =>
  typeof node === "number" || typeof node === "string"
    ? String(node)
    : Array.isArray(node)
      ? node.map(progressText).join("")
      : node && typeof node === "object"
        ? progressText(node.props?.children)
        : "";
assert.equal(d.stateNames.dispatched, "已派发");
const mixedProgress = {
  run_id: "phase-run",
  cancellation_requested: true,
  counts: [
    { state: "queued", episode_count: 2 },
    { state: "dispatched", episode_count: 3 },
    { state: "cancel_requested", episode_count: 1 },
    { state: "completed", episode_count: 4 },
    { state: "failed", episode_count: 2 },
    { state: "timeout", episode_count: 1 },
    { state: "cancelled", episode_count: 1 },
  ],
};
const phaseValues = (overview) =>
  Object.fromEntries(
    [
      ...nodes(overview, (node) => node.props?.className?.split(" ").includes("run-stage")).map((node) => [
        progressText(nodes(node, (child) => child.type === "h3")[0]),
        Number(progressText(nodes(node, (child) => child.type === "strong")[0])),
      ]),
      ...nodes(overview, (node) => node.type === "dl").flatMap((node) =>
        nodes(node, (child) => child.type === "dt").map((term, index) => [
          progressText(term),
          Number(progressText(nodes(node, (child) => child.type === "dd")[index])),
        ]),
      ),
    ],
  );
tree = render(runs.RunProgressOverview, { status: mixedProgress });
assert.deepEqual(phaseValues(tree), {
  排队: 2,
  已派发: 4,
  执行结束: 8,
  正常完成: 4,
  执行失败: 2,
  超时: 1,
  已取消: 1,
});
assert.ok(progressText(tree).includes("其中取消中 1"));
assert.ok(
  nodes(
    tree,
    (node) => node.type === "Badge" && node.props.value === "cancel_requested",
  ).length,
);
reset();
tree = render(runs.RunProgressOverview, {
  status: { ...mixedProgress, cancellation_requested: false, counts: [] },
});
assert.ok(Object.values(phaseValues(tree)).every((value) => value === 0));
assert.ok(
  nodes(tree, (node) => node.type === "Badge" && node.props.value === "empty")
    .length,
);
reset();
tree = render(runs.RunProgressOverview, {
  status: {
    ...mixedProgress,
    counts: [{ state: "cancel_requested", episode_count: 3 }],
  },
});
assert.equal(phaseValues(tree).已派发, 3);
assert.equal(phaseValues(tree).执行结束, 0);
assert.equal(
  phaseValues(tree).已取消,
  0,
  "cancellation request is not a terminal result",
);
reset();
tree = render(runs.RunProgressOverview, {
  status: {
    ...mixedProgress,
    cancellation_requested: false,
    counts: [{ state: "timeout", episode_count: 2 }],
  },
});
assert.equal(
  phaseValues(tree).已派发,
  0,
  "a pre-dispatch timeout does not imply Worker execution",
);
assert.equal(phaseValues(tree).执行结束, 2);
assert.equal(phaseValues(tree).超时, 2);
reset();

runApi.getRun = async () => mixedProgress;
runApi.getRunConfiguration = async (id) => ({
  name: "Mixed outcomes",
  run_spec: { ...other, run_id: id },
});
const pageScores = [
  { status: "ok", reward: 0 },
  { status: "ok", reward: 0, success: false },
  { status: "ok", reward: 1, success: true },
  { status: "error" },
  undefined,
];
runApi.getResults = async (id, cursor, limit) => {
  assert.equal(id, mixedProgress.run_id);
  assert.equal(cursor, 0);
  assert.equal(limit, 20);
  return pageScores.map((score, i) => ({
    sequence: i + 1,
    result: {
      run_id: id,
      episode_id: `episode-${i}`,
      attempt_id: 1,
      sample_id: `sample-${i}`,
      execution_status: i === 4 ? "failed" : "completed",
      finished_at_ms: 1,
      score,
    },
  }));
};
tree = render(runs.RunDetail, { id: mixedProgress.run_id });
await settle();
tree = render(runs.RunDetail, { id: mixedProgress.run_id });
assert.ok(
  nodes(
    tree,
    (node) =>
      node.type === runs.RunProgressOverview &&
      node.props.status === mixedProgress,
  ).length,
);
assert.ok(
  nodes(
    tree,
    (node) => node.type === "Panel" && node.props.title === "样本与评分结果",
  ).length,
);
const scoreSummary = nodes(
  tree,
  (node) => node.props?.className === "run-score-summary",
)[0];
assert.equal(
  progressText(scoreSummary),
  "当前页 5 条结果正常评分 3评分异常 1未评分 1",
);
const scoreCounts = nodes(scoreSummary, (node) => node.type === "b").map(
  (node) => node.props.children,
);
assert.deepEqual(
  scoreCounts,
  [3, 1, 1],
  "grading counts describe the current page, not all 14 episodes",
);
assert.equal(
  nodes(scoreSummary, (node) => node.type === "span")[0].props.children[1],
  5,
);
const scoreRows = nodes(tree, (node) => node.type === "tr").slice(1);
assert.equal(
  progressText(nodes(scoreRows[0], (node) => node.type === "td")[2]),
  "已评分 · reward 0",
  "zero reward alone does not imply failure",
);
assert.ok(
  text(nodes(scoreRows[1], (node) => node.type === "td")[2]).startsWith(
    "未通过",
  ),
);
assert.ok(
  text(nodes(scoreRows[2], (node) => node.type === "td")[2]).startsWith("通过"),
);
assert.equal(
  text(nodes(scoreRows[3], (node) => node.type === "td")[2]),
  "评分异常",
);
assert.equal(
  text(nodes(scoreRows[4], (node) => node.type === "td")[2]),
  "未评分",
);
reset();

effectsEnabled = false;
// YAML actions use the visible edit, report failures, and never submit implicitly.
const ui = load("ui.tsx");
let editedConfig = { steps: 3 },
  editorDirty = false,
  editorAccepted = 0;
const editorProps = () => ({
  value: editedConfig,
  editable: true,
  onDirtyChange: (value) => {
    editorDirty = value;
  },
  onApply: (value) => {
    if (value.steps < 1) return false;
    editedConfig = value;
    editorAccepted++;
  },
});
const editorButton = (tree, label) =>
  nodes(tree, (n) => n.type === ui.Button && text(n).includes(label))[0].props;
tree = render(ui.YamlView, editorProps());
nodes(tree, (n) => n.type === "textarea")[0].props.onChange({
  target: { value: "steps: 4\n" },
});
assert.equal(editorDirty, true);
tree = render(ui.YamlView, editorProps());
let downloadedEdit;
d.download = (_name, content) => {
  downloadedEdit = content;
};
editorButton(tree, "下载 YAML").onClick();
assert.equal(downloadedEdit, "steps: 4\n");
assert.equal(editorAccepted, 0);
editorButton(tree, "确认修改").onClick();
assert.equal(editedConfig.steps, 4);
assert.equal(editorDirty, false);
tree = render(ui.YamlView, editorProps());
assert.ok(text(tree).includes("修改已应用"));
for (const invalid of ["steps: [", "steps: 0\n"]) {
  nodes(tree, (n) => n.type === "textarea")[0].props.onChange({
    target: { value: invalid },
  });
  tree = render(ui.YamlView, editorProps());
  editorButton(tree, "确认修改").onClick();
  tree = render(ui.YamlView, editorProps());
  assert.equal(editedConfig.steps, 4);
  assert.equal(editorAccepted, 1);
  assert.equal(editorDirty, true);
  assert.ok(nodes(tree, (n) => n.props.className === "error-text").length);
}
reset();
console.log(
  "PASS: configuration selection, validation and YAML downloads never submit runs or training; publication and management still use real APIs.",
);


// Cluster consumes the Server's current state, rather than stale drain flags.
reset();
effectsEnabled = true;
const cluster = load("Cluster.tsx");
const clusterWorker = {registration:{worker_id:"stopped",endpoint:"http://worker",capacity:3},
  state:"offline",ready:false,draining:true,seen_at_ms:1,
  heartbeat:{available_slots:3},reservations:[]};
runApi.getWorkerPage = async () => ({workers:[clusterWorker],total_workers:8,online_workers:3,
  offline_workers:5,ready_workers:3,capacity:13,ready_capacity:5,missing_heartbeat:0,matched_count:1});
render(cluster.Cluster);
await new Promise(resolve => setTimeout(resolve, 0));
tree = render(cluster.Cluster);
const workerRow = nodes(tree, n => n.type === "tr" && text(n).includes("stopped"))[0];
assert.ok(text(workerRow).includes("离线"));
assert.ok(!text(workerRow).includes("排空中"));
assert.ok(text(workerRow).includes("—"));
assert.equal(nodes(tree,n => n.type === "Metric" && n.props.label === "可调度槽位总量")[0].props.value,"5");
reset();
effectsEnabled = false;
console.log("PASS: offline Worker is not rendered as draining or with stale free slots; capacity uses the global ready summary.");


// Each page is one directory read, identities are data IDs, versions load on demand.
const datasetViews=load("DatasetBrowser.tsx");
const refA={id:"full-gsm8k",revision:"sha256:"+"a".repeat(64),split:"train",subset:""};
const refB={...refA,split:"test"};
const catalogCalls=[];
runApi.listDatasets=async()=>{throw Error("must not scan partitions")};
runApi.getDatasetComponent=async()=>{throw Error("must not resolve all manifests")};
runApi.listDatasetCatalog=async(search,offset)=>{catalogCalls.push([search,offset]);return {datasets:[{id:refA.id,version_count:2},{id:"full-gsm8k-probe",version_count:1}],next_offset:offset+20};};
const versionCalls=[];
const version={id:refA.id,revision:refA.revision,dataset_package:{id:"datasets/gsm8k",version:"1.0.0",digest:refA.revision},publication_status:"complete",expected_partitions:2,partitions:[{dataset:refA,sample_count:7473},{dataset:refB,sample_count:1319}]};
runApi.listDatasetVersions=async(id,offset)=>{versionCalls.push([id,offset]);return {versions:[version]};};
effectsEnabled=true;reset();
render(datasetViews.DatasetBrowser,{onImportCode(){},onImportData(){}});
await new Promise(r=>setTimeout(r,230));
tree=render(datasetViews.DatasetBrowser,{onImportCode(){},onImportData(){}});
assert.equal(catalogCalls.length,1);assert.equal(versionCalls.length,0);
assert.equal(nodes(tree,n=>n.type==="tbody")[0].props.children.length,2);
assert.ok(text(tree).includes("full-gsm8k-probe"));assert.ok(!text(tree).includes("列表分类"));
button(tree,"查看版本与划分").onClick();
tree=render(datasetViews.DatasetBrowser,{onImportCode(){},onImportData(){}});
const vn=nodes(tree,n=>typeof n.type==="function" && n.type.name==="DatasetVersions")[0];
reset();render(vn.type,vn.props);await new Promise(r=>setTimeout(r,0));
tree=render(vn.type,vn.props);assert.deepEqual(versionCalls,[[refA.id,0]]);
assert.equal(nodes(tree,n=>n.type==="tbody")[0].props.children.length,2);
assert.ok(text(tree).includes("7,473"));assert.ok(text(tree).includes("绑定代码包"));
const boundCodeNode = nodes(tree, n => typeof n.type === "function" && n.type.name === "DatasetCodeSource")[0];
assert.equal(boundCodeNode.props.component, version.dataset_package);

button(tree,"查看样本").onClick();tree=render(vn.type,vn.props);
assert.equal(tree.props.row.dataset.revision,refA.revision);
reset();
runApi.listDatasetVersions=async()=>({versions:[{...version,publication_status:"publishing",partitions:[version.partitions[0]]}]});
render(vn.type,vn.props);await new Promise(r=>setTimeout(r,0));tree=render(vn.type,vn.props);
assert.equal(button(tree,"查看样本").disabled,true);assert.ok(text(tree).includes("尚未发布"));
reset();
runApi.listDatasetCatalog=async()=>{throw Error("directory unavailable")};
render(datasetViews.DatasetBrowser,{onImportCode(){},onImportData(){}});await new Promise(r=>setTimeout(r,230));
tree=render(datasetViews.DatasetBrowser,{onImportCode(){},onImportData(){}});assert.ok(text(tree).includes("directory unavailable"));assert.equal(nodes(tree,n=>n.type==="tbody").length,0);
reset();effectsEnabled=false;
console.log("PASS: bounded dataset directory, lazy versions, exact identity and incomplete/error states.");

// Version selection reports the resolved parent state, not a speculative click.
reset(); effectsEnabled = false;
let selectedPackage;
const release104 = { id: "agents/openhands", version: "1.0.4", manifest: {} };
const release105 = { ...release104, version: "1.0.5" };
const pickerProps = () => ({ label: "训练智能体", defaultId: "", disabled: false,
  selected: selectedPackage,
  onSelect: (component) => { selectedPackage = component; } });
runApi.listPackages = async () => ({ releases: [release104, release105] });
let resolveSelection;
let selectionReads = 0;
runApi.getPackage = (reference) => {
  selectionReads++;
  return new Promise((resolve) => { resolveSelection = () => resolve({
    component: { ...reference, digest: "sha256:" + "a".repeat(64) }, manifest: {} }); });
};
tree = render(resources.PackagePicker, pickerProps());
await button(tree, "查询发布版本").onClick();
tree = render(resources.PackagePicker, pickerProps());
const releaseButton = (tree, version) => button(nodes(tree,
  n => n.type === "div" && n.props.className === "package-picker-result" && text(n).includes(version))[0], "选择");
const resolving = releaseButton(tree, "1.0.5").onClick();
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("正在选择…"));
assert.equal(nodes(tree, n => n.props.role === "status").length, 0);
assert.equal(releaseButton(tree, "1.0.4").disabled, true);
assert.equal(button(tree, "查询发布版本").disabled, true);
assert.equal(selectionReads, 1);
resolveSelection(); await resolving;
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("已选择：agents/openhands @ 1.0.5"));
assert.equal(releaseButton(tree, "1.0.5")["aria-pressed"], true);
assert.equal(releaseButton(tree, "1.0.5").disabled, true);
assert.equal(releaseButton(tree, "1.0.4")["aria-pressed"], false);
const retainedDigest = selectedPackage.digest;
runApi.getPackage = async () => { throw Error("release unavailable"); };
await releaseButton(tree, "1.0.4").onClick();
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("release unavailable"));
assert.equal(selectedPackage.version, "1.0.5");
assert.equal(selectedPackage.digest, retainedDigest);
assert.ok(text(tree).includes("已选择：agents/openhands @ 1.0.5"));
runApi.getPackage = async (reference) => ({ component: { ...reference, digest: retainedDigest }, manifest: {} });
await releaseButton(tree, "1.0.4").onClick();
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("已选择：agents/openhands @ 1.0.4"));
assert.equal(releaseButton(tree, "1.0.5")["aria-pressed"], false);
// Rejected role metadata must not fabricate a successful parent selection.
const rejectingProps = { ...pickerProps(), onSelect: () => { throw Error("wrong role"); } };
await releaseButton(render(resources.PackagePicker, rejectingProps), "1.0.5").onClick();
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("wrong role"));
assert.equal(selectedPackage.version, "1.0.4");
await button(tree, "查询发布版本").onClick();
tree = render(resources.PackagePicker, pickerProps());
assert.ok(text(tree).includes("已选择：agents/openhands @ 1.0.4"));
reset();
console.log("PASS: exact resolved agent/tool selections remain visible, selection loading is explicit, and failed reads or rejected roles preserve the prior choice.");

// Selection collects transport pages, loads versions only for the chosen ID,
// and keeps RunSpec selection when browsing or resolving a different choice.
reset(); effectsEnabled = true;
const choiceIds = Array.from({ length: 21 }, (_, i) => ({ id: i === 20 ? refA.id : "dataset-" + i, version_count: 21 }));
const choiceCatalogReads = [], choiceVersionReads = [], choiceSelections = [];
runApi.listDatasetCatalog = async (_search, offset) => {
  choiceCatalogReads.push(offset);
  return { datasets: choiceIds.slice(offset, offset + 20), next_offset: offset === 0 ? 20 : undefined };
};
const choiceVersions = Array.from({ length: 21 }, (_, i) => i === 20 ? version : ({ ...version,
  revision: "sha256:" + String(i).padStart(64, "0"), publication_status: "publishing", partitions: [] }));
runApi.listDatasetVersions = async (id, offset) => {
  choiceVersionReads.push([id, offset]);
  return { versions: choiceVersions.slice(offset, offset + 20), next_offset: offset === 0 ? 20 : undefined };
};
let choiceSelected;
const choiceProps = () => ({ label: "训练数据", selected: choiceSelected, exclude: refA,
  onSelect: async row => { choiceSelections.push(row); choiceSelected = row.dataset; } });
render(datasetViews.DatasetPicker, choiceProps()); await settle();
tree = render(datasetViews.DatasetPicker, choiceProps());
assert.deepEqual(choiceCatalogReads, [0, 20]); assert.deepEqual(choiceVersionReads, []);
assert.equal(nodes(tree, n => n.type === "option" && n.props.value === refA.id).length, 1, "dataset beyond the first page is selectable without paging");
assert.equal(nodes(tree, n => n.type === "Button" && /上一页|下一页/.test(text(n))).length, 0);
field(tree, "数据集").onChange({ target: { value: refA.id } });
render(datasetViews.DatasetPicker, choiceProps()); await settle();
tree = render(datasetViews.DatasetPicker, choiceProps());
assert.deepEqual(choiceVersionReads, [[refA.id, 0], [refA.id, 20]]);
assert.equal(nodes(tree, n => n.type === "option" && n.props.disabled && n.props.value?.startsWith("sha256:")).length, 20, "publishing versions cannot be selected");
field(tree, "版本").onChange({ target: { value: refA.revision } });
tree = render(datasetViews.DatasetPicker, choiceProps());
assert.equal(nodes(tree, n => n.type === "option" && n.props.value === runApi.datasetKey(refA))[0].props.disabled, true);
field(tree, "划分").onChange({ target: { value: runApi.datasetKey(refA) } });
assert.equal(choiceSelections.length, 0, "training partition cannot be reused for validation");
field(tree, "划分").onChange({ target: { value: runApi.datasetKey(refB) } }); await settle();
tree = render(datasetViews.DatasetPicker, choiceProps());
assert.equal(choiceSelections.length, 1); assert.equal(field(tree, "划分").value, runApi.datasetKey(refB));
assert.ok(text(tree).includes("已选择："));
const choiceSearch = nodes(tree, n => n.type === "SearchBox")[0]; choiceSearch.props.onChange("does-not-exist");
tree = render(datasetViews.DatasetPicker, choiceProps());
assert.equal(choiceSelected.split, "test"); assert.equal(field(tree, "划分").value, runApi.datasetKey(refB));
assert.deepEqual(choiceCatalogReads, [0, 20], "filtering names never scans manifests or partitions");
runApi.listDatasetCatalog = async (_search, offset) => {
  if (offset) throw Error("later directory page unavailable");
  return { datasets: choiceIds.slice(0, 20), next_offset: 20 };
};
reset(); render(datasetViews.DatasetPicker, { label: "数据", onSelect: async () => {} }); await settle();
tree = render(datasetViews.DatasetPicker, { label: "数据", onSelect: async () => {} });
assert.ok(text(tree).includes("later directory page unavailable"));
assert.equal(field(tree, "数据集").disabled, true, "failed later page is not advertised as the complete inventory");
runApi.listDatasetCatalog = async () => ({ datasets: [choiceIds[0]], next_offset: 0 });
reset(); render(datasetViews.DatasetPicker, { label: "数据", onSelect: async () => {} }); await settle();
tree = render(datasetViews.DatasetPicker, { label: "数据", onSelect: async () => {} });
assert.ok(text(tree).includes("无效的后续位置"));
reset(); effectsEnabled = false;
console.log("PASS: no-page dataset selection, lazy versions, exact partitions, retained selection and incomplete-directory failures.");

// Dataset navigation is unified; code and data imports keep different inputs.
reset(); effectsEnabled = false;
location.hash = "#/datasets?search=existing";
tree = render(resources.Datasets);
assert.equal(nodes(tree, n => n.type === "Tabs").length, 0);
const browserOf = view => nodes(view, n => n.type === datasetViews.DatasetBrowser)[0];
assert.equal(browserOf(tree).props.initialSearch, "existing");
browserOf(tree).props.onImportCode();
tree = render(resources.Datasets);
let importNode = nodes(tree, n => n.type === delivery.ResourceDelivery)[0];
assert.equal(importNode.props.resource.kind, "dataset");
assert.equal(importNode.props.component, undefined, "code import starts with an uploaded project");
importNode.props.onClose();
tree = render(resources.Datasets);
assert.equal(browserOf(tree).props.revision, 1, "closing import refreshes the existing dataset list");
browserOf(tree).props.onImportData();
tree = render(resources.Datasets);
assert.equal(nodes(tree, n => n.type === delivery.ResourceDelivery).length, 0, "data import requires a code version");
const codePicker = nodes(tree, n => n.type === resources.PackagePicker)[0];
assert.equal(codePicker.props.role, "dataset");
const importComponent = { id: "dataset-code", version: "1.2.3", digest: "sha256:" + "d".repeat(64) };
codePicker.props.onSelect(importComponent, {});
tree = render(resources.Datasets);
importNode = nodes(tree, n => n.type === delivery.ResourceDelivery)[0];
assert.equal(importNode.props.component, importComponent, "data import retains the resolved code identity");
const dataImportProps = importNode.props;
importNode.props.onClose();
tree = render(resources.Datasets);
browserOf(tree).props.onImportData();
tree = render(resources.Datasets);
assert.ok(nodes(tree, n => n.type === resources.PackagePicker).length, "reopening data import cannot retain an old code selection");
nodes(tree, n => n.type === "Modal")[0].props.onClose();
tree = render(resources.Datasets);
assert.equal(browserOf(tree).props.onManageCode, undefined);
assert.equal(nodes(tree, n => n.type === "Modal").length, 0, "closing import leaves only the dataset list");
const detailNode = render(resources.DatasetDetail, { id: "data%2Fone" });
assert.equal(detailNode.type, resources.Datasets);
assert.equal(detailNode.props.exactId, "data/one");

// Exercise the existing delivery endpoints through each imported input kind.
let uploadedFiles = [], datasetInputs = [];
runApi.uploadArchive = async file => {
  uploadedFiles.push(file.name);
  return { id: file.name, name: file.name, size_bytes: 10 };
};
runApi.publishDataset = async (uploadId, component, key) => {
  datasetInputs.push({ uploadId, component });
  return { id: key };
};
reset();
tree = render(delivery.ResourceDelivery, dataImportProps);
assert.equal(nodes(tree, n => n.type === "Field" && n.props.label === "代码项目 ZIP").length, 0);
const dataFileInput = field(tree, "数据目录 ZIP");
dataFileInput.onChange({ target: { files: [{ name: "data.zip" }] } });
await settle();
tree = render(delivery.ResourceDelivery, dataImportProps);
await button(tree, "准备并发布数据").onClick();
await settle();
assert.equal(datasetInputs.length, 1);
assert.equal(datasetInputs[0].uploadId, "data.zip");
assert.equal(datasetInputs[0].component, importComponent);
reset();
const codeImportProps = { resource: { kind: "dataset", id: "", version: "" }, onClose() {} };
tree = render(delivery.ResourceDelivery, codeImportProps);
assert.equal(nodes(tree, n => n.type === "Field" && n.props.label === "数据目录 ZIP").length, 0);
field(tree, "代码项目 ZIP").onChange({ target: { files: [{ name: "code.zip" }] } });
await settle();
tree = render(delivery.ResourceDelivery, codeImportProps);
const beforeCodeImports = publishInputs.length;
await button(tree, "构建并发布代码").onClick();
await settle();
assert.equal(publishInputs.length, beforeCodeImports + 1);
assert.equal(publishInputs.at(-1).input.role, "dataset");
assert.equal(publishInputs.at(-1).input.upload_id, "code.zip");
assert.deepEqual(uploadedFiles, ["data.zip", "code.zip"]);
reset();
console.log("PASS: unified dataset navigation, separate code/data imports, fixed code binding and existing publication endpoints.");

effectsEnabled = true; reset();
const sourceReads = [];
let failSource = true;
runApi.getPackageSource = async (reference, signal) => {
  sourceReads.push({ reference, signal });
  if (failSource) throw Error("source unavailable");
  return { "adapter.py": "bound source" };
};
tree = render(boundCodeNode.type, boundCodeNode.props);
assert.equal(sourceReads.length, 0, "listing versions does not fetch source");
button(tree, "查看绑定代码").onClick();
render(boundCodeNode.type, boundCodeNode.props); await settle();
tree = render(boundCodeNode.type, boundCodeNode.props);
assert.ok(text(tree).includes("source unavailable"));
assert.equal(sourceReads[0].reference, version.dataset_package);
failSource = false;
button(tree, "重试读取代码").onClick();
render(boundCodeNode.type, boundCodeNode.props); await settle();
tree = render(boundCodeNode.type, boundCodeNode.props);
const boundSource = nodes(tree, n => n.props?.origin === "当前数据版本绑定的代码")[0];
assert.equal(boundSource.props.files["adapter.py"], "bound source");
button(tree, "收起绑定代码").onClick();
tree = render(boundCodeNode.type, boundCodeNode.props);
assert.equal(nodes(tree, n => n.props?.origin === "当前数据版本绑定的代码").length, 0);
assert.ok(sourceReads.at(-1).signal.aborted);
reset(); effectsEnabled = false;
// The editor stays usable locally, but privileged builds use the existing capability.
for (const allowed of [false, true]) {
  context.capabilities = { platform: true, publication: allowed, environment_publication: true };
  tree = render(resources.ComponentEditor, { scope: "agent" });
  assert.ok(button(tree, "保存草稿"));
  assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("构建与校验声明")).length, allowed ? 1 : 0);
  assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("发布组件")).length, allowed ? 1 : 0);
  reset();
}
context.capabilities = { publication: true };
for (const kind of ["agent", "tool"]) {
  const catalog = resources.ComponentCatalog({ kind });
  assert.equal(catalog.props.role, kind === "tool" ? "tools" : "agent");
  const page = render(catalog.type, catalog.props);
  assert.ok(button(page, "上传代码项目"));
  reset();
}
context.capabilities = { platform: true, publication: false };
context.identity = { workspace_id: "alice-space" };
for (const kind of ["agent", "tool"]) {
  const catalog = resources.ComponentCatalog({ kind });
  const page = render(catalog.type, catalog.props);
  assert.equal(nodes(page, n => n.type === "Button" && text(n).includes("上传代码项目")).length, 0);
  const viewTabs = nodes(page, n => n.props?.value === "all" && typeof n.props?.onChange === "function")[0];
  assert.ok(viewTabs, "platform hub exposes workspace/public selector");
  viewTabs.props.onChange("mine");
  const changed = render(catalog.type, catalog.props);
  assert.ok(nodes(changed, n => n.props?.value === "mine").length);
  reset();
}
context.identity = undefined;
context.capabilities = {};
console.log("PASS: bound source is lazy, pinned and retryable; agent/tool catalogs remain available.");

// Exact Hub selections enter the same assistant and are re-resolved through Web.
effectsEnabled = true;
const commandSelectionReads = [];
runApi.getDatasetManifest = async reference => {
  commandSelectionReads.push(structuredClone(reference));
  return { dataset: reference, dataset_package: datasetPackage };
};
runApi.getTrainingTemplate = async () => structuredClone(d.sources.verl.sync);
for (const purpose of ["evaluation", "trajectory_collection", "training"]) {
  reset();
  tree = render(guide.CommandGuide, { initialPurpose: purpose, dataset: publishedDataset });
  button(tree, "打开配置助手").onClick();
  assert.equal(new URLSearchParams(location.hash.split("?")[1]).get("purpose"), purpose);
  assert.equal(JSON.stringify(d.configurationDataset()), JSON.stringify(publishedDataset));
  reset();
  const wizard = purpose === "training" ? training.TrainingNew : runs.RunWizard;
  render(wizard); await settle();
  tree = render(wizard);
  const picker = nodes(tree, n => n.type === datasetViews.DatasetPicker && n.props.label !== "独立验证集")[0];
  assert.equal(JSON.stringify(picker.props.selected), JSON.stringify(publishedDataset));
  assert.deepEqual(commandSelectionReads.at(-1), publishedDataset);
  assert.equal(sentInputs.length, 0);
  assert.equal(trainingInputs.length, 0);
}
reset();
runApi.getDatasetManifest = async () => { throw Error("selected resource unavailable"); };
render(runs.RunWizard); await settle();
tree = render(runs.RunWizard);
assert.ok(text(tree).includes("selected resource unavailable"));
assert.equal(nodes(tree, n => n.type === datasetViews.DatasetPicker)[0].props.selected.id, "",
  "failed explicit Hub selection must not silently reuse a previous draft dataset");
location.hash = "#/runs/new?dataset=%7B%7D";
assert.throws(() => d.configurationDataset(), /固定版本/);
reset(); effectsEnabled = false;
console.log("PASS: Hub-to-command selection is pinned, revalidated, and never submits a task.");

assert.equal(d.scopedDraftKey("draft", undefined), undefined);
assert.equal(d.scopedDraftKey("draft", {}), "draft");
assert.equal(d.scopedDraftKey("draft", {platform:true}), undefined);
assert.notEqual(d.scopedDraftKey("draft", {platform:true}, {user_id:"alice",workspace_id:"team"}),
  d.scopedDraftKey("draft", {platform:true}, {user_id:"bob",workspace_id:"team"}));
assert.notEqual(d.scopedDraftKey("draft", {platform:true}, {user_id:"alice",workspace_id:"personal"}),
  d.scopedDraftKey("draft", {platform:true}, {user_id:"alice",workspace_id:"team"}));
console.log("PASS: drafts are separated by verified account/workspace and unavailable during identity checks.");
