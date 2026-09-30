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
    setError("");
    setLoading(true);
    setSnapshot(null);
    setSelected(null);
    getWorkerPage(search, filter, page * 20, 20, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          setSnapshot(value);
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted)
          setError(error instanceof Error ? error.message : "集群状态查询失败");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [refresh, search, filter, page]);
  const state = (worker: WorkerStatus) =>
    worker.draining
      ? "排空中"
      : worker.ready === true
        ? "就绪"
        : !worker.heartbeat
          ? "尚无心跳"
          : worker.heartbeat.preparation_ready === false
            ? "资源未准备就绪"
            : "未就绪";
  const updated = (worker: WorkerStatus) =>
    worker.heartbeat && worker.seen_at_ms
      ? new Date(worker.seen_at_ms).toLocaleString("zh-CN")
      : "—";
  return (
    <>
      <PageHead
        title="集群"
        description="直接读取 Server 保存的 Worker 状态，页面只读。"
        actions={
          <Button disabled={loading} onClick={() => setRefresh((v) => v + 1)}>
            刷新
          </Button>
        }
      />
      <Notice>
        Server 按节点 ID
        稳定排序并分页；顶部汇总覆盖全部节点，不受筛选影响。就绪不等于有空闲槽位，资源启用由资源页调用安装器处理。
      </Notice>
      <div className="form-grid">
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
            <option value="ready">就绪</option>
            <option value="unready">未就绪</option>
            <option value="draining">排空中</option>
          </select>
        </Field>
      </div>
      {loading && <p role="status">正在查询 Worker…</p>}
      {error && (
        <Notice>
          {error} 请确认 uenv-web 配置了正确的 --metrics-endpoint；此处不是
          Server 的任务端口。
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
            <Metric label="已确认就绪" value={number(snapshot.ready_workers)} />
            <Metric label="注册槽位总量" value={number(snapshot.capacity)} />
            <Metric
              label="尚无心跳"
              value={number(snapshot.missing_heartbeat)}
            />
          </div>
          <Panel>
            <div className="table-wrap">
              <table aria-label="真实 Worker 状态">
                <thead>
                  <tr>
                    <th>Worker / 地址</th>
                    <th>状态</th>
                    <th>注册槽位 / 最近心跳空闲</th>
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
                        {worker.heartbeat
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
          <Notice>
            组件和数据版本保留原始身份及摘要。此接口不提供组件分类元数据，页面不会凭名称猜测类型。最近心跳空闲量不是调度器扣除全部预约后的可接单量。
          </Notice>
          <YamlView value={selected} name="worker-status.yaml" />
        </Modal>
      )}
    </>
  );
}
