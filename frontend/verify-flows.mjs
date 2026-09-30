import fs from "node:fs";
import vm from "node:vm";
import path from "node:path";
import assert from "node:assert/strict";
import ts from "typescript";
import { randomUUID } from "node:crypto";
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
const location = { hash: "#/runs/new?purpose=evaluation" };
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
    crypto: { randomUUID },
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
    window: { scrollTo() {} },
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
field(tree, "数据集版本与划分").onChange({
  target: { value: runApi.datasetKey(publishedDataset) },
});
await settle();
tree = render(runs.RunWizard);
assert.equal(
  field(tree, "数据集版本与划分").value,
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
pickerNode = nodes(tree, (n) => n.props?.label === "选择工具包发布")[0];
pickerNode.props.onSelect(liveTool, {
  provided_tools: [
    { implementation: { id: "tools/custom/tools/greet", version: "0.2.0" } },
  ],
});
tree = render(runs.RunWizard);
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
  button(tree, "创建真实运行").disabled,
  true,
  "validation is required before submission",
);
button(tree, "校验配置与发布版本").onClick();
await settle();
tree = render(runs.RunWizard);
assert.equal(checkedInputs.length, 1);
assert.equal(button(tree, "创建真实运行").disabled, false);
const beforeRuns = state.runs.length;
const createReal = button(tree, "创建真实运行");
createReal.onClick();
createReal.onClick();
await settle();
tree = render(runs.RunWizard);
assert.equal(
  sentInputs.length,
  1,
  "double click does not create another identity",
);
assert.equal(sentInputs[0].run.dataset.revision, publishedDataset.revision);
assert.equal(sentInputs[0].run.agent.implementation.digest, liveAgent.digest);
assert.equal(sentInputs[0].run.tools[0].implementation.digest, liveTool.digest);
assert.equal(sentInputs[0].run.model.credential_ref, "registered-credential");
assert.equal(
  state.runs.length,
  beforeRuns,
  "the run store must not be modified to simulate acceptance",
);
finishSubmit();
await settle();
tree = render(runs.RunWizard);
await settle();
tree = render(runs.RunWizard);
assert.ok(button(tree, "查看真实运行"));
const originalKey = sentInputs[0].key;
reset();
tree = render(runs.RunWizard);
await settle();
tree = render(runs.RunWizard);
assert.equal(
  sentInputs.length,
  1,
  "refresh only queries persisted submission status",
);
assert.equal(
  JSON.parse(storage.get("uenv-live-run-submission-v1")).id,
  originalKey,
);
assert.ok(button(tree, "查看真实运行"));
button(tree, "开始另一条运行").onClick();
tree = render(runs.RunWizard);
assert.equal(storage.has("uenv-live-run-submission-v1"), false);
reset();
effectsEnabled = false;

// YAML applies a new dataset identity even when it is outside the current page,
// while shape errors / inline secrets leave the last valid input unchanged.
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
  field(tree, "数据集版本与划分").value,
  runApi.datasetKey(other.dataset),
);
yaml = nodes(tree, (n) => n.type === "YamlView" && n.props.editable)[0];
yaml.props.onApply({ ...other, tools: {} });
tree = render(runs.RunWizard);
assert.equal(
  field(tree, "数据集版本与划分").value,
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
assert.equal(button(tree, "创建真实运行").disabled, true);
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
runApi.getDeploymentTargets = async () => ({
  workers: [{ worker_id: "worker-1", node: "one", process_profiles: [] }],
  server: "http://server",
  hub: "http://hub",
});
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
field(tree, "共享模型路径").onChange({ target: { value: "/shared/model" } });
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
tree = render(training.TrainingNew);
runEditor = nodes(
  tree,
  (n) => n.type === "YamlView" && n.props.value?.purpose === "training",
)[0];
runEditor.props.onApply({ ...updated, purpose: "evaluation" });
tree = render(training.TrainingNew);
assert.equal(
  nodes(
    tree,
    (n) => n.type === "YamlView" && n.props.value?.purpose === "training",
  )[0].props.value.purpose,
  "training",
);
const start = button(tree, "启动真实训练");
start.onClick();
start.onClick();
await settle();
assert.equal(trainingInputs.length, 1);
assert.equal(trainingInputs[0].input.run.limits.total_timeout_ms, 987654);
assert.equal(
  trainingInputs[0].input.trainer.actor_rollout_ref.model.path,
  "/shared/model",
);
assert.ok(location.hash.includes(trainingInputs[0].key));
reset();
const pendingTraining = "training-lost-reply";
storage.set("uenv-pending-training-v1", pendingTraining);
runApi.getOperation = async (id) => {
  assert.equal(id, pendingTraining);
  return {
    id,
    kind: "training",
    state: "unknown",
    stage: "preparing_and_submitting",
    created_at_ms: 1,
    updated_at_ms: 1,
  };
};
tree = render(training.TrainingNew);
await settle();
tree = render(training.TrainingNew);
assert.equal(
  trainingInputs.length,
  1,
  "refresh only reads the original training operation",
);
assert.ok(button(tree, "启动真实训练").disabled);
assert.ok(button(tree, "查看原训练"));
button(tree, "创建另一份训练（保留原任务）").onClick();
tree = render(training.TrainingNew);
assert.equal(storage.has("uenv-pending-training-v1"), false);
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
});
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
button(tree, "请求停止").onClick();
await settle();
tree = render(training.TrainingDetail, { id: "real-training" });
assert.deepEqual(stopCalls, [{ id: "real-training", flag: true }]);
assert.ok(
  nodes(
    tree,
    (n) =>
      n.type === "Metric" &&
      n.props.label === "Ray 状态" &&
      n.props.value === "训练运行中",
  ).length,
);
assert.ok(button(tree, "请求停止").disabled);
reset();
effectsEnabled = false;
console.log(
  "PASS: live task selection, validation, idempotency and refresh; publication waits for Hub; deployment uses fixed identity; training uses real requests, preserves configs and does not fabricate termination or metrics.",
);
