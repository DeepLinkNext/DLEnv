import { getWorkerPage } from "./api";
import type { WorkerStatus, WorkerPage } from "./api";
import { useEffect, useState } from "react";
import { number } from "./domain";
import {
  Button,
  Empty,
  Metric,
  Modal,
  Notice,
  PageHead,
  Panel,
  SearchBox,
  Field,
  YamlView,
} from "./ui";
export function Cluster() {
  const [snapshot, setSnapshot] = useState<WorkerPage | null>(null);
  const [search, setSearch] = useState(""),
    [filter, setFilter] = useState("all");
  const workers = snapshot?.workers;
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<WorkerStatus | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    setError("");
    setLoading(true);
    getWorkerPage(search, filter, page * 20, 20, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          setSnapshot(value);
          setSelected((previous) => previous
            ? value.workers.find((worker) => worker.registration.worker_id === previous.registration.worker_id) ?? null
            : null);
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted)
          setError(error instanceof Error ? error.message : "集群状态查询失败");
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
          timer = window.setTimeout(() => setRefresh((v) => v + 1), 5000);
        }
      });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [refresh, search, filter, page]);
  const state = (worker: WorkerStatus) => ({
    missing_heartbeat: "尚无心跳",
    offline: "离线",
    draining: "排空中",
    ready: "就绪",
    unready: "未就绪",
  })[worker.state];
  const updated = (worker: WorkerStatus) =>
    worker.heartbeat && worker.seen_at_ms
      ? new Date(worker.seen_at_ms).toLocaleString("zh-CN")
      : "—";
  return (
    <>
      <PageHead
        title="集群"
        description="查看 Worker 在线状态与可调度容量，每 5 秒自动刷新。"
        actions={
          <Button disabled={loading} onClick={() => setRefresh((v) => v + 1)}>
            刷新
          </Button>
        }
      />
      <div className="cluster-filters">
        <SearchBox
          value={search}
          onChange={(value) => {
            setSearch(value);
            setPage(0);
          }}
          placeholder="搜索 Worker ID"
        />
        <Field label="节点状态">
          <select
            value={filter}
            onChange={(e) => {
              setFilter(e.target.value);
              setPage(0);
            }}
          >
            <option value="all">全部</option>
            <option value="online">在线</option>
            <option value="ready">就绪</option>
            <option value="unready">不可调度</option>
            <option value="draining">排空中</option>
            <option value="offline">离线</option>
            <option value="missing_heartbeat">尚无心跳</option>
          </select>
        </Field>
      </div>
      {loading && <p role="status">正在查询 Worker…</p>}
      {error && (
        <Notice>
          {error}
          <Button onClick={() => setRefresh((v) => v + 1)}>重试</Button>
        </Notice>
      )}
      {snapshot && workers && (
        <>
          <div className="metrics four">
            <Metric
              label="已注册 Worker"
              value={number(snapshot.total_workers)}
            />
            <Metric label="在线 Worker" value={number(snapshot.online_workers)} />
            <Metric label="可调度槽位总量" value={number(snapshot.ready_capacity)} />
            <Metric
              label="离线 Worker"
              value={number(snapshot.offline_workers)}
            />
          </div>
          <Panel>
            <div className="table-wrap">
              <table aria-label="真实 Worker 状态">
                <thead>
                  <tr>
                    <th>Worker / 地址</th>
                    <th>状态</th>
                    <th>配置槽位 / 心跳报告空闲</th>
                    <th>未释放预约</th>
                    <th>最近心跳接收时间</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {workers.map((worker) => (
                    <tr key={worker.registration.worker_id}>
                      <td>
                        {worker.registration.worker_id}
                        <small className="cell-sub">
                          {worker.registration.endpoint}
                        </small>
                      </td>
                      <td>{state(worker)}</td>
                      <td>
                        {number(worker.registration.capacity)} /{" "}
                        {worker.heartbeat && worker.state !== "offline"
                          ? number(worker.heartbeat.available_slots)
                          : "—"}
                      </td>
                      <td>{number(worker.reservations.length)}</td>
                      <td>{updated(worker)}</td>
                      <td>
                        <Button onClick={() => setSelected(worker)}>
                          详情
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!workers.length && <Empty title="没有符合条件的 Worker" />}
            <div className="table-footer">
              <span>
                匹配 {number(snapshot.matched_count)} 个 · 第 {page + 1} 页
              </span>
              <div>
                <Button
                  disabled={page === 0}
                  onClick={() => setPage((v) => v - 1)}
                >
                  上一页
                </Button>
                <Button
                  disabled={snapshot.next_offset === undefined}
                  onClick={() => setPage((v) => v + 1)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </Panel>
        </>
      )}
      {selected && (
        <Modal
          wide
          title={selected.registration.worker_id}
          onClose={() => setSelected(null)}
        >
          <YamlView value={selected} name="worker-status.yaml" />
        </Modal>
      )}
    </>
  );
}
