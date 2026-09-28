import {
  configErrors,
  matchDataset,
  configShapeErrors,
  applyRunConfig,
  datasetCatalog,
  componentCatalog,
  resourceKey,
  ResourcePublication,
} from "./domain";
import {
  Activity,
  ArrowLeft,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronRight,
  Code2,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Layers,
  Play,
  Plus,
  Square,
} from "lucide-react";
import React, { useEffect, useState } from "react";
import {
  Config,
  Purpose,
  Run,
  byDataset,
  datasets,
  download,
  go,
  makeConfig,
  number,
  purposes,
  sources,
  uid,
} from "./domain";
import { useStore } from "./store";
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
  SearchBox,
  Steps,
  Tabs,
  Toggle,
  Trend,
  Validation,
  YamlView,
} from "./ui";
export function RunTable({
  runs,
  compact = false,
}: {
  runs: Run[];
  compact?: boolean;
}) {
  const { publications } = useStore();
  const lookupDataset = (id: string) => byDataset(id, publications);
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>运行名称 / 数据集</th>
            <th>用途</th>
            <th>状态</th>
            <th>结束进度</th>
            {!compact && <th>模型</th>}
            <th />
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.id}>
              <td>
                <a className="run-link" href={`#/runs/${r.id}`}>
                  <span
                    className={`mini-icon ${lookupDataset(r.dataset).color}`}
                  >
                    {lookupDataset(r.dataset).letters}
                  </span>
                  <span>
                    <b>{r.name}</b>
                    <small>
                      {lookupDataset(r.dataset).name} <span>·</span> {r.created}
                    </small>
                  </span>
                </a>
              </td>
              <td>
                <span className={`purpose ${r.purpose}`}>
                  {purposes[r.purpose]}
                </span>
              </td>
              <td>
                <Badge value={r.state} />
              </td>
              <td className="progress-cell">
                <Progress
                  value={r.done + r.failed + r.cancelled}
                  total={r.total}
                />
              </td>
              {!compact && (
                <td>
                  <span className="mono muted">{r.model}</span>
                </td>
              )}
              <td>
                <a
                  href={`#/runs/${r.id}`}
                  className="row-arrow"
                  aria-label={`查看 ${r.name}`}
                >
                  <ArrowRight size={17} />
                </a>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!runs.length && <Empty title="没有符合条件的运行" />}
    </div>
  );
}
export function Runs() {
  const { publications } = useStore();
  const lookupDataset = (id: string) => byDataset(id, publications);
  const { runs, training, workers } = useStore();
  const params = new URLSearchParams(location.hash.split("?")[1]);
  const requestedType =
    params.get("type") ||
    (location.hash.split("?")[0] === "#/runs/training" ? "training" : "all");
  const filter = [
    "all",
    "evaluation",
    "trajectory_collection",
    "training",
  ].includes(requestedType)
    ? requestedType
    : "all";
  const [status, setStatus] = useState("all"),
    [query, setQuery] = useState(""),
    [page, setPage] = useState(0),
    [create, setCreate] = useState(false),
    [purpose, setPurpose] = useState("evaluation");
  // Sessions are top-level tasks. Their execution batches stay in session detail.
  const childIds = new Set(training.flatMap((t) => t.runIds));
  const tasks = [
    ...runs
      .filter((r) => !childIds.has(r.id))
      .map((r) => ({
        id: r.id,
        name: r.name,
        type: r.purpose,
        kind: "run" as const,
        state: r.state,
        dataset: r.dataset,
        model: r.model,
        done: r.done + r.failed + r.cancelled,
        total: r.total,
        unit: "Episode",
        detail: r.created,
        href: `#/runs/${r.id}`,
      })),
    ...training.map((t) => ({
      id: t.id,
      name: t.name,
      type: "training",
      kind: "training" as const,
      state: t.state,
      dataset: t.dataset,
      model: t.model,
      done: t.step,
      total: t.steps,
      unit: "训练步",
      detail: `${t.mode === "async" ? "全异步" : "同步"} · ${t.runIds.length} 个采样批次`,
      href: `#/runs/training/${t.id}`,
    })),
  ];
  const types = [
    { id: "all", label: "全部" },
    { id: "evaluation", label: "评测" },
    { id: "trajectory_collection", label: "轨迹采集" },
    { id: "training", label: "训练" },
  ];
  const statusGroup = (s: string) =>
    ["running", "dispatched", "queued", "cancel_requested"].includes(s)
      ? "active"
      : ["paused", "cancelled"].includes(s)
        ? "stopped"
        : s;
  const list = tasks.filter(
    (t) =>
      (filter === "all" || t.type === filter) &&
      (status === "all" || statusGroup(t.state) === status) &&
      `${t.name} ${t.id} ${t.model} ${lookupDataset(t.dataset).name}`
        .toLowerCase()
        .includes(query.toLowerCase()),
  );
  const attention = [
    ...runs
      .filter((r) => r.state === "failed" || r.failed > 0)
      .map((r) => ({
        id: r.id,
        name: r.name,
        detail: r.failed > 0 ? `${r.failed} 个样本执行失败` : "任务执行失败",
        href: `#/runs/${r.id}`,
        target: "查看运行",
        severity: "error",
      })),
    ...workers
      .filter((w) => w.state !== "ready")
      .map((w) => ({
        id: w.id,
        name: w.id,
        detail: <Badge value={w.state} />,
        href: "#/cluster",
        target: "查看节点",
        severity: "warning",
      })),
  ];
  return (
    <>
      <PageHead
        title="运行"
        description="查看任务进展，管理评测、轨迹采集和训练。"
      />
      <div className="metrics four run-metrics" aria-label="全部任务概况">
        <Metric
          label="全部任务"
          value={tasks.length}
          sub="评测、轨迹采集与训练"
        />
        <Metric
          label="进行中"
          value={tasks.filter((t) => statusGroup(t.state) === "active").length}
          sub="包含排队和取消中的任务"
        />
        <Metric
          label="已完成"
          value={tasks.filter((t) => t.state === "completed").length}
          sub="任务已结束，结果可查看"
        />
        <Metric
          label="执行失败"
          value={tasks.filter((t) => t.state === "failed").length}
          sub="部分样本失败见下方提示"
        />
      </div>
      {attention.length > 0 && (
        <details className="run-attention">
          <summary>
            需要关注 <span>{attention.length} 项</span>
            <small>查看失败记录与节点状态</small>
          </summary>
          {attention.map((item) => (
            <a className="attention-row" href={item.href} key={item.id}>
              <span className={`status-dot ${item.severity}`} />
              <div>
                <b>{item.name}</b>
                <small>{item.detail}</small>
              </div>
              <span className="text-link">
                {item.target}
                <ArrowRight size={14} />
              </span>
            </a>
          ))}
        </details>
      )}
      <Panel className="task-list">
        <Tabs
          items={types.map((t) => ({
            ...t,
            count: tasks.filter((x) => t.id === "all" || x.type === t.id)
              .length,
          }))}
          value={filter}
          onChange={(v) => {
            go(v === "all" ? "/runs" : `/runs?type=${v}`);
          }}
        />
        <div className="table-toolbar run-toolbar">
          <div className="actions">
            <Button
              variant="primary"
              onClick={() => {
                setPurpose(filter === "all" ? "evaluation" : filter);
                setCreate(true);
              }}
            >
              <Plus size={16} />
              创建任务
            </Button>
          </div>
          <div className="run-filters">
            <select
              aria-label="任务状态"
              value={status}
              onChange={(e) => {
                setStatus(e.target.value);
                setPage(0);
              }}
            >
              <option value="all">全部状态</option>
              <option value="active">进行中</option>
              <option value="completed">已完成</option>
              <option value="failed">执行失败</option>
              <option value="stopped">已停止 / 已取消</option>
            </select>
            <SearchBox
              value={query}
              onChange={(v) => {
                setQuery(v);
                setPage(0);
              }}
              placeholder="搜索名称、数据集或模型"
            />
          </div>
        </div>
        <div className="table-wrap">
          <table className="tasks-table">
            <thead>
              <tr>
                <th>任务名称 / ID</th>
                <th>类型</th>
                <th>状态</th>
                <th>数据集 / 模型</th>
                <th>进度</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {list.slice(page * 8, page * 8 + 8).map((t) => (
                <tr key={t.id}>
                  <td>
                    <a className="task-name" href={t.href}>
                      {t.name}
                    </a>
                    <small className="cell-sub mono">{t.id}</small>
                  </td>
                  <td>
                    {t.kind === "training"
                      ? "训练"
                      : purposes[t.type as Purpose]}
                  </td>
                  <td>
                    <Badge value={t.state} />
                  </td>
                  <td>
                    {lookupDataset(t.dataset).name}
                    <small className="cell-sub">{t.model}</small>
                  </td>
                  <td className="progress-cell">
                    <span className="task-progress-label">
                      {number(t.done)} / {number(t.total)}{" "}
                      <small>{t.unit}</small>
                    </span>
                    <Progress value={t.done} total={t.total} label={false} />
                    <small className="cell-sub">{t.detail}</small>
                  </td>
                  <td>
                    <a className="text-link" href={t.href}>
                      详情
                    </a>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!list.length && <Empty title="没有符合条件的任务" />}
        </div>
        <div className="table-footer">
          <span>共 {list.length} 个任务</span>
          <div>
            <Button disabled={!page} onClick={() => setPage((p) => p - 1)}>
              上一页
            </Button>
            <span className="page-number">{page + 1}</span>
            <Button
              disabled={(page + 1) * 8 >= list.length}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页
            </Button>
          </div>
        </div>
      </Panel>
      {filter === "training" && (
        <p className="list-note">训练会话关联的采样批次在任务详情中查看。</p>
      )}
      {create && (
        <Modal
          title="创建任务"
          onClose={() => setCreate(false)}
          footer={
            <>
              <Button onClick={() => setCreate(false)}>取消</Button>
              <Button
                variant="primary"
                onClick={() => {
                  localStorage.removeItem("uenv-run-draft");
                  go(
                    purpose === "training"
                      ? "/runs/training/new"
                      : `/runs/new?purpose=${purpose}`,
                  );
                }}
              >
                下一步
              </Button>
            </>
          }
        >
          <p className="muted">选择任务类型，填写对应的配置。</p>
          <div className="task-type-options">
            {[
              {
                id: "evaluation",
                label: "评测",
                description: "执行样本，查看评分与交互轨迹。",
              },
              {
                id: "trajectory_collection",
                label: "轨迹采集",
                description: "批量采集模型与工具的交互记录。",
              },
              {
                id: "training",
                label: "训练",
                description: "使用 VeRL 同步或全异步配方训练模型。",
              },
            ].map((t) => (
              <label key={t.id} className={purpose === t.id ? "selected" : ""}>
                <input
                  type="radio"
                  name="task-type"
                  value={t.id}
                  checked={purpose === t.id}
                  onChange={() => setPurpose(t.id)}
                />
                <span>
                  <b>{t.label}</b>
                  <small>{t.description}</small>
                </span>
              </label>
            ))}
          </div>
        </Modal>
      )}
    </>
  );
}
interface Draft {
  name: string;
  dataset: string;
  config: Config;
  batch: number;
  output: string;
  step: number;
}
function defaultDraft(publications: ResourcePublication[]): Draft {
  const query = new URLSearchParams(location.hash.split("?")[1]);
  const selected = query.get("dataset") || "gsm8k";
  const purpose: Purpose =
    query.get("purpose") === "trajectory_collection"
      ? "trajectory_collection"
      : query.get("purpose") === "training"
        ? "training"
        : "evaluation";
  try {
    const d = JSON.parse(localStorage.getItem("uenv-run-draft") || "null");
    if (
      !configShapeErrors(d?.config).length &&
      d?.config?.purpose === purpose &&
      d?.dataset &&
      (!query.has("dataset") || d.dataset === selected)
    )
      return {
        ...d,
        ...applyRunConfig(d.config, purpose, publications),
        step: Math.min(4, Math.max(0, Number(d.step) || 0)),
      };
  } catch {}
  return {
    name: `${byDataset(selected, publications).name} · ${purposes[purpose]}`,
    dataset: selected,
    config: makeConfig(selected, purpose, publications),
    batch: 32,
    output: "./results/new-run",
    step: 0,
  };
}
export function RunWizard() {
  const { setRuns, operate, notify, publications } = useStore();
  const availableDatasets = datasetCatalog(publications);
  const agents = componentCatalog("agent", publications);
  const tools = componentCatalog("tool", publications);
  const [toolPackage, setToolPackage] = useState("");
  const [toolName, setToolName] = useState("");
  const [draft, setDraft] = useState(() => defaultDraft(publications)),
    [apiKey, setApiKey] = useState(""),
    [yaml, setYaml] = useState(false),
    [checked, setChecked] = useState(false),
    [submitting, setSubmitting] = useState(false);
  const [purpose] = useState(() => draft.config.purpose as Purpose);
  const { config: c, step } = draft;
  const d = byDataset(draft.dataset, publications);
  const set = (patch: Partial<Draft>) => setDraft((v) => ({ ...v, ...patch }));
  const patch = (fn: (v: Config) => void) => {
    const next = structuredClone(c);
    fn(next);
    const shape = configShapeErrors(next);
    if (shape.length) {
      notify(shape.join("；"));
      return;
    }
    set({ config: next });
  };
  useEffect(() => {
    localStorage.setItem("uenv-run-draft", JSON.stringify(draft));
  }, [draft]);
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [step]);
  const errors = [
    ...configErrors(c),
    ...(matchDataset(c, publications)?.id !== draft.dataset
      ? ["所选数据与配置版本不一致，请重新选择数据或导入配置"]
      : []),
    ...(c.purpose !== purpose ? ["任务类型与创建入口不一致"] : []),
    ...(c.model.credential_ref && !apiKey.trim()
      ? ["请填写 API Key，或选择无需认证"]
      : []),
  ];
  const split = d.splits.find(
    (s) => s.split === c.dataset.split && s.subset === (c.dataset.subset || ""),
  );
  const total = c.dataset.sample_ids
    ? c.dataset.sample_ids.length
    : (split?.count ?? 0);
  if (total <= 0)
    errors.push("当前划分没有样本数量，请填写样本 ID 或重新发布数据");
  const fields = [
    "选择数据",
    "智能体与工具",
    "模型与评分",
    "执行预算",
    "检查并提交",
  ];
  function submit() {
    setChecked(true);
    if (errors.length || !draft.name.trim() || !(draft.batch > 0)) return;
    setSubmitting(true);
    setApiKey("");
    const id = uid("demo-run");
    operate(
      "创建运行",
      ["检查前端配置", "准备样本（演示）", "接纳首批（演示）"],
      `${draft.name} · ${total} 条样本`,
      () => {
        setRuns((v) => [
          {
            id,
            name: draft.name,
            dataset: draft.dataset,
            purpose: c.purpose,
            state: "queued",
            total,
            done: 0,
            failed: 0,
            active: 0,
            queued: total,
            cancelled: 0,
            created: new Date().toLocaleString("zh-CN"),
            model: c.model.model_id,
            scoring: c.scoring.enabled,
            config: structuredClone(c),
          },
          ...v,
        ]);
        localStorage.removeItem("uenv-run-draft");
        go("/runs/" + id);
      },
    );
  }
  return (
    <>
      <button className="back" onClick={() => go("/runs")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title={`创建${purposes[purpose]}任务`}
        description="选择数据、智能体和模型，确认配置后提交。"
        actions={
          <>
            <Button
              onClick={() => {
                notify("草稿已保存在当前浏览器");
              }}
            >
              <FileText size={15} />
              保存草稿
            </Button>
            <Button onClick={() => setYaml(true)}>
              <Code2 size={15} />
              配置 YAML
            </Button>
          </>
        }
      />
      <Steps labels={fields} current={step} />
      <div className="wizard-layout">
        <Panel className="wizard-body">
          <div className="section-heading">
            <h2>{fields[step]}</h2>
            <p>
              {
                [
                  "选择已发布的数据版本，明确本次任务的范围。",
                  "参数随组件版本定义，工具由你明确授权。",
                  "填写模型服务地址、模型名称和认证信息。",
                  "设置单条 Episode 的资源和执行预算。",
                  "确认配置与数据范围，再创建演示运行。",
                ][step]
              }
            </p>
          </div>
          {step === 0 && (
            <>
              <Field label="运行名称">
                <input
                  value={draft.name}
                  onChange={(e) => set({ name: e.target.value })}
                  placeholder="为本次运行起个名字"
                />
              </Field>
              <Field label="数据集">
                <select
                  value={draft.dataset}
                  onChange={(e) => {
                    const id = e.target.value;
                    set({
                      dataset: id,
                      config: makeConfig(id, purpose, publications),
                      name: `${byDataset(id, publications).name} · ${purposes[purpose]}`,
                    });
                  }}
                >
                  {availableDatasets.map((x) => (
                    <option value={x.id} key={x.id}>
                      {x.name} — {x.category}
                    </option>
                  ))}
                </select>
              </Field>
              <div className="selected-resource">
                <span className={`dataset-symbol ${d.color}`}>{d.letters}</span>
                <div>
                  <b>{d.name}</b>
                  <p>{d.description}</p>
                  <span className="mono">
                    固定版本 · {d.revision.slice(0, 22)}…
                  </span>
                </div>
                <Badge value="ready" label="示例发布版本" />
              </div>
              <div className="form-grid">
                <Field label="数据划分 / 子集">
                  <select
                    value={`${c.dataset.split}|${c.dataset.subset || ""}`}
                    onChange={(e) => {
                      const [split, subset] = e.target.value.split("|");
                      patch((v) => {
                        v.dataset.split = split;
                        v.dataset.subset = subset;
                        delete v.dataset.sample_ids;
                      });
                    }}
                  >
                    {d.splits.map((s) => (
                      <option
                        key={`${s.split}|${s.subset}`}
                        value={`${s.split}|${s.subset}`}
                      >
                        {s.split}
                        {s.subset ? ` / ${s.subset}` : ""} · {number(s.count)}{" "}
                        条
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="样本范围">
                  <select
                    value={c.dataset.sample_ids ? "selected" : "all"}
                    onChange={(e) =>
                      patch((v) => {
                        if (e.target.value === "all")
                          delete v.dataset.sample_ids;
                        else v.dataset.sample_ids = ["demo-sample-001"];
                      })
                    }
                  >
                    <option value="all">完整划分</option>
                    <option value="selected">指定样本 ID</option>
                  </select>
                </Field>
              </div>
              {c.dataset.sample_ids && (
                <Field
                  label="样本 ID（每行一个）"
                  hint="预览使用演示 ID；真实接入后从已发布样本列表中选择。"
                >
                  <textarea
                    value={c.dataset.sample_ids.join("\n")}
                    onChange={(e) =>
                      patch(
                        (v) =>
                          (v.dataset.sample_ids = e.target.value
                            .split("\n")
                            .filter(Boolean)),
                      )
                    }
                  />
                </Field>
              )}
              <Notice>
                本次选择 {number(total)}{" "}
                条样本。分批大小只影响提交节奏，不改变选择总量。
              </Notice>
            </>
          )}
          {step === 1 && (
            <>
              <Field label="智能体">
                <select
                  value={resourceKey({
                    kind: "agent",
                    ...c.agent.implementation,
                  })}
                  onChange={(e) => {
                    const selected = agents.find(
                      (a) => resourceKey(a) === e.target.value,
                    );
                    if (!selected) return;
                    patch((v) => {
                      v.agent = {
                        implementation: {
                          id: selected.id,
                          version: selected.version,
                        },
                        config:
                          selected.id === "agents/plain"
                            ? { history_policy: "full", system_prompt: "" }
                            : {},
                      };
                      v.tools = [];
                    });
                  }}
                >
                  {agents.map((a) => (
                    <option key={resourceKey(a)} value={resourceKey(a)}>
                      {a.id} · {a.version}
                    </option>
                  ))}
                </select>
              </Field>
              <ConfigEditor
                value={c.agent.config}
                path="agent.config"
                onChange={(v) => patch((n) => (n.agent.config = v))}
              />
              {c.agent.implementation.id.includes("openhands") && (
                <Notice tone="orange">
                  OpenHands
                  的配置与原生工具应由所选发布版本解析。演示中可编辑绑定，完整兼容性检查留给组件校验。
                </Notice>
              )}
              <div className="subheading">
                <h3>
                  已授权工具 <span>{c.tools.length}</span>
                </h3>
              </div>
              <div className="form-grid">
                <Field label="工具包">
                  <select
                    value={toolPackage}
                    onChange={(e) => setToolPackage(e.target.value)}
                  >
                    <option value="">选择已发布的工具包</option>
                    {tools.map((t) => (
                      <option key={resourceKey(t)} value={resourceKey(t)}>
                        {t.id} · {t.version}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field
                  label="包内工具名称"
                  hint="填写源码中导出的工具名，例如 add。离线预览不执行 Python 来发现工具。"
                >
                  <input
                    value={toolName}
                    onChange={(e) => setToolName(e.target.value)}
                  />
                </Field>
              </div>
              <Button
                disabled={
                  !toolPackage || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(toolName)
                }
                onClick={() => {
                  const selected = tools.find(
                    (t) => resourceKey(t) === toolPackage,
                  );
                  if (!selected) return;
                  if (c.tools.some((t: Config) => t.name === toolName)) {
                    notify("工具名称已存在");
                    return;
                  }
                  patch((v) =>
                    v.tools.push({
                      name: toolName,
                      implementation: {
                        id: `${selected.id}/tools/${toolName}`,
                        version: selected.version,
                      },
                      config: {},
                    }),
                  );
                  setToolName("");
                }}
              >
                <Plus size={14} />
                添加工具
              </Button>
              {c.tools.length ? (
                <ConfigEditor
                  value={c.tools}
                  path="tools"
                  onChange={(v) => patch((n) => (n.tools = v))}
                />
              ) : (
                <Empty
                  title="未授权工具"
                  detail="智能体只能进行模型生成。需要工具时，在上方添加显式绑定。"
                />
              )}
            </>
          )}
          {step === 2 && (
            <>
              <div className="form-grid">
                <Field
                  label="模型 URL"
                  hint="OpenAI 兼容服务的基础地址，例如 https://example.com/v1。"
                >
                  <input
                    aria-label="模型 URL"
                    value={c.model.endpoint}
                    onChange={(e) =>
                      patch((n) => (n.model.endpoint = e.target.value))
                    }
                  />
                </Field>
                <Field label="模型名称">
                  <input
                    aria-label="模型名称"
                    value={c.model.model_id}
                    onChange={(e) =>
                      patch((n) => (n.model.model_id = e.target.value))
                    }
                  />
                </Field>
                <Field label="认证方式">
                  <select
                    aria-label="认证方式"
                    value={c.model.credential_ref ? "key" : "none"}
                    onChange={(e) => {
                      setApiKey("");
                      patch(
                        (n) =>
                          (n.model.credential_ref =
                            e.target.value === "key" ? "web-task-model" : ""),
                      );
                    }}
                  >
                    <option value="none">无需认证</option>
                    <option value="key">API Key</option>
                  </select>
                </Field>
                {c.model.credential_ref && (
                  <Field
                    label="API Key"
                    hint="仅用于本次表单；刷新后需重新填写，不写入草稿或导出文件。"
                  >
                    <input
                      aria-label="API Key"
                      type="password"
                      autoComplete="off"
                      value={apiKey}
                      onChange={(e) => setApiKey(e.target.value)}
                      placeholder="输入 API Key"
                    />
                  </Field>
                )}
              </div>
              <Notice>
                当前为离线预览，模型地址和密钥不会发送；请使用示例密钥体验。
              </Notice>
              <ConfigEditor
                value={c.model.generation}
                path="model.generation"
                onChange={(v) => patch((n) => (n.model.generation = v))}
              />
              <Toggle
                label="启用评分"
                hint={
                  c.purpose === "trajectory_collection"
                    ? "关闭时记录轨迹，结果显示“未评分”。"
                    : "评测任务必须启用评分。"
                }
                checked={c.scoring.enabled}
                disabled={c.purpose !== "trajectory_collection"}
                onChange={(v) => patch((n) => (n.scoring.enabled = v))}
              />
            </>
          )}
          {step === 3 && (
            <>
              <Field label="执行后端">
                <select
                  value={c.backend.implementation.id}
                  onChange={(e) =>
                    patch((v) => (v.backend.implementation.id = e.target.value))
                  }
                >
                  <option value="backends/process">Process</option>
                  <option value="backends/docker">Docker</option>
                  <option value="backends/podman">Podman</option>
                </select>
              </Field>
              <ConfigEditor
                value={c.backend.resources}
                path="backend.resources"
                onChange={(v) => patch((n) => (n.backend.resources = v))}
              />
              <ConfigEditor
                value={c.limits}
                path="limits"
                onChange={(v) => patch((n) => (n.limits = v))}
              />
              <details className="advanced">
                <summary>重试、保留期与镜像覆盖</summary>
                <ConfigEditor
                  value={c.retry}
                  path="retry"
                  onChange={(v) => patch((n) => (n.retry = v))}
                />
                <Field label="轨迹保留（天）">
                  <input
                    type="number"
                    min="1"
                    value={c.trajectory_retention_days}
                    onChange={(e) =>
                      patch(
                        (v) =>
                          (v.trajectory_retention_days = Number(
                            e.target.value,
                          )),
                      )
                    }
                  />
                </Field>
                <Toggle
                  label="显式固定镜像"
                  hint="必须使用符合所选数据绑定规则的固定镜像；Worker 准备能力仍需校验。"
                  checked={!!c.runtime}
                  onChange={(v) =>
                    patch((n) => {
                      if (v) n.runtime = { image: "" };
                      else delete n.runtime;
                    })
                  }
                />
                {c.runtime && (
                  <ConfigEditor
                    value={c.runtime}
                    path="runtime"
                    onChange={(v) => patch((n) => (n.runtime = v))}
                  />
                )}
              </details>
            </>
          )}
          {step === 4 && (
            <>
              <Validation errors={errors} />
              <div className="review-grid">
                {[
                  ["运行名称", draft.name],
                  ["用途", purposes[c.purpose as Purpose]],
                  ["数据", `${d.name} / ${c.dataset.split}`],
                  ["样本量", `${number(total)} 条`],
                  ["智能体", c.agent.implementation.id],
                  ["模型", c.model.model_id],
                  ["模型 URL", c.model.endpoint],
                  [
                    "认证",
                    c.model.credential_ref
                      ? apiKey
                        ? "API Key（已填写）"
                        : "API Key（待填写）"
                      : "无需认证",
                  ],
                  ["工具", `${c.tools.length} 项显式绑定`],
                  ["后端", c.backend.implementation.id],
                ].map(([k, v]) => (
                  <div key={k}>
                    <small>{k}</small>
                    <b>{v}</b>
                  </div>
                ))}
              </div>
              <div className="form-grid">
                <Field label="每批提交数量">
                  <input
                    type="number"
                    min="1"
                    value={draft.batch}
                    onChange={(e) => set({ batch: Number(e.target.value) })}
                  />
                </Field>
                <Field label="结果输出位置">
                  <input
                    value={draft.output}
                    onChange={(e) => set({ output: e.target.value })}
                  />
                </Field>
              </div>
              <Notice>
                本次创建的是演示运行。不会向 Server
                提交任务，不会调用模型或创建容器。
              </Notice>
            </>
          )}
          {checked && step !== 4 && errors.length > 0 && (
            <Validation errors={errors} />
          )}
          <div className="wizard-footer">
            <Button
              disabled={step === 0}
              onClick={() => set({ step: step - 1 })}
            >
              <ArrowLeft size={15} />
              上一步
            </Button>
            <span>草稿自动保存</span>
            {step < 4 ? (
              <Button variant="primary" onClick={() => set({ step: step + 1 })}>
                下一步
                <ArrowRight size={15} />
              </Button>
            ) : (
              <Button variant="primary" disabled={submitting} onClick={submit}>
                <Play size={15} />
                {submitting ? "正在创建…" : "创建演示运行"}
              </Button>
            )}
          </div>
        </Panel>
        <aside className="wizard-summary">
          <h3>本次运行</h3>
          <div className={`dataset-symbol large ${d.color}`}>{d.letters}</div>
          <h2>{d.name}</h2>
          <p>{d.description}</p>
          <dl>
            <dt>用途</dt>
            <dd>{purposes[c.purpose as Purpose]}</dd>
            <dt>数据划分</dt>
            <dd>
              {c.dataset.split} {c.dataset.subset}
            </dd>
            <dt>样本数量</dt>
            <dd>{number(total)}</dd>
            <dt>智能体</dt>
            <dd>{c.agent.implementation.id.split("/").pop()}</dd>
            <dt>执行后端</dt>
            <dd>{c.backend.implementation.id.split("/").pop()}</dd>
            <dt>评分</dt>
            <dd>{c.scoring.enabled ? "启用" : "关闭"}</dd>
          </dl>
          <div className="summary-foot">
            <CheckCircle2 size={17} />
            <span>
              公开配置来自仓库示例
              <br />
              保留真实字段与单位
            </span>
          </div>
          <button className="text-button" onClick={() => go("/help")}>
            查看任务指南
            <ExternalLink size={13} />
          </button>
        </aside>
      </div>
      {yaml && (
        <Modal wide title="运行配置" onClose={() => setYaml(false)}>
          <Notice>
            这是公共任务配置。由 Bridge 解析版本并展开为 RunSpec；不是已解析的
            RunSpec。
          </Notice>
          <YamlView
            value={c}
            name="run.yaml"
            editable
            onApply={(v) => {
              try {
                const next = applyRunConfig(v, purpose, publications);
                set(next);
                setChecked(false);
                notify("已应用到表单，数据范围已同步");
              } catch (error) {
                notify((error as Error).message);
              }
            }}
          />
        </Modal>
      )}
    </>
  );
}
export function RunDetail({ id }: { id: string }) {
  const { publications } = useStore();
  const lookupDataset = (id: string) => byDataset(id, publications);
  const { runs, training, setRuns, operate } = useStore();
  const r = runs.find((v) => v.id === id);
  const parents = training.filter((t) => t.runIds.includes(id));
  const [tab, setTab] = useState(
      new URLSearchParams(location.hash.split("?")[1]).get("tab") ===
        "resources"
        ? "resources"
        : "episodes",
    ),
    [filter, setFilter] = useState("all"),
    [page, setPage] = useState(0),
    [cancel, setCancel] = useState(false),
    [exporting, setExporting] = useState(false),
    [attachments, setAttachments] = useState(true);
  if (!r)
    return (
      <Empty
        title="运行不存在"
        action={<Button onClick={() => go("/runs")}>返回运行</Button>}
      />
    );
  const ended = r.done + r.failed + r.cancelled;
  const eps = Array.from({ length: r.total }, (_, i) => ({
    n: i + 1,
    state:
      i < r.done
        ? "completed"
        : i < r.done + r.failed
          ? "failed"
          : r.cancelled
            ? "cancelled"
            : "pending",
    reward: i % 7 === 0 ? 0 : 1,
  })).filter((e) => filter === "all" || e.state === filter);
  return (
    <>
      <button className="back" onClick={() => go("/runs")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title={r.name}
        description={`${lookupDataset(r.dataset).name} · ${r.model} · ${r.created}`}
        actions={
          <>
            <Button onClick={() => setExporting(true)}>
              <Download size={15} />
              导出结果
            </Button>
            {["queued", "dispatched", "cancel_requested"].includes(r.state) ? (
              <Button
                disabled={r.state === "cancel_requested"}
                onClick={() => setCancel(true)}
              >
                <Square size={14} />
                取消运行
              </Button>
            ) : (
              <Button
                onClick={() => {
                  localStorage.setItem(
                    "uenv-run-draft",
                    JSON.stringify({
                      name: r.name + " · 再次运行",
                      dataset: r.dataset,
                      config: r.config,
                      batch: 32,
                      output: "./results/new-run",
                      step: 0,
                    }),
                  );
                  go(`/runs/new?purpose=${r.purpose}`);
                }}
              >
                <Copy size={15} />
                再次运行
              </Button>
            )}
          </>
        }
      />
      {parents.length > 0 && (
        <div className="parent-tasks">
          <span>所属训练：</span>
          {parents.map((t) => (
            <a
              className="text-link"
              key={t.id}
              href={`#/runs/training/${t.id}`}
            >
              {t.name}
            </a>
          ))}
        </div>
      )}
      <div className="run-status-strip">
        <Badge value={r.state} />
        <div>
          <Progress value={ended} total={r.total} />
        </div>
        <span>
          已结束 {number(ended)} / {number(r.total)} 条
        </span>
        <span className="muted">演示快照</span>
      </div>
      <div className="metrics four">
        <Metric
          label="已完成"
          value={number(r.done)}
          sub="执行正常结束"
          color="teal"
        />
        <Metric
          label="执行中 / 排队"
          value={
            <>
              {r.active}
              <em> / {r.queued}</em>
            </>
          }
          sub="调度统计计数"
        />
        <Metric
          label="执行失败"
          value={r.failed}
          sub="与评分零分分别统计"
          color="orange"
        />
        <Metric
          label={r.scoring ? "平均 Reward" : "评分"}
          value={
            r.scoring
              ? r.done
                ? (1 - Math.ceil(r.done / 7) / r.done).toFixed(3)
                : "—"
              : "未评分"
          }
          sub={r.scoring ? "演示值 · 已完成样本" : "轨迹采集已关闭评分"}
          color="violet"
        />
      </div>
      <Tabs
        items={[
          { id: "episodes", label: "样本与结果", count: r.total },
          { id: "score", label: "评分报告" },
          { id: "resources", label: "执行资源" },
          { id: "config", label: "有效配置" },
          { id: "files", label: "文件与导出" },
        ]}
        value={tab}
        onChange={setTab}
      />
      {tab === "resources" && (
        <Panel
          title="执行资源"
          extra={
            <a
              className="text-link"
              href={`#/cluster?backend=${encodeURIComponent(
                String(r.config.backend?.implementation?.id || "")
                  .split("/")
                  .pop() || "all",
              )}&run=${encodeURIComponent(r.id)}`}
            >
              查看支持此后端的 Worker
              <ArrowRight size={14} />
            </a>
          }
        >
          <div className="padded">
            <div className="review-grid">
              {[
                ["执行后端", r.config.backend?.implementation?.id ?? "未配置"],
                [
                  "后端版本",
                  r.config.backend?.implementation?.version ?? "未配置",
                ],
                [
                  "CPU 核数",
                  r.config.backend?.resources?.cpu_cores ?? "未配置",
                ],
                [
                  "内存",
                  r.config.backend?.resources?.memory_bytes != null
                    ? `${Number(r.config.backend.resources.memory_bytes) / 1073741824} GiB`
                    : "未配置",
                ],
                [
                  "磁盘",
                  r.config.backend?.resources?.disk_bytes != null
                    ? `${Number(r.config.backend.resources.disk_bytes) / 1073741824} GiB`
                    : "未配置",
                ],
                [
                  "进程数量上限",
                  r.config.backend?.resources?.process_limit ?? "未配置",
                ],
              ].map(([label, value]) => (
                <div key={String(label)}>
                  <small>{label}</small>
                  <b>{String(value)}</b>
                </div>
              ))}
            </div>
            <Notice>
              以上为每条 Episode
              的资源配置。当前预览尚未接入实际执行节点与分配记录；集群入口仅按后端能力筛选，不表示任务已分配到这些
              Worker。
            </Notice>
          </div>
        </Panel>
      )}
      {tab === "episodes" && (
        <Panel>
          <div className="table-toolbar">
            <div className="segmented">
              {[
                ["all", "全部"],
                ["completed", "已完成"],
                ["failed", "执行失败"],
                ["pending", "等待结果"],
              ].map(([v, l]) => (
                <button
                  className={filter === v ? "active" : ""}
                  key={v}
                  onClick={() => {
                    setFilter(v);
                    setPage(0);
                  }}
                >
                  {l}
                </button>
              ))}
            </div>
            <span className="muted small">无结果的样本不推断为执行中</span>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>样本 / Episode</th>
                  <th>执行状态</th>
                  <th>评分</th>
                  <th>轨迹</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {eps.slice(page * 8, page * 8 + 8).map((e) => (
                  <tr key={e.n}>
                    <td>
                      <b>样本 {String(e.n).padStart(4, "0")}</b>
                      <span className="cell-sub mono">
                        demo-ep-{e.n} · attempt 1
                      </span>
                    </td>
                    <td>
                      <Badge
                        value={e.state}
                        label={e.state === "pending" ? "等待结果" : undefined}
                      />
                    </td>
                    <td>
                      {e.state === "completed" ? (
                        r.scoring ? (
                          <span
                            className={e.reward ? "score good" : "score zero"}
                          >
                            {e.reward.toFixed(1)}{" "}
                            <small>{e.reward ? "通过" : "未通过"}</small>
                          </span>
                        ) : (
                          <span className="muted">未评分</span>
                        )
                      ) : (
                        "—"
                      )}
                    </td>
                    <td>
                      {e.state === "completed" ? (
                        <span className="complete-trace">
                          <Check size={13} />
                          完整轨迹
                        </span>
                      ) : e.state === "failed" ? (
                        <Badge value="orange" label="部分轨迹" />
                      ) : (
                        "—"
                      )}
                    </td>
                    <td>
                      {["completed", "failed"].includes(e.state) && (
                        <a
                          className="text-link"
                          href={`#/runs/${r.id}/episodes/${e.n}`}
                        >
                          查看轨迹
                          <ArrowUpRightIcon />
                        </a>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!eps.length && <Empty />}
          </div>
          <div className="table-footer">
            <span>共 {number(eps.length)} 条样本</span>
            <div>
              <Button disabled={!page} onClick={() => setPage((v) => v - 1)}>
                上一页
              </Button>
              <span className="page-number">{page + 1}</span>
              <Button
                disabled={(page + 1) * 8 >= eps.length}
                onClick={() => setPage((v) => v + 1)}
              >
                下一页
              </Button>
            </div>
          </div>
        </Panel>
      )}
      {tab === "score" &&
        (r.scoring ? (
          <div className="two-columns">
            <Panel title="Reward 分布">
              <div className="padded">
                <Trend values={[12, 23, 20, 34, 26, 40, 39, 50, 64, 60]} />
                <p className="muted small">
                  演示汇总，仅覆盖已完成且评分成功的 {r.done} 条样本。
                </p>
              </div>
            </Panel>
            <Panel title="结果解释">
              <div className="padded explanatory">
                <h3>执行与评分是两个维度</h3>
                <p>
                  Reward 为 0 是有效评分。执行失败和评分异常不自动转换为 0。
                </p>
                <p>
                  尚未结束的样本不进入当前平均值；最终统计需要等待全部批次提交并结束。
                </p>
              </div>
            </Panel>
          </div>
        ) : (
          <Empty
            title="本次采集未启用评分"
            detail="仍可查看完整的模型生成、工具交互与最终回答。"
          />
        ))}
      {tab === "config" && <YamlView value={r.config} name="run.yaml" />}
      {tab === "files" && (
        <Panel title="结果与轨迹">
          <div className="file-list">
            {[
              "results.jsonl",
              "index.json",
              "episode-000000 / result.json",
              "episode-000000 / manifest.json",
              "episode-000000 / events.jsonl",
            ].map((f) => (
              <div key={f}>
                <FileText size={18} />
                <span>{f}</span>
                <small>演示产物</small>
              </div>
            ))}
          </div>
          <div className="padded">
            <Button onClick={() => setExporting(true)}>
              <Download size={15} />
              导出当前结果快照
            </Button>
          </div>
        </Panel>
      )}
      {cancel && (
        <Modal
          title="取消运行"
          onClose={() => setCancel(false)}
          footer={
            <>
              <Button onClick={() => setCancel(false)}>继续运行</Button>
              <Button
                variant="danger"
                onClick={() => {
                  setCancel(false);
                  setRuns((v) =>
                    v.map((x) =>
                      x.id === id ? { ...x, state: "cancel_requested" } : x,
                    ),
                  );
                  operate(
                    "取消运行",
                    ["停止后续提交", "发送取消请求", "确认取消终态"],
                    r.name,
                    () =>
                      setRuns((v) =>
                        v.map((x) =>
                          x.id === id
                            ? {
                                ...x,
                                state: "cancelled",
                                active: 0,
                                queued: 0,
                                cancelled: x.total - x.done - x.failed,
                              }
                            : x,
                        ),
                      ),
                  );
                }}
              >
                确认取消
              </Button>
            </>
          }
        >
          <p>
            停止后续批次，并取消本次运行尚未结束的 {r.total - ended}{" "}
            条任务。已完成的结果仍会保留。
          </p>
          <Notice>演示会先显示“取消中”，再更新为取消终态。</Notice>
        </Modal>
      )}
      {exporting && (
        <Modal
          title="导出结果"
          onClose={() => setExporting(false)}
          footer={
            <>
              <Button onClick={() => setExporting(false)}>返回</Button>
              <Button
                variant="primary"
                onClick={() => {
                  setExporting(false);
                  operate(
                    "导出演示快照",
                    ["汇总当前结果", "整理轨迹清单", "生成下载文件"],
                    r.name,
                    () =>
                      download(
                        `${id}-preview.json`,
                        JSON.stringify(
                          {
                            demo: true,
                            scope: "current-snapshot",
                            includeAttachments: attachments,
                            run: r,
                            notice: "演示快照；不包含真实轨迹附件",
                          },
                          null,
                          2,
                        ),
                      ),
                  );
                }}
              >
                <Download size={15} />
                导出演示快照
              </Button>
            </>
          }
        >
          <Notice>
            当前已结束 {ended} / {r.total}
            。下载文件明确标识演示数据；真实目录归档需接入 Bridge。
          </Notice>
          <Toggle
            label="包含引用附件"
            hint="原始导出结构保留 result、manifest、events 和附件索引。"
            checked={attachments}
            onChange={setAttachments}
          />
          <Field label="导出范围">
            <select>
              <option>当前已保存的结果快照</option>
            </select>
          </Field>
        </Modal>
      )}
    </>
  );
}
function ArrowUpRightIcon() {
  return <ExternalLink size={13} />;
}
export function Episode({ runId, n }: { runId: string; n: number }) {
  const { publications } = useStore();
  const lookupDataset = (id: string) => byDataset(id, publications);
  const { runs } = useStore();
  const r = runs.find((x) => x.id === runId);
  const [selected, setSelected] = useState(2),
    [raw, setRaw] = useState(false);
  if (!r) return <Empty title="运行不存在" />;
  if (n < 1 || n > r.done + r.failed)
    return (
      <Empty
        title="尚无最终结果"
        detail="请从已完成或失败的样本进入轨迹详情。"
        action={<Button onClick={() => go(`/runs/${runId}`)}>返回运行</Button>}
      />
    );
  const swe = r.dataset.startsWith("swe");
  const failed = n > r.done;
  let events = [
    {
      kind: "state",
      title: "准备执行环境",
      time: "00:00.000",
      body: swe
        ? "准备固定镜像，挂载隔离工作区。"
        : "初始化数据集环境，读取公开任务输入。",
    },
    {
      kind: "observation",
      title: "接收任务",
      time: "00:00.124",
      body: swe
        ? "修复仓库中路径解析函数对空路径的处理，并增加回归测试。"
        : "小明原来有 12 支铅笔，送给同学 5 支，又买了 8 支。他现在有多少支铅笔？",
    },
    {
      kind: "generation",
      title: "模型生成",
      time: "00:00.806",
      body: swe
        ? "先检查相关函数和现有测试，定位边界输入的处理方式。"
        : "先计算送出后剩余的数量，再加上新买的数量。调用 subtract(12, 5)，再调用 add(7, 8)。",
    },
    {
      kind: "tool_call",
      title: swe ? "调用工具 · terminal" : "调用工具 · subtract",
      time: "00:01.012",
      body: swe ? '{"command": "cat src/path_utils.py"}' : '{"a": 12, "b": 5}',
    },
    {
      kind: "tool_result",
      title: "工具返回",
      time: "00:01.154",
      body: swe
        ? 'def normalize_path(path):\n    return path.strip().rstrip("/")'
        : "7",
    },
    {
      kind: "generation",
      title: "最终回答",
      time: "00:02.483",
      body: swe
        ? '已增加空路径检查，并为该输入添加回归用例。\n\n```diff\n+ if not path:\n+     return "."\n```'
        : "送出后剩下 12 − 5 = 7 支；新买 8 支后，总共 7 + 8 = 15 支。\n\n#### 15",
    },
    ...(r.scoring
      ? [
          {
            kind: "score",
            title: "数据集评分",
            time: "00:02.614",
            body: JSON.stringify(
              { status: "ok", reward: n % 7 === 1 ? 0 : 1 },
              null,
              2,
            ),
          },
        ]
      : []),
    {
      kind: "terminal",
      title: "轨迹封存",
      time: "00:02.720",
      body: "execution_status: completed\ntrajectory_status: final_complete",
    },
  ];
  if (!r.config.tools?.length)
    events = events.filter(
      (e) => !["tool_call", "tool_result"].includes(e.kind),
    );
  if (failed)
    events = [
      ...events.slice(0, 3),
      {
        kind: "error",
        title: "执行错误",
        time: "00:02.100",
        body: "演示错误：执行预算耗尽；部分轨迹已保存。",
      },
      {
        kind: "terminal",
        title: "部分轨迹封存",
        time: "00:02.720",
        body: "execution_status: failed\ntrajectory_status: final_partial",
      },
    ];
  const ev = events[Math.min(selected, events.length - 1)];
  return (
    <>
      <button className="back" onClick={() => go(`/runs/${runId}`)}>
        <ArrowLeft size={15} />
        返回运行详情
      </button>
      <PageHead
        title={`样本 ${String(n).padStart(4, "0")} · 交互轨迹`}
        description={`${lookupDataset(r.dataset).name} · demo-ep-${n} · attempt 1`}
        actions={
          <>
            <Button
              disabled={n <= 1}
              onClick={() => go(`/runs/${runId}/episodes/${n - 1}`)}
            >
              上一条
            </Button>
            <Button
              disabled={n >= r.done}
              onClick={() => go(`/runs/${runId}/episodes/${n + 1}`)}
            >
              下一条
            </Button>
            <Button
              onClick={() =>
                download(
                  `demo-trace-${n}.json`,
                  JSON.stringify({ demo: true, events }, null, 2),
                )
              }
            >
              <Download size={15} />
              下载演示轨迹
            </Button>
          </>
        }
      />
      <div className="trace-banner">
        <Badge value={failed ? "failed" : "completed"} />
        <Badge
          value={failed ? "orange" : "green"}
          label={failed ? "最终部分轨迹" : "最终完整轨迹"}
        />
        <span>{events.length} 个事件</span>
        <span>2.72s</span>
        <span>模型来源 real · 演示记录</span>
      </div>
      <div className="trace-layout">
        <Panel
          className="timeline"
          title="事件时间线"
          extra={<span className="small muted">按 sequence 排序</span>}
        >
          {events.map((e, i) => (
            <button
              key={i}
              className={`event ${selected === i ? "active" : ""}`}
              onClick={() => setSelected(i)}
            >
              <span className={`event-dot ${e.kind}`}>
                <span>{i + 1}</span>
              </span>
              <div>
                <strong>{e.title}</strong>
                <small>
                  {e.kind} <span>·</span> {e.time}
                </small>
              </div>
              <ChevronRight size={15} />
            </button>
          ))}
        </Panel>
        <Panel
          className="event-detail"
          title={ev.title}
          extra={
            <Button onClick={() => setRaw((v) => !v)}>
              <Code2 size={14} />
              {raw ? "内容视图" : "原始记录"}
            </Button>
          }
        >
          <div className="event-meta">
            <span>
              sequence <b>{selected}</b>
            </span>
            <span>
              kind <b>{ev.kind}</b>
            </span>
            <span>
              elapsed <b>{ev.time}</b>
            </span>
          </div>
          <div className="event-content">
            {raw ? (
              <pre>
                {JSON.stringify(
                  {
                    demo: true,
                    sequence: selected,
                    kind: ev.kind,
                    payload: { preview: ev.body },
                  },
                  null,
                  2,
                )}
              </pre>
            ) : (
              <pre>{ev.body}</pre>
            )}
          </div>
          {ev.kind === "generation" && (
            <div className="generation-stats">
              <div>
                <small>输入 token</small>
                <strong>128</strong>
              </div>
              <div>
                <small>输出 token</small>
                <strong>86</strong>
              </div>
              <div>
                <small>结束原因</small>
                <strong>stop</strong>
              </div>
              <div>
                <small>参数版本</small>
                <strong>未记录</strong>
              </div>
            </div>
          )}
          <div className="padded">
            <Notice>
              此处展示合成的交互示例；回放只读取事件，不会重新执行工具。
            </Notice>
          </div>
        </Panel>
      </div>
    </>
  );
}
