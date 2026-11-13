import { useEffect, useState } from "react";
import { Copy } from "lucide-react";
import * as api from "./api";
import { runDisplay, stateNames } from "./domain";
import { Badge, Button, Empty, Notice, Panel, Progress, SearchBox } from "./ui";

// Server owns grouping, filtering, execution facts and persisted training observations.
const object = (v: api.Json | undefined): api.JsonObject => v && typeof v === "object" && !Array.isArray(v) ? v : {};
const errorText = (e: unknown) => e instanceof Error ? e.message : "读取失败";
const aborted = (e: unknown) => e instanceof Error && e.name === "AbortError";
const trainPath = (id: string) => "#/runs/training/" + encodeURIComponent(id);
export interface RunListItem {
  key: string;
  id: string;
  name: string;
  kind: "training" | "run";
  purpose: string;
  config?: api.JsonObject;
  status: string;
  statusLabel: string;
  mode?: string;
  progress?: { value: number; total?: number; unit: string };
  outcome: string;
  outcomeDetail?: string;
  attention?: string;
  time?: number;
  timeLabel?: string;
  samplingCount?: number;
  datasetCount?: number;
}
export function catalogItem(item: api.CatalogItem): RunListItem {
  const r = item.record;
  const training = "training" in r ? r.training : undefined;
  const metadata = "run" in r ? r.run : r.training;
  const observation = r.observation;
  const metrics = observation?.metrics;
  const statusLabels: Record<string, string> = {preparing:"准备中", queued:"排队", dispatched:"已派发", running:"训练中", completed:"已完成", failed:"失败", timeout:"超时", cancelled:"已取消", cancel_requested:"停止中", unknown:"待确认"};
  const results = item.results;
  const outcome = training ? metrics?.mean_reward === undefined ? "尚无奖励记录" : `平均奖励 ${metrics.mean_reward.toFixed(4)}`
    : results.judged ? `评分通过 ${results.passed} / ${results.judged}`
    : results.mean_reward !== undefined ? `平均奖励 ${results.mean_reward.toFixed(4)}`
    : results.trajectories ? `轨迹 ${results.trajectories} 条` : "尚无结果";
  return { key: r.target.kind + ":" + r.target.id, id: r.target.id, kind:r.target.kind,
    name: metadata.name, purpose:item.purpose, config:{purpose:item.purpose, dataset:metadata.datasets[0] ? {...metadata.datasets[0]} : {}, dataset_package:{...metadata.dataset_package}},
    status:item.state, statusLabel:statusLabels[item.state] || stateNames[item.state] || item.state,
    mode:training ? training.mode === "sync" ? "同步" : "异步" : undefined,
    progress:training ? metrics ? {value:metrics.step,total:training.total_steps,unit:"步"} : undefined
      : {value:item.ended,total:"run" in r ? r.run.planned_episodes : undefined,unit:"条任务"},
    outcome, outcomeDetail:results.score_errors ? `评分错误 ${results.score_errors}` : undefined,
    attention:item.stale ? "状态暂未更新，当前显示上次确认的结果。" : undefined,
    time:observation?.finished_at_ms || observation?.started_at_ms || r.created_at_ms,
    timeLabel:observation?.finished_at_ms ? "结束" : observation?.started_at_ms ? "启动" : "登记",
    samplingCount:item.sampling_runs, datasetCount:metadata.datasets.length };
}

export function RunListRow({ item }: { item: RunListItem }) {
  const [copied, setCopied] = useState(false),
    [copyError, setCopyError] = useState("");
  const config = item.config || {},
    display = runDisplay(config);
  const dataset = object(config.dataset),
    component = object(config.dataset_package);
  const purpose =
    item.purpose === "training" && item.kind === "run"
      ? "训练采样"
      : display.purpose;
  const label = item.kind === "training" ? "训练" : purpose;
  const href =
    item.kind === "training"
      ? trainPath(item.id)
      : "#/runs/" + encodeURIComponent(item.id);
  const name = item.name || `${label} · ${display.dataset}`;
  const configPending = !item.config && !item.attention;
  return (
    <tr>
      <td className="run-name-cell">
        <a className="run-name" href={href} title={name}>
          {configPending && !item.name ? "正在读取运行详情…" : name}
        </a>
        <div className="run-id-line">
          <span title={item.id}>{item.id}</span>
          <button
            className="copy-run-id"
            aria-label={`复制 ID ${item.id}`}
            title={copied ? "已复制" : "复制完整 ID"}
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(item.id);
                setCopied(true);
                setCopyError("");
              } catch {
                setCopyError("复制失败，请选中 ID 复制");
              }
            }}
          >
            <Copy size={12} />
          </button>
          {copied && <small role="status">已复制</small>}
        </div>
        {copyError && <small role="status">{copyError}</small>}
        {item.kind === "training" && (
          <a className="run-secondary-link" href={href + "?tab=runs"}>
            采样记录
            {item.samplingCount === undefined
              ? ""
              : ` · ${item.samplingCount} 批`}
          </a>
        )}
        {item.purpose === "training" && item.kind === "run" && (
          <small>未关联训练作业</small>
        )}
      </td>
      <td>
        <span className={`run-purpose ${item.purpose}`}>{label}</span>
        {item.mode && <small>{item.mode}</small>}
      </td>
      <td className="run-dataset-cell">
        {(item.datasetCount || 0) > 1 && <small>共 {item.datasetCount} 个数据划分，详情查看完整配置</small>}
        <span title={display.dataset}>
          {configPending
            ? "读取中…"
            : dataset.id
              ? String(dataset.id)
              : "数据版本未记录"}
        </span>
        <small>
          {configPending
            ? ""
            : dataset.id
              ? [dataset.split, dataset.subset].filter(Boolean).join(" · ") ||
                "划分未记录"
              : "仅保存了数据集包"}
        </small>
        {dataset.revision && (
          <small title={String(dataset.revision)}>
            版本{" "}
            {String(dataset.revision)
              .replace(/^sha256:/, "")
              .slice(0, 12)}
            …
          </small>
        )}
        {component.id && (
          <small title={`${component.id}@${component.version || "未知版本"}`}>
            包 {String(component.id).replace(/^datasets\//, "")} ·{" "}
            {String(component.version || "未知版本")}
          </small>
        )}
      </td>
      <td>
        <Badge value={item.status} label={item.statusLabel || undefined} />
        {item.attention && (
          <details className="run-read-error">
            <summary>读取提示</summary>
            {item.attention}
          </details>
        )}
      </td>
      <td className="run-progress-cell">
        {item.progress ? (
          <>
            <span>
              {item.progress.value.toLocaleString()}
              {item.progress.total !== undefined
                ? ` / ${item.progress.total.toLocaleString()}`
                : ""}{" "}
              {item.progress.unit}
            </span>
            {item.progress.total !== undefined && item.progress.total > 0 && (
              <Progress
                value={item.progress.value}
                total={item.progress.total}
                label={false}
              />
            )}
            {item.kind === "run" && <small>已结束任务（含异常终止）</small>}
            {item.kind === "training" && (
              <small>
                {item.progress.total === undefined
                  ? "总步数未记录"
                  : "训练步数"}
              </small>
            )}
          </>
        ) : (
          <>
            <span>尚无步数记录</span>
            <small>等待训练指标</small>
          </>
        )}
      </td>
      <td className="run-outcome-cell">
        <span>{item.outcome}</span>
        {item.outcomeDetail && <small>{item.outcomeDetail}</small>}
      </td>
      <td className="run-time-cell">
        {item.time ? (
          <>
            <time dateTime={new Date(item.time).toISOString()}>
              {new Date(item.time).toLocaleString("zh-CN", {
                month: "2-digit",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
                hour12: false,
              })}
            </time>
            <small>{item.timeLabel}</small>
          </>
        ) : (
          <small>未记录</small>
        )}
      </td>
      <td>
        <a href={href}>详情</a>
      </td>
    </tr>
  );
}

export function RunList({
  trainingEnabled,
  tokenRevision,
  revision,
}: {
  trainingEnabled: boolean;
  tokenRevision: number;
  revision: number;
}) {
  const [catalog, setCatalog] = useState<api.CatalogPage>(),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(true);
  const [search, setSearch] = useState(""),
    [purpose, setPurpose] = useState(""),
    [status, setStatus] = useState(""),
    [sort, setSort] = useState("newest"),
    [page, setPage] = useState(0);
  useEffect(() => {
    setCatalog(undefined);
  }, [trainingEnabled, tokenRevision]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      setLoading(true);
      try {
        const value = await api.listCatalog({offset:page*20, limit:20, sort, search, purpose, state:status}, controller.signal);
        if (!controller.signal.aborted) {
          setCatalog(value);
          setError("");
        }
      } catch (e) {
        if (!aborted(e)) setError(errorText(e));
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
          timer = setTimeout(load, 15000);
        }
      }
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [
    trainingEnabled,
    tokenRevision,
    revision,
    search,
    purpose,
    status,
    sort,
    page,
  ]);
  useEffect(() => setPage(0), [search, purpose, status, sort]);
  const filtered = (catalog?.items || []).map(catalogItem);
  const lastPage = Math.max(0, Math.ceil((catalog?.total || 0) / 20) - 1), currentPage = page;
  return (
    <>
      <div className="run-list-filters">
        <SearchBox
          value={search}
          onChange={setSearch}
          placeholder="搜索名称、ID 或数据集"
        />
        <label>
          任务类型
          <select
            aria-label="任务类型"
            value={purpose}
            onChange={(e) => setPurpose(e.target.value)}
          >
            <option value="">全部类型</option>
            <option value="training">训练</option>
            <option value="evaluation">评测</option>
            <option value="trajectory_collection">轨迹采集</option>
          </select>
        </label>
        <label>
          执行状态
          <select
            aria-label="执行状态"
            value={status}
            onChange={(e) => setStatus(e.target.value)}
          >
            <option value="">全部状态</option>
            <option value="preparing">准备中</option><option value="queued">排队</option>
            <option value="dispatched">已派发</option><option value="running">训练中</option>
            <option value="pause_requested">暂停中</option>
            <option value="paused">已暂停</option>
            <option value="resuming">恢复中</option>
            <option value="completed">已完成</option>
            <option value="failed">失败</option>
            <option value="timeout">超时</option>
            <option value="cancel_requested">取消 / 停止中</option>
            <option value="cancelled">已取消 / 已停止</option>
            <option value="unknown">待确认</option>
          </select>
        </label>
        <label>
          排序
          <select
            aria-label="运行排序"
            value={sort}
            onChange={(e) => setSort(e.target.value)}
          >
            <option value="newest">最近提交 / 启动优先</option>
            <option value="oldest">较早提交 / 启动优先</option>
            <option value="name">名称</option>
          </select>
        </label>
      </div>
      <div className="run-list-summary" aria-live="polite">
        <span>
          {catalog
            ? `${catalog.total} 条运行 · 训练采样请在训练详情中查看`
            : error ? "运行记录暂时不可用" : "正在汇总运行与训练状态…"}
        </span>
        <span>{loading ? "正在刷新当前页…" : "每 15 秒更新"}</span>
      </div>
      {error && (
        <Notice tone="red">
          {error} {catalog ? "以下为上次读取的记录。" : ""}
        </Notice>
      )}
      <Panel className="run-list-panel">
        <div className="table-wrap">
          <table className="run-list-table">
            <thead>
              <tr>
                <th>名称 / ID</th>
                <th>类型</th>
                <th>数据集</th>
                <th>实际状态</th>
                <th>进度</th>
                <th>结果摘要</th>
                <th>提交 / 启动 / 结束</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered

                .map((item) => (
                  <RunListRow key={item.key} item={item} />
                ))}
            </tbody>
          </table>
        </div>
        {!filtered.length && (
          <Empty
            title={error && !catalog ? "运行记录加载失败" : loading ? "正在读取运行记录…" : "没有符合条件的运行"}
            detail={
              error && !catalog ? "连接恢复后会自动重试，也可点击刷新。" : loading ? "正在读取当前页的状态、进度和结果摘要。" : undefined
            }
          />
        )}
        <div className="wizard-footer">
          <Button
            disabled={!currentPage}
            onClick={() => setPage(currentPage - 1)}
          >
            上一页
          </Button>
          <span>
            第 {currentPage + 1} / {lastPage + 1} 页
          </span>
          <Button
            disabled={currentPage >= lastPage}
            onClick={() => setPage(currentPage + 1)}
          >
            下一页
          </Button>
        </div>
      </Panel>
    </>
  );
}
