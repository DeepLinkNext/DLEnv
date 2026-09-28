import { Activity, CheckCircle2, HardDrive, Server } from "lucide-react";
import { useMemo, useState } from "react";
import { WorkerTable, SlotUsage } from "./Workers";
import { useStore } from "./store";
import { WorkerResource, resourceKey, number } from "./domain";
import { Badge, Button, Metric, Modal, Notice, PageHead, Panel } from "./ui";
export function Cluster() {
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
