import { useEffect, useState } from "react";
import * as api from "./api";
import { go, download } from "./domain";
import { OperationStatus } from "./ResourceDelivery";
import { trainingStatus, summarizeResults, stateNames } from "./domain";
import { useStore } from "./store";
import {
  Badge,
  Button,
  Empty,
  Field,
  Metric,
  Notice,
  Panel,
  Tabs,
  Modal,
  Progress,
  YamlView,
} from "./ui";

const message = (e: unknown) =>
  e instanceof Error ? e.message : "训练请求失败。";
const object = (value: api.Json | undefined): api.JsonObject =>
  value && typeof value === "object" && !Array.isArray(value) ? value : {};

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
    if (!detail?.local_execution) void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, outputsReady, revision, tokenRevision, detail?.local_execution]);
  useEffect(() => {
    if (tab !== "logs" || !outputsReady || detail?.local_execution) return;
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
  const slime = detail?.framework === "slime";
  const cleanupPending = !detail?.local_execution && detail?.job?.resources_released === false;
  const slimeConfig = object(detail?.execution_config?.trainer.slime);
  const latest = metrics[metrics.length - 1],
    reward = latest?.data[slime ? "rollout/raw_reward" : "critic/rewards/mean"];
  const progressStep = latest && (slime && !detail?.local_execution
    ? Math.max(-1, ...metrics.filter(row => finite(row.data["train/grad_norm"])).map(row => row.step)) + 1
    : latest.step);
  const target = slime ? slimeConfig.num_rollout : object(
    detail?.execution_config?.trainer.trainer,
  ).total_training_steps;
  const total = finite(target) && target > 0 ? target : undefined;
  const lastCheckpoint = [...checkpoints].sort((a, b) => b.step - a.step)[0];
  const dataset = object(detail?.run.dataset),
    model = object(
      object(detail?.execution_config?.trainer.actor_rollout_ref).model,
    );
  const modelPath = String(
    (slime ? slimeConfig.hf_checkpoint : model.path) || object(detail?.run.model).model_id || "未记录模型",
  );
  const algorithm = slime ? slimeConfig.advantage_estimator : object(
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
      {detail?.local_execution && <Notice>训练在你的 GPU 机器上运行。平台显示状态、最近一次指标和采样结果；完整日志与检查点保存在本机输出目录，轨迹可从采样记录逐项导出。</Notice>}
      {detail?.local_execution && detail.job?.resources_released === false && <Notice tone="red">本机资源尚未确认释放，请在训练机器查看输出目录中的清理错误。</Notice>}
      {detail?.local_execution && !!detail.attempts?.length && <section className="panel">
        <h3>执行尝试</h3>
        <table><thead><tr><th>尝试</th><th>恢复起点</th><th>最近上报步数</th><th>状态</th></tr></thead>
          <tbody>{detail.attempts.map(a => <tr key={a.request.attempt_id}>
            <td>{a.request.attempt_id}{a.request.attempt_id === detail.current_attempt_id ? "（当前）" : ""}</td>
            <td>{a.request.checkpoint_step === undefined ? "首次启动" : `检查点 ${a.request.checkpoint_step}`}</td>
            <td>{a.observation?.metrics?.step ?? "尚未上报"}</td><td>{stateNames[a.observation?.state || "unknown"] || "待确认"}</td>
          </tr>)}</tbody></table>
        {!slime && <><p className="muted">原进程结束后，在 GPU 机器上用原输出目录和检查点恢复；每次恢复使用新的输出目录。</p>
        <code>uenv training resume --from-directory ./results/previous --checkpoint ./results/previous/checkpoints/global_step_10 --output ./results/resumed</code></>}
      </section>}
      {detail && !detail.local_execution && !detail.execution_config && (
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
          <Button disabled={!outputsReady || detail?.local_execution} onClick={() => setShowExport(true)}>
            导出轨迹
          </Button>
          {(active || cleanupPending) && (
            <Button
              disabled={busy || (detail?.job?.stop_requested && !cleanupPending)}
              onClick={() => setShowStop(true)}
            >
              {cleanupPending && !active ? "清理所属资源" : detail?.job?.stop_requested ? "停止中…" : "停止训练"}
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
              状态暂未更新，当前显示上次确认的结果：{detail.observation_error}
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
                    ? `${progressStep}${total ? ` / ${total}` : ""} 步`
                    : metricsLoaded
                      ? "尚无步数"
                      : "读取中…"
                }
                sub={
                  latest && total ? (
                    <Progress value={progressStep!} total={total} label={false} />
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
              ].filter(item => !detail.local_execution || !["checkpoints", "logs"].includes(item.id))}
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
                  <small>显示最近 2000 条记录；暂无数据的时段留空。</small>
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
                  <dt>训练框架</dt><dd>{detail.framework || "历史未记录"}</dd>
                  <dt>算法</dt>
                  <dd>{String(algorithm || "未记录")}</dd>
                  <dt>目标步数</dt>
                  <dd>{total || "未记录"}</dd>
                  <dt>训练批量</dt>
                  <dd>
                    {String(
                      (slime ? slimeConfig.global_batch_size : object(detail.execution_config?.trainer.data)
                        .train_batch_size) ?? "未记录",
                    )}
                  </dd>
                  <dt>学习率</dt>
                  <dd>
                    {String(
                      (slime ? slimeConfig.lr : object(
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
          title={cleanupPending && !active ? "清理所属资源" : "停止训练"}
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
              disabled={busy || detail?.local_execution}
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
