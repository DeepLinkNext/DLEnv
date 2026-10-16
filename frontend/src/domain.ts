import type * as api from "./api";
import source from "./generated/source.json";
import type { Json, JsonObject } from "./api";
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

// A draft is local convenience, never permission. Do not restore an internal or
// another workspace's draft while the current identity is still being checked.
export function scopedDraftKey(base: string, capabilities?: api.Capabilities, identity?: api.PlatformIdentity): string | undefined {
  if (!capabilities) return undefined;
  if (!capabilities.platform) return base;
  return identity ? `${base}:${identity.user_id}:${identity.workspace_id}` : undefined;
}

// A Hub detail can carry an exact partition into the existing configuration
// assistant. This is selection input, never an authorization or a run template.
export function configurationDataset(): api.DatasetRef | undefined {
  const query = new URLSearchParams(location.hash.split("?")[1]);
  if (!query.has("dataset")) return undefined;
  const values = query.getAll("dataset");
  if (values.length !== 1 || values[0].length > 4096) throw Error("数据集选择链接无效。");
  let value: unknown;
  try { value = JSON.parse(values[0]); } catch { throw Error("数据集选择链接无效。"); }
  if (!value || typeof value !== "object" || Array.isArray(value)) throw Error("数据集选择链接无效。");
  const ref = value as Record<string, unknown>;
  if (Object.keys(ref).length !== 4 || !["id", "revision", "split", "subset"].every(key => typeof ref[key] === "string") ||
      !ref.id || !ref.split || !/^sha256:[a-f0-9]{64}$/.test(String(ref.revision)))
    throw Error("数据集选择链接缺少固定版本或划分。");
  return { id: String(ref.id), revision: String(ref.revision), split: String(ref.split), subset: String(ref.subset) };
}

export function runDisplay(config: JsonObject) {
  const object = (value: Json | undefined): JsonObject =>
    value !== null && typeof value === "object" && !Array.isArray(value)
      ? value
      : {};
  const text = (value: Json | undefined) =>
    typeof value === "string" ? value : "";
  const purposes: Record<Purpose, string> = {
    training: "训练",
    evaluation: "评测",
    trajectory_collection: "轨迹采集",
  };
  const purpose = text(config.purpose),
    dataset = object(config.dataset),
    component = object(config.dataset_package);
  return {
    purpose: Object.hasOwn(purposes, purpose)
      ? purposes[purpose as Purpose]
      : "未记录类型",
    dataset: text(dataset.id) || text(component.id) || "未记录数据集",
    datasetDetail: text(dataset.id)
      ? [text(dataset.split), text(dataset.subset), text(dataset.revision)]
          .filter(Boolean)
          .join(" · ")
      : text(component.id)
        ? `数据集包 · ${text(component.version) || "版本未记录"}`
        : "",
  };
}

// These are editing templates, not a catalogue of published data or deployed code.
// The live wizard replaces identities with Hub selections before SDK validation.
export function makeConfig(
  id = "gsm8k",
  purpose: Purpose = "evaluation",
): Config {
  const example = sources.examples[id];
  if (!example) throw new Error("未找到运行配置模板");
  const config = structuredClone(
    example[
      purpose === "evaluation"
        ? "evaluation"
        : purpose === "training"
          ? "train"
          : "collection"
    ] ||
      example.evaluation ||
      example.train ||
      example.collection,
  );
  config.purpose = purpose;
  config.dataset = { id: "", revision: "", split: "", subset: "" };
  config.model.model_id = "";
  config.model.endpoint = "https://model.example.invalid/v1";
  config.model.credential_ref = "";
  config.scoring.enabled = purpose !== "trajectory_collection";
  if (purpose === "training") {
    config.agent = {
      implementation: { id: "", version: "" },
      config: { history_policy: "full", system_prompt: "" },
    };
    config.tools = [];
    config.limits.max_generations = 1;
    config.limits.max_tool_calls = 0;
    config.training = { require_token_trace: true };
  } else delete config.training;
  return config;
}

export const stateNames: Record<string, string> = {
  preparing: "准备中",
  unknown: "待确认",
  queued: "排队中",
  dispatched: "已派发",
  completed: "已完成",
  failed: "执行失败",
  cancel_requested: "取消中",
  cancelled: "已取消",
  timeout: "执行超时",
  empty: "尚无任务",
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
  };
  files?: Record<string, string>;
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

export function trainingStatus(detail?: api.TrainingDetails) {
  if (detail?.status_error)
    return { status: "unknown", statusLabel: "状态待确认" };
  if (detail?.job) {
    if (
      detail.job.stop_requested &&
      ["PENDING", "RUNNING"].includes(detail.job.state)
    )
      return { status: "cancel_requested", statusLabel: "停止中" };
    const states = {
      PENDING: ["queued", "排队中"],
      RUNNING: ["dispatched", "训练中"],
      SUCCEEDED: ["completed", "已完成"],
      FAILED: ["failed", "训练失败"],
      STOPPED: ["cancelled", "已停止"],
    };
    const [status, statusLabel] = states[detail.job.state];
    return { status, statusLabel };
  }
  const state = detail?.operation.state;
  if (state === "running")
    return { status: "queued", statusLabel: "准备与提交中" };
  if (state === "failed" || state === "partial_failed")
    return { status: "failed", statusLabel: "提交失败" };
  return { status: "unknown", statusLabel: "状态待确认" };
}
export function summarizeResults(events: api.ResultEvent[], purpose: string) {
  // Retried episodes are counted once, using their latest saved result.
  const latest = new Map<string, api.EpisodeResult>();
  for (const event of [...events].sort((a, b) => a.sequence - b.sequence))
    latest.set(event.result.episode_id, event.result);
  const values = [...latest.values()];
  const scored = values.filter((r) => r.score?.status === "ok");
  const judged = scored.filter((r) => r.score?.success !== undefined);
  const passed = judged.filter((r) => r.score?.success === true).length;
  const abnormal = values.filter(
    (r) => r.score && r.score.status !== "ok",
  ).length;
  const unscored = values.filter((r) => !r.score).length;
  const time = values.length
    ? Math.max(...values.map((r) => r.finished_at_ms))
    : undefined;
  const outcome =
    purpose === "trajectory_collection"
      ? `已保存 ${values.filter((r) => r.trajectory_ref).length} 条轨迹`
      : judged.length
        ? `评分通过 ${passed} / ${judged.length}`
        : scored.length
          ? `已评分 ${scored.length} 条`
          : "暂无正常评分";
  const detail = values.length
    ? `正常评分 ${scored.length} · 评分异常 ${abnormal} · 未评分 ${unscored}`
    : "尚无已保存结果";
  // A published data identity may be recovered from actual results, never
  // inferred from a code-package ID or the current Hub catalogue.
  const first = values[0]?.dataset;
  const dataset =
    first &&
    values.every((r) => JSON.stringify(r.dataset) === JSON.stringify(first))
      ? first
      : undefined;
  return { outcome, detail, time, dataset };
}
