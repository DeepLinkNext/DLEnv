import { useEffect, useRef, useState } from "react";
import * as api from "./api";
import { makeConfig, go, download } from "./domain";
import { PackagePicker } from "./Resources";
import { OperationStatus } from "./ResourceDelivery";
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
  SearchBox,
  Tabs,
  Trend,
  YamlView,
} from "./ui";

const message = (e: unknown) =>
  e instanceof Error ? e.message : "训练请求失败。";
const object = (value: api.Json | undefined): api.JsonObject =>
  value && typeof value === "object" && !Array.isArray(value) ? value : {};
const states: Record<api.TrainingJob["state"], string> = {
  PENDING: "Ray 排队中",
  RUNNING: "训练运行中",
  SUCCEEDED: "训练完成",
  FAILED: "训练失败",
  STOPPED: "已停止",
};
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
export function TrainingList() {
  const [offset, setOffset] = useState(0),
    [page, setPage] = useState<{
      trainings: api.TrainingSummary[];
      next_offset?: number;
    }>(),
    [error, setError] = useState(""),
    [revision, refresh] = useState(0);
  const { tokenRevision } = useStore();
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.listTrainings(offset, 20, controller.signal);
        if (!controller.signal.aborted) {
          setPage(value);
          setError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 5000);
    }
    setPage(undefined);
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [offset, revision, tokenRevision]);
  return (
    <Panel
      title="训练作业"
      extra={
        <Button variant="primary" onClick={() => go("/runs/training/new")}>
          创建训练
        </Button>
      }
    >
      <Notice>
        列表中的状态表示准备与提交进度。打开详情查询 Ray 实际执行状态、采样
        Run、指标及检查点。
      </Notice>
      {error && (
        <Notice tone="red">
          {error}
          <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
        </Notice>
      )}
      {page && (
        <>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>名称 / 作业 ID</th>
                  <th>训练模式</th>
                  <th>提交状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {page.trainings.map((item) => (
                  <tr key={item.operation.id}>
                    <td>
                      {item.name || item.operation.id}
                      <small>{item.operation.id}</small>
                    </td>
                    <td>{item.mode === "sync" ? "同步" : "全异步"}</td>
                    <td>
                      {api.operationStates[item.operation.state]}
                      {item.operation.error && (
                        <small>{item.operation.error}</small>
                      )}
                    </td>
                    <td>
                      <a href={"#" + trainPath(item.operation.id)}>
                        真实训练详情
                      </a>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!page.trainings.length && <Empty title="尚未创建训练作业" />}
          <div className="table-footer">
            <span>第 {Math.floor(offset / 20) + 1} 页</span>
            <div>
              <Button
                disabled={offset === 0}
                onClick={() => setOffset((v) => Math.max(0, v - 20))}
              >
                上一页
              </Button>
              <Button
                disabled={page.next_offset === undefined}
                onClick={() => setOffset(page.next_offset!)}
              >
                下一页
              </Button>
            </div>
          </div>
        </>
      )}
    </Panel>
  );
}

export function TrainingNew() {
  const { tokenRevision } = useStore();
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
  const [trainer, setTrainer] = useState<api.JsonObject>(),
    [search, setSearch] = useState(""),
    [offset, setOffset] = useState(0),
    [datasets, setDatasets] = useState<api.DatasetPage>(),
    [selectedDataset, setSelectedDataset] = useState("");
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [revision, refresh] = useState(0);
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
    setError("");
    api
      .getTrainingTemplate(mode, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setTrainer(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [mode, tokenRevision, revision]);
  useEffect(() => {
    const controller = new AbortController();
    setDatasets(undefined);
    api
      .listDatasets(search, offset, 20, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setDatasets(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [search, offset]);
  const modelPath = trainer
    ? object(object(trainer.actor_rollout_ref).model).path
    : "";
  return (
    <>
      <button className="back" onClick={() => go("/runs?type=training")}>
        返回训练列表
      </button>
      <PageHead
        title="创建训练"
        description="准备真实训练输入，经 Ray 启动仓库已有 VeRL 入口。"
      />
      <Notice>
        训练环境、Ray
        集群与共享目录由管理员配置。模型路径需在所有训练节点可见；节点上的
        AgentLoop 网关地址与 TLS 在 VeRL 配方中填写。
      </Notice>
      {error && (
        <Notice tone="red">
          {error}
          <Button disabled={busy} onClick={() => refresh((v) => v + 1)}>
            重新读取配方
          </Button>
        </Notice>
      )}
      {previousId && (
        <Panel title="恢复原训练请求">
          <div className="padded">
            <Notice>
              已记录请求 {previousId}。刷新只查询原请求，不会自动再次启动训练。
            </Notice>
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
      <Panel title="训练任务">
        <div className="padded form-grid">
          <Field label="名称">
            <input
              value={name}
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
      </Panel>
      <Panel title="选择真实数据划分">
        <div className="padded">
          <SearchBox
            value={search}
            onChange={(v) => {
              setSearch(v);
              setOffset(0);
            }}
            placeholder="搜索 Hub 数据集"
          />
          <Field label="Hub 固定数据版本">
            <select
              value={selectedDataset}
              disabled={busy}
              onChange={async (e) => {
                const row = datasets?.datasets.find(
                  (row) => api.datasetKey(row.dataset) === e.target.value,
                );
                if (!row) return;
                setBusy(true);
                setError("");
                try {
                  const manifest = await api.getDatasetManifest(row.dataset);
                  setRun((value) => ({
                    ...value,
                    dataset: { ...row.dataset },
                    dataset_package: manifest.dataset_package,
                  }));
                  setSelectedDataset(api.datasetKey(row.dataset));
                } catch (error) {
                  setError(message(error));
                } finally {
                  setBusy(false);
                }
              }}
            >
              <option value="">请选择</option>
              {datasets?.datasets.map((row) => (
                <option
                  key={api.datasetKey(row.dataset)}
                  value={api.datasetKey(row.dataset)}
                >
                  {row.dataset.id} / {row.dataset.split} {row.dataset.subset} ·{" "}
                  {row.dataset.revision}
                </option>
              ))}
            </select>
          </Field>
          <Button
            disabled={busy || !offset}
            onClick={() => setOffset((v) => Math.max(0, v - 20))}
          >
            上一页
          </Button>
          <Button
            disabled={busy || datasets?.next_offset === undefined}
            onClick={() => setOffset(datasets!.next_offset!)}
          >
            下一页
          </Button>
        </div>
      </Panel>
      <PackagePicker
        label="训练智能体"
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
      <Panel title="模型">
        <div className="padded">
          <Field
            label="共享模型路径"
            hint="同时写入 UEnv model.model_id 与 VeRL actor_rollout_ref.model.path。"
          >
            <input
              value={
                typeof modelPath === "string" && modelPath !== "???"
                  ? modelPath
                  : ""
              }
              disabled={!trainer || busy}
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
      </Panel>
      <Panel title="UEnv 任务配置">
        <div className="padded">
          <YamlView
            value={run}
            name="train-run.yaml"
            editable
            onApply={(value) => {
              try {
                setRun(runConfig(value));
                setError("");
              } catch (e) {
                setError(message(e));
              }
            }}
          />
          <Button
            disabled={busy}
            onClick={() => {
              try {
                localStorage.setItem(
                  "uenv-training-run-draft",
                  JSON.stringify(runConfig(run)),
                );
              } catch (e) {
                setError(message(e));
              }
            }}
          >
            保存任务配置草稿
          </Button>
        </div>
      </Panel>
      {trainer && (
        <Panel title="VeRL 配方">
          <div className="padded">
            <YamlView
              value={trainer}
              name={"verl-" + mode + ".yaml"}
              editable
              onApply={(value) => {
                if (
                  !value ||
                  typeof value !== "object" ||
                  Array.isArray(value)
                ) {
                  setError("VeRL 配方需要是对象。");
                  return;
                }
                setTrainer(value as api.JsonObject);
              }}
            />
          </div>
        </Panel>
      )}
      <Notice>
        数据读取器、AgentLoop、执行入口和输出目录由已有集成固定。可编辑配方中的训练参数；新增执行钩子或更换配置继承需要管理员更新受管配方。
      </Notice>
      <Button
        variant="primary"
        disabled={busy || !trainer || !!previousId}
        onClick={async () => {
          if (lock.current || !trainer || previousId) return;
          lock.current = true;
          setBusy(true);
          setError("");
          try {
            const body = { name, mode, run: runConfig(run), trainer },
              encoded = JSON.stringify(body);
            if (pending.current?.input !== encoded)
              pending.current = { input: encoded, id: crypto.randomUUID() };
            localStorage.setItem(pendingTrainingKey, pending.current.id);
            setPreviousId(pending.current.id);
            const op = await api.createTraining(body, pending.current.id);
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
    </>
  );
}

export function TrainingDetail({ id }: { id: string }) {
  const { tokenRevision } = useStore();
  const [detail, setDetail] = useState<api.TrainingDetails>(),
    [error, setError] = useState(""),
    [revision, refresh] = useState(0),
    [tab, setTab] = useState("metrics"),
    [busy, setBusy] = useState(false),
    [cancelSampling, setCancelSampling] = useState(true);
  const [exporting, setExporting] = useState(false),
    [exportAttachments, setExportAttachments] = useState(false),
    [exportMessage, setExportMessage] = useState("");
  const [metrics, setMetrics] = useState<api.MetricRecord[]>([]),
    [logs, setLogs] = useState<string[]>([]),
    [outputError, setOutputError] = useState(""),
    [checkpoints, setCheckpoints] = useState<api.Checkpoint[]>([]);
  const [runPage, setRunPage] = useState<{
      run_ids: string[];
      next_offset?: number;
    }>(),
    [runOffset, setRunOffset] = useState(0),
    [metric, setMetric] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.getTraining(id, controller.signal);
        if (!controller.signal.aborted) {
          setDetail(value);
          setError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 4000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, revision, tokenRevision]);
  useEffect(() => {
    if (detail?.operation.state === "running" || !detail) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>,
      offset = 0;
    setOutputError("");
    setMetrics([]);
    setLogs([]);
    async function load() {
      try {
        if (tab === "metrics") {
          const page = await api.getTrainingOutput(
            id,
            "metrics",
            offset,
            controller.signal,
          );
          offset = page.next_offset;
          if (!controller.signal.aborted)
            setMetrics((values) =>
              (page.reset ? page.records : [...values, ...page.records]).slice(
                -2000,
              ),
            );
        } else if (tab === "logs") {
          const page = await api.getTrainingOutput(
            id,
            "logs",
            offset,
            controller.signal,
          );
          offset = page.next_offset;
          if (!controller.signal.aborted)
            setLogs((values) =>
              (page.reset ? page.records : [...values, ...page.records]).slice(
                -2000,
              ),
            );
        } else if (tab === "checkpoints") {
          const value = await api.getTrainingCheckpoints(id, controller.signal);
          if (!controller.signal.aborted) setCheckpoints(value);
        } else if (tab === "runs") {
          const value = await api.getTrainingRuns(
            id,
            runOffset,
            controller.signal,
          );
          if (!controller.signal.aborted) setRunPage(value);
        }
        if (!controller.signal.aborted) setOutputError("");
      } catch (e) {
        if (!controller.signal.aborted) setOutputError(message(e));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 4000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, tab, runOffset, revision, tokenRevision, detail?.operation.state]);
  const metricNames = Array.from(
    new Set(
      metrics.flatMap((row) =>
        Object.entries(row.data)
          .filter(
            ([, value]) => typeof value === "number" && Number.isFinite(value),
          )
          .map(([key]) => key),
      ),
    ),
  ).sort();
  const chosen = metricNames.includes(metric) ? metric : metricNames[0];
  const values = metrics
    .map((row) => row.data[chosen])
    .filter(
      (value): value is number =>
        typeof value === "number" && Number.isFinite(value),
    );
  const active =
    detail?.job && ["PENDING", "RUNNING"].includes(detail.job.state);
  return (
    <>
      <button className="back" onClick={() => go("/runs?type=training")}>
        返回训练列表
      </button>
      <PageHead
        title={detail?.name || id}
        description="训练状态来自 Ray，指标和检查点来自 VeRL，采样 Run 来自 AgentLoop 索引。"
        actions={<Button onClick={() => refresh((v) => v + 1)}>刷新</Button>}
      />
      {error && <Notice tone="red">{error}</Notice>}
      {detail && (
        <>
          <OperationStatus
            operation={detail.operation}
            onRefresh={() => refresh((v) => v + 1)}
          />
          {detail.status_error && (
            <Notice tone="red">
              无法确认 Ray 当前状态：{detail.status_error}
              。这不代表训练失败或已经停止。
            </Notice>
          )}
          <div className="metrics four">
            <Metric
              label="Ray 状态"
              value={detail.job ? states[detail.job.state] : "尚未确认"}
              sub={detail.job?.stop_requested ? "已请求停止，等待实际终态" : ""}
            />
            <Metric
              label="模式"
              value={detail.mode === "sync" ? "同步" : "全异步"}
            />
            <Metric
              label="最近指标步"
              value={metrics.length ? metrics[metrics.length - 1].step : "—"}
            />
            <Metric
              label="已确认采样取消"
              value={detail.job?.sampling_cancelled ? "是" : "—"}
            />
          </div>
          <Panel title="停止训练">
            <div className="padded">
              <label>
                <input
                  type="checkbox"
                  checked={cancelSampling}
                  disabled={busy}
                  onChange={(e) => setCancelSampling(e.target.checked)}
                />
                训练终止后，同时取消未完成的采样 Run
              </label>
              <Button
                disabled={busy || !active || detail.job?.stop_requested}
                onClick={async () => {
                  if (busy) return;
                  setBusy(true);
                  setError("");
                  try {
                    const job = await api.stopTraining(id, cancelSampling);
                    setDetail((value) => value && { ...value, job });
                    refresh((v) => v + 1);
                  } catch (e) {
                    setError(message(e));
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                请求停止
              </Button>
            </div>
          </Panel>
          <Panel title="导出训练轨迹">
            <div className="padded">
              <label>
                <input
                  type="checkbox"
                  checked={exportAttachments}
                  disabled={exporting}
                  onChange={(e) => setExportAttachments(e.target.checked)}
                />
                包含结果附件
              </label>
              <Button
                disabled={exporting || detail.operation.state === "running"}
                onClick={async () => {
                  if (exporting) return;
                  setExporting(true);
                  setExportMessage("");
                  try {
                    const result = await api.exportTraining(
                      id,
                      exportAttachments,
                    );
                    const url = URL.createObjectURL(result.blob);
                    const link = document.createElement("a");
                    link.href = url;
                    link.download = "uenv-training-results.zip";
                    link.click();
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                    setExportMessage(
                      result.partial
                        ? "已导出读取时的结果快照，存在不完整轨迹或失败项，请查看 index.json。"
                        : "已导出读取时的结果快照；后续产生的采样 Run 不包含在本次导出中。",
                    );
                  } catch (e) {
                    setExportMessage(message(e));
                  } finally {
                    setExporting(false);
                  }
                }}
              >
                {exporting ? "正在导出…" : "导出真实训练轨迹"}
              </Button>
              {exportMessage && <Notice>{exportMessage}</Notice>}
            </div>
          </Panel>
          <Tabs
            value={tab}
            onChange={setTab}
            items={[
              { id: "metrics", label: "训练指标" },
              { id: "runs", label: "采样 Run" },
              { id: "checkpoints", label: "检查点" },
              { id: "logs", label: "日志" },
              { id: "config", label: "提交配置" },
            ]}
          />
          {outputError && <Notice tone="red">{outputError}</Notice>}
          {tab === "metrics" && (
            <Panel title="VeRL 原生指标">
              <div className="padded">
                {!metrics.length ? (
                  <Empty title="尚无指标记录" detail="不补造零值或固定曲线。" />
                ) : (
                  <>
                    <Field label="指标名称">
                      <select
                        value={chosen}
                        onChange={(e) => setMetric(e.target.value)}
                      >
                        {metricNames.map((name) => (
                          <option key={name}>{name}</option>
                        ))}
                      </select>
                    </Field>
                    {values.length > 1 && <Trend values={values} />}
                    <p>
                      最多展示最近 2000 条记录；步数与指标保留 VeRL 原始字段。
                    </p>
                    <YamlView
                      value={metrics[metrics.length - 1]}
                      name="latest-metric.yaml"
                    />
                  </>
                )}
              </div>
            </Panel>
          )}
          {tab === "runs" && (
            <Panel title="真实采样批次">
              <div className="padded">
                {runPage?.run_ids.map((run) => (
                  <p key={run}>
                    <a href={"#/runs/" + encodeURIComponent(run)}>{run}</a>
                  </p>
                ))}
                {!runPage?.run_ids.length && (
                  <Empty title="暂无采样 Run 索引" />
                )}
                <Button
                  disabled={!runOffset}
                  onClick={() => setRunOffset((v) => Math.max(0, v - 100))}
                >
                  上一页
                </Button>
                <Button
                  disabled={runPage?.next_offset === undefined}
                  onClick={() => setRunOffset(runPage!.next_offset!)}
                >
                  下一页
                </Button>
              </div>
            </Panel>
          )}
          {tab === "checkpoints" && (
            <Panel title="已完成保存的检查点">
              <div className="padded">
                {checkpoints.map((checkpoint) => (
                  <p key={checkpoint.path}>
                    步 {checkpoint.step} · <code>{checkpoint.path}</code>
                    <Button
                      onClick={() =>
                        download(
                          "checkpoint-" + checkpoint.step + ".json",
                          JSON.stringify(checkpoint, null, 2),
                        )
                      }
                    >
                      下载位置元数据
                    </Button>
                  </p>
                ))}
                {!checkpoints.length && (
                  <Empty title="尚无已完成保存的检查点" />
                )}
                <Notice>
                  模型权重仍保存在训练共享目录，不复制到 Web。列表受 VeRL
                  保存完成标记约束。
                </Notice>
              </div>
            </Panel>
          )}
          {tab === "logs" && (
            <Panel title="训练驱动日志">
              <pre className="terminal">
                {logs.join("") || "尚无完整日志行。"}
              </pre>
            </Panel>
          )}
          {tab === "config" && (
            <>
              <YamlView value={detail.run} name="submitted-run.yaml" />
              <YamlView value={detail.trainer} name="submitted-verl.yaml" />
            </>
          )}
        </>
      )}
    </>
  );
}
