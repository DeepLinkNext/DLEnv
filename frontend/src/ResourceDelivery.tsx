import { mergePublications, publicationDatasetId, go } from "./domain";
import { ComponentSource } from "./ComponentSource";
import { useMemo, useState } from "react";
import { WorkerTable } from "./Workers";
import {
  ResourcePublication,
  resourceKey,
  hasResource,
  enableResource,
} from "./domain";
import { useStore } from "./store";
import { Badge, Button, Field, Modal, Notice, Validation } from "./ui";

// A shared preview of package/data publication and component preparation.
// These steps do not invoke Hub APIs or change Worker deployment configuration.
export function ResourceDelivery({
  resource,
  published = false,
  datasetPartitions,
  onClose,
}: {
  resource: ResourcePublication;
  published?: boolean;
  datasetPartitions?: ResourcePublication[];
  onClose: () => void;
}) {
  const { workers, setWorkers, setPublications, operate, operations } =
    useStore();
  const [dataId, setDataId] = useState(
    resource.data?.id || resource.id.replace(/^datasets\//, ""),
  );
  const [split, setSplit] = useState(resource.data?.split || "test");
  const [subset, setSubset] = useState(resource.data?.subset || "");
  const [count, setCount] = useState(resource.data?.count || 1);
  const [directory, setDirectory] = useState("./data");
  const [targets, setTargets] = useState<string[]>([]);
  const [released, setReleased] = useState<ResourcePublication | null>(
    published ? resource : null,
  );
  const [operationId, setOperationId] = useState("");
  const operation = operations.find((o) => o.id === operationId);
  const busy = operation?.status === "running";
  const pendingTargets = useMemo(() => {
    if (!released) return [];
    const ids = new Set(targets);
    return workers
      .filter(
        (w) =>
          ids.has(w.id) && w.state === "ready" && !hasResource(w, released),
      )
      .map((w) => w.id);
  }, [workers, targets, released]);
  const errors = [
    ...(!resource.id || !resource.version
      ? ["项目声明需要包含组件标识和版本。"]
      : []),
    ...(resource.kind === "dataset" &&
    (!dataId.trim() ||
      !split.trim() ||
      !directory.trim() ||
      !Number.isInteger(count) ||
      count <= 0)
      ? ["请填写数据名称、划分、来源目录和正整数样本数。"]
      : []),
  ];
  const release = () => {
    // Demo data revisions are deliberately not presented as real Hub digests.
    const next: ResourcePublication = {
      ...resource,
      ...(resource.kind === "dataset"
        ? {
            data: {
              id: dataId.trim(),
              count,
              split: split.trim(),
              subset: subset.trim(),
              revision:
                resource.data?.revision || `demo-revision-${Date.now()}`,
            },
          }
        : {}),
    };
    setOperationId(
      operate(
        "发布到 Hub",
        resource.kind === "dataset"
          ? [
              "检查代码包声明",
              "构建并发布代码包（演示）",
              "转换并校验数据",
              "发布数据版本（演示）",
            ]
          : ["检查组件声明", "构建组件包", "发布固定版本（演示）"],
        `${next.id}@${next.version}`,
        () => {
          setPublications((items) => mergePublications(items, [next]));
          setReleased(next);
        },
      ),
    );
  };
  const enable = () => {
    if (!released || !pendingTargets.length || busy) return;
    const selectedTargets = new Set(pendingTargets);
    setOperationId(
      operate(
        "在 Worker 启用",
        [
          "读取目标节点已有组件",
          "追加所选资源",
          "准备资源（演示）",
          "检查准备结果（演示）",
        ],
        `${released.id}@${released.version} → ${selectedTargets.size} 个 Worker`,
        () => {
          setWorkers((items) =>
            items.map((w) =>
              selectedTargets.has(w.id) ? enableResource(w, released) : w,
            ),
          );
          setTargets([]);
        },
      ),
    );
  };
  return (
    <Modal
      wide
      title={released ? "在 Worker 启用" : "发布到 Hub"}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>关闭</Button>
          {!released ? (
            <Button
              variant="primary"
              disabled={busy || !!errors.length}
              onClick={release}
            >
              发布到 Hub（演示）
            </Button>
          ) : (
            <Button
              variant="primary"
              disabled={busy || !pendingTargets.length}
              onClick={enable}
            >
              在 Worker 启用（演示）
            </Button>
          )}
        </>
      }
    >
      <Notice>
        {released
          ? "选择要启用此版本的 Worker。当前为离线预览，操作仅保存到浏览器，不修改真实节点。"
          : "离线演示：不会上传文件或修改真实节点。发布后可选择 Worker 启用。"}
      </Notice>
      <div className="review-grid">
        <div>
          <small>组件</small>
          <b>{resource.id}</b>
        </div>
        <div>
          <small>代码版本</small>
          <b>{resource.version}</b>
        </div>
      </div>
      {!released && resource.kind === "dataset" && (
        <div className="form-grid">
          <Field label="数据名称">
            <input
              value={dataId}
              onChange={(e) => setDataId(e.target.value)}
              disabled={busy}
            />
          </Field>
          <Field label="数据来源目录">
            <input
              value={directory}
              onChange={(e) => setDirectory(e.target.value)}
              disabled={busy}
            />
          </Field>
          <Field label="数据划分">
            <input
              value={split}
              onChange={(e) => setSplit(e.target.value)}
              disabled={busy}
            />
          </Field>
          <Field
            label="样本数（本地演示）"
            hint="仅用于前端任务范围展示；未读取真实数据文件。"
          >
            <input
              type="number"
              min={1}
              step={1}
              value={count}
              onChange={(e) => setCount(Number(e.target.value))}
              disabled={busy}
            />
          </Field>
          <Field label="子集（可选）">
            <input
              value={subset}
              onChange={(e) => setSubset(e.target.value)}
              disabled={busy}
            />
          </Field>
        </div>
      )}
      {!released && <Validation errors={errors} />}
      {released && (
        <>
          <p>
            <Badge value="ready" label="已发布（演示）" />
          </p>
          {datasetPartitions && (
            <Field label="启用的数据划分">
              <select
                value={resourceKey(released)}
                disabled={busy}
                onChange={(event) => {
                  const next = datasetPartitions.find(
                    (r) => resourceKey(r) === event.target.value,
                  );
                  if (next) {
                    setReleased(next);
                    setTargets([]);
                  }
                }}
              >
                {datasetPartitions.map((r) => (
                  <option key={resourceKey(r)} value={resourceKey(r)}>
                    {r.data!.split}
                    {r.data!.subset ? ` / ${r.data!.subset}` : ""}
                  </option>
                ))}
              </select>
            </Field>
          )}
          {released.data && (
            <p className="muted">
              数据：{released.data.id} / {released.data.split} ·{" "}
              {released.data.revision}
            </p>
          )}
          <h3>选择 Worker</h3>
          <p className="muted">仅追加所选资源，保留节点已有组件与容量配置。</p>
          <WorkerTable
            workers={workers}
            selection={{
              resource: released,
              ids: targets,
              onChange: setTargets,
              disabled: busy,
            }}
          />
        </>
      )}
      {operation && (
        <p role="status">
          {operation.status === "running"
            ? `${operation.steps[Math.min(operation.at, operation.steps.length - 1)]}…`
            : operation.status === "success"
              ? `${operation.title}已完成（演示）`
              : "操作未完成，请重试"}
        </p>
      )}
    </Modal>
  );
}

export function PublishedResources({
  kind,
}: {
  kind: ResourcePublication["kind"];
}) {
  const { publications } = useStore();
  const [selected, setSelected] = useState<ResourcePublication | null>(null);
  const [source, setSource] = useState<ResourcePublication | null>(null);
  const list = publications.filter((r) => r.kind === kind);
  if (!list.length) return null;
  return (
    <section className="panel padded">
      <h3>已发布资源（演示）</h3>
      {list.map((r) => (
        <div className="attention-row" key={resourceKey(r)}>
          <div>
            <b>
              {r.id} · {r.version}
            </b>
            <small>
              {r.data
                ? `${r.data.id} / ${r.data.split} · ${r.data.revision}`
                : "Hub 发布记录"}
            </small>
          </div>
          <div className="actions">
            <Button onClick={() => setSource(r)}>查看源码</Button>
            {r.kind === "dataset" && r.data && (
              <Button
                onClick={() =>
                  go(
                    `/runs/new?purpose=evaluation&dataset=${encodeURIComponent(publicationDatasetId(r))}`,
                  )
                }
              >
                创建评测
              </Button>
            )}
            <Button onClick={() => setSelected(r)}>在 Worker 启用</Button>
          </div>
        </div>
      ))}
      {source && (
        <Modal
          wide
          title={`${source.id} · ${source.version}`}
          onClose={() => setSource(null)}
        >
          {source.files ? (
            <ComponentSource id={resourceKey(source)} files={source.files} />
          ) : source.recipe ? (
            <ComponentSource id={`dataset-${source.recipe}`} />
          ) : (
            <Notice>
              此旧版演示记录未保存源码。重新从开发页面发布后，可查看该版本的文件。
            </Notice>
          )}
        </Modal>
      )}
      {selected && (
        <ResourceDelivery
          resource={selected}
          published
          onClose={() => setSelected(null)}
        />
      )}
    </section>
  );
}
