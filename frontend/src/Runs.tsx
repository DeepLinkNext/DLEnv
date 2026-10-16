import { scopedDraftKey } from "./domain";
import { stringify } from "yaml";
import { CommandGuide, taskFiles } from "./CommandGuide";
import React, { useEffect, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  Code2,
  Download,
  Play,
  Plus,
  Square,
} from "lucide-react";
import { configShapeErrors, makeConfig, go, download, Purpose, configurationDataset } from "./domain";
import { RunList } from "./RunList";
import { useStore } from "./store";
import { CredentialRegistration } from "./ResourceDelivery";
import { PackagePicker } from "./Resources";
import { DatasetPicker } from "./DatasetBrowser";
import {
  Badge,
  Button,
  ConfigEditor,
  Empty,
  Field,
  Metric,
  Modal,
  Notice,
  PageHead,
  Panel,
  Progress,
  RunCreationLayout,
  Tabs,
  YamlView,
} from "./ui";
import * as api from "./api";
import type {
  DatasetSummary,
  Json,
  JsonObject,
  PackageRelease,
  ResultEvent,
  RunStatus,
  Submission,
} from "./api";

const runPath = (id: string) => "/runs/" + encodeURIComponent(id);
const message = (error: unknown) =>
  error instanceof Error ? error.message : "请求失败，请重试。";
const cancelled = (error: unknown) =>
  error instanceof Error && error.name === "AbortError";
const objectPart = (value: Json | undefined): JsonObject =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? value
    : {};
const textPart = (value: Json | undefined) =>
  typeof value === "string" ? value : "";

const submissionNames: Record<Submission["state"], string> = {
  preparing: "准备样本",
  submitting: "正在确认提交",
  accepted: "已接纳",
  failed: "准备失败（未提交）",
  unknown: "接纳结果待核对",
};
function SubmissionRow({
  item,
  onRefresh,
}: {
  item: Submission;
  onRefresh: () => void;
}) {
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  return (
    <tr>
      <td className="submission-identity">
        <span>{item.name || item.id}</span>
        {item.name && item.name !== item.id && <small>{item.id}</small>}
      </td>
      <td>
        {submissionNames[item.state]}
        {item.error && <small>{item.error}</small>}
        {error && <Notice tone="red">{error}</Notice>}
      </td>
      <td>
        {item.state === "accepted" && item.run_id && (
          <a href={"#" + runPath(item.run_id)}>查看运行</a>
        )}
        {item.state === "unknown" && (
          <Button
            disabled={busy}
            onClick={async () => {
              if (busy) return;
              setBusy(true);
              setError("");
              try {
                await api.retrySubmission(item.id);
                onRefresh();
              } catch (e) {
                setError(message(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "核对中…" : "按原批次重试"}
          </Button>
        )}
      </td>
    </tr>
  );
}

export function Runs() {
  const { capabilities, tokenPresent, tokenRevision } = useStore();
  const trainingEnabled = Boolean((capabilities?.training || capabilities?.local_training) && tokenPresent);
  const [creating, setCreating] = useState(false);
  const parameters = new URLSearchParams(location.hash.split("?")[1]);
  const [tab, setTab] = useState(
    parameters.get("tab") === "submissions" ? "submissions" : "runs",
  );
  const [revision, refresh] = useState(0),
    [subOffset, setSubOffset] = useState(0),
    [submissions, setSubmissions] = useState<api.SubmissionPage>(),
    [subError, setSubError] = useState("");
  useEffect(() => {
    if (tab !== "submissions") return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.listSubmissions(
          subOffset,
          20,
          controller.signal,
        );
        if (!controller.signal.aborted) {
          setSubmissions(value);
          setSubError("");
        }
      } catch (e) {
        if (!cancelled(e)) setSubError(message(e));
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, 3000);
      }
    }
    setSubmissions(undefined);
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [tab, subOffset, revision]);
  return (
    <>
      <PageHead
        title="运行"
        description="查看训练、评测与轨迹采集的实际状态、进度和结果。"
        actions={
          <>
            <Button onClick={() => refresh((x) => x + 1)}>刷新</Button>
            <Button variant="primary" onClick={() => setCreating(true)}>
              <Plus size={15} />
              创建运行
            </Button>
          </>
        }
      />
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "runs", label: "全部运行" },
          { id: "submissions", label: "提交记录" },
        ]}
      />
      {tab === "runs" && (
        <RunList
          trainingEnabled={trainingEnabled}
          tokenRevision={tokenRevision}
          revision={revision}
        />
      )}
      {tab === "submissions" && (
        <>
          {subError && <Notice tone="red">{subError}</Notice>}
          {submissions && (
            <Panel>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>名称 / 提交身份</th>
                      <th>接纳状态</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {submissions.submissions.map((item) => (
                      <SubmissionRow
                        key={item.id}
                        item={item}
                        onRefresh={() => refresh((x) => x + 1)}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
              {!submissions.submissions.length && (
                <Empty title="暂无提交记录" />
              )}
              <div className="wizard-footer">
                <Button
                  disabled={subOffset === 0}
                  onClick={() => setSubOffset(Math.max(0, subOffset - 20))}
                >
                  上一页
                </Button>
                <Button
                  disabled={submissions.next_offset === undefined}
                  onClick={() => setSubOffset(submissions.next_offset!)}
                >
                  下一页
                </Button>
              </div>
            </Panel>
          )}
        </>
      )}
      {creating && (
        <Modal wide title="创建运行" onClose={() => setCreating(false)}>
          <CommandGuide />
        </Modal>
      )}
    </>
  );
}

const draftKey = "uenv-live-run-draft-v1";
interface Draft {
  name: string;
  config: JsonObject;
  step: number;
}

function checkedConfig(value: unknown, executable = false): JsonObject {
  const errors = configShapeErrors(value);
  if (errors.length) throw new Error(errors.join("；"));
  const config = value as JsonObject,
    model = objectPart(config.model);
  if (["api_key", "headers", "password", "token"].some((key) => key in model))
    throw new Error("使用 credential_ref；配置中不保存 API Key。");
  const endpoint = textPart(model.endpoint);
  let url: URL | undefined;
  try {
    url = new URL(endpoint);
  } catch {
    /* Allow incomplete typing; submission validates the full endpoint. */
  }
  if (executable) {
    if (!endpoint.trim()) throw new Error("请填写模型服务地址后再校验和创建运行。");
    if (
      !url || !["http:", "https:"].includes(url.protocol) || !url.hostname ||
      /\s/.test(endpoint) || url.search || url.hash
    ) throw new Error("模型服务地址必须是完整的 HTTP 或 HTTPS 地址。");
    if (!textPart(model.model_id).trim())
      throw new Error("请填写模型名称后再校验和创建运行。");
  }
  if (url?.username || url?.password || /^[^/]+:\/\/[^/]*@/.test(endpoint))
    throw new Error("模型地址中不能包含用户名或密钥。");
  if (
    !["evaluation", "trajectory_collection"].includes(textPart(config.purpose))
  )
    throw new Error("此入口用于评测或轨迹采集；训练请使用训练入口。");
  JSON.stringify(config); // The editor only produces JSON values; server owns schema validation.
  return config;
}
function initialDraft(key?: string): Draft {
  const purpose =
    new URLSearchParams(location.hash.split("?")[1]).get("purpose") ===
    "trajectory_collection"
      ? "trajectory_collection"
      : "evaluation";
  try {
    const saved = JSON.parse((key ? localStorage.getItem(key) : null) || "null");
    const config = checkedConfig(saved.config);
    if (!new URLSearchParams(location.hash.split("?")[1]).has("dataset") && typeof saved.name === "string" && config.purpose === purpose)
      return {
        name: saved.name,
        config,
        step: Math.min(4, Math.max(0, Number(saved.step) || 0)),
      };
  } catch {
    /* A malformed or retired demonstration draft is not executable input. */
  }
  const config: JsonObject = makeConfig("gsm8k", purpose);
  config.dataset = { id: "", revision: "", split: "", subset: "" };
  config.tools = [];
  objectPart(objectPart(config.agent).config).system_prompt = "";
  objectPart(config.model).credential_ref = "";
  objectPart(config.model).endpoint = "";
  objectPart(config.model).model_id = "";
  return { name: "", config, step: 0 };
}
export function RunWizard() {
  const { capabilities, identity } = useStore();
  const key = scopedDraftKey(draftKey, capabilities, identity);
  const [draft, setDraft] = useState(() => initialDraft(key));
  const [error, setError] = useState("");
  const [yaml, setYaml] = useState(false),
    [validating, setValidating] = useState(false),
    [validated, setValidated] = useState("");
  const [toolPackage, setToolPackage] = useState<api.ResolvedComponent>(),
    [providedTools, setProvidedTools] = useState<JsonObject[]>([]),
    [toolName, setToolName] = useState("");
  const config = draft.config,
    dataset = objectPart(config.dataset),
    agent = objectPart(config.agent),
    model = objectPart(config.model);
  const frozen = validating;
  const selectedDataset = {
    id: textPart(dataset.id),
    revision: textPart(dataset.revision),
    split: textPart(dataset.split),
    subset: textPart(dataset.subset),
  };
  const signature = JSON.stringify(config),
    steps = [
      "选择数据",
      "智能体与工具",
      "模型与评分",
      "执行预算",
      "检查并下载",
    ];
  useEffect(() => {
    try {
      if (key) localStorage.setItem(key, JSON.stringify(draft));
    } catch {
      setError("草稿保存失败；请检查浏览器存储设置。");
    }
  }, [draft, key]);
  function apply(value: unknown) {
    if (frozen) return;
    try {
      const next = checkedConfig(value);
      setDraft((d) => ({ ...d, config: next }));
      setValidated("");
      setError("");
    } catch (e) {
      setError(message(e));
    }
  }
  function setPart(key: string, value: Json) {
    apply({ ...config, [key]: value });
  }
  useEffect(() => {
    const controller = new AbortController();
    try {
      const selected = configurationDataset();
      if (selected) void selectDataset({ dataset: selected }, controller.signal);
    } catch (e) { setError(message(e)); }
    return () => controller.abort();
  }, []);
  async function selectDataset(item: Pick<DatasetSummary, "dataset">, signal?: AbortSignal) {
    setError("");
    setValidating(true);
    try {
      const manifest = await api.getDatasetManifest(item.dataset, signal);
      if (signal?.aborted) return;
      const next = {
        ...config,
        dataset: { ...item.dataset },
        dataset_package: manifest.dataset_package,
      };
      setDraft((d) => ({ ...d, config: checkedConfig(next) }));
      setValidated("");
    } catch (e) {
      if (!signal?.aborted) setError(message(e));
    } finally {
      if (!signal?.aborted) setValidating(false);
    }
  }
  async function check() {
    if (frozen) return;
    setValidating(true);
    setError("");
    try {
      await api.validateRun(checkedConfig(config, true));
      setValidated(signature);
    } catch (e) {
      setError(message(e));
      setValidated("");
    } finally {
      setValidating(false);
    }
  }
  return (
    <div className="run-create">
      <button className="back" onClick={() => go("/runs")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title="创建运行"
        description="选择数据集、智能体和模型，下载配置后在自己的终端执行。"
        actions={
          <Button disabled={frozen} onClick={() => setYaml(true)}>
            <Code2 size={15} />
            配置 YAML
          </Button>
        }
      />
      {error && <Notice tone="red">{error}</Notice>}
      <RunCreationLayout
        steps={steps}
        current={draft.step}
        summary={
          <>
            <dl>
              <dt>用途</dt>
              <dd>
                {textPart(config.purpose) === "evaluation"
                  ? "评测"
                  : "轨迹采集"}
              </dd>
              <dt>数据</dt>
              <dd>{textPart(dataset.id) || "未选择"}</dd>
              <dt>模型</dt>
              <dd>{textPart(model.model_id) || "未配置"}</dd>
              <dt>智能体</dt>
              <dd>
                {textPart(objectPart(agent.implementation).id)
                  ? textPart(objectPart(agent.implementation).id) +
                    (textPart(objectPart(agent.implementation).version)
                      ? " @ " + textPart(objectPart(agent.implementation).version)
                      : "")
                  : "未选择"}
              </dd>
            </dl>
          </>
        }
        footer={
          <>
            <Button
              disabled={draft.step === 0 || frozen}
              onClick={() => setDraft((d) => ({ ...d, step: d.step - 1 }))}
            >
              <ArrowLeft size={15} />
              上一步
            </Button>
            <span>草稿自动保存</span>
            {draft.step < 4 ? (
              <Button
                disabled={frozen}
                variant="primary"
                onClick={() => setDraft((d) => ({ ...d, step: d.step + 1 }))}
              >
                下一步
                <ArrowRight size={15} />
              </Button>
            ) : (
              <Button
                variant="primary"
                disabled={
                  frozen || validated !== signature
                }
                onClick={() => download(taskFiles[config.purpose as Purpose], stringify(config), "application/yaml")}
              >
                <Download size={15} />
                下载任务 YAML
              </Button>
            )}
          </>
        }
      >
        <fieldset
          disabled={frozen}
          style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}
        >
          <h2>{steps[draft.step]}</h2>
          {draft.step === 0 && (
            <>
              <div className="form-grid">
                <Field label="运行名称">
                  <input
                    value={draft.name}
                    maxLength={200}
                    onChange={(e) =>
                      setDraft((d) => ({ ...d, name: e.target.value }))
                    }
                  />
                </Field>
                <Field label="用途">
                  <select
                    value={textPart(config.purpose)}
                    onChange={(e) => {
                      const purpose = e.target.value;
                      apply({
                        ...config,
                        purpose,
                        scoring: { enabled: purpose === "evaluation" },
                      });
                    }}
                  >
                    <option value="evaluation">评测</option>
                    <option value="trajectory_collection">轨迹采集</option>
                  </select>
                </Field>
              </div>
              <DatasetPicker label="评测与采集数据" selected={selectedDataset} disabled={frozen} onSelect={selectDataset} />
              <Field
                label="样本 ID（每行一个）"
                hint="留空读取完整划分；填写时使用此版本中的 sample_id。"
              >
                <textarea
                  value={
                    Array.isArray(dataset.sample_ids)
                      ? dataset.sample_ids.join("\n")
                      : ""
                  }
                  onChange={(e) => {
                    const next = { ...dataset };
                    const ids = e.target.value
                      .split("\n")
                      .map((s) => s.trim())
                      .filter(Boolean);
                    if (ids.length) next.sample_ids = ids;
                    else delete next.sample_ids;
                    setPart("dataset", next);
                  }}
                />
              </Field>
            </>
          )}
          {draft.step === 1 && (
            <>
              <PackagePicker
                label="选择智能体发布"
                selected={{
                  id: textPart(objectPart(agent.implementation).id),
                  version: textPart(objectPart(agent.implementation).version),
                }}
                defaultId={textPart(objectPart(agent.implementation).id)}
                disabled={frozen}
                onSelect={(component, manifest) => {
                  if (!textPart(objectPart(manifest.entrypoints).agent))
                    throw new Error("该发布未声明 agent 角色。");
                  setPart("agent", {
                    implementation: { ...component },
                    config: {},
                  });
                }}
              />
              <ConfigEditor
                value={agent}
                path="agent"
                onChange={(value: Json) => setPart("agent", value)}
              />
              <PackagePicker
                label="选择工具包发布"
                selected={toolPackage}
                role="tools"
                defaultId="tools/"
                disabled={frozen}
                onSelect={(component, manifest) => {
                  if (
                    !Array.isArray(manifest.provided_tools) ||
                    !manifest.provided_tools.length
                  )
                    throw new Error("该发布未提供工具。");
                  setToolPackage(component);
                  setProvidedTools(manifest.provided_tools.map(objectPart));
                }}
              />
              <Field
                label="包内工具名称"
                hint={
                  toolPackage
                    ? `${toolPackage.id} @ ${toolPackage.version}`
                    : "先选择工具包，再输入其中的工具名称。"
                }
              >
                <input
                  value={toolName}
                  onChange={(e) => setToolName(e.target.value)}
                />
              </Field>
              <Button
                disabled={
                  !toolPackage || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(toolName)
                }
                onClick={() => {
                  if (!toolPackage) return;
                  const tools = Array.isArray(config.tools) ? config.tools : [];
                  if (
                    tools.some((tool) => objectPart(tool).name === toolName)
                  ) {
                    setError("工具名称重复。");
                    return;
                  }
                  const tool = providedTools.find(
                    (item) =>
                      objectPart(item.implementation).id ===
                      `${toolPackage.id}/tools/${toolName}`,
                  );
                  if (!tool) {
                    setError("该发布没有声明这个工具名称。");
                    return;
                  }
                  setPart("tools", [
                    ...tools,
                    {
                      name: toolName,
                      implementation: {
                        ...objectPart(tool.implementation),
                        digest: toolPackage.digest,
                      },
                      config: {},
                    },
                  ]);
                  setToolName("");
                }}
              >
                <Plus size={15} />
                添加工具
              </Button>
              <ConfigEditor
                value={config.tools}
                path="tools"
                onChange={(value: Json) => setPart("tools", value)}
              />
            </>
          )}
          {draft.step === 2 && (
            <>
              <Notice>请填写模型服务地址和模型名称；数据集和智能体不会自动选择模型。</Notice>
              {capabilities?.deployment && <CredentialRegistration
                onRegistered={(reference) =>
                  setPart("model", { ...model, credential_ref: reference })
                }
              />}
              {capabilities?.platform && !capabilities.deployment && <p className="muted">模型需要密钥时，请按使用指南在运行 CLI 的机器上配置。</p>}
              <ConfigEditor
                value={model}
                path="model"
                onChange={(value: Json) => setPart("model", value)}
              />
              <ConfigEditor
                value={config.scoring}
                path="scoring"
                onChange={(value: Json) => setPart("scoring", value)}
              />
            </>
          )}
          {draft.step === 3 && (
            <>
              {["backend", "limits", "retry"].map((key) => (
                <ConfigEditor
                  key={key}
                  value={config[key]}
                  path={key}
                  onChange={(value: Json) => setPart(key, value)}
                />
              ))}
              <ConfigEditor
                value={config.trajectory_retention_days}
                path="trajectory_retention_days"
                onChange={(value: Json) =>
                  setPart("trajectory_retention_days", value)
                }
              />
            </>
          )}
          {draft.step === 4 && (
            <>
              <YamlView value={config} name={taskFiles[config.purpose as Purpose]} />
              <CommandGuide initialPurpose={config.purpose as Purpose} name={draft.name} assistant={false} />
              <Notice>校验通过后下载任务 YAML，在自己的终端执行命令。</Notice>
              <Button disabled={validating} onClick={() => void check()}>
                {validating ? "校验中…" : "校验配置与发布版本"}
              </Button>
              {validated === signature && (
                <Notice tone="green">配置检查通过。</Notice>
              )}
            </>
          )}
        </fieldset>
      </RunCreationLayout>
      {yaml && (
        <Modal wide title="运行配置" onClose={() => setYaml(false)}>
          <YamlView
            value={config}
            name={taskFiles[config.purpose as Purpose]}
            editable
            disabled={frozen}
            applyLabel="确认并返回"
            onApply={(value) => {
              try {
                checkedConfig(value);
                apply(value);
                setYaml(false);
              } catch (e) {
                setError(message(e));
                return false;
              }
            }}
          />
        </Modal>
      )}
    </div>
  );
}

export function RunProgressOverview({ status }: { status: RunStatus }) {
  const progress = api.runProgress(status),
    counts = new Map(
      status.counts.map((entry) => [entry.state, entry.episode_count]),
    ),
    count = (state: api.RunState) => counts.get(state) || 0,
    cancelling = count("cancel_requested");
  return (
    <Panel className="run-overview">
      <div className="run-overview-heading">
        <div>
          <span className="run-eyebrow">EPISODE 进度</span>
          <h2>运行概览</h2>
        </div>
        <div className="run-progress-total">
          <Badge value={progress.state} />
          <span>总计 <b>{progress.total}</b> 个 Episode</span>
        </div>
      </div>
      <div className="run-stages">
        <div className={`run-stage ${count("queued") > 0 ? "has-active" : ""}`}>
          <div className="run-stage-top"><span className="run-stage-number">01</span><strong>{count("queued")}</strong></div>
          <h3>排队</h3>
          <p>等待分配执行节点</p>
        </div>
        <div className={`run-stage ${count("dispatched") + cancelling > 0 ? "has-active" : ""}`}>
          <div className="run-stage-top"><span className="run-stage-number">02</span><strong>{count("dispatched") + cancelling}</strong></div>
          <h3>已派发</h3>
          <p>已分配执行节点{cancelling > 0 && <span className="run-cancelling">其中取消中 {cancelling}</span>}</p>
        </div>
        <div className="run-stage">
          <div className="run-stage-top"><span className="run-stage-number">03</span><strong>{progress.ended}</strong></div>
          <h3>执行结束</h3>
          <p>结束状态见下方统计</p>
        </div>
      </div>
      <div className="run-outcome-strip">
        <div className="run-outcome-caption"><h3>结束结果</h3><span>执行完成与评分分开展示</span></div>
        <dl className="run-outcome-counts">
          <div className="run-outcome-success"><dt><i />正常完成</dt><dd>{count("completed")}</dd></div>
          <div className="run-outcome-failed"><dt><i />执行失败</dt><dd>{count("failed")}</dd></div>
          <div className="run-outcome-timeout"><dt><i />超时</dt><dd>{count("timeout")}</dd></div>
          <div className="run-outcome-cancelled"><dt><i />已取消</dt><dd>{count("cancelled")}</dd></div>
        </dl>
      </div>
    </Panel>
  );
}

export function RunDetail({ id }: { id: string }) {
  const { capabilities, identity } = useStore();
  const [status, setStatus] = useState<RunStatus>(),
    [configuration, setConfiguration] = useState<api.RunConfiguration>(),
    [configError, setConfigError] = useState("");
  const canCancel = !capabilities?.platform || (identity !== undefined && configuration?.can_cancel === true);
  const [error, setError] = useState(""),
    [events, setEvents] = useState<ResultEvent[]>([]),
    [cursor, setCursor] = useState(0),
    [history, setHistory] = useState<number[]>([]),
    [resultError, setResultError] = useState("");
  const [tab, setTab] = useState("results"),
    [revision, refresh] = useState(0),
    [busy, setBusy] = useState(false),
    [confirm, setConfirm] = useState(false),
    [notice, setNotice] = useState(""),
    [attachments, setAttachments] = useState(false);
  useEffect(() => {
    setConfiguration(undefined);
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.getRun(id, controller.signal);
        if (!controller.signal.aborted) {
          setStatus(value);
          setError("");
        }
      } catch (e) {
        if (!cancelled(e)) setError(message(e));
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, 3000);
      }
    }
    void load();
    api
      .getRunConfiguration(id, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          setConfiguration(value);
          setConfigError("");
        }
      })
      .catch((e) => {
        if (!cancelled(e)) setConfigError(message(e));
      });
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, revision]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.getResults(id, cursor, 20, controller.signal);
        if (!controller.signal.aborted) {
          setEvents(value);
          setResultError("");
        }
      } catch (e) {
        if (!cancelled(e)) setResultError(message(e));
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, 3000);
      }
    }
    setEvents([]);
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, cursor, revision]);
  const progress = status && api.runProgress(status);
  const scored = events.filter(
      ({ result }) => result.score?.status === "ok",
    ).length,
    scoreErrors = events.filter(
      ({ result }) => result.score && result.score.status !== "ok",
    ).length,
    unscored = events.filter(({ result }) => !result.score).length;
  return (
    <div className="run-detail">
      <button className="back" onClick={() => go("/runs")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title={configuration?.name && configuration.name !== id ? configuration.name : "运行详情"}
        description={`运行 ID · ${id}`}
        actions={
          <>
            <Button onClick={() => refresh((x) => x + 1)}>刷新</Button>
            <Button
              disabled={
                busy ||
                !canCancel ||
                !progress ||
                progress.active === 0 ||
                status?.cancellation_requested ||
                Boolean(error)
              }
              onClick={() => setConfirm(true)}
            >
              <Square size={15} />
              取消运行
            </Button>
          </>
        }
      />
      {error && (
        <Notice tone="red">
          {error} {status ? "以下为上次读取的状态。" : ""}
        </Notice>
      )}
      {notice && <Notice tone="orange">{notice}</Notice>}
      {status && <RunProgressOverview status={status} />}
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "results", label: "结果" },
          { id: "config", label: "运行配置" },
          { id: "export", label: "结果导出" },
        ]}
      />
      {tab === "config" && (
        <Panel>
          {configError && (
            <Notice tone="red">配置查询失败：{configError}</Notice>
          )}
          {configuration && (
            <YamlView value={configuration.run_spec} name="resolved-run.yaml" />
          )}
        </Panel>
      )}
      {tab === "results" && (
        <Panel title="样本与评分结果" className="run-results">
          {resultError && (
            <Notice tone="red">{resultError} 已展示内容可能尚未更新。</Notice>
          )}
          <div className="run-score-summary">
            <span>当前页 {events.length} 条结果</span>
            <span>
              正常评分 <b>{scored}</b>
            </span>
            <span>
              评分异常 <b>{scoreErrors}</b>
            </span>
            <span>
              未评分 <b>{unscored}</b>
            </span>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>样本 / Episode</th>
                  <th>执行状态</th>
                  <th>评分</th>
                  <th>结束时间</th>
                  <th>详情</th>
                </tr>
              </thead>
              <tbody>
                {events.map(({ sequence, result, files_expires_at_ms }) => (
                  <tr key={sequence}>
                    <td className="run-sample-cell">
                      <span>{result.sample_id}</span>
                      <small>
                        {result.episode_id} · attempt {result.attempt_id}
                      </small>
                    </td>
                    <td>
                      <Badge value={result.execution_status} />
                    </td>
                    <td>
                      {result.score?.status === "ok" ? (
                        <>
                          {result.score.success === undefined
                            ? "已评分"
                            : result.score.success
                              ? "通过"
                              : "未通过"}
                          {result.score.reward !== undefined && (
                            <small> · reward {result.score.reward}</small>
                          )}
                        </>
                      ) : result.score ? (
                        "评分异常"
                      ) : (
                        "未评分"
                      )}
                    </td>
                    <td>
                      {new Date(result.finished_at_ms).toLocaleString("zh-CN")}
                    </td>
                    <td>
                      <a
                        href={
                          "#" +
                          runPath(id) +
                          "/episodes/" +
                          encodeURIComponent(result.episode_id) +
                          "?attempt=" +
                          result.attempt_id
                        }
                      >
                        结果与轨迹
                      </a>
                      {files_expires_at_ms !== undefined && <small>{Date.now() >= files_expires_at_ms ? "附件已到期" : `附件保留至 ${new Date(files_expires_at_ms).toLocaleString("zh-CN")}`}</small>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!events.length && !resultError && (
            <Empty title="本页暂无已保存结果" />
          )}
          <div className="wizard-footer">
            <Button
              disabled={!history.length}
              onClick={() => {
                setCursor(history[history.length - 1]);
                setHistory((h) => h.slice(0, -1));
              }}
            >
              上一页
            </Button>
            <span>第 {history.length + 1} 页 · 本页 {events.length} 条</span>
            <Button
              disabled={events.length < 20}
              onClick={() => {
                setHistory((h) => [...h, cursor]);
                setCursor(events[events.length - 1].sequence);
              }}
            >
              下一页
            </Button>
          </div>
        </Panel>
      )}
      {tab === "export" && (
        <Panel title="下载运行结果">
          <div className="padded">
            <p>打包下载本次运行已保存的样本结果、评分和交互轨迹。</p>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={attachments}
                disabled={busy}
                onChange={(e) => setAttachments(e.target.checked)}
              />
              <span>包含结果和轨迹引用的附件</span>
            </label>
            <div className="actions">
              <Button
                variant="primary"
                disabled={busy || !status}
                onClick={async () => {
                  setBusy(true);
                  setNotice("");
                  try {
                    const exported = await api.exportRun(id, attachments);
                    const url = URL.createObjectURL(exported.blob),
                      link = document.createElement("a");
                    link.href = url;
                    link.download = "uenv-results.zip";
                    link.click();
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                    setNotice(
                      exported.partial
                        ? "ZIP 已下载，部分轨迹或附件不完整，请查看 ZIP 内的 index.json。"
                        : "ZIP 已下载。运行中后续产生的结果不在本次文件中。",
                    );
                  } catch (e) {
                    setNotice(message(e));
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                <Download size={15} />
                {busy ? "正在打包…" : "下载 ZIP"}
              </Button>
            </div>
            <Notice>
              运行中导出只包含读取时已有的结果。不完整或读取失败的项目会记录在
              ZIP 内的 index.json 中。
            </Notice>
          </div>
        </Panel>
      )}
      {confirm && (
        <Modal
          title="取消未完成任务"
          onClose={() => !busy && setConfirm(false)}
        >
          <Notice tone="orange">
            已完成的结果保留。此操作请求取消排队或运行中的任务，不会立即把它们标记为已取消。
          </Notice>
          <Button
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setNotice("");
              try {
                await api.cancelRun(id);
                setConfirm(false);
                setNotice("已提交取消请求，正在等待任务停止。");
                refresh((x) => x + 1);
              } catch (e) {
                setNotice(message(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            确认取消
          </Button>
        </Modal>
      )}
    </div>
  );
}

export function Episode({ runId, id }: { runId: string; id: string }) {
  const [result, setResult] = useState<api.EpisodeResult>(),
    [trajectory, setTrajectory] = useState<api.Trajectory>(),
    [error, setError] = useState(""),
    [traceError, setTraceError] = useState(""),
    [expires, setExpires] = useState<number>(),
    [page, setPage] = useState(0),
    [revision, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setResult(undefined);
    setTrajectory(undefined);
    setError("");
    setTraceError("");
    setExpires(undefined);
    async function load() {
      try {
        const attempt = new URLSearchParams(location.hash.split("?")[1]).get(
          "attempt",
        );
        const entries = await api.getResults(
          runId,
          0,
          100,
          controller.signal,
          id,
        );
        if (controller.signal.aborted) return;
        const entry = entries.find(
          (event) =>
            attempt === null || String(event.result.attempt_id) === attempt,
        );
        const item = entry?.result;
        setExpires(entry?.files_expires_at_ms);
        if (!item) throw new Error("未找到这个 Episode 的已保存结果。");
        setResult(item);
        if (item.trajectory_ref && (entry?.files_expires_at_ms === undefined || Date.now() < entry.files_expires_at_ms)) {
          try {
            const value = await api.getTrajectory(item, controller.signal);
            if (!controller.signal.aborted) setTrajectory(value);
          } catch (e) {
            if (!cancelled(e)) setTraceError(message(e));
          }
        }
      } catch (e) {
        if (!cancelled(e)) setError(message(e));
      }
    }
    void load();
    return () => controller.abort();
  }, [runId, id, revision]);
  return (
    <>
      <button className="back" onClick={() => go(runPath(runId))}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title="结果与轨迹"
        description={id}
        actions={
          <Button onClick={() => refresh((x) => x + 1)}>重新读取</Button>
        }
      />
      {error && <Notice tone="red">{error}</Notice>}
      {result && (
        <Panel title="已保存结果">
          <Badge value={result.execution_status} />
          <pre className="mono">{JSON.stringify(result.document, null, 2)}</pre>
        </Panel>
      )}
      {expires !== undefined && <Notice>{Date.now() >= expires ? "附件已到期，不能继续下载；任务记录和评分仍保留。" : `附件保留至 ${new Date(expires).toLocaleString("zh-CN")}，请及时导出。`}</Notice>}
      {result && !result.trajectory_ref && (
        <Notice>此结果没有轨迹文件。</Notice>
      )}
      {traceError && (
        <Notice tone="red">
          轨迹读取失败：{traceError} 结果记录仍然可查看。
        </Notice>
      )}
      {trajectory && (
        <Panel title="轨迹记录">
          <Notice>
            清单状态：{textPart(trajectory.manifest.trajectory_status)} ·{" "}
            {trajectory.events.length} 个事件
          </Notice>
          {trajectory.events
            .slice(page * 20, page * 20 + 20)
            .map((event, index) => (
              <details key={page * 20 + index} className="array-detail">
                <summary>
                  事件 {page * 20 + index + 1} ·{" "}
                  {textPart(event.type) || textPart(event.kind)}
                </summary>
                <pre className="mono">{JSON.stringify(event, null, 2)}</pre>
              </details>
            ))}
          <div className="wizard-footer">
            <Button disabled={!page} onClick={() => setPage((p) => p - 1)}>
              上一页
            </Button>
            <Button
              disabled={(page + 1) * 20 >= trajectory.events.length}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页
            </Button>
          </div>
        </Panel>
      )}
    </>
  );
}
