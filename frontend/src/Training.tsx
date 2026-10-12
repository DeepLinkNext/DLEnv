import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight } from "lucide-react";
import * as api from "./api";
import { makeConfig, go, download } from "./domain";
import { PackagePicker } from "./Resources";
import { DatasetPicker } from "./DatasetBrowser";
import { OperationStatus } from "./ResourceDelivery";
import { trainingStatus, summarizeResults } from "./domain";
import { useStore } from "./store";
import {
  Badge,
  Button,
  Empty,
  Field,
  Metric,
  Notice,
  PageHead,
  Panel,
  RunCreationLayout,
  Tabs,
  Modal,
  Progress,
  YamlView,
} from "./ui";

const message = (e: unknown) =>
  e instanceof Error ? e.message : "训练请求失败。";
const object = (value: api.Json | undefined): api.JsonObject =>
  value && typeof value === "object" && !Array.isArray(value) ? value : {};
const pendingTrainingKey = "uenv-pending-training-v1";
const trainPath = (id: string) => "/runs/training/" + encodeURIComponent(id);

function runConfig(value: unknown): api.JsonObject {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw Error("运行配置需要是对象。");
  const config = value as api.JsonObject,
    model = object(config.model);
  if (config.purpose !== "training")
    throw Error("训练配置的 purpose 必须为 training。");
  if (["api_key", "headers", "password", "token"].some((key) => key in model))
    throw Error("运行配置中使用凭据引用，不保存原始密钥。");
  if (typeof model.endpoint === "string") {
    const endpoint = new URL(model.endpoint);
    if (
      endpoint.username ||
      endpoint.password ||
      endpoint.search ||
      endpoint.hash
    )
      throw Error("模型地址不能包含凭据、查询参数或片段。");
  }
  return config;
}
export function TrainingNew() {
  const { tokenRevision } = useStore();
  const [step, setStep] = useState(0);
  const steps = ["选择数据", "智能体", "训练模型", "训练参数", "检查并提交"];
  const [name, setName] = useState(""),
    [mode, setMode] = useState<"sync" | "async">("sync");
  const [run, setRun] = useState<api.JsonObject>(() => {
    try {
      const saved = JSON.parse(
        localStorage.getItem("uenv-training-run-draft") || "null",
      );
      return runConfig(saved);
    } catch {
      /* Invalid drafts never become executable input. */
    }
    const initial: api.JsonObject = makeConfig("gsm8k", "training");
    initial.dataset = { id: "", revision: "", split: "", subset: "" };
    initial.agent = { implementation: { id: "", version: "" }, config: {} };
    initial.tools = [];
    object(initial.model).model_id = "";
    return initial;
  });
  const [trainer, setTrainer] = useState<api.JsonObject>();
  const [validation, setValidation] = useState<{ dataset: api.DatasetRef; dataset_package: api.JsonObject }>();
  const [recipeError, setRecipeError] = useState("");
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [revision, refresh] = useState(0);
  const [runDirty, setRunDirty] = useState(false),
    [trainerDirty, setTrainerDirty] = useState(false);
  const pending = useRef<{ input: string; id: string }>(),
    lock = useRef(false);
  const [previousId, setPreviousId] = useState(() => {
    const value = localStorage.getItem(pendingTrainingKey) || "";
    return /^[A-Za-z0-9_-]{8,128}$/.test(value) ? value : "";
  });
  const [previous, setPrevious] = useState<api.Operation>();
  useEffect(() => {
    if (!previousId) return;
    const controller = new AbortController();
    api
      .getOperation(previousId, controller.signal)
      .then((op) => {
        if (op.kind !== "training") throw Error("原请求不属于训练操作。");
        if (!controller.signal.aborted) setPrevious(op);
      })
      .catch((e) => {
        if (!controller.signal.aborted)
          setError("原训练请求尚未核对：" + message(e));
      });
    return () => controller.abort();
  }, [previousId, tokenRevision, revision]);
  useEffect(() => {
    const controller = new AbortController();
    setTrainer(undefined);
    setRecipeError("");
    api
      .getTrainingTemplate(mode, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setTrainer(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setRecipeError(message(e));
      });
    return () => controller.abort();
  }, [mode, tokenRevision, revision]);
  const selectedDataset: api.DatasetRef = {
    id: String(object(run.dataset).id || ""), revision: String(object(run.dataset).revision || ""),
    split: String(object(run.dataset).split || ""), subset: String(object(run.dataset).subset || ""),
  };
  const selectedAgent = {
    id: String(object(object(run.agent).implementation).id || ""),
    version: String(object(object(run.agent).implementation).version || ""),
  };
  const agentLabel = selectedAgent.id
    ? selectedAgent.id + (selectedAgent.version ? " @ " + selectedAgent.version : "")
    : "未选择";
  const modelPath = trainer
    ? object(object(trainer.actor_rollout_ref).model).path
    : "";
  return (
    <div className="run-create">
      <button className="back" onClick={() => go("/runs")}>
        <ArrowLeft size={15} />
        返回运行
      </button>
      <PageHead
        title="创建运行"
        description="选择训练数据、智能体和模型，检查配置后提交。"
      />
      {recipeError && (
        <Notice tone="red">
          训练配方读取失败：{recipeError}
          <Button disabled={busy} onClick={() => refresh((v) => v + 1)}>
            重新读取配方
          </Button>
        </Notice>
      )}
      {error && <Notice tone="red">{error}</Notice>}
      {previousId && (
        <Panel title="恢复原训练请求">
          <div className="padded">
            <Notice>已保存提交记录 {previousId}，可继续查询提交状态。</Notice>
            {previous && (
              <OperationStatus
                operation={previous}
                onRefresh={() => refresh((v) => v + 1)}
              />
            )}
            <Button onClick={() => go(trainPath(previousId))}>
              查看原训练
            </Button>
            <Button onClick={() => refresh((v) => v + 1)}>核对原请求</Button>
            <Button
              disabled={!previous || busy}
              onClick={() => {
                localStorage.removeItem(pendingTrainingKey);
                setPreviousId("");
                setPrevious(undefined);
                pending.current = undefined;
              }}
            >
              创建另一份训练（保留原任务）
            </Button>
          </div>
        </Panel>
      )}
      <RunCreationLayout
        steps={steps}
        current={step}
        summary={
          <dl>
            <dt>用途</dt>
            <dd>训练 · {mode === "sync" ? "同步" : "全异步"}</dd>
            <dt>数据</dt>
            <dd>{String(object(run.dataset).id || "未选择")}</dd>
            <dt>模型</dt>
            <dd>
              {typeof modelPath === "string" &&
              modelPath.trim() &&
              modelPath !== "???"
                ? modelPath
                : "未配置"}
            </dd>
            <dt>智能体</dt>
            <dd>
              {agentLabel}
            </dd>
          </dl>
        }
        footer={
          <>
            <Button
              disabled={busy || step === 0}
              onClick={() => setStep((value) => value - 1)}
            >
              <ArrowLeft size={15} />
              上一步
            </Button>
            <span>
              {runDirty || trainerDirty
                ? "训练参数有未应用的修改，请返回确认。"
                : "用途：训练"}
            </span>
            {step < 4 ? (
              <Button
                variant="primary"
                disabled={busy || (step === 3 && (runDirty || trainerDirty))}
                onClick={() => setStep((value) => value + 1)}
              >
                下一步
                <ArrowRight size={15} />
              </Button>
            ) : (
              <Button
                variant="primary"
                disabled={
                  step !== 4 ||
                  busy ||
                  !trainer ||
                  !!previousId ||
                  runDirty ||
                  trainerDirty
                }
                onClick={async () => {
                  if (
                    step !== 4 ||
                    lock.current ||
                    !trainer ||
                    previousId ||
                    runDirty ||
                    trainerDirty
                  )
                    return;
                  lock.current = true;
                  setBusy(true);
                  setError("");
                  try {
                    if (!validation) throw Error("请选择独立验证集后再启动训练。");
                    if (api.datasetKey(validation.dataset) === api.datasetKey(object(run.dataset) as unknown as api.DatasetRef))
                      throw Error("训练集与验证集不能选择同一个数据划分。");
                    if (typeof modelPath !== "string" || !modelPath.trim() || modelPath === "???")
                      throw Error("请填写共享模型目录。");
                    const checkedRun = runConfig(run);
                    const body = { name, mode, run: checkedRun, trainer,
                      validation_run: { ...checkedRun, dataset: { ...validation.dataset },
                        dataset_package: validation.dataset_package } },
                      encoded = JSON.stringify(body);
                    if (pending.current?.input !== encoded)
                      pending.current = {
                        input: encoded,
                        id: api.createRequestId(),
                      };
                    localStorage.setItem(
                      pendingTrainingKey,
                      pending.current.id,
                    );
                    setPreviousId(pending.current.id);
                    const op = await api.createTraining(
                      body,
                      pending.current.id,
                    );
                    setPrevious(op);
                    localStorage.removeItem(pendingTrainingKey);
                    setPreviousId("");
                    go(trainPath(op.id));
                  } catch (e) {
                    if (
                      e instanceof api.ApiError &&
                      [400, 401, 403, 413, 422].includes(e.status)
                    ) {
                      localStorage.removeItem(pendingTrainingKey);
                      setPreviousId("");
                      pending.current = undefined;
                    }
                    setError(message(e));
                  } finally {
                    lock.current = false;
                    setBusy(false);
                  }
                }}
              >
                {busy ? "登记训练请求…" : "启动真实训练"}
              </Button>
            )}
          </>
        }
      >
        <h2>{steps[step]}</h2>
        <div hidden={step !== 0} className="creation-step">
          {" "}
          <div className="form-grid">
            <Field label="运行名称">
              <input
                value={name}
                placeholder="为本次训练起一个易于识别的名称"
                maxLength={200}
                disabled={busy}
                onChange={(e) => setName(e.target.value)}
              />
            </Field>
            <Field label="训练模式">
              <select
                value={mode}
                disabled={busy}
                onChange={(e) => setMode(e.target.value as "sync" | "async")}
              >
                <option value="sync">同步</option>
                <option value="async">全异步</option>
              </select>
            </Field>
          </div>
          <DatasetPicker label="训练数据" selected={selectedDataset} exclude={validation?.dataset} disabled={busy}
            onSelect={async row => {
              setBusy(true); setError("");
              try {
                const manifest = await api.getDatasetManifest(row.dataset);
                setRun(value => ({ ...value, dataset: { ...row.dataset }, dataset_package: manifest.dataset_package }));
              } catch (e) { setError(message(e)); } finally { setBusy(false); }
            }} />
          <DatasetPicker label="独立验证集" selected={validation?.dataset} exclude={selectedDataset} disabled={busy}
            hint="选择与训练数据不同的划分，用于检查训练效果；不会参与参数更新。"
            onSelect={async row => {
              setBusy(true); setError("");
              try {
                const manifest = await api.getDatasetManifest(row.dataset);
                setValidation({ dataset: { ...row.dataset }, dataset_package: object(manifest.dataset_package) });
              } catch (e) { setError(message(e)); } finally { setBusy(false); }
            }} />
        </div>
        <div hidden={step !== 1} className="creation-step">
          {" "}
          <PackagePicker
            label="训练智能体"
            selected={selectedAgent}
            role="agent"
            defaultId=""
            disabled={busy}
            onSelect={(component) =>
              setRun((value) => ({
                ...value,
                agent: { implementation: { ...component }, config: {} },
              }))
            }
          />
        </div>
        <div hidden={step !== 2} className="creation-step">
          {" "}
          <div className="form-stack">
            <Field
              label="共享模型路径"
              hint="填写所有训练节点均可访问的模型目录。"
            >
              <input
                value={
                  typeof modelPath === "string" &&
                  modelPath.trim() &&
                  modelPath !== "???"
                    ? modelPath
                    : ""
                }
                disabled={!trainer || busy}
                placeholder="例如 /data/models/your-model"
                onChange={(e) => {
                  const path = e.target.value;
                  setRun((value) => ({
                    ...value,
                    model: { ...object(value.model), model_id: path },
                  }));
                  setTrainer(
                    (value) =>
                      value && {
                        ...value,
                        actor_rollout_ref: {
                          ...object(value.actor_rollout_ref),
                          model: {
                            ...object(object(value.actor_rollout_ref).model),
                            path,
                          },
                        },
                      },
                  );
                }}
              />
            </Field>
          </div>
        </div>
        <div hidden={step !== 3} className="creation-step">
          {" "}
          <div className="training-config-sections">
            <Panel title="任务配置">
              <div className="padded">
                <p className="editor-help-text">
                  保存后用于本次训练，并保留在当前浏览器，供下次创建训练使用。仅保存此处的任务配置。
                </p>
                <YamlView
                  value={run}
                  name="train-run.yaml"
                  editable
                  disabled={busy}
                  applyLabel="保存并应用"
                  appliedMessage="任务配置已保存并应用。"
                  onDirtyChange={setRunDirty}
                  onApply={(value) => {
                    try {
                      const next = runConfig(value);
                      localStorage.setItem(
                        "uenv-training-run-draft",
                        JSON.stringify(next),
                      );
                      setRun(next);
                      setError("");
                    } catch (e) {
                      setError(message(e));
                      return false;
                    }
                  }}
                />
              </div>
            </Panel>
            {trainer && (
              <Panel title="训练参数 · VeRL">
                <div className="padded">
                  <p className="editor-help-text">
                    调整本次训练的步数、学习率等参数。应用后生效，重新打开页面会恢复默认值。
                  </p>
                  <YamlView
                    value={trainer}
                    name={"verl-" + mode + ".yaml"}
                    editable
                    disabled={busy}
                    applyLabel="应用训练参数"
                    appliedMessage="训练参数已应用。"
                    onDirtyChange={setTrainerDirty}
                    onApply={(value) => {
                      if (
                        !value ||
                        typeof value !== "object" ||
                        Array.isArray(value)
                      ) {
                        setError("VeRL 配方需要是对象。");
                        return false;
                      }
                      setTrainer(value as api.JsonObject);
                    }}
                  />
                </div>
              </Panel>
            )}
          </div>
        </div>
        <div hidden={step !== 4} className="creation-step">
          <p>检查本次训练的配置。提交后可在运行列表查看进度和结果。</p>
          <dl className="training-config-grid">
            <dt>名称</dt>
            <dd>{name || "未填写"}</dd>
            <dt>训练模式</dt>
            <dd>{mode === "sync" ? "同步" : "全异步"}</dd>
            <dt>数据集</dt>
            <dd>{String(object(run.dataset).id || "未选择")}</dd>
            <dt>数据划分</dt>
            <dd>{String(object(run.dataset).split || "未选择")}</dd>
            <dt>独立验证集</dt>
            <dd>{validation ? `${validation.dataset.id} / ${validation.dataset.split} ${validation.dataset.subset}` : "未选择"}</dd>
            <dt>智能体</dt>
            <dd>
              {agentLabel}
            </dd>
            <dt>模型</dt>
            <dd>
              {typeof modelPath === "string" &&
              modelPath.trim() &&
              modelPath !== "???"
                ? modelPath
                : "未配置"}
            </dd>
          </dl>
          <details className="advanced-settings">
            <summary>查看任务配置</summary>
            <YamlView value={run} name="train-run.yaml" />
          </details>
          {trainer && (
            <details className="advanced-settings">
              <summary>查看训练参数</summary>
              <YamlView value={trainer} name={"verl-" + mode + ".yaml"} />
            </details>
          )}
        </div>{" "}
      </RunCreationLayout>
    </div>
  );
}

const metricLabels: Record<string, string> = {
  "critic/rewards/mean": "采样平均奖励",
  "actor/loss": "训练损失",
  "actor/entropy": "策略熵",
};
const finite = (v: api.Json | undefined): v is number =>
  typeof v === "number" && Number.isFinite(v);
const clockText = (v?: number | null) =>
  v ? new Date(v).toLocaleString("zh-CN", { hour12: false }) : "未记录";
export function durationText(start?: number | null, end?: number | null) {
  if (!start || !end || end < start) return "未记录";
  const seconds = Math.floor((end - start) / 1000);
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds / 60) % 60} 分 ${seconds % 60} 秒`;
}
export function metricSegments(records: api.MetricRecord[], name: string) {
  const segments: { step: number; value: number }[][] = [];
  let segment: { step: number; value: number }[] = [];
  // Preserve records' step coordinates. A missing value or restarted step
  // breaks a line; neither is silently interpolated across.
  for (const record of records) {
    const value = record.data[name];
    if (
      !finite(value) ||
      (segment.length && record.step <= segment[segment.length - 1].step)
    ) {
      if (segment.length) segments.push(segment);
      segment = [];
    }
    if (finite(value)) segment.push({ step: record.step, value });
  }
  if (segment.length) segments.push(segment);
  return segments;
}
export function TrainingChart({
  records,
  name,
}: {
  records: api.MetricRecord[];
  name: string;
}) {
  const segments = metricSegments(records, name),
    points = segments.flat();
  if (!points.length)
    return <Empty title="暂无该指标" detail="等待训练写入指标记录。" />;
  const minX = Math.min(...points.map((p) => p.step)),
    maxX = Math.max(...points.map((p) => p.step));
  const minY = Math.min(...points.map((p) => p.value)),
    maxY = Math.max(...points.map((p) => p.value));
  const margin =
    minY === maxY ? Math.max(Math.abs(minY) * 0.1, 0.01) : (maxY - minY) * 0.08;
  const lo = minY - margin,
    hi = maxY + margin;
  const x = (step: number) =>
    maxX === minX ? 340 : 68 + ((step - minX) / (maxX - minX)) * 562;
  const y = (value: number) => 210 - ((value - lo) / (hi - lo)) * 180;
  const last = points[points.length - 1];
  return (
    <div
      className={`training-chart${name === "actor/loss" ? " training-chart-loss" : ""}`}
    >
      <div className="training-chart-caption">
        <div>
          <span>{metricLabels[name] || name}</span>
          <strong>{last.value.toPrecision(5)}</strong>
        </div>
        <span>第 {last.step} 步</span>
      </div>
      <svg
        viewBox="0 0 660 260"
        role="img"
        aria-label={`${metricLabels[name] || name}，横轴训练步数，纵轴指标值`}
      >
        {[0, 1, 2, 3].map((i) => {
          const value = lo + ((hi - lo) * i) / 3;
          return (
            <g key={i}>
              <line
                x1="68"
                x2="630"
                y1={y(value)}
                y2={y(value)}
                stroke="#e1e7ef"
                strokeDasharray="4 4"
              />
              <text x="58" y={y(value) + 4} textAnchor="end">
                {value.toPrecision(3)}
              </text>
            </g>
          );
        })}
        {[...new Set([minX, Math.round((minX + maxX) / 2), maxX])].map(
          (step) => (
            <text key={step} x={x(step)} y="232" textAnchor="middle">
              {step}
            </text>
          ),
        )}
        <text x="350" y="254" textAnchor="middle">
          训练步数
        </text>
        {segments.map((segment, index) => (
          <polyline
            key={index}
            points={segment.map((p) => `${x(p.step)},${y(p.value)}`).join(" ")}
            fill="none"
            stroke="var(--training-chart-color, #315dff)"
            strokeWidth="2"
          />
        ))}
        {points.map((p, i) => (
          <circle
            key={i}
            cx={x(p.step)}
            cy={y(p.value)}
            r="3.5"
            fill="var(--training-chart-color, #315dff)"
            tabIndex={0}
          >
            <title>
              第 {p.step} 步：{p.value}
            </title>
          </circle>
        ))}
      </svg>
      <small>{name} · 悬停或聚焦数据点查看数值</small>
    </div>
  );
}
function CopyText({
  value,
  label = "复制",
}: {
  value: string;
  label?: string;
}) {
  const [state, setState] = useState("");
  return (
    <Button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value);
          setState("已复制");
        } catch {
          setState("复制失败");
        }
      }}
    >
      {state || label}
    </Button>
  );
}

function TrainingSampling({ id, revision }: { id: string; revision: number }) {
  const [offset, setOffset] = useState(0),
    [page, setPage] = useState(0);
  const [index, setIndex] = useState<{
    run_ids: string[];
    next_offset?: number;
  }>();
  const [rows, setRows] = useState<
    Record<string, { run?: api.RunStatus; outcome?: string; error?: string }>
  >({});
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setIndex(undefined);
    setRows({});
    setError("");
    api
      .getTrainingRuns(id, offset, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setIndex(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [id, offset, revision]);
  useEffect(() => {
    if (!index) return;
    const controller = new AbortController();
    const ids = index.run_ids.slice(page * 20, page * 20 + 20);
    let next = 0;
    async function worker() {
      while (next < ids.length && !controller.signal.aborted) {
        const runId = ids[next++];
        try {
          const run = await api.getRun(runId, controller.signal);
          if (!controller.signal.aborted)
            setRows((v) => ({ ...v, [runId]: { run } }));
          const events: api.ResultEvent[] = [];
          let after = 0;
          for (;;) {
            const batch = await api.getResults(
              runId,
              after,
              100,
              controller.signal,
            );
            events.push(...batch);
            if (batch.length < 100) break;
            after = batch[batch.length - 1].sequence;
          }
          const summary = summarizeResults(events, "training");
          if (!controller.signal.aborted)
            setRows((v) => ({
              ...v,
              [runId]: { run, outcome: summary.outcome },
            }));
        } catch (e) {
          if (!controller.signal.aborted)
            setRows((v) => ({
              ...v,
              [runId]: { ...v[runId], error: message(e) },
            }));
        }
      }
    }
    void Promise.all(Array.from({ length: 4 }, worker));
    return () => controller.abort();
  }, [index, page]);
  const shown = index?.run_ids.slice(page * 20, page * 20 + 20) || [];
  return (
    <Panel title="采样记录">
      <div className="padded">
        <p className="muted">
          每行是一批采样任务；执行完成与评分通过分别统计。
        </p>
        {error && <Notice tone="red">{error}</Notice>}
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>采样批次 / ID</th>
              <th>执行状态</th>
              <th>已结束 / 任务数</th>
              <th>评分摘要</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((runId, i) => {
              const row = rows[runId],
                progress = row?.run ? api.runProgress(row.run) : undefined;
              return (
                <tr key={runId}>
                  <td>
                    <strong>采样批次</strong>
                    <small className="training-id">{runId}</small>
                  </td>
                  <td>
                    {progress ? <Badge value={progress.state} /> : "读取中…"}
                  </td>
                  <td>
                    {progress ? `${progress.ended} / ${progress.total}` : "—"}
                  </td>
                  <td>{row?.error || row?.outcome || "读取中…"}</td>
                  <td>
                    <a href={"#/runs/" + encodeURIComponent(runId)}>详情</a>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {!shown.length && (
        <Empty
          title={index ? "暂无采样记录" : "正在读取采样记录…"}
          detail="此处仅显示该训练索引中登记的采样。"
        />
      )}
      <div className="wizard-footer">
        <Button
          disabled={!offset && !page}
          onClick={() => {
            if (page) setPage(page - 1);
            else {
              setOffset(Math.max(0, offset - 100));
              setPage(4);
            }
          }}
        >
          上一页
        </Button>
        <span>第 {offset / 20 + page + 1} 页</span>
        <Button
          disabled={
            !index ||
            (page * 20 + 20 >= index.run_ids.length &&
              index.next_offset === undefined)
          }
          onClick={() => {
            if (index && page * 20 + 20 < index.run_ids.length)
              setPage(page + 1);
            else if (index?.next_offset !== undefined) {
              setOffset(index.next_offset);
              setPage(0);
            }
          }}
        >
          下一页
        </Button>
      </div>
    </Panel>
  );
}

export function TrainingDetail({ id }: { id: string }) {
  const { tokenRevision } = useStore();
  const [detail, setDetail] = useState<api.TrainingDetails>(),
    [error, setError] = useState("");
  const [revision, refresh] = useState(0),
    [updatedAt, setUpdatedAt] = useState(0);
  const [tab, setTab] = useState(() => {
    const value = new URLSearchParams(location.hash.split("?")[1]).get("tab");
    return value && ["runs", "checkpoints", "logs", "config"].includes(value)
      ? value
      : "overview";
  });
  const [metrics, setMetrics] = useState<api.MetricRecord[]>([]),
    [metricsError, setMetricsError] = useState(""),
    [metricsLoaded, setMetricsLoaded] = useState(false);
  const [checkpoints, setCheckpoints] = useState<api.Checkpoint[]>([]),
    [checkpointError, setCheckpointError] = useState(""),
    [checkpointsLoaded, setCheckpointsLoaded] = useState(false);
  const [logs, setLogs] = useState<string[]>([]),
    [logError, setLogError] = useState("");
  const [metric, setMetric] = useState("critic/rewards/mean");
  const [showStop, setShowStop] = useState(false),
    [cancelSampling, setCancelSampling] = useState(true),
    [busy, setBusy] = useState(false);
  const [showExport, setShowExport] = useState(false),
    [exportAttachments, setExportAttachments] = useState(false),
    [exporting, setExporting] = useState(false),
    [exportMessage, setExportMessage] = useState("");
  useEffect(() => {
    setDetail(undefined);
    setMetrics([]);
    setCheckpoints([]);
    setMetricsLoaded(false);
    setCheckpointsLoaded(false);
    setError("");
  }, [id, tokenRevision]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.getTraining(id, controller.signal);
        if (!controller.signal.aborted) {
          setDetail(value);
          setUpdatedAt(Date.now());
          setError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 10000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, revision, tokenRevision]);
  const outputsReady = !!detail && detail.operation.state !== "running";
  // Summary outputs are independent of selected tabs. Each source fails and
  // refreshes independently; switching tabs never clears the summary.
  useEffect(() => {
    if (!outputsReady) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>,
      offset = 0;
    async function load() {
      try {
        await api.readTrainingMetrics(
          id,
          offset,
          controller.signal,
          (value) => {
            const first = offset === 0;
            offset = value.next_offset;
            setMetrics((old) =>
              (first || value.reset
                ? value.records
                : [...old, ...value.records]
              ).slice(-2000),
            );
            setMetricsLoaded(true);
            setMetricsError("");
          },
          api.getTrainingOutput,
        );
      } catch (e) {
        if (!controller.signal.aborted) setMetricsError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 10000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, outputsReady, revision, tokenRevision]);
  useEffect(() => {
    if (!outputsReady) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.getTrainingCheckpoints(id, controller.signal);
        if (!controller.signal.aborted) {
          setCheckpoints(value);
          setCheckpointsLoaded(true);
          setCheckpointError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setCheckpointError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 15000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, outputsReady, revision, tokenRevision]);
  useEffect(() => {
    if (tab !== "logs" || !outputsReady) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>,
      offset = 0;
    setLogs([]);
    setLogError("");
    async function load() {
      try {
        const value = await api.getTrainingOutput(
          id,
          "logs",
          offset,
          controller.signal,
        );
        offset = value.next_offset;
        if (!controller.signal.aborted) {
          setLogs((old) =>
            (value.reset ? value.records : [...old, ...value.records]).slice(
              -2000,
            ),
          );
          setLogError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setLogError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 4000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, tab, outputsReady, revision, tokenRevision]);
  const state = trainingStatus(detail);
  const active =
    !detail?.status_error &&
    !!detail?.job &&
    ["PENDING", "RUNNING"].includes(detail.job.state);
  const latest = metrics[metrics.length - 1],
    reward = latest?.data["critic/rewards/mean"];
  const target = object(
    detail?.execution_config?.trainer.trainer,
  ).total_training_steps;
  const total = finite(target) && target > 0 ? target : undefined;
  const lastCheckpoint = [...checkpoints].sort((a, b) => b.step - a.step)[0];
  const dataset = object(detail?.run.dataset),
    model = object(
      object(detail?.execution_config?.trainer.actor_rollout_ref).model,
    );
  const modelPath = String(
    model.path || object(detail?.run.model).model_id || "未记录模型",
  );
  const algorithm = object(
    detail?.execution_config?.trainer.algorithm,
  ).adv_estimator;
  const names = [
    ...new Set(
      metrics.flatMap((r) =>
        Object.keys(r.data).filter((key) => finite(r.data[key])),
      ),
    ),
  ].sort();
  const chosen = names.includes(metric)
    ? metric
    : names.includes("critic/rewards/mean")
      ? "critic/rewards/mean"
      : names[0];
  const checkpointLabel = lastCheckpoint
    ? `第 ${lastCheckpoint.step} 步`
    : checkpointError
      ? "读取失败"
      : checkpointsLoaded
        ? "尚未保存"
        : "读取中…";
  return (
    <div className="run-detail training-detail">
      <button className="back" onClick={() => go("/runs")}>
        返回运行列表
      </button>
      {detail && !detail.execution_config && (
        <Notice tone="orange">
          {detail.configuration_error
            ? `启动配方读取失败：${detail.configuration_error}`
            : "尚无保存的启动配方；算法、目标步数等执行参数暂不可确认。"}
        </Notice>
      )}
      <div className="training-detail-head">
        <div>
          <div className="training-title">
            <h1>{detail?.name || "训练详情"}</h1>
          </div>
          <div className="training-id-line">
            <code>{id}</code>
            <CopyText value={id} label="复制 ID" />
          </div>
        </div>
        <div className="training-actions">
          <Button onClick={() => refresh((n) => n + 1)}>刷新</Button>
          <Button disabled={!outputsReady} onClick={() => setShowExport(true)}>
            导出轨迹
          </Button>
          {active && (
            <Button
              disabled={busy || detail?.job?.stop_requested}
              onClick={() => setShowStop(true)}
            >
              {detail?.job?.stop_requested ? "停止中…" : "停止训练"}
            </Button>
          )}
        </div>
      </div>
      {error && (
        <Notice tone="red">
          状态刷新失败：{error}；已显示的信息可能过期。
        </Notice>
      )}
      {detail && (
        <>
          {detail.observation_error && (
            <Notice>
              后台观测暂不可用，保留上次确认的状态：{detail.observation_error}
            </Notice>
          )}
          {detail.status_error && (
            <Notice tone="red">
              训练状态暂时无法确认：{detail.status_error}
            </Notice>
          )}
          {detail.operation.error && (
            <Notice tone="red">{detail.operation.error}</Notice>
          )}
          {metricsError && (
            <Notice tone="orange">
              指标读取失败：{metricsError}。保留上次已读取的指标。
            </Notice>
          )}
          {checkpointError && (
            <Notice tone="orange">检查点读取失败：{checkpointError}。</Notice>
          )}
          <section className="panel training-overview" aria-label="训练概览">
            <div className="run-overview-heading">
              <div>
                <span className="run-eyebrow">TRAINING 进度</span>
                <h2>训练概览</h2>
              </div>
              <Badge value={state.status} label={state.statusLabel} />
            </div>
            <div className="metrics four training-summary">
              <Metric
                label="训练进度"
                value={
                  latest
                    ? `${latest.step}${total ? ` / ${total}` : ""} 步`
                    : metricsLoaded
                      ? "尚无步数"
                      : "读取中…"
                }
                sub={
                  latest && total ? (
                    <Progress value={latest.step} total={total} label={false} />
                  ) : (
                    "按训练指标记录"
                  )
                }
              />
              <Metric
                label="运行耗时"
                value={durationText(
                  detail.job?.start_time_ms,
                  detail.job?.end_time_ms || (active ? updatedAt : undefined),
                )}
                sub={
                  <>
                    <span>开始 {clockText(detail.job?.start_time_ms)}</span>
                    {detail.job?.end_time_ms && (
                      <span>结束 {clockText(detail.job.end_time_ms)}</span>
                    )}
                  </>
                }
              />
              <Metric
                label="采样平均奖励"
                value={finite(reward) ? reward.toFixed(4) : "—"}
                sub={
                  latest ? `第 ${latest.step} 步 · 训练采样指标` : "等待指标记录"
                }
              />
              <Metric
                label="最新检查点"
                value={checkpointLabel}
                sub={
                  lastCheckpoint ? (
                    <button
                      className="training-inline-link"
                      onClick={() => setTab("checkpoints")}
                    >
                      查看保存位置
                    </button>
                  ) : (
                    "仅统计已完成保存的检查点"
                  )
                }
              />
            </div>
            <div className="training-context">
              <span title={modelPath}>
                <b>模型</b>{" "}
                {modelPath.split(/[\\/]/).filter(Boolean).at(-1) || modelPath}
              </span>
              <span>
                <b>数据集</b> {String(dataset.id || "未记录")} /{" "}
                {String(dataset.split || "未记录划分")}
              </span>
              <span>
                <b>算法</b>{" "}
                {typeof algorithm === "string"
                  ? algorithm.toUpperCase()
                  : "未记录"}
              </span>
              <span>{detail.mode === "sync" ? "同步训练" : "全异步训练"}</span>
            </div>
          </section>
          <div className="training-tabs">
            <Tabs
              value={tab}
              onChange={setTab}
              items={[
                { id: "overview", label: "概览" },
                { id: "runs", label: "采样记录" },
                { id: "checkpoints", label: "检查点" },
                { id: "logs", label: "日志" },
                { id: "config", label: "配置" },
              ]}
            />
            <small>
              状态更新{" "}
              {updatedAt
                ? new Date(updatedAt).toLocaleTimeString("zh-CN", {
                    hour12: false,
                  })
                : "—"}
            </small>
          </div>
          {tab === "overview" && (
            <>
              <div className="training-chart-grid">
                <Panel title="采样奖励">
                  <TrainingChart records={metrics} name="critic/rewards/mean" />
                </Panel>
                <Panel title="训练损失">
                  <TrainingChart records={metrics} name="actor/loss" />
                </Panel>
              </div>
              <div className="training-evaluation">
                <strong>关联评测</strong>
                <p>
                  此训练记录未提供关联评测，暂不能判断训练前后的效果变化。采样奖励不等于评测准确率。
                </p>
                <a href="#/runs">查看运行列表中的评测</a>
              </div>
              <details className="training-disclosure">
                <summary>更多训练指标</summary>
                <div className="padded">
                  <Field label="选择指标">
                    <select
                      value={chosen || ""}
                      onChange={(e) => setMetric(e.target.value)}
                    >
                      <option value="" disabled>
                        请选择
                      </option>
                      {names.map((name) => (
                        <option key={name} value={name}>
                          {metricLabels[name] ? `${metricLabels[name]} · ` : ""}
                          {name}
                        </option>
                      ))}
                    </select>
                  </Field>
                  {chosen && <TrainingChart records={metrics} name={chosen} />}
                  <small>最多显示最近 2000 条记录；缺失值不补零。</small>
                  {latest && (
                    <details>
                      <summary>最新指标原始记录</summary>
                      <YamlView value={latest} name="latest-metric.yaml" />
                    </details>
                  )}
                </div>
              </details>
              <details className="training-disclosure">
                <summary>执行记录与提交信息</summary>
                <div className="padded">
                  <OperationStatus
                    operation={detail.operation}
                    onRefresh={() => refresh((n) => n + 1)}
                  />
                  <p>状态读取：Ray；指标与检查点：VeRL；采样关联：训练索引。</p>
                  {detail.job?.stop_requested && (
                    <p>
                      已请求停止；采样取消
                      {detail.job.sampling_cancelled ? "已确认" : "尚未确认"}。
                    </p>
                  )}
                </div>
              </details>
            </>
          )}
          {tab === "runs" && (
            <TrainingSampling key={id} id={id} revision={revision} />
          )}
          {tab === "checkpoints" && (
            <Panel title="已保存的检查点">
              <div className="padded">
                <p>
                  模型权重保存在训练共享目录；此处可复制位置或下载位置元数据。
                </p>
              </div>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>训练步数</th>
                      <th>保存位置</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...checkpoints]
                      .sort((a, b) => b.step - a.step)
                      .map((c) => (
                        <tr key={c.path}>
                          <td>
                            第 {c.step} 步
                            {c.path === lastCheckpoint?.path && (
                              <small>最新</small>
                            )}
                          </td>
                          <td>
                            <code className="training-path">{c.path}</code>
                          </td>
                          <td>
                            <div className="training-actions">
                              <CopyText value={c.path} label="复制路径" />
                              <Button
                                onClick={() =>
                                  download(
                                    `checkpoint-${c.step}.json`,
                                    JSON.stringify(c, null, 2),
                                  )
                                }
                              >
                                下载元数据
                              </Button>
                            </div>
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
              {!checkpoints.length && (
                <Empty
                  title={checkpointLabel}
                  detail="仅显示训练框架确认保存完成的检查点。"
                />
              )}
            </Panel>
          )}
          {tab === "logs" && (
            <Panel title="训练日志">
              {logError && <Notice tone="red">{logError}</Notice>}
              <pre className="terminal">
                {logs.join("") || "正在读取日志，尚无完整日志行。"}
              </pre>
            </Panel>
          )}
          {tab === "config" && (
            <Panel title="训练配置">
              <div className="padded">
                <dl className="training-config-grid">
                  <dt>模型</dt>
                  <dd>{modelPath}</dd>
                  <dt>数据集</dt>
                  <dd>
                    {String(dataset.id || "未记录")} /{" "}
                    {String(dataset.split || "未记录")}
                  </dd>
                  <dt>数据版本</dt>
                  <dd>{String(dataset.revision || "未记录")}</dd>
                  <dt>算法</dt>
                  <dd>{String(algorithm || "未记录")}</dd>
                  <dt>目标步数</dt>
                  <dd>{total || "未记录"}</dd>
                  <dt>训练批量</dt>
                  <dd>
                    {String(
                      object(detail.execution_config?.trainer.data)
                        .train_batch_size ?? "未记录",
                    )}
                  </dd>
                  <dt>学习率</dt>
                  <dd>
                    {String(
                      (object(
                        object(
                          detail.execution_config?.trainer.actor_rollout_ref,
                        ).actor,
                      ).optim &&
                        object(
                          object(
                            object(
                              detail.execution_config?.trainer
                                .actor_rollout_ref,
                            ).actor,
                          ).optim,
                        ).lr) ||
                        "未记录",
                    )}
                  </dd>
                </dl>
                <details className="training-disclosure">
                  <summary>完整任务配置 YAML</summary>
                  <YamlView value={detail.run} name="submitted-run.yaml" />
                </details>
                <details className="training-disclosure">
                  <summary>原始提交配方 YAML</summary>
                  <YamlView value={detail.trainer} name="submitted-verl.yaml" />
                </details>
                {detail.execution_config && (
                  <details className="training-disclosure">
                    <summary>实际启动配方 YAML</summary>
                    <p>
                      训练启动时保存的配方，包含合并的默认值与系统管理路径；不代表第三方框架全部展开配置。
                    </p>
                    <YamlView
                      value={detail.execution_config.trainer}
                      name="launch-verl.yaml"
                    />
                  </details>
                )}
              </div>
            </Panel>
          )}
        </>
      )}
      {showStop && (
        <Modal
          title="停止训练"
          onClose={() => !busy && setShowStop(false)}
          footer={
            <>
              <Button disabled={busy} onClick={() => setShowStop(false)}>
                返回
              </Button>
              <Button
                disabled={busy || !active || detail?.job?.stop_requested}
                onClick={async () => {
                  if (busy || !active) return;
                  setBusy(true);
                  setError("");
                  try {
                    const job = await api.stopTraining(id, cancelSampling);
                    setDetail((v) => v && { ...v, job });
                    setShowStop(false);
                  } catch (e) {
                    setError(message(e));
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                {busy ? "正在请求…" : "确认停止"}
              </Button>
            </>
          }
        >
          <p>请求后需等待训练进程实际停止。</p>
          <label className="training-check">
            <input
              type="checkbox"
              checked={cancelSampling}
              disabled={busy}
              onChange={(e) => setCancelSampling(e.target.checked)}
            />
            同时取消尚未完成的采样任务
          </label>
        </Modal>
      )}
      {showExport && (
        <Modal
          title="导出训练轨迹"
          onClose={() => !exporting && setShowExport(false)}
          footer={
            <>
              <Button disabled={exporting} onClick={() => setShowExport(false)}>
                关闭
              </Button>
              <Button
                disabled={exporting}
                onClick={async () => {
                  if (exporting) return;
                  setExporting(true);
                  setExportMessage("");
                  try {
                    const result = await api.exportTraining(
                      id,
                      exportAttachments,
                    );
                    const url = URL.createObjectURL(result.blob),
                      link = document.createElement("a");
                    link.href = url;
                    link.download = "uenv-training-results.zip";
                    link.click();
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                    setExportMessage(
                      result.partial
                        ? "已导出，存在不完整轨迹或失败项，详见 index.json。"
                        : "已导出当前结果快照。",
                    );
                  } catch (e) {
                    setExportMessage(message(e));
                  } finally {
                    setExporting(false);
                  }
                }}
              >
                {exporting ? "正在导出…" : "导出 ZIP"}
              </Button>
            </>
          }
        >
          <p>
            导出当前已保存的采样结果与轨迹；后续产生的结果不包含在本次导出中。
          </p>
          <label className="training-check">
            <input
              type="checkbox"
              checked={exportAttachments}
              disabled={exporting}
              onChange={(e) => setExportAttachments(e.target.checked)}
            />
            包含结果附件
          </label>
          {exportMessage && <Notice>{exportMessage}</Notice>}
        </Modal>
      )}
    </div>
  );
}
