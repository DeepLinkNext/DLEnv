import fs from "node:fs";
import vm from "node:vm";
import path from "node:path";
import assert from "node:assert/strict";
import ts from "typescript";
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
  useEffect() {},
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
    URL,
    URLSearchParams,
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
  return component(props);
}
function reset() {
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
    (n) => n.type === "Field" && n.props.label === label,
  )[0];
  assert.ok(n, `field ${label}`);
  return n.props.children.props;
}
const d = load("domain.ts");
for (const dataset of d.datasets) {
  for (const purpose of ["evaluation", "trajectory_collection"]) {
    const config = d.makeConfig(dataset.id, purpose);
    assert.equal(d.configErrors(config).length, 0, `${dataset.id} ${purpose}`);
    assert.ok(d.matchDataset(config, []), `${dataset.id} version and split`);
  }
}
const base = d.makeConfig("gsm8k", "evaluation");
assert.equal(d.configErrors(base).length, 0);
for (const malformed of [
  null,
  [],
  { ...base, tools: {} },
  { ...base, agent: {} },
  { ...base, backend: {} },
  { ...base, dataset: { ...base.dataset, sample_ids: {} } },
])
  assert.throws(() => d.applyRunConfig(malformed, "evaluation", []));
assert.throws(() =>
  d.applyRunConfig(
    { ...base, purpose: "trajectory_collection" },
    "evaluation",
    [],
  ),
);
assert.throws(() =>
  d.applyRunConfig(
    { ...base, model: { ...base.model, api_key: "not-a-secret" } },
    "evaluation",
    [],
  ),
);
const other = d.makeConfig("pubmedqa", "evaluation");
assert.equal(d.applyRunConfig(other, "evaluation", []).dataset, "pubmedqa");
const runs = load("Runs.tsx"),
  resources = load("Resources.tsx"),
  training = load("Training.tsx");
// Live queries are the default; the retained import flow requires explicit preview.
reset();
let tree = render(resources.Datasets);
const catalogTabs = nodes(tree, (n) => n.type === "Tabs")[0];
assert.equal(catalogTabs.props.value, "live");
assert.equal(nodes(tree, (n) => n.type === "Button" && text(n).includes("导入数据")).length, 0);
const liveCatalog = nodes(tree, (n) => typeof n.type === "function")[0];
catalogTabs.props.onChange("preview");
tree = render(resources.Datasets);
const previewCatalog = nodes(tree, (n) => typeof n.type === "function")[0];
assert.ok(previewCatalog);
assert.notEqual(previewCatalog.type, liveCatalog.type);
// The existing shallow renderer gives each explicitly rendered component its
// own hook slots. Render the selected child without exporting test-only symbols.
reset();
tree = render(previewCatalog.type, previewCatalog.props);
button(tree, "导入数据").onClick();
tree = render(previewCatalog.type, previewCatalog.props);
const flow = nodes(tree, (n) => n.props?.spec?.title === "准备并发布数据")[0]
  .props.spec;
assert.equal(flow.validate(flow.config).length, 0);
flow.onDone(flow.config);
assert.ok(state.publications.length > 0);
const dataset = d.datasetCatalog(state.publications).find((x) => x.publication);
assert.ok(dataset);
assert.equal(dataset.splits.length, flow.config.dataset.splits.length);
const parsed = JSON.parse(JSON.stringify(state.publications));
assert.equal(
  d.datasetCatalog(parsed).find((x) => x.id === dataset.id).total,
  dataset.total,
);
// Custom package versions can be selected and enabled without copying source to Workers.
context.setPublications((items) =>
  d.mergePublications(items, [
    {
      kind: "agent",
      id: "agents/custom",
      version: "0.1.0",
      files: { "agent.py": "original" },
    },
    {
      kind: "tool",
      id: "tools/custom",
      version: "0.2.0",
      files: { "tools.py": "original" },
    },
  ]),
);
const agent = state.publications.find((r) => r.kind === "agent"),
  tool = state.publications.find((r) => r.kind === "tool");
const worker = d.enableResource(d.initialWorkers[0], tool);
assert.ok(d.hasResource(worker, tool));
assert.equal(worker.components.at(-1).files, undefined);
reset();
tree = render(runs.RunWizard);
field(tree, "数据集").onChange({ target: { value: dataset.id } });
tree = render(runs.RunWizard);
assert.equal(field(tree, "数据集").value, dataset.id);
button(tree, "下一步").onClick();
tree = render(runs.RunWizard);
field(tree, "智能体").onChange({ target: { value: d.resourceKey(agent) } });
tree = render(runs.RunWizard);
assert.equal(field(tree, "智能体").value, d.resourceKey(agent));
field(tree, "工具包").onChange({ target: { value: d.resourceKey(tool) } });
tree = render(runs.RunWizard);
field(tree, "包内工具名称").onChange({ target: { value: "greet" } });
tree = render(runs.RunWizard);
assert.equal(button(tree, "添加工具").disabled, false);
button(tree, "添加工具").onClick();
tree = render(runs.RunWizard);
const bindings = nodes(
  tree,
  (n) => n.type === "ConfigEditor" && n.props.path === "tools",
)[0].props.value;
assert.equal(bindings[0].implementation.id, "tools/custom/tools/greet");
assert.equal(bindings[0].implementation.version, "0.2.0");
for (let i = 0; i < 3; i++) {
  button(tree, "下一步").onClick();
  tree = render(runs.RunWizard);
}
const submit = nodes(
  tree,
  (n) =>
    n.type === "Button" &&
    text(n).includes("创建") &&
    typeof n.props.onClick === "function",
).at(-1);
assert.ok(submit);
assert.ok(!submit.props.disabled);
submit.props.onClick();
assert.equal(state.runs[0].dataset, dataset.id);
assert.equal(state.runs[0].config.agent.implementation.id, agent.id);
assert.equal(
  state.runs[0].config.tools[0].implementation.version,
  tool.version,
);
// Training persists edited UEnv configuration and uses it for later sampling batches.
reset();
tree = render(training.TrainingNew);
let editor = nodes(
  tree,
  (n) => n.type === "ConfigEditor" && n.props.value?.purpose === "training",
)[0];
const edited = structuredClone(editor.props.value);
edited.limits.total_timeout_ms = 987654;
editor.props.onChange(edited);
tree = render(training.TrainingNew);
editor = nodes(
  tree,
  (n) => n.type === "ConfigEditor" && n.props.value?.purpose === "training",
)[0];
editor.props.onChange({ ...edited, purpose: "evaluation" });
tree = render(training.TrainingNew);
assert.equal(
  nodes(
    tree,
    (n) => n.type === "ConfigEditor" && n.props.value?.purpose === "training",
  )[0].props.value.purpose,
  "training",
);
button(tree, "下一步").onClick();
tree = render(training.TrainingNew);
const modelInput = nodes(
  tree,
  (n) => n.type === "input" && n.props.value === "???",
)[0];
assert.ok(modelInput);
modelInput.props.onChange({ target: { value: "/models/test" } });
tree = render(training.TrainingNew);
button(tree, "下一步").onClick();
tree = render(training.TrainingNew);
assert.equal(button(tree, "启动演示训练").disabled, false);
button(tree, "启动演示训练").onClick();
assert.equal(state.training[0].runConfig.limits.total_timeout_ms, 987654);
context.setTraining(JSON.parse(JSON.stringify(state.training)));
const saved = state.training[0];
reset();
tree = render(training.TrainingDetail, { id: saved.id });
const tabs = nodes(tree, (n) => n.type === "Tabs")[0];
tabs.props.onChange("runs");
tree = render(training.TrainingDetail, { id: saved.id });
button(tree, "演示新增采样批次").onClick();
assert.equal(state.runs[0].config.limits.total_timeout_ms, 987654);

// YAML UI applies both config and identity, and leaves prior state intact on rejection.
location.hash = "#/runs/new?purpose=evaluation";
reset();
tree = render(runs.RunWizard);
button(tree, "配置 YAML").onClick();
tree = render(runs.RunWizard);
let yaml = nodes(tree, (n) => n.type === "YamlView" && n.props.editable)[0];
yaml.props.onApply(other);
tree = render(runs.RunWizard);
assert.equal(field(tree, "数据集").value, "pubmedqa");
yaml = nodes(tree, (n) => n.type === "YamlView" && n.props.editable)[0];
yaml.props.onApply({ ...other, tools: {} });
tree = render(runs.RunWizard);
assert.equal(field(tree, "数据集").value, "pubmedqa");
assert.ok(notices.at(-1).includes("tools"));
// Publishing snapshots source and enabling writes real local Worker state.
const delivery = load("ResourceDelivery.tsx");
context.setWorkers([d.initialWorkers[0]]);
const authored = {
  kind: "dataset",
  id: "datasets/new-demo",
  version: "0.1.0",
  files: { "adapter.py": "before edit" },
};
reset();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
field(tree, "样本数（本地演示）").onChange({ target: { value: "23" } });
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
button(tree, "发布到 Hub（演示）").onClick();
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
const published = state.publications.find((p) => p.id === authored.id);
assert.equal(published.data.count, 23);
authored.files["adapter.py"] = "after edit";
assert.equal(published.files["adapter.py"], "before edit");
const picker = nodes(tree, (n) => n.props?.selection?.onChange)[0];
picker.props.selection.onChange([state.workers[0].id]);
tree = render(delivery.ResourceDelivery, { resource: authored, onClose() {} });
assert.equal(button(tree, "在 Worker 启用（演示）").disabled, false);
button(tree, "在 Worker 启用（演示）").onClick();
assert.ok(d.hasResource(state.workers[0], published));
const custom = d
  .datasetCatalog(state.publications)
  .find((x) => x.publication?.id === authored.id);
assert.equal(
  d.makeConfig(custom.id, "evaluation", state.publications).dataset.id,
  published.data.id,
);
console.log(
  "PASS: malformed YAML rejected; dataset identity synchronized; import completion persisted; published dataset/agent/tool selected and submitted; Worker references stay small; training purpose fixed; training configuration survives serialization and sampling.",
);