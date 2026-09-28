import source from "./generated/source.json";
// Dynamic configuration is confined to editors/imports; documents retain the source YAML shape.
export type Config = Record<string, any>;
export const sources = source as unknown as {
  examples: Record<string, Config>;
  configs: Record<string, Config>;
  templates: Record<string, string>;
  manual: Record<string, string>;
  verl: Record<string, Config>;
  plainSchema: Config;
  agents: Record<string, Config>;
  tools: Record<string, Config>;
  openhandsNativeTools: string[];
};
export type Purpose = "evaluation" | "trajectory_collection" | "training";
export type RunState =
  | "queued"
  | "dispatched"
  | "completed"
  | "failed"
  | "cancel_requested"
  | "cancelled";
export interface Dataset {
  id: string;
  name: string;
  description: string;
  category: string;
  color: string;
  letters: string;
  total: number;
  version: string;
  splits: { split: string; subset: string; count: number }[];
  revision: string;
  publication?: ResourcePublication;
}
const descriptions = [
  [
    "gsm8k",
    "GSM8K",
    "小学数学应用题，检验多步计算与推理能力",
    "数学推理",
    "blue",
    "G8",
  ],
  [
    "pubmedqa",
    "PubMedQA",
    "基于医学文献的研究问答与分类",
    "科学问答",
    "teal",
    "PQ",
  ],
  [
    "olymmath",
    "OlymMATH",
    "中英文奥林匹克数学推理与答案验证",
    "数学推理",
    "violet",
    "OM",
  ],
  ["scitab", "SciTab", "基于科学表格的陈述验证", "科学问答", "orange", "ST"],
  [
    "dscodebench",
    "DSCodeBench",
    "数据科学代码生成与测试执行",
    "代码能力",
    "teal",
    "DS",
  ],
  [
    "swe_verified",
    "SWE-bench Verified",
    "经过人工验证的真实软件问题修复",
    "软件工程",
    "violet",
    "SV",
  ],
  [
    "swe_lite",
    "SWE-bench Lite",
    "精简的软件问题修复任务集",
    "软件工程",
    "blue",
    "SL",
  ],
  [
    "swe_pro",
    "SWE-bench Pro",
    "跨仓库复杂软件工程任务",
    "软件工程",
    "orange",
    "SP",
  ],
  [
    "swe_smith",
    "SWE-Smith",
    "具有问题描述的软件工程训练任务",
    "软件工程",
    "teal",
    "SS",
  ],
];
export const datasets: Dataset[] = descriptions.map(
  ([id, name, description, category, color, letters], i) => {
    const e = sources.examples[id];
    const splits = (e.dataset?.splits || []).map((s: Config) => ({
      split: s.split,
      subset: s.subset || "",
      count: s.count || 0,
    }));
    const cfg = e.evaluation || e.train || e.collection;
    return {
      id,
      name,
      description,
      category,
      color,
      letters,
      splits,
      total:
        id === "pubmedqa"
          ? 1000
          : splits.reduce((n: number, s: { count: number }) => n + s.count, 0),
      version: e.package.version,
      revision: "sha256:" + String(i + 1).repeat(64),
    };
  },
);
export const byDataset = (
  id: string,
  publications: ResourcePublication[] = [],
) =>
  datasetCatalog(publications).find((d) => d.id === id) || {
    ...datasets[0],
    id,
    name: id,
    description: "资源记录不可用",
    total: 0,
    splits: [],
  };
export const purposes: Record<Purpose, string> = {
  evaluation: "评测",
  trajectory_collection: "轨迹采集",
  training: "训练采样",
};
export const stateNames: Record<string, string> = {
  queued: "排队中",
  dispatched: "执行中",
  completed: "已完成",
  failed: "执行失败",
  cancel_requested: "取消中",
  cancelled: "已取消",
  ready: "就绪",
  draining: "排空中",
  stale: "状态更新超时",
  running: "训练中",
  paused: "已停止",
  success: "已完成",
  pending: "待执行",
};
export const stateColor: Record<string, string> = {
  completed: "green",
  ready: "green",
  success: "green",
  failed: "red",
  dispatched: "blue",
  running: "blue",
  queued: "orange",
  cancel_requested: "orange",
  draining: "orange",
  stale: "red",
};
export interface Run {
  id: string;
  name: string;
  dataset: string;
  purpose: Purpose;
  state: RunState;
  total: number;
  done: number;
  failed: number;
  active: number;
  queued: number;
  cancelled: number;
  created: string;
  model: string;
  scoring: boolean;
  config: Config;
}
export function makeConfig(
  id = "gsm8k",
  purpose: Purpose = "evaluation",
  publications: ResourcePublication[] = [],
): Config {
  const d = byDataset(id, publications);
  const e =
    sources.examples[d.publication?.recipe || id] || sources.examples.gsm8k;
  const c = structuredClone(
    e[
      purpose === "evaluation"
        ? "evaluation"
        : purpose === "training"
          ? "train"
          : "collection"
    ] ||
      e.evaluation ||
      e.train ||
      e.collection,
  );
  c.purpose = purpose;
  c.dataset.revision = d.revision;
  if (d.publication?.data) {
    const { id, revision, split, subset } = d.publication.data;
    const part =
      purpose === "training"
        ? d.splits.find((p) => p.split === "train")
        : undefined;
    c.dataset = {
      id,
      revision,
      split: part?.split || split,
      subset: part?.subset ?? subset,
    };
    if (!d.publication.recipe) c.tools = [];
  }
  c.model.model_id = "Qwen3-8B";
  c.model.endpoint = "https://model.example.invalid/v1";
  c.model.credential_ref = "";
  c.scoring.enabled = purpose !== "trajectory_collection";
  if (purpose === "training") {
    c.agent = {
      implementation: { id: "agents/plain", version: "1.0.2" },
      config: { history_policy: "full", system_prompt: "" },
    };
    c.tools = [];
    c.limits.max_generations = 1;
    c.limits.max_tool_calls = 0;
    c.training = { require_token_trace: true };
  } else delete c.training;
  return c;
}
const initialSpecs: [
  string,
  string,
  Purpose,
  RunState,
  number,
  number,
  number,
  number,
][] = [
  [
    "SWE Verified · 工具交互评测",
    "swe_verified",
    "evaluation",
    "dispatched",
    500,
    312,
    4,
    24,
  ],
  [
    "GSM8K · 基线能力评测",
    "gsm8k",
    "evaluation",
    "completed",
    1319,
    1319,
    0,
    0,
  ],
  [
    "PubMedQA · 轨迹采集",
    "pubmedqa",
    "trajectory_collection",
    "dispatched",
    500,
    286,
    0,
    16,
  ],
  [
    "SciTab · 表格推理评测",
    "scitab",
    "evaluation",
    "completed",
    1224,
    1221,
    3,
    0,
  ],
  ["GSM8K · GRPO 采样批次", "gsm8k", "training", "completed", 32, 32, 0, 0],
  [
    "DSCodeBench · 代码评测",
    "dscodebench",
    "evaluation",
    "failed",
    1000,
    816,
    184,
    0,
  ],
];
export const initialRuns: Run[] = initialSpecs.map(
  ([name, dataset, purpose, state, total, done, failed, active], i) => ({
    id: `demo-run-${String(i + 1).padStart(3, "0")}`,
    name,
    dataset,
    purpose,
    state,
    total,
    done,
    failed,
    active,
    queued: total - done - failed - active,
    cancelled: 0,
    created: [
      "09-27 10:32",
      "09-27 09:18",
      "09-27 10:05",
      "09-26 16:20",
      "09-27 10:40",
      "09-26 14:08",
    ][i],
    model: "Qwen3-8B",
    scoring: purpose !== "trajectory_collection",
    config: makeConfig(dataset, purpose),
  }),
);
export interface Worker {
  id: string;
  host: string;
  state: "ready" | "draining" | "stale";
  capacity: number;
  available: number;
  reserved: number;
  cpu: number;
  memory: number;
  backend: string[];
  components: WorkerResource[];
  seen: string;
}
export const initialWorkers: Worker[] = [
  {
    id: "worker-01",
    host: "compute-a",
    state: "ready",
    capacity: 32,
    available: 8,
    reserved: 3,
    cpu: 32,
    memory: 128,
    backend: ["Docker", "Process"],
    components: ["gsm8k", "swe_verified", "plain", "openhands"].map((id) =>
      legacyResource(id),
    ),
    seen: "2 秒前",
  },
  {
    id: "worker-02",
    host: "compute-b",
    state: "ready",
    capacity: 32,
    available: 16,
    reserved: 1,
    cpu: 32,
    memory: 128,
    backend: ["Docker", "Podman"],
    components: ["pubmedqa", "scitab", "plain"].map((id) => legacyResource(id)),
    seen: "3 秒前",
  },
  {
    id: "worker-03",
    host: "compute-c",
    state: "ready",
    capacity: 16,
    available: 16,
    reserved: 0,
    cpu: 16,
    memory: 64,
    backend: ["Process"],
    components: ["gsm8k", "plain", "arithmetic"].map((id) =>
      legacyResource(id),
    ),
    seen: "2 秒前",
  },
  {
    id: "worker-04",
    host: "compute-d",
    state: "draining",
    capacity: 16,
    available: 12,
    reserved: 0,
    cpu: 16,
    memory: 64,
    backend: ["Docker"],
    components: ["swe_verified", "openhands"].map((id) => legacyResource(id)),
    seen: "4 秒前",
  },
];
export interface Training {
  id: string;
  name: string;
  mode: "sync" | "async";
  state: "running" | "completed" | "paused";
  step: number;
  steps: number;
  model: string;
  dataset: string;
  config: Config;
  runConfig?: Config;
  runIds: string[];
}
export const initialTraining: Training[] = [
  {
    id: "demo-training-01",
    name: "GSM8K · GRPO 全异步训练",
    mode: "async",
    state: "running",
    step: 64,
    steps: 100,
    model: "Qwen3-8B",
    dataset: "gsm8k",
    config: structuredClone(sources.verl.async),
    runConfig: makeConfig("gsm8k", "training"),
    runIds: ["demo-run-005"],
  },
  {
    id: "demo-training-02",
    name: "GSM8K · 同步训练基线",
    mode: "sync",
    state: "completed",
    step: 100,
    steps: 100,
    model: "Qwen3-8B",
    dataset: "gsm8k",
    config: structuredClone(sources.verl.sync),
    runConfig: makeConfig("gsm8k", "training"),
    runIds: ["demo-run-005"],
  },
];
export interface Operation {
  id: string;
  title: string;
  steps: string[];
  at: number;
  status: "running" | "success" | "failed";
  created: string;
  detail: string;
}
export const uid = (prefix: string) =>
  `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
export const number = (n: number) => n.toLocaleString("en-US");
export const go = (route: string) => {
  location.hash = route;
};
export function download(name: string, content: string, type = "text/plain") {
  const u = URL.createObjectURL(new Blob([content], { type }));
  const a = document.createElement("a");
  a.href = u;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(u), 1500);
}

export interface ResourcePublication {
  kind: "dataset" | "agent" | "tool";
  id: string;
  version: string;
  data?: {
    id: string;
    revision: string;
    split: string;
    subset: string;
    count?: number;
  };
  recipe?: string;
  files?: Record<string, string>;
}
export type WorkerResource = Omit<ResourcePublication, "kind"> & {
  kind: ResourcePublication["kind"] | "unknown";
};
export function resourceKey(r: WorkerResource) {
  return JSON.stringify([
    r.kind,
    r.id,
    r.version,
    r.data?.id,
    r.data?.revision,
    r.data?.split,
    r.data?.subset || "",
  ]);
}
export function hasResource(worker: Worker, resource: ResourcePublication) {
  return worker.components.some(
    (item) => resourceKey(item) === resourceKey(resource),
  );
}
export function enableResource(
  worker: Worker,
  resource: ResourcePublication,
): Worker {
  if (worker.state !== "ready" || hasResource(worker, resource)) return worker;
  const { files, recipe, ...reference } = resource;
  return { ...worker, components: [...worker.components, reference] };
}
export function datasetResource(
  d: Dataset,
  part = d.splits[0],
): ResourcePublication {
  if (d.publication)
    return { ...d.publication, data: { ...d.publication.data!, ...part } };
  return {
    kind: "dataset",
    id: `datasets/${d.id}`,
    version: d.version,
    data: {
      id: sources.examples[d.id].dataset.id,
      count: part.count,
      revision: d.revision,
      split: part.split,
      subset: part.subset || "",
    },
  };
}
// Older preview records only named packages; do not invent a data revision for them.
export function legacyResource(
  value: string,
  publications: ResourcePublication[] = [],
): WorkerResource {
  const published = publications.find(
    (r) =>
      value ===
      (r.data
        ? `${r.data.id}@${r.data.revision}/${r.data.split}${r.data.subset ? `/${r.data.subset}` : ""}`
        : `${r.id}@${r.version}`),
  );
  if (published) return published;
  for (const [kind, declarations] of [
    ["agent", sources.agents],
    ["tool", sources.tools],
  ] as const) {
    for (const [alias, declaration] of Object.entries(declarations)) {
      if (
        value === alias ||
        value === `${declaration.id}@${declaration.version}`
      ) {
        return { kind, id: declaration.id, version: declaration.version };
      }
    }
  }
  const dataset = datasets.find((d) => value === d.id);
  if (dataset)
    return {
      kind: "dataset",
      id: `datasets/${dataset.id}`,
      version: dataset.version,
    };
  for (const d of datasets) {
    for (const part of d.splits) {
      const r = datasetResource(d, part);
      if (
        value ===
        `${r.data!.id}@${r.data!.revision}/${r.data!.split}${r.data!.subset ? `/${r.data!.subset}` : ""}`
      )
        return r;
    }
  }
  // Keep unrecognized persisted records visible instead of assigning a guessed category.
  return { kind: "unknown", id: value, version: "" };
}

// One local catalog is shared by publication, selection and configuration import.
export function publicationDatasetId(r: ResourcePublication) {
  return `local:${encodeURIComponent(JSON.stringify([r.id, r.version, r.data?.id, r.data?.revision]))}`;
}
export function datasetCatalog(publications: ResourcePublication[]): Dataset[] {
  const result = datasets.map((d) => ({ ...d, splits: [...d.splits] }));
  for (const r of publications) {
    if (r.kind !== "dataset" || !r.data) continue;
    const id = publicationDatasetId(r);
    const part = {
      split: r.data.split,
      subset: r.data.subset || "",
      count: r.data.count || 0,
    };
    const existing = result.find((d) => d.id === id);
    if (existing) {
      if (
        !existing.splits.some(
          (p) => p.split === part.split && p.subset === part.subset,
        )
      )
        existing.splits.push(part);
      existing.total = existing.splits.reduce((n, p) => n + p.count, 0);
    } else
      result.push({
        id,
        name: r.data.id,
        description: `${r.id} · ${r.version} · 本地发布记录`,
        category: datasets.find((d) => d.id === r.recipe)?.category || "自定义",
        color: "blue",
        letters: "DS",
        total: part.count,
        version: r.version,
        revision: r.data.revision,
        splits: [part],
        publication: r,
      });
  }
  return result;
}
export function componentCatalog(
  kind: "agent" | "tool",
  publications: ResourcePublication[],
) {
  const builtins: ResourcePublication[] = Object.values(
    kind === "agent" ? sources.agents : sources.tools,
  ).map((r) => ({ kind, id: r.id, version: r.version }));
  return [
    ...new Map(
      [...builtins, ...publications.filter((r) => r.kind === kind)].map((r) => [
        resourceKey(r),
        r,
      ]),
    ).values(),
  ];
}
export function mergePublications(
  items: ResourcePublication[],
  incoming: ResourcePublication[],
) {
  return [
    ...new Map(
      [...items, ...structuredClone(incoming)].map((r) => [resourceKey(r), r]),
    ).values(),
  ];
}
export function matchDataset(
  config: Config,
  publications: ResourcePublication[],
) {
  return datasetCatalog(publications).find(
    (d) =>
      (d.publication?.data?.id || sources.examples[d.id]?.dataset.id) ===
        config.dataset?.id &&
      d.revision === config.dataset?.revision &&
      d.splits.some(
        (p) =>
          p.split === config.dataset.split &&
          p.subset === (config.dataset.subset || ""),
      ),
  );
}
export function configShapeErrors(c: unknown): string[] {
  const object = (v: any): v is Config =>
    !!v && typeof v === "object" && !Array.isArray(v);
  if (!object(c)) return ["配置必须是对象"];
  const errors: string[] = [];
  const at = (path: string) =>
    path
      .split(".")
      .reduce((v: any, key) => (object(v) ? v[key] : undefined), c);
  for (const path of [
    "dataset",
    "agent",
    "agent.implementation",
    "agent.config",
    "model",
    "model.generation",
    "backend",
    "backend.implementation",
    "backend.resources",
    "limits",
    "scoring",
    "retry",
  ])
    if (!object(at(path))) errors.push(`${path} 必须是对象`);
  for (const path of [
    "purpose",
    "dataset.id",
    "dataset.revision",
    "dataset.split",
    "agent.implementation.id",
    "agent.implementation.version",
    "model.model_id",
    "model.endpoint",
    "model.source",
    "backend.implementation.id",
    "backend.implementation.version",
  ])
    if (typeof at(path) !== "string") errors.push(`${path} 必须是文本`);
  if (c.dataset?.subset != null && typeof c.dataset.subset !== "string")
    errors.push("dataset.subset 必须是文本");
  if (
    c.dataset?.sample_ids != null &&
    (!Array.isArray(c.dataset.sample_ids) ||
      !c.dataset.sample_ids.every((v: unknown) => typeof v === "string"))
  )
    errors.push("样本 ID 必须是文本列表");
  if (!Array.isArray(c.tools)) errors.push("tools 必须是列表");
  else if (
    c.tools.some(
      (t: any) =>
        !object(t) ||
        typeof t.name !== "string" ||
        !object(t.implementation) ||
        typeof t.implementation.id !== "string" ||
        typeof t.implementation.version !== "string" ||
        !object(t.config),
    )
  )
    errors.push("每个工具必须包含名称、实现 ID、版本和配置对象");
  return errors;
}
export function applyRunConfig(
  value: unknown,
  purpose: Purpose,
  publications: ResourcePublication[],
) {
  const shape = configShapeErrors(value);
  if (shape.length) throw new Error(shape.join("；"));
  const config = structuredClone(value as Config);
  if (config.purpose !== purpose) throw new Error("任务类型与创建入口不一致");
  if (Object.hasOwn(config.model, "api_key"))
    throw new Error("API Key 请在模型表单中填写，不放入配置 YAML");
  const errors = configErrors(config);
  if (errors.length) throw new Error(errors.join("；"));
  const dataset = matchDataset(config, publications);
  if (!dataset)
    throw new Error("未找到对应的数据版本或划分，请先在数据集页面发布");
  return { config, dataset: dataset.id };
}
export function dataImportErrors(c: Config): string[] {
  const errors: string[] = [];
  if (!c || !sources.examples[c.recipe]) errors.push("请选择已有数据配方");
  if (typeof c?.dataset?.id !== "string" || !c.dataset.id.trim())
    errors.push("请填写数据名称");
  if (
    typeof c?.dataset_package?.id !== "string" ||
    !c.dataset_package.id.trim() ||
    typeof c?.dataset_package?.version !== "string" ||
    !c.dataset_package.version.trim()
  )
    errors.push("请填写代码包标识和版本");
  if (
    !Array.isArray(c?.dataset?.splits) ||
    !c.dataset.splits.length ||
    c.dataset.splits.some(
      (s: any) =>
        typeof s?.split !== "string" ||
        !s.split.trim() ||
        (s.subset != null && typeof s.subset !== "string") ||
        !Number.isInteger(s.count) ||
        s.count <= 0,
    )
  )
    errors.push("每个划分需要名称和正整数样本数（本地演示）");
  return errors;
}
export function importedPublications(c: Config): ResourcePublication[] {
  const errors = dataImportErrors(c);
  if (errors.length) throw new Error(errors.join("；"));
  const revision = `demo-revision-${Date.now()}`;
  return c.dataset.splits.map((p: Config) => ({
    kind: "dataset",
    id: c.dataset_package.id,
    version: c.dataset_package.version,
    recipe: c.recipe,
    data: {
      id: c.dataset.id,
      revision,
      split: p.split,
      subset: p.subset || "",
      count: p.count,
    },
  }));
}

export function configErrors(c: Config) {
  const shape = configShapeErrors(c);
  if (shape.length) return shape;
  const errors: string[] = [];
  if (!["evaluation", "trajectory_collection", "training"].includes(c.purpose))
    errors.push("请选择有效的运行用途");
  if (!c.dataset?.id || !c.dataset?.revision || !c.dataset?.split)
    errors.push("请选择数据、固定版本和划分");
  if (!c.agent?.implementation?.id) errors.push("请选择智能体");
  if (!c.model?.model_id) errors.push("请填写模型名称");
  try {
    const u = new URL(c.model?.endpoint);
    if (!["http:", "https:"].includes(u.protocol)) throw Error();
  } catch {
    errors.push("模型地址必须为 http:// 或 https:// 地址");
  }
  if (c.model?.max_transport_retries !== 0)
    errors.push("模型传输重试当前必须为 0");
  if (!(c.model?.generation?.top_p > 0 && c.model.generation.top_p <= 1))
    errors.push("Top P 必须大于 0 且不超过 1");
  if (c.model?.generation?.temperature < 0) errors.push("温度不能为负数");
  if (!(c.model?.generation?.max_output_tokens > 0))
    errors.push("单次输出 token 上限必须大于 0");
  if (
    !(
      c.backend?.resources?.cpu_cores > 0 &&
      c.backend?.resources?.memory_bytes > 0
    )
  )
    errors.push("CPU 和内存预算必须大于 0");
  if (!(c.limits?.total_timeout_ms > c.limits?.finalize_reserve_ms))
    errors.push("总超时必须大于收尾预留");
  if (
    !(c.limits?.max_generations >= 1 && c.limits?.max_total_output_tokens > 0)
  )
    errors.push("生成次数和累计 token 上限必须大于 0");
  if (c.purpose !== "trajectory_collection" && !c.scoring?.enabled)
    errors.push("评测与训练必须启用评分");
  const names = c.tools?.map((t: Config) => t.name) || [];
  if (new Set(names).size !== names.length) errors.push("工具调用名称不可重复");
  if (
    c.purpose === "training" &&
    (c.agent?.implementation?.id !== "agents/plain" ||
      c.tools?.length ||
      c.limits?.max_generations !== 1 ||
      c.model?.source !== "real" ||
      !c.training?.require_token_trace)
  )
    errors.push("当前 VeRL 需要 PlainAgent、无工具、单轮与真实 token 记录");
  return errors;
}
