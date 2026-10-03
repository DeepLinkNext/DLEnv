import { useEffect, useState } from "react";
import { Plus, Copy } from "lucide-react";
import * as api from "./api";
import { go, number } from "./domain";
import { useStore } from "./store";
import { ResourceDelivery } from "./ResourceDelivery";
import {
  Button,
  Empty,
  Field,
  Modal,
  Notice,
  PageHead,
  Panel,
  SearchBox,
  Tabs,
  YamlView,
} from "./ui";
import {
  readDatasetCatalog,
  readDatasetCategories,
  saveDatasetCategories,
  categoryLabels,
  shortRevision,
} from "./datasetCatalog";
import type { DatasetGroup, DatasetCategory } from "./datasetCatalog";
const message = (e: unknown) => (e instanceof Error ? e.message : "读取失败。");

export function DatasetDetail({ id }: { id: string }) {
  return (
    <DatasetBrowser
      initialSearch={decodeURIComponent(id)}
      exactId={decodeURIComponent(id)}
      onImport={() => go("/datasets")}
    />
  );
}
export function DatasetBrowser({
  initialSearch = "",
  exactId,
  onImport,
}: {
  initialSearch?: string;
  exactId?: string;
  onImport: () => void;
}) {
  const [search, setSearch] = useState(initialSearch);
  const [catalog, setCatalog] = useState<DatasetGroup[]>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [progress, setProgress] = useState("");
  const [refreshKey, refresh] = useState(0);
  const [page, setPage] = useState(0);
  const [filter, setFilter] = useState("all");
  const [categories, setCategories] = useState(readDatasetCategories);
  const [selected, setSelected] = useState<string | undefined>(exactId);
  const { notify } = useStore();
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setProgress("");
    setError("");
    readDatasetCatalog(controller.signal, (groups, resolved, total) => {
      if (!controller.signal.aborted) {
        setCatalog(groups);
        setProgress(`正在整理版本：${resolved} / ${total}`);
      }
    })
      .then((value) => {
        if (!controller.signal.aborted) {
          setCatalog(value);
          setPage(0);
        }
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [refreshKey]);
  const categoryOf = (id: string): DatasetCategory =>
    Object.prototype.hasOwnProperty.call(categories, id)
      ? categories[id]
      : "unclassified";
  const visible = (catalog || []).filter(
    (group) =>
      (!exactId ||
        group.id === exactId ||
        group.versions.some((v) => v.id === exactId)) &&
      [group.id, ...group.versions.map((v) => v.id)].some((id) =>
        id.toLowerCase().includes(search.toLowerCase()),
      ) &&
      (filter === "all" ||
        group.versions.some((v) => categoryOf(v.id) === filter)),
  );
  const pages = Math.max(1, Math.ceil(visible.length / 20));
  const currentPage = Math.min(page, pages - 1);
  const current = catalog?.find(
    (group) =>
      group.id === selected || group.versions.some((v) => v.id === selected),
  );
  function changeCategory(id: string, value: DatasetCategory) {
    const next = { ...categories, [id]: value };
    try {
      saveDatasetCategories(next);
      setCategories(next);
    } catch {
      notify("无法保存列表分类，请检查浏览器存储权限。");
    }
  }
  return (
    <>
      <PageHead
        title="数据集"
        description="选择数据集，再查看版本、划分与样本。"
        actions={
          <>
            <Button onClick={onImport}>导入数据</Button>
            <Button onClick={() => go("/datasets/new")}>
              <Plus size={15} />
              开发数据集代码
            </Button>
            <Button disabled={loading} onClick={() => refresh((v) => v + 1)}>
              刷新
            </Button>
          </>
        }
      />
      <Panel>
        <div className="table-toolbar dataset-toolbar">
          <SearchBox
            value={search}
            onChange={(value) => {
              setSearch(value);
              setPage(0);
            }}
            placeholder="搜索数据集名称"
          />
          <select
            aria-label="列表分类"
            value={filter}
            onChange={(e) => {
              setFilter(e.target.value);
              setPage(0);
            }}
          >
            <option value="all">全部分类</option>
            {Object.entries(categoryLabels).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </div>
        {loading && (
          <p className="padded" role="status">
            {progress || (catalog ? "正在刷新目录…" : "正在读取数据集目录…")}
          </p>
        )}
        {error && (
          <Notice tone="red">
            {error}
            <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
          </Notice>
        )}
        {catalog && (
          <>
            <div className="table-wrap">
              <table aria-label="Hub 数据集">
                <thead>
                  <tr>
                    <th>数据集</th>
                    <th>版本</th>
                    <th>可用划分</th>
                    <th>列表分类</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {visible
                    .slice(currentPage * 20, currentPage * 20 + 20)
                    .map((group) => (
                      <tr key={group.id}>
                        <td>
                          <strong>{group.id.replace(/^datasets\//, "")}</strong>
                        </td>
                        <td>{group.versions.length} 个发布版本</td>
                        <td>
                          <div className="dataset-splits">
                            {group.splits.map((split) => (
                              <span key={split}>{split || "未命名划分"}</span>
                            ))}
                          </div>
                        </td>
                        <td>
                          {[
                            ...new Set(
                              group.versions.map((v) => categoryOf(v.id)),
                            ),
                          ]
                            .map((c) => categoryLabels[c])
                            .join("、")}
                        </td>
                        <td>
                          <Button onClick={() => setSelected(group.id)}>
                            查看版本与划分
                          </Button>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            {!visible.length && <Empty title="没有匹配的数据集" />}
            <div className="table-footer">
              <span>
                {visible.length} 个数据集 · 第 {currentPage + 1} / {pages} 页
              </span>
              <div>
                <Button
                  disabled={currentPage === 0}
                  onClick={() => setPage(currentPage - 1)}
                >
                  上一页
                </Button>
                <Button
                  disabled={currentPage + 1 >= pages}
                  onClick={() => setPage(currentPage + 1)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        )}
      </Panel>
      {current && (
        <DatasetVersions
          key={current.id}
          group={current}
          categoryOf={categoryOf}
          onCategory={changeCategory}
          onClose={() => setSelected(undefined)}
        />
      )}
    </>
  );
}
function DatasetVersions({
  group,
  categoryOf,
  onCategory,
  onClose,
}: {
  group: DatasetGroup;
  categoryOf: (id: string) => DatasetCategory;
  onCategory: (id: string, value: DatasetCategory) => void;
  onClose: () => void;
}) {
  const [revision, setRevision] = useState(
    group.versions.length === 1 ? group.versions[0].key : "",
  );
  const [selected, setSelected] = useState<api.DatasetSummary>();
  const { notify } = useStore();
  const version = group.versions.find((value) => value.key === revision);
  if (selected)
    return (
      <DatasetSheet
        key={api.datasetKey(selected.dataset)}
        row={selected}
        onClose={() => setSelected(undefined)}
      />
    );
  return (
    <Modal
      wide
      title={group.id.replace(/^datasets\//, "")}
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <div className="dataset-version-controls">
        <Field
          label="数据版本"
          hint="版本标识用于区分固定内容，不表示发布时间或推荐顺序。"
        >
          <select
            value={revision}
            onChange={(e) => setRevision(e.target.value)}
          >
            <option value="">
              请选择版本（共 {group.versions.length} 个）
            </option>
            {group.versions.map((value) => (
              <option key={value.key} value={value.key}>
                {value.id} · {shortRevision(value.revision)}… ·{" "}
                {value.partitions.length} 个划分 / 子集
              </option>
            ))}
          </select>
        </Field>
        <Field label="列表分类" hint="仅保存在此浏览器，不改变 Hub 发布内容。">
          <select
            disabled={!version}
            value={version ? categoryOf(version.id) : "unclassified"}
            onChange={(e) =>
              version &&
              onCategory(version.id, e.target.value as DatasetCategory)
            }
          >
            {Object.entries(categoryLabels).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </Field>
      </div>
      {version ? (
        <>
          <p>
            <strong>发布名称：</strong>
            {version.id}
          </p>
          <div className="dataset-revision">
            <code>{version.revision}</code>
            <Button
              onClick={async () => {
                try {
                  await navigator.clipboard.writeText(version.revision);
                  notify("已复制完整版本标识。");
                } catch {
                  notify("复制失败，请选中版本标识手动复制。");
                }
              }}
            >
              <Copy size={14} />
              复制
            </Button>
          </div>
          <div className="table-wrap">
            <table aria-label="版本划分">
              <thead>
                <tr>
                  <th>划分</th>
                  <th>子集</th>
                  <th>样本数</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {version.partitions.map((row) => (
                  <tr key={api.datasetKey(row.dataset)}>
                    <td>{row.dataset.split}</td>
                    <td>{row.dataset.subset || "—"}</td>
                    <td>{number(row.sample_count)}</td>
                    <td>
                      <Button onClick={() => setSelected(row)}>
                        查看样本与启用
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <Empty
          title="请选择一个版本"
          detail="选择后查看该版本的划分和样本数。"
        />
      )}
    </Modal>
  );
}
function DatasetSheet({
  row,
  onClose,
}: {
  row: api.DatasetSummary;
  onClose: () => void;
}) {
  const [manifest, setManifest] = useState<api.JsonObject>(),
    [samples, setSamples] = useState<api.PublicSample[]>(),
    [tab, setTab] = useState("samples"),
    [offset, setOffset] = useState(0);
  const [error, setError] = useState(""),
    [revision, refresh] = useState(0),
    [delivery, setDelivery] = useState<api.ResolvedComponent>();
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    setSamples(undefined);
    setManifest(undefined);
    Promise.all([
      api.getDatasetManifest(row.dataset, controller.signal),
      api.getSamples(row.dataset, offset, 20, controller.signal),
    ])
      .then(([data, values]) => {
        if (!controller.signal.aborted) {
          setManifest(data);
          setSamples(values);
        }
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [row.dataset, offset, revision]);
  if (delivery)
    return (
      <ResourceDelivery
        resource={{
          kind: "dataset",
          id: delivery.id,
          version: delivery.version,
          data: { ...row.dataset },
        }}
        component={delivery}
        onClose={() => setDelivery(undefined)}
      />
    );
  return (
    <Modal
      wide
      title={row.dataset.id}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>返回版本与划分</Button>
          <Button
            disabled={!manifest}
            onClick={async () => {
              try {
                const ref = manifest!.dataset_package;
                if (
                  !ref ||
                  typeof ref !== "object" ||
                  Array.isArray(ref) ||
                  typeof ref.id !== "string" ||
                  typeof ref.version !== "string"
                )
                  throw Error("发布清单缺少代码身份。");
                const resolved = await api.getPackage({
                  id: ref.id,
                  version: ref.version,
                });
                if (resolved.component.digest !== ref.digest)
                  throw Error("代码摘要与数据发布绑定不一致。");
                setDelivery(resolved.component);
              } catch (e) {
                setError(message(e));
              }
            }}
          >
            在 Worker 启用
          </Button>
        </>
      }
    >
      <YamlView value={row.dataset} name="dataset-reference.yaml" />
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "samples", label: "公开样本" },
          { id: "manifest", label: "发布清单" },
        ]}
      />
      {error && (
        <Notice tone="red">
          {error}
          <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
        </Notice>
      )}
      {tab === "manifest" && manifest && (
        <YamlView value={manifest} name="dataset-manifest.yaml" />
      )}
      {tab === "samples" && samples && (
        <>
          {samples.map((sample) => (
            <Panel key={sample.task.sample_id} title={sample.task.sample_id}>
              <div className="padded">
                <YamlView value={sample.task.input} name="task-input.yaml" />
              </div>
            </Panel>
          ))}
          {!samples.length && <Empty title="本页无样本" />}
          <div className="table-footer">
            <span>
              {offset + samples.length} / {row.sample_count}
            </span>
            <div>
              <Button
                disabled={offset === 0}
                onClick={() => setOffset((v) => Math.max(0, v - 20))}
              >
                上一页
              </Button>
              <Button
                disabled={
                  samples.length < 20 ||
                  offset + samples.length >= row.sample_count
                }
                onClick={() => setOffset((v) => v + 20)}
              >
                下一页
              </Button>
            </div>
          </div>
        </>
      )}
    </Modal>
  );
}
