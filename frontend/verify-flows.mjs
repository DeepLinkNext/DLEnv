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
const clipboardWrites = [];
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
      (v) => { slots[i] = typeof v === "function" ? v(slots[i]) : v; },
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
    navigator: { clipboard: { writeText: async value => { clipboardWrites.push(value); } } },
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
const liveAgent = { id: "agents/custom", version: "0.1.0", digest: "sha256:" + "a".repeat(64) };
const settle = () => new Promise((resolve) => setImmediate(resolve));
// Publication becomes enableable only after a confirmed Hub result.
const delivery = load("ResourceDelivery.tsx");
effectsEnabled = true;
const authored = {
  kind: "agent",
  id: "agents/custom",
  version: "1.0.0",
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
assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("预热所选版本")).length, 0);
context.capabilities = { management: true, deployment: true };
tree = render(delivery.ResourceDelivery, { resource: authored, component: liveAgent, onClose() {} });
await settle();
assert.equal(targetReads, 1, "existing deployment capability enables the original node query");
context.capabilities = { platform: true, deployment: false };
tree = render(delivery.ResourceDelivery, { resource: authored, component: liveAgent, onClose() {} });
assert.equal(nodes(tree, n => n.type === "Button" && text(n).includes("预热所选版本")).length, 0, "a capability change hides previously loaded deployment controls");
assert.equal(targetReads, 1);
context.capabilities = { management: true, deployment: true };
reset();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
assert.ok(button(tree, "构建并发布代码").disabled, "publication requires an uploaded project");
runApi.uploadArchive = async file => ({ id: "agent-upload", name: file.name, size_bytes: 10 });
field(tree, "代码项目 ZIP").onChange({ target: { files: [{ name: "agent.zip" }] } });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
const publishButton = button(tree, "构建并发布代码");
publishButton.onClick();
publishButton.onClick();
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
await settle();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
assert.equal(publishInputs.length, 1);
assert.equal(publishInputs[0].input.upload_id, "agent-upload");
assert.equal(publishInputs[0].input.files, undefined);
assert.equal(
  nodes(
    tree,
    (n) => n.type === "Button" && text(n).includes("预热所选版本"),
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
assert.ok(button(tree, "预热所选版本").disabled);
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
    stage: "preparing_resources",
    created_at_ms: 1,
    updated_at_ms: 1,
  });
};
button(tree, "预热所选版本").onClick();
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

// Training details continue to use the existing backend after wizard removal.
reset();
const updated = d.makeConfig("gsm8k", "training");
updated.dataset = publishedDataset;
updated.agent.implementation = liveAgent;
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
for (const local of [false, true]) {
  reset();
  runApi.getTraining = async () => ({...detail, framework:"slime", local_execution:local,
    job:{...job,state:"FAILED",resources_released:false,stop_requested:true},
    attempts:[{request:{attempt_id:"attempt-one"},observation:{state:"failed"}}]});
  tree = render(training.TrainingDetail, {id:"real-training"});
  await settle();
  tree = render(training.TrainingDetail, {id:"real-training"});
  assert.equal(nodes(tree, n => n.type === "Button" && text(n) === "清理所属资源").length, local ? 0 : 1);
  if (local) {
    assert.ok(text(tree).includes("本机资源尚未确认释放"));
    assert.ok(!text(tree).includes("uenv training resume"), "slime must not offer unimplemented checkpoint recovery");
  }
}
reset();
runApi.getTraining = async () => ({...detail, framework: "slime", local_execution: false,
  execution_config: {trainer: {slime: {num_rollout: 4}}},
  job: {...job, state: "SUCCEEDED"}});
runApi.getTrainingOutput = async (_id, kind) => ({records: kind === "metrics" ? [
  {step: 3, data: {"rollout/raw_reward": 0.25, "rollout/rewards": 0.0, "train/grad_norm": 2.0}},
] : [], next_offset: 1, has_more: false});
tree = render(training.TrainingDetail, {id: "real-training"});
await settle();
tree = render(training.TrainingDetail, {id: "real-training"});
await settle();
tree = render(training.TrainingDetail, {id: "real-training"});
assert.equal(nodes(tree, n => n.type === "Metric" && n.props.value === "4 / 4 步").length, 1);
assert.equal(nodes(tree, n => n.type === "Metric" && n.props.value === "0.2500").length, 1);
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
assert.ok(!text(tree).includes("配置助手"));
reset();
context.capabilities = {platform:true,local_training:true,submissions:true,environment_publication:true};
tree = render(guide.CommandGuide, {initialPurpose:"training"});
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && /--execution local --framework verl --id \S+ --run train.yaml --trainer trainer.yaml --mode sync/.test(n.props.command)).length, 1);
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.includes("managed-client.yaml")).length, 0);
reset();
context.capabilities = {training:true,training_frameworks:{slime:["sync"]}};
tree = render(guide.CommandGuide, {initialPurpose:"training"});
assert.equal(nodes(tree, n => typeof n.props?.command === "string" && n.props.command.includes("--framework slime")).length, 1);
assert.equal(nodes(tree, n => n.props?.command?.includes("integrations.slime.configuration")).length, 1);
assert.equal(nodes(tree, n => n.type === "Tabs")[1].props.value, "slime");
reset();
context.capabilities = {platform:true,local_training:true,submissions:true,environment_publication:true};
for (const [role, label, directory, chapter] of [
  ["dataset", "环境", "my-environment", "custom-dataset"],
  ["agent", "智能体", "my-agent", "custom-agent"],
  ["tools", "工具", "my-tools", "custom-tool"],
]) {
  tree = render(guide.PublicationGuide, { role });
  button(tree, `通过 CLI 发布${label}`).onClick();
  tree = render(guide.PublicationGuide, { role });
  assert.equal(nodes(tree, n => n.type === "Modal")[0].props.title, `发布自定义${label}`);
  assert.equal(nodes(tree, n => n.props?.command === "uenv hub namespace").length, 0);
  const publicationCommands = nodes(tree, n => typeof n.props?.command === "string").map(n => n.props.command);
  const initCommand = `uenv init ${role} ./${directory}`;
  const publishCommand = `uenv package publish ./${directory}${role === "dataset" ? "/code" : ""} --output component.json`;
  assert.deepEqual(Array.from(publicationCommands), [
    `uenv login --url ${location.origin}`, initCommand, publishCommand,
    ...(role === "dataset" ? [`uenv data publish ./${directory}/data --package component.json`] : []),
  ]);
  assert.ok(nodes(tree, n => n.type === "a" && n.props.href.endsWith(`?page=${chapter}`)).length);
  const dataCommands = nodes(tree, n => n.props?.command?.startsWith("uenv data "));
  assert.deepEqual(Array.from(dataCommands, n => n.props.command), role === "dataset" ? ["uenv data publish ./my-environment/data --package component.json"] : []);
  if (role !== "dataset") assert.ok(!text(tree).includes("dataset.yaml"));
  reset();
}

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
assert.deepEqual(
  JSON.parse(JSON.stringify(d.trainingStatus({...trainingDetail,job:{...trainingDetail.job,state:"STOPPED"}}))),
  {status:"cancelled",statusLabel:"已停止"},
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
for (const [state,label] of [["pause_requested","暂停中"],["paused","已暂停"],["resuming","恢复中"]]) {
  const item = runList.catalogItem({...evalCatalog,state,phase:state,ended:20});
  assert.equal(item.status,state);
  assert.equal(item.statusLabel,label);
  assert.equal(item.progress.value,20);
  assert.equal(d.stateNames[state],label);
}
const runCatalogQueries = [];
const savedListCatalog = runApi.listCatalog;
runApi.listCatalog = async query => {runCatalogQueries.push(query);return {items:[],total:0};};
reset();
tree = render(runList.RunList,{trainingEnabled:true,tokenRevision:0,revision:0});
await settle();
for (const state of ["pause_requested","paused","resuming"]) {
  const select = nodes(tree,node=>node.type==="select" && node.props["aria-label"]==="执行状态")[0];
  assert.equal(nodes(select,node=>node.type==="option" && node.props.value===state).length,1);
  select.props.onChange({target:{value:state}});
  tree = render(runList.RunList,{trainingEnabled:true,tokenRevision:0,revision:0});
  await settle();
  assert.equal(runCatalogQueries.at(-1).state,state,"state filter is sent to the authoritative catalog");
}
reset();
runApi.listCatalog = savedListCatalog;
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
tree = render(runs.RunProgressOverview, {status:{
  ...mixedProgress,cancellation_requested:false,
  counts:[{state:"queued",episode_count:2},{state:"resuming",episode_count:3},
    {state:"dispatched",episode_count:4},{state:"pause_requested",episode_count:5},
    {state:"paused",episode_count:6},{state:"completed",episode_count:1}],
}});
assert.equal(phaseValues(tree).排队,5);
assert.equal(phaseValues(tree).已派发,9);
assert.equal(phaseValues(tree).执行结束,1);
assert.ok(progressText(tree).includes("其中恢复中 3"));
assert.ok(progressText(tree).includes("其中暂停中 5"));
assert.ok(progressText(tree).includes("已暂停 6 个 Episode"));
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
const savedRunIdentity = context.identity;
const savedRunConfiguration = runApi.getRunConfiguration;
context.identity = {workspace_id:"paused-run-owner"};
runApi.getRunConfiguration = async id => ({...(await savedRunConfiguration(id)),can_cancel:true});
for (const state of ["pause_requested","paused","resuming"]) {
  reset();
  runApi.getRun = async () => ({...mixedProgress,cancellation_requested:false,counts:[{state,episode_count:1}]});
  tree = render(runs.RunDetail,{id:mixedProgress.run_id});
  await settle();
  tree = render(runs.RunDetail,{id:mixedProgress.run_id});
  assert.equal(Boolean(button(tree,"取消运行").disabled),false,"unfinished paused runs can still be cancelled");
}
reset();
runApi.getRunConfiguration = async id => ({...(await savedRunConfiguration(id)),can_cancel:false});
tree = render(runs.RunDetail,{id:mixedProgress.run_id});
await settle();
tree = render(runs.RunDetail,{id:mixedProgress.run_id});
assert.equal(button(tree,"取消运行").disabled,true,"resume states do not bypass Server cancellation authorization");
context.identity = savedRunIdentity;
runApi.getRunConfiguration = savedRunConfiguration;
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
  "PASS: run and training details, publication and management continue to use real APIs.",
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
// Resource browsing retains publication and source access without a web editor.
assert.equal(resources.ComponentEditor, undefined);
for (const allowed of [false, true]) {
  context.capabilities = { platform: true, publication: allowed, environment_publication: true };
  const datasetPage = render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
  assert.equal(nodes(datasetPage, n => n.type === guide.PublicationGuide)[0].props.role, "dataset");
  assert.equal(nodes(datasetPage, n => n.type === "Button" && text(n).includes("开发数据集代码")).length, 0);
  for (const kind of ["agent", "tool"]) {
    reset();
    const catalog = resources.ComponentCatalog({ kind });
    const page = render(catalog.type, catalog.props);
    assert.equal(nodes(page, n => n.type === "Button" && text(n).includes("从 SDK 模板开发")).length, 0);
    const publicationGuide = nodes(page, n => n.type === guide.PublicationGuide)[0];
    assert.equal(publicationGuide.props.role, kind === "tool" ? "tools" : "agent");
    assert.equal(nodes(page, n => n.type === "Button" && text(n).includes("上传代码项目")).length, allowed ? 1 : 0);
  }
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
effectsEnabled = true;
const hubCatalogViews = [];
runApi.packageCatalog = async (...args) => {
  hubCatalogViews.push(args.at(-1));
  return { packages: [] };
};
for (const kind of ["agent", "tool"]) {
  const catalog = resources.ComponentCatalog({ kind });
  const page = render(catalog.type, catalog.props);
  assert.equal(nodes(page, n => n.type === "Button" && text(n).includes("上传代码项目")).length, 0);
  const viewTabs = nodes(page, n => n.props?.value === "public" && typeof n.props?.onChange === "function")[0];
  assert.equal(hubCatalogViews.at(-1), "public");
  assert.ok(viewTabs, "platform hub exposes workspace/public selector");
  viewTabs.props.onChange("mine");
  const changed = render(catalog.type, catalog.props);
  assert.ok(nodes(changed, n => n.props?.value === "mine").length);
  assert.equal(hubCatalogViews.at(-1), "mine");
  await settle();
  reset();
}
context.identity = undefined;
context.capabilities = {};
console.log("PASS: bound source is lazy, pinned and retryable; agent/tool catalogs remain available.");

// All purposes use the same CLI guide; browsing never validates or submits work.
effectsEnabled = true;
let unexpectedRequests = 0;
for (const method of ["validateRun", "submitRun", "validateTraining", "createTraining", "getTrainingTemplate", "getDatasetManifest"])
  runApi[method] = async () => { unexpectedRequests++; throw Error("Command guide must not prepare work"); };
context.capabilities = { platform: true, submissions: true, local_training: true };
for (const [purpose, file] of [["evaluation", "evaluate.yaml"], ["trajectory_collection", "collect.yaml"], ["training", "train.yaml"]]) {
  reset();
  tree = render(guide.CommandGuide, { initialPurpose: purpose, dataset: publishedDataset });
  await settle();
  assert.ok(text(tree).includes(publishedDataset.revision));
  assert.ok(!text(tree).includes("配置助手"));
  assert.equal(nodes(tree, n => ["DatasetPicker", "ConfigEditor", "RunCreationLayout"].includes(n.type)).length, 0);
  const commands = nodes(tree, n => typeof n.props?.command === "string").map(n => n.props.command);
  assert.ok(commands.includes("python -m pip install -U uenv-bridge"));
  assert.ok(commands.some(c => c.includes("--run " + file)));
  if (purpose === "training") {
    const command = commands.find(c => c.includes("training start"));
    tree = render(guide.CommandGuide, { initialPurpose: purpose, dataset: publishedDataset });
    assert.ok(nodes(tree, n => n.props?.command === command).length, "rerender preserves the training ID");
  }
}
assert.equal(unexpectedRequests, 0);
reset(); effectsEnabled = false;
console.log("PASS: all task types use CLI commands without configuration forms or submission requests.");

// Workspace names are presentation only; navigation, selection and copying use full IDs.
const nameWorkspace = "00000000-0000-4000-8000-000000000001";
const namePrefix = `workspaces/${nameWorkspace}/`;
context.identity = { workspace_id: nameWorkspace };
context.capabilities = { platform: true };
assert.equal(d.resourceName(namePrefix + "my-dataset", nameWorkspace), "my-dataset");
assert.equal(d.resourceName(namePrefix + "nested/my-dataset", nameWorkspace), "nested/my-dataset");
for (const id of ["datasets/gsm8k", "workspaces/another-space/my-dataset", namePrefix])
  assert.equal(d.resourceName(id, nameWorkspace), id);
assert.equal(d.resourceName(namePrefix + "my-dataset"), namePrefix + "my-dataset");
const fullIdCopy = view => nodes(view, n => n.type === guide.CopyCommand && n.props.label === "ID")[0]?.props;
const ownRef = { ...refA, id: namePrefix + "my-dataset" };
const ownVersion = { ...version, id: ownRef.id, dataset_package: { ...version.dataset_package, id: ownRef.id },
  partitions: [{ dataset: ownRef, sample_count: 2 }] };
const nameReads = [];
runApi.listDatasetCatalog = async (_search, _offset, _signal, view) => {
  nameReads.push(["catalog", view]); return { datasets: [{ id: ownRef.id, version_count: 1 }] };
};
runApi.listDatasetVersions = async (id, _offset, _signal, view) => {
  nameReads.push(["versions", id, view]); return { versions: [ownVersion] };
};
reset(); effectsEnabled = true;
render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
tree = render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
nodes(tree, n => n.props.value === "public" && typeof n.props.onChange === "function")[0].props.onChange("mine");
render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
await new Promise(resolve => setTimeout(resolve, 230));
tree = render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
const ownRow = nodes(tree, n => n.type === "tbody")[0];
assert.equal(text(nodes(ownRow, n => n.type === "strong")[0]), "my-dataset");
assert.equal(nodes(ownRow, n => n.type === "strong")[0].props.title, ownRef.id);
button(tree, "查看版本与划分").onClick();
tree = render(datasetViews.DatasetBrowser, { onImportCode() {}, onImportData() {} });
const ownVersions = nodes(tree, n => typeof n.type === "function" && n.type.name === "DatasetVersions")[0];
assert.equal(ownVersions.props.id, ownRef.id);
reset(); render(ownVersions.type, ownVersions.props); await settle();
tree = render(ownVersions.type, ownVersions.props);
assert.equal(tree.props.title, "my-dataset");
assert.equal(fullIdCopy(tree).command, ownRef.id);
assert.deepEqual(nameReads.at(-1), ["versions", ownRef.id, "mine"]);
button(tree, "查看样本").onClick();
tree = render(ownVersions.type, ownVersions.props);
const ownSheet = tree;
runApi.getDatasetManifest = async ref => {
  nameReads.push(["manifest", ref.id]); return { dataset_package: ownVersion.dataset_package };
};
runApi.getSamples = async ref => { nameReads.push(["samples", ref.id]); return []; };
reset(); render(ownSheet.type, ownSheet.props); await settle();
tree = render(ownSheet.type, ownSheet.props);
assert.equal(tree.props.title, "my-dataset");
assert.equal(fullIdCopy(tree).command, ownRef.id);
assert.deepEqual(nameReads.slice(-2), [["manifest", ownRef.id], ["samples", ownRef.id]]);
button(tree, "用于运行").onClick(); tree = render(ownSheet.type, ownSheet.props);
assert.equal(nodes(tree, n => n.type === guide.CommandGuide)[0].props.dataset.id, ownRef.id);

reset(); render(datasetViews.DatasetPicker, { label: "训练数据", selected: ownRef, onSelect: async () => {} }); await settle();
tree = render(datasetViews.DatasetPicker, { label: "训练数据", selected: ownRef, onSelect: async () => {} });
const ownOption = nodes(tree, n => n.type === "option" && n.props.value === ownRef.id)[0];
assert.equal(text(ownOption), "my-dataset");
assert.ok(text(tree).includes("已选择：my-dataset / train"));

for (const kind of ["agent", "tool"]) {
  const id = namePrefix + (kind === "agent" ? "my-agent" : "my-tools");
  const name = d.resourceName(id, nameWorkspace);
  const release = { id, version: "0.1.0", manifest: {} };
  const packageReads = [];
  runApi.packageCatalog = async role => { packageReads.push(["catalog", role]); return { packages: [{ id, version_count: 1 }] }; };
  runApi.listPackageReleases = async value => { packageReads.push(["versions", value]); return { releases: [release] }; };
  runApi.getPackage = async ref => { packageReads.push(["resolve", ref.id, ref.version]); return { component: { ...ref, digest: refA.revision }, manifest: {} }; };
  reset();
  const catalog = resources.ComponentCatalog({ kind });
  render(catalog.type, catalog.props); await settle();
  tree = render(catalog.type, catalog.props);
  assert.equal(text(nodes(tree, n => n.type === "tbody")[0]).startsWith(name), true);
  button(tree, "查看版本").onClick(); tree = render(catalog.type, catalog.props);
  const packageVersions = nodes(tree, n => typeof n.type === "function" && n.type.name === "PackageVersions")[0];
  assert.equal(packageVersions.props.id, id);
  packageVersions.props.onSelect(release); tree = render(catalog.type, catalog.props);
  const packageSheet = nodes(tree, n => typeof n.type === "function" && n.type.name === "PackageSheet")[0];
  reset(); render(packageVersions.type, packageVersions.props); await settle();
  tree = render(packageVersions.type, packageVersions.props);
  assert.equal(tree.props.title, name + " · 代码版本");
  assert.equal(fullIdCopy(tree).command, id);
  assert.deepEqual(packageReads.at(-1), ["versions", id]);
  reset(); render(packageSheet.type, packageSheet.props); await settle();
  tree = render(packageSheet.type, packageSheet.props);
  assert.equal(tree.props.title, name + "@0.1.0");
  assert.equal(fullIdCopy(tree).command, id);
  assert.deepEqual(packageReads.at(-1), ["resolve", id, "0.1.0"]);
  runApi.listPackages = async () => ({ releases: [release] });
  let selectedId;
  const props = { label: "组件", defaultId: "", disabled: false, onSelect: component => { selectedId = component.id; } };
  reset(); tree = render(resources.PackagePicker, props);
  await button(tree, "查询发布版本").onClick(); tree = render(resources.PackagePicker, props);
  assert.equal(text(nodes(tree, n => n.type === "code")[0]), name + " @ 0.1.0");
  await button(tree, "选择该版本").onClick(); assert.equal(selectedId, id);
  reset(); tree = render(guide.CopyCommand, { command: id, label: "ID" });
  await nodes(tree, n => n.type === "Button")[0].props.onClick();
  tree = render(guide.CopyCommand, { command: id, label: "ID" });
  assert.equal(nodes(tree, n => n.type === "Button")[0].props["aria-label"], "已复制ID");
  assert.equal(clipboardWrites.at(-1), id);
}
reset(); effectsEnabled = false;
const sourceBrowser = load("ComponentSource.tsx");
tree = render(sourceBrowser.ComponentSource, { id: ownRef.id, files: { "adapter.py": "bound source" } });
assert.equal(text(nodes(tree, n => n.type === "span")[0]), "作者项目文件 · my-dataset");
assert.equal(nodes(tree, n => n.type === "span")[0].props.title, ownRef.id);
reset(); context.identity = undefined; context.capabilities = {};
console.log("PASS: readable personal resource names preserve exact catalog, version, source, YAML and copied identities across datasets, agents and tools.");
