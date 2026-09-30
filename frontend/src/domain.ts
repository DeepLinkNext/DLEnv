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
  queued: "排队中",
  dispatched: "执行中",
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
