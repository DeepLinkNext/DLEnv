import { getWorkers } from "./api";
import type { WorkerStatus } from "./api";
import { Activity, CheckCircle2, HardDrive, Server } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { WorkerTable, SlotUsage } from "./Workers";
import { useStore } from "./store";
import { WorkerResource, resourceKey, number } from "./domain";
import { Badge, Button, Empty, Metric, Modal, Notice, PageHead, Panel, Tabs, YamlView } from "./ui";
function ClusterPreview() {
  const { workers, runs } = useStore();
  const query = new URLSearchParams(location.hash.split("?")[1]);
  const sourceRun = runs.find((r) => r.id === query.get("run"));
  const requestedBackend = query.get("backend") || "all";
  const backend = ["all", "process", "docker", "podman"].includes(
    requestedBackend,
  )
    ? requestedBackend
    : "all";
  const summary = useMemo(
    () =>
      workers.reduce(
        (total, w) => ({
          ready: total.ready + (w.state === "ready" ? 1 : 0),
          capacity: total.capacity + w.capacity,
          used: total.used + w.capacity - w.available,
          attention: total.attention + (w.state !== "ready" ? 1 : 0),
        }),
        { ready: 0, capacity: 0, used: 0, attention: 0 },
      ),
    [workers],
  );
  const [selected, setSelected] = useState("");
  const worker = workers.find((w) => w.id === selected);
  return (
    <>
      <PageHead
        title="集群"
        description="查看节点状态和已启用资源。从数据集、智能体或工具列表选择资源，在 Worker 启用。"
      />
      <div className="metrics four cluster-metrics">
        <Metric
          label="已注册 Worker"
          value={number(workers.length)}
          icon={<Server size={17} />}
          sub="当前演示快照"
        />
        <Metric
          label="就绪 Worker"
          value={number(summary.ready)}
          icon={<CheckCircle2 size={17} />}
          sub="就绪不等于存在空位"
          color="teal"
        />
        <Metric
          label="总并发槽位"
          value={
            <span title={number(summary.capacity)}>
              {new Intl.NumberFormat("zh-CN", {
                notation: "compact",
                maximumFractionDigits: 1,
              }).format(summary.capacity)}
            </span>
          }
          icon={<HardDrive size={17} />}
          sub={`已用 ${number(summary.used)} / 共 ${number(summary.capacity)}`}
        />
        <Metric
          label="需关注节点"
          value={number(summary.attention)}
          icon={<Activity size={17} />}
          sub="排空中或状态超时"
          color="orange"
        />
      </div>
      {sourceRun && (
        <Notice>
          来自运行：{sourceRun.name}
          。以下按后端能力筛选，不代表完整调度检查或实际分配结果。{" "}
          <a
            className="text-link"
            href={`#/runs/${sourceRun.id}?tab=resources`}
          >
            返回运行资源
          </a>
        </Notice>
      )}
      <Panel>
        <WorkerTable
          workers={workers}
          initialBackend={backend}
          onOpen={setSelected}
        />
      </Panel>
      {worker && (
        <Modal
          wide
          title={worker.id}
          onClose={() => setSelected("")}
          footer={<Button onClick={() => setSelected("")}>关闭</Button>}
        >
          <div className="review-grid">
            {[
              ["主机", worker.host],
              ["槽位总量", number(worker.capacity)],
              [
                "资源容量",
                `${number(worker.cpu)} CPU · ${number(worker.memory)} GiB`,
              ],
              ["最近更新", worker.seen],
              ["预留", String(worker.reserved)],
              ["后端", worker.backend.join(", ")],
            ].map(([k, v]) => (
              <div key={k}>
                <small>{k}</small>
                <b>{v}</b>
              </div>
            ))}
          </div>
          <SlotUsage worker={worker} />
          <h3 className="worker-detail-resources-title">已准备组件</h3>
          <div className="worker-resource-groups">
            {(
              [
                ["dataset", "数据集"],
                ["agent", "智能体"],
                ["tool", "工具"],
                ["unknown", "未识别的旧记录"],
              ] as const
            ).map(([kind, label]) => {
              const resources = worker.components.filter(
                (r) => r.kind === kind,
              );
              if (kind === "unknown" && !resources.length) return null;
              return (
                <section key={kind}>
                  <h4>
                    {label}
                    <span className="muted">{resources.length}</span>
                  </h4>
                  {resources.length ? (
                    <ul>
                      {resources.map((r: WorkerResource) => (
                        <li key={resourceKey(r)}>
                          <span>{r.id}</span>
                          {r.version && <code>{r.version}</code>}
                          {r.data ? (
                            <small>
                              {r.data.id} · {r.data.split}
                              {r.data.subset ? ` / ${r.data.subset}` : ""}
                              <br />
                              {r.data.revision}
                            </small>
                          ) : (
                            kind === "dataset" && (
                              <small>
                                数据集代码包；旧记录未包含数据划分信息
                              </small>
                            )
                          )}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="muted">暂无已启用{label}</p>
                  )}
                </section>
              );
            })}
          </div>
          <Notice>
            预留任务可能已计入已用槽位，两者不能相加。系统会根据节点状态和资源余量安排任务。
          </Notice>
        </Modal>
      )}
    </>
  );
}


export function Cluster() {
  const [mode, setMode] = useState("live");
  return <>
    <Tabs value={mode} onChange={setMode} items={[{ id: "live", label: "集群实时查询" }, { id: "preview", label: "离线功能预览" }]} />
    {mode === "live" ? <ClusterBrowser /> : <ClusterPreview />}
  </>;
}
function ClusterBrowser() {
  const [workers, setWorkers] = useState<WorkerStatus[] | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<WorkerStatus | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    setError(""); setLoading(true); setWorkers(null); setSelected(null);
    getWorkers(controller.signal).then(value => {
      if (!controller.signal.aborted) { setWorkers(value); setPage(0); }
    }).catch(error => {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "集群状态查询失败");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [refresh]);
  const ready = workers?.filter(worker => worker.ready === true).length || 0;
  const capacity = workers?.reduce((sum, worker) => sum + worker.registration.capacity, 0) || 0;
  const missingHeartbeat = workers?.filter(worker => !worker.heartbeat).length || 0;
  const state = (worker: WorkerStatus) => worker.draining ? "排空中" : worker.ready === true ? "就绪"
    : !worker.heartbeat ? "尚无心跳" : worker.heartbeat.preparation_ready === false ? "资源未准备就绪" : "未就绪";
  const updated = (worker: WorkerStatus) => worker.heartbeat && worker.seen_at_ms
    ? new Date(worker.seen_at_ms).toLocaleString("zh-CN") : "—";
  return <>
    <PageHead title="集群" description="直接读取 Server 保存的 Worker 状态，页面只读。"
      actions={<Button disabled={loading} onClick={() => setRefresh(v => v + 1)}>刷新</Button>} />
    <Notice>当前查询返回完整 Worker 快照，表格每页展示 20 条；尚未实现服务端分页。就绪状态由 Server 计算，不代表存在空闲槽位。资源启用仍在离线预览中。</Notice>
    {loading && <p role="status">正在查询 Worker…</p>}
    {error && <Notice>{error} 请确认 uenv-web 配置了正确的 --metrics-endpoint；此处不是 Server 的任务端口。
      <Button onClick={() => setRefresh(v => v + 1)}>重试</Button></Notice>}
    {workers && <>
      <div className="metrics four">
        <Metric label="已注册 Worker" value={number(workers.length)} />
        <Metric label="已确认就绪" value={number(ready)} />
        <Metric label="注册槽位总量" value={number(capacity)} />
        <Metric label="尚无心跳" value={number(missingHeartbeat)} />
      </div>
      <Panel><div className="table-wrap"><table aria-label="真实 Worker 状态"><thead><tr>
        <th>Worker / 地址</th><th>状态</th><th>注册槽位 / 最近心跳空闲</th><th>未释放预约</th><th>最近心跳接收时间</th><th>操作</th>
      </tr></thead><tbody>{workers.slice(page * 20, page * 20 + 20).map(worker => <tr key={worker.registration.worker_id}>
        <td>{worker.registration.worker_id}<small className="cell-sub">{worker.registration.endpoint}</small></td>
        <td>{state(worker)}</td>
        <td>{number(worker.registration.capacity)} / {worker.heartbeat ? number(worker.heartbeat.available_slots) : "—"}</td>
        <td>{number(worker.reservations.length)}</td><td>{updated(worker)}</td>
        <td><Button onClick={() => setSelected(worker)}>详情</Button></td>
      </tr>)}</tbody></table></div>
        {!workers.length && <Empty title="Server 尚未登记 Worker" />}
        <div className="table-footer"><span>共 {number(workers.length)} 个 · 第 {page + 1} 页</span><div>
          <Button disabled={page === 0} onClick={() => setPage(v => v - 1)}>上一页</Button>
          <Button disabled={(page + 1) * 20 >= workers.length} onClick={() => setPage(v => v + 1)}>下一页</Button>
        </div></div>
      </Panel>
    </>}
    {selected && <Modal wide title={selected.registration.worker_id} onClose={() => setSelected(null)}>
      <Notice>组件和数据版本保留原始身份及摘要。此接口不提供组件分类元数据，页面不会凭名称猜测类型。最近心跳空闲量不是调度器扣除全部预约后的可接单量。</Notice>
      <YamlView value={selected} name="worker-status.yaml" />
    </Modal>}
  </>;
}
