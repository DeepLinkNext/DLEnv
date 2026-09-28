import {
  Activity,
  ArrowLeft,
  ArrowRight,
  Cpu,
  Download,
  FolderOpen,
  Layers,
  Play,
  Plus,
  Square,
} from "lucide-react";
import { useEffect, useState } from "react";
import { stringify } from "yaml";
import {
  Config,
  datasets,
  download,
  go,
  makeConfig,
  sources,
  uid,
} from "./domain";
import { RunTable } from "./Runs";
import {
  configErrors,
  configShapeErrors,
  datasetCatalog,
  matchDataset,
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
  Steps,
  Tabs,
  Trend,
  Validation,
  YamlView,
} from "./ui";
import { Workflow, WorkflowSpec } from "./Workflows";
export function TrainingNew() {
  const { setTraining, operate, publications, notify } = useStore();
  const availableDatasets = datasetCatalog(publications);
  const [mode, setMode] = useState<"sync" | "async">("sync"),
    [config, setConfig] = useState<Config>(() =>
      structuredClone(sources.verl.sync),
    ),
    [dataset, setDataset] = useState("gsm8k"),
    [name, setName] = useState("GSM8K · GRPO 训练"),
    [step, setStep] = useState(0),
    [busy, setBusy] = useState(false),
    [tab, setTab] = useState("guided"),
    [run, setRun] = useState<Config>(() => makeConfig("gsm8k", "training"));
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [step]);
  const errors = configErrors(run);
  if (run.purpose !== "training") errors.push("训练任务的用途必须为 training");
  if (
    !config.actor_rollout_ref.model.path ||
    config.actor_rollout_ref.model.path === "???"
  )
    errors.push("请填写训练模型路径");
  if (
    !(
      config.trainer.nnodes > 0 &&
      config.trainer.n_gpus_per_node > 0 &&
      config.data.train_batch_size > 0
    )
  )
    errors.push("训练节点、GPU 和批大小必须大于 0");
  if (
    mode === "async" &&
    !(config.rollout.nnodes > 0 && config.rollout.n_gpus_per_node > 0)
  )
    errors.push("全异步采样节点和 GPU 必须大于 0");
  const update = (path: string[], v: any) => {
    const c = structuredClone(config);
    let target = c;
    path.slice(0, -1).forEach((k) => (target = target[k]));
    target[path[path.length - 1]] = v;
    setConfig(c);
  };
  return (
    <>
      <button className="back" onClick={() => go("/runs?type=training")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title="创建训练"
        description="使用完整的 VeRL 配方，明确训练与采样的资源分配。"
        actions={
          <Button
            onClick={() => {
              download(
                `verl_${mode === "async" ? "async" : "sync"}.yaml`,
                stringify(config),
              );
              download("training-run.yaml", stringify(run));
            }}
          >
            <Download size={15} />
            导出两份配置
          </Button>
        }
      />
      <Steps
        labels={["数据与任务", "VeRL 与资源", "检查并启动"]}
        current={step}
      />
      <div className="wizard-layout">
        <Panel className="wizard-body">
          <div className="section-heading">
            <h2>{["训练输入", "训练配置", "启动确认"][step]}</h2>
          </div>
          {step === 0 && (
            <>
              <Field label="训练名称">
                <input value={name} onChange={(e) => setName(e.target.value)} />
              </Field>
              <Field label="数据集">
                <select
                  value={dataset}
                  onChange={(e) => {
                    setDataset(e.target.value);
                    setRun(
                      makeConfig(e.target.value, "training", publications),
                    );
                  }}
                >
                  {availableDatasets
                    .filter(
                      (d) =>
                        d.splits.some((s) => s.split === "train") &&
                        d.category !== "软件工程",
                    )
                    .map((d) => (
                      <option value={d.id} key={d.id}>
                        {d.name} / train
                      </option>
                    ))}
                </select>
              </Field>
              <Notice>
                当前集成限定单轮文本、PlainAgent、无工具，并要求真实 token /
                logprob 记录。准备训练输入不调用模型。
              </Notice>
              <div className="review-grid">
                {[
                  ["智能体", "PlainAgent"],
                  ["工具", "无工具"],
                  ["生成次数", "1"],
                  ["评分与 token", "必须启用"],
                ].map(([k, v]) => (
                  <div key={k}>
                    <small>{k}</small>
                    <b>{v}</b>
                  </div>
                ))}
              </div>
              <details className="advanced">
                <summary>查看与编辑完整 UEnv 任务配置</summary>
                <ConfigEditor
                  value={run}
                  onChange={(value) => {
                    const errors = configShapeErrors(value);
                    if (value.purpose !== "training")
                      errors.push("训练任务的用途不能修改");
                    if (errors.length) notify(errors.join("；"));
                    else {
                      const selected = matchDataset(value, publications);
                      if (!selected) {
                        notify("未找到对应的数据版本或划分");
                        return;
                      }
                      setRun(value);
                      setDataset(selected.id);
                    }
                  }}
                />
              </details>
            </>
          )}
          {step === 1 && (
            <>
              <div className="choice-grid two">
                {(["sync", "async"] as const).map((m) => (
                  <button
                    className={`choice ${mode === m ? "selected" : ""}`}
                    key={m}
                    onClick={() => {
                      setMode(m);
                      const next = structuredClone(sources.verl[m]);
                      next.actor_rollout_ref.model.path =
                        config.actor_rollout_ref.model.path;
                      setConfig(next);
                    }}
                  >
                    <strong>{m === "sync" ? "同步训练" : "全异步训练"}</strong>
                    <small>
                      {m === "sync"
                        ? "采样与优化按训练批次推进"
                        : "采样与训练独立分配 GPU"}
                    </small>
                    <span className="radio-mark" />
                  </button>
                ))}
              </div>
              <Tabs
                value={tab}
                onChange={setTab}
                items={[
                  { id: "guided", label: "常用参数" },
                  { id: "all", label: "完整配方表单" },
                  { id: "yaml", label: "YAML" },
                ]}
              />
              {tab === "guided" && (
                <>
                  <Field
                    label="模型路径"
                    hint="每个训练 / 采样节点都需要可以访问。"
                  >
                    <input
                      value={config.actor_rollout_ref.model.path}
                      onChange={(e) =>
                        update(
                          ["actor_rollout_ref", "model", "path"],
                          e.target.value,
                        )
                      }
                      placeholder="/models/Qwen3-8B"
                    />
                  </Field>
                  <div className="form-grid">
                    {[
                      ["训练批大小", ["data", "train_batch_size"]],
                      [
                        "PPO Mini Batch",
                        ["actor_rollout_ref", "actor", "ppo_mini_batch_size"],
                      ],
                      ["Prompt 最大长度", ["data", "max_prompt_length"]],
                      ["Response 最大长度", ["data", "max_response_length"]],
                      ["训练节点", ["trainer", "nnodes"]],
                      ["每节点训练 GPU", ["trainer", "n_gpus_per_node"]],
                      ["Epoch", ["trainer", "total_epochs"]],
                      ["保存频率", ["trainer", "save_freq"]],
                    ].map(([label, path]) => {
                      const p = path as string[];
                      return (
                        <Field label={label as string} key={label as string}>
                          <input
                            type="number"
                            min="1"
                            value={Number(p.reduce((v, k) => v[k], config))}
                            onChange={(e) => update(p, Number(e.target.value))}
                          />
                        </Field>
                      );
                    })}
                  </div>
                  {mode === "async" && (
                    <>
                      <ConfigEditor
                        value={config.rollout}
                        path="rollout"
                        onChange={(v) => update(["rollout"], v)}
                      />
                      <ConfigEditor
                        value={config.async_training}
                        path="async_training"
                        onChange={(v) => update(["async_training"], v)}
                      />
                    </>
                  )}
                  <details className="advanced">
                    <summary>网关与输出目录</summary>
                    <ConfigEditor
                      value={config.uenv}
                      path="uenv"
                      onChange={(v) => update(["uenv"], v)}
                    />
                  </details>
                </>
              )}
              {tab === "all" && (
                <ConfigEditor value={config} onChange={setConfig} />
              )}{" "}
              {tab === "yaml" && (
                <YamlView value={config} name={`verl_${mode}.yaml`} />
              )}
            </>
          )}
          {step === 2 && (
            <>
              <Validation errors={errors} />
              <Notice>
                将准备训练输入并启动演示会话。真实 Python
                进程、GPU、检查点均未接入。
              </Notice>
              <div className="review-grid">
                {[
                  ["训练名称", name],
                  ["模式", mode === "async" ? "全异步" : "同步"],
                  ["模型", config.actor_rollout_ref.model.path],
                  [
                    "训练 GPU",
                    String(
                      config.trainer.nnodes * config.trainer.n_gpus_per_node,
                    ),
                  ],
                  [
                    "采样 GPU",
                    mode === "async"
                      ? String(
                          config.rollout.nnodes *
                            config.rollout.n_gpus_per_node,
                        )
                      : "与同步配方一致",
                  ],
                  ["数据", dataset],
                ].map(([k, v]) => (
                  <div key={k}>
                    <small>{k}</small>
                    <b>{v}</b>
                  </div>
                ))}
              </div>
              {(!config.actor_rollout_ref.model.path ||
                config.actor_rollout_ref.model.path === "???") && (
                <Notice tone="orange">
                  尚未填写模型路径，请返回“VeRL 与资源”。
                </Notice>
              )}
            </>
          )}
          <div className="wizard-footer">
            <Button disabled={!step} onClick={() => setStep((v) => v - 1)}>
              <ArrowLeft size={15} />
              上一步
            </Button>
            {step < 2 ? (
              <Button variant="primary" onClick={() => setStep((v) => v + 1)}>
                下一步
                <ArrowRight size={15} />
              </Button>
            ) : (
              <Button
                variant="primary"
                disabled={
                  errors.length > 0 ||
                  busy ||
                  !name.trim() ||
                  config.actor_rollout_ref.model.path === "???" ||
                  !config.actor_rollout_ref.model.path ||
                  run.tools.length !== 0 ||
                  run.limits.max_generations !== 1 ||
                  run.agent.implementation.id !== "agents/plain" ||
                  run.model.source !== "real"
                }
                onClick={() => {
                  setBusy(true);
                  const id = uid("demo-training");
                  operate(
                    "创建训练会话",
                    ["准备训练输入", "检查配置边界", "创建演示会话"],
                    name,
                    () => {
                      setTraining((v) => [
                        {
                          id,
                          name,
                          mode,
                          state: "running",
                          step: 0,
                          steps: 100,
                          model: config.actor_rollout_ref.model.path
                            .split("/")
                            .pop(),
                          dataset,
                          config: structuredClone(config),
                          runConfig: structuredClone(run),
                          runIds: [],
                        },
                        ...v,
                      ]);
                      go("/runs/training/" + id);
                    },
                  );
                }}
              >
                <Play size={15} />
                启动演示训练
              </Button>
            )}
          </div>
        </Panel>
        <aside className="wizard-summary">
          <h2>VeRL · GRPO</h2>
          <p>VeRL 训练配置</p>
          <dl>
            <dt>模式</dt>
            <dd>{mode === "sync" ? "同步" : "全异步"}</dd>
            <dt>数据</dt>
            <dd>{dataset}</dd>
            <dt>轨迹</dt>
            <dd>真实 token 记录</dd>
            <dt>智能体</dt>
            <dd>PlainAgent</dd>
          </dl>
          <Notice>一次训练会产生多个 UEnv Run，训练会话统一关联它们。</Notice>
        </aside>
      </div>
    </>
  );
}
export function TrainingDetail({ id }: { id: string }) {
  const { training, runs, setTraining, setRuns, operate } = useStore();
  const t = training.find((x) => x.id === id);
  const [tab, setTab] = useState("overview"),
    [stop, setStop] = useState(false),
    [cancelRuns, setCancelRuns] = useState(true),
    [flow, setFlow] = useState<WorkflowSpec | null>(null);
  if (!t) return <Empty title="训练不存在" />;
  return (
    <>
      <button className="back" onClick={() => go("/runs?type=training")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title={t.name}
        description={`${t.model} · ${t.mode === "async" ? "全异步" : "同步"} · 原生 VeRL`}
        actions={
          <>
            <Button
              onClick={() =>
                setFlow({
                  title: "导出训练轨迹",
                  description:
                    "按训练输出目录关联的多个 UEnv Run 汇总结果；检查点单独管理。",
                  config: {
                    training_directory: t.config.uenv.output_dir,
                    run_ids: t.runIds,
                    attachments: true,
                    output: "./exports/training",
                  },
                  steps: [
                    "读取训练 Run 索引",
                    "汇总各 Run 结果",
                    "整理轨迹和附件",
                    "生成演示清单",
                  ],
                  onDone: () =>
                    download(
                      "training-export-preview.json",
                      JSON.stringify({ demo: true, session: t }, null, 2),
                    ),
                })
              }
            >
              <Download size={15} />
              导出轨迹
            </Button>
            {t.state === "running" && (
              <Button onClick={() => setStop(true)}>
                <Square size={14} />
                停止训练
              </Button>
            )}
          </>
        }
      />
      <div className="run-status-strip">
        <Badge value={t.state} />
        <div>
          <Progress value={t.step} total={t.steps} />
        </div>
        <span>
          训练步骤 {t.step} / {t.steps}
        </span>
        <span className="muted">模拟指标</span>
      </div>
      <div className="metrics four">
        <Metric
          label="平均 Reward"
          value="0.782"
          sub="演示采样批次"
          color="teal"
        />
        <Metric
          label="Policy Loss"
          value="−0.018"
          sub="训练框架指标 · 演示"
          color="violet"
        />
        <Metric
          label="训练进度"
          value={`${Math.round((t.step / t.steps) * 100)}%`}
          sub={`${t.step} / ${t.steps} 步`}
        />
        <Metric label="采样批次" value={t.runIds.length} sub="按采样调用关联" />
      </div>
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "overview", label: "训练概览" },
          { id: "runs", label: "采样批次", count: t.runIds.length },
          { id: "checkpoints", label: "检查点" },
          { id: "logs", label: "日志" },
          { id: "config", label: "配置" },
        ]}
      />
      {tab === "overview" && (
        <>
          <div className="two-columns">
            <Panel
              title="平均奖励"
              extra={<span className="tag">演示趋势</span>}
            >
              <div className="padded">
                <div className="chart-value">
                  0.782 <small>Reward</small>
                </div>
                <Trend
                  values={[
                    0.18, 0.22, 0.2, 0.32, 0.38, 0.36, 0.45, 0.46, 0.56, 0.52,
                    0.62, 0.66, 0.63, 0.73, 0.75, 0.78,
                  ]}
                  color="#439f93"
                />
                <div className="axis">
                  <span>step 0</span>
                  <span>step 32</span>
                  <span>step 64</span>
                </div>
              </div>
            </Panel>
            <Panel
              title="Policy Loss"
              extra={<span className="tag">演示趋势</span>}
            >
              <div className="padded">
                <div className="chart-value">
                  −0.018 <small>Loss</small>
                </div>
                <Trend
                  values={[
                    0.11, 0.095, 0.103, 0.071, 0.076, 0.048, 0.053, 0.035,
                    0.026, 0.035, 0.01, 0.013, -0.009, -0.004, -0.015, -0.018,
                  ]}
                  color="#8880d9"
                />
                <div className="axis">
                  <span>step 0</span>
                  <span>step 32</span>
                  <span>step 64</span>
                </div>
              </div>
            </Panel>
          </div>
          <Panel title="训练与执行">
            <div className="training-flow">
              <div>
                <Cpu />
                <b>VeRL 采样</b>
                <small>token / logprob / version</small>
              </div>
              <ArrowRight />
              <div>
                <Layers />
                <b>UEnv 执行与评分</b>
                <small>Episode / 轨迹 / reward</small>
              </div>
              <ArrowRight />
              <div>
                <Activity />
                <b>VeRL 优化</b>
                <small>权重 / loss / checkpoint</small>
              </div>
            </div>
          </Panel>
        </>
      )}
      {tab === "runs" && (
        <Panel
          title="采样批次"
          extra={
            t.state === "running" && (
              <Button
                onClick={() => {
                  const runId = uid("demo-sample");
                  setRuns((v) => [
                    {
                      id: runId,
                      name: `${t.name} · 采样批次`,
                      dataset: t.dataset,
                      purpose: "training",
                      state: "completed",
                      total: 8,
                      done: 8,
                      failed: 0,
                      active: 0,
                      queued: 0,
                      cancelled: 0,
                      created: new Date().toLocaleTimeString(),
                      model: t.model,
                      scoring: true,
                      config: structuredClone(
                        t.runConfig || makeConfig(t.dataset, "training"),
                      ),
                    },
                    ...v,
                  ]);
                  setTraining((v) =>
                    v.map((x) =>
                      x.id === id
                        ? {
                            ...x,
                            runIds: [...x.runIds, runId],
                            step: Math.min(x.steps, x.step + 1),
                          }
                        : x,
                    ),
                  );
                }}
              >
                <Plus size={14} />
                演示新增采样批次
              </Button>
            )
          }
        >
          <RunTable
            runs={runs.filter((r) => t.runIds.includes(r.id))}
            compact
          />
        </Panel>
      )}
      {tab === "checkpoints" && (
        <Panel title="检查点 · 演示">
          <div className="file-list">
            {[10, 20, 30, 40, 50, 60]
              .filter((n) => n <= t.step)
              .map((n) => (
                <div key={n}>
                  <FolderOpen size={20} />
                  <span>global_step_{n}</span>
                  <small>{t.config.trainer.default_local_dir}</small>
                  <Button
                    onClick={() =>
                      download(
                        `checkpoint-${n}-preview.json`,
                        JSON.stringify(
                          {
                            demo: true,
                            step: n,
                            path: t.config.trainer.default_local_dir,
                          },
                          null,
                          2,
                        ),
                      )
                    }
                  >
                    下载元数据
                  </Button>
                </div>
              ))}
          </div>
          <div className="padded">
            <Notice>
              这里只提供演示元数据，没有模型权重文件。恢复参数由 VeRL
              原生配置管理。
            </Notice>
          </div>
        </Panel>
      )}
      {tab === "logs" && (
        <Panel title="训练日志 · 演示">
          <pre className="terminal">{`[preview] VeRL recipe: ${t.mode}\n[preview] UEnv dataset prepared\n[preview] AgentLoop registered: uenv\n[preview] associated_runs=${t.runIds.length}\n[preview] step=${t.step} / ${t.steps}\n[preview] reward/mean=0.782 policy/loss=-0.018\n[preview] session=${t.state}\n\n以上为界面演示日志，没有启动真实训练进程。`}</pre>
        </Panel>
      )}
      {tab === "config" && (
        <>
          <YamlView value={t.config} name={`verl_${t.mode}.yaml`} />
          <YamlView
            value={t.runConfig || makeConfig(t.dataset, "training")}
            name="training-run.yaml"
          />
        </>
      )}{" "}
      {stop && (
        <Modal
          title="停止训练"
          onClose={() => setStop(false)}
          footer={
            <>
              <Button onClick={() => setStop(false)}>返回</Button>
              <Button
                variant="danger"
                onClick={() => {
                  setStop(false);
                  operate(
                    "停止训练",
                    [
                      "请求训练进程停止",
                      "确认进程终止",
                      cancelRuns
                        ? "取消关联运行中的剩余任务"
                        : "保留关联 UEnv 任务",
                    ],
                    t.name,
                    () => {
                      setTraining((v) =>
                        v.map((x) =>
                          x.id === id ? { ...x, state: "paused" } : x,
                        ),
                      );
                      if (cancelRuns)
                        setRuns((v) =>
                          v.map((r) =>
                            t.runIds.includes(r.id) &&
                            ["dispatched", "queued"].includes(r.state)
                              ? {
                                  ...r,
                                  state: "cancelled",
                                  cancelled: r.total - r.done - r.failed,
                                  active: 0,
                                  queued: 0,
                                }
                              : r,
                          ),
                        );
                    },
                  );
                }}
              >
                确认停止
              </Button>
            </>
          }
        >
          <p>训练进程和 UEnv 任务分别处理。已经完成的结果和检查点保留。</p>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={cancelRuns}
              onChange={(e) => setCancelRuns(e.target.checked)}
            />
            同时取消关联 Run 的剩余任务
          </label>
        </Modal>
      )}
      {flow && <Workflow spec={flow} onClose={() => setFlow(null)} />}
    </>
  );
}
