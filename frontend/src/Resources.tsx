import { useEffect, useRef, useState } from "react";
import { parse, stringify } from "yaml";
import {
  ArrowLeft,
  Download,
  FileText,
  Plus,
  Save,
  Upload,
} from "lucide-react";
import * as api from "./api";
import { ComponentSource } from "./ComponentSource";
import {
  ResourceDelivery,
  OperationStatus,
  useOperation,
} from "./ResourceDelivery";
import { download, go, number, sources } from "./domain";
import type { ResourcePublication } from "./domain";
import { useStore } from "./store";
import {
  Button,
  ConfigEditor,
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

const message = (e: unknown) => (e instanceof Error ? e.message : "读取失败。");
const roleName: Record<api.PackageRole, string> = {
  dataset: "数据集代码",
  agent: "智能体",
  tools: "工具",
};
const scopeOf = (role: api.PackageRole): ResourcePublication["kind"] =>
  role === "tools" ? "tool" : role;

export function Datasets() {
  const [tab, setTab] = useState("data");
  return (
    <>
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "data", label: "数据版本" },
          { id: "code", label: "数据集代码与导入" },
        ]}
      />
      {tab === "data" ? (
        <DatasetBrowser
          initialSearch={
            new URLSearchParams(location.hash.split("?")[1]).get("search") || ""
          }
          onImport={() => setTab("code")}
        />
      ) : (
        <PackageBrowser role="dataset" />
      )}
    </>
  );
}
export function DatasetDetail({ id }: { id: string }) {
  return (
    <DatasetBrowser
      initialSearch={decodeURIComponent(id)}
      onImport={() => go("/datasets")}
    />
  );
}
function DatasetBrowser({
  initialSearch = "",
  onImport,
}: {
  initialSearch?: string;
  onImport: () => void;
}) {
  const [search, setSearch] = useState(initialSearch),
    [offsets, setOffsets] = useState([0]),
    [revision, refresh] = useState(0);
  const [page, setPage] = useState<api.DatasetPage>(),
    [selected, setSelected] = useState<api.DatasetSummary>(),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(false);
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setPage(undefined);
    setError("");
    api
      .listDatasets(search, offset, 20, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setPage(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [search, offset, revision]);
  return (
    <>
      <PageHead
        title="数据集"
        description="Hub 中真实的固定数据版本、划分与公开样本。"
        actions={
          <>
            <Button onClick={onImport}>导入数据</Button>
            <Button onClick={() => go("/datasets/new")}>
              <Plus size={15} />
              开发数据集代码
            </Button>
            <Button onClick={() => refresh((v) => v + 1)}>刷新</Button>
          </>
        }
      />
      <Panel>
        <div className="table-toolbar">
          <SearchBox
            value={search}
            onChange={(value) => {
              setSearch(value);
              setOffsets([0]);
            }}
            placeholder="搜索 Hub 数据集"
          />
        </div>
        {loading && (
          <p className="padded" role="status">
            正在查询 Hub…
          </p>
        )}
        {error && (
          <Notice tone="red">
            {error}
            <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
          </Notice>
        )}
        {page && (
          <>
            <div className="table-wrap">
              <table aria-label="Hub 数据集">
                <thead>
                  <tr>
                    <th>数据集</th>
                    <th>固定版本</th>
                    <th>划分 / 子集</th>
                    <th>样本数</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {page.datasets.map((row) => (
                    <tr key={api.datasetKey(row.dataset)}>
                      <td>{row.dataset.id}</td>
                      <td>
                        <code>{row.dataset.revision}</code>
                      </td>
                      <td>
                        {row.dataset.split} / {row.dataset.subset || "—"}
                      </td>
                      <td>{number(row.sample_count)}</td>
                      <td>
                        <Button onClick={() => setSelected(row)}>
                          查看与启用
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!page.datasets.length && <Empty title="Hub 未返回匹配数据" />}
            <div className="table-footer">
              <span>第 {offsets.length} 页</span>
              <div>
                <Button
                  disabled={loading || offsets.length === 1}
                  onClick={() => setOffsets((v) => v.slice(0, -1))}
                >
                  上一页
                </Button>
                <Button
                  disabled={loading || page.next_offset === undefined}
                  onClick={() => {
                    if (page.next_offset !== undefined)
                      setOffsets((v) => [...v, page.next_offset!]);
                  }}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        )}
      </Panel>
      {selected && (
        <DatasetSheet row={selected} onClose={() => setSelected(undefined)} />
      )}
    </>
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
          <Button onClick={onClose}>关闭</Button>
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
      <Notice>
        样本仅展示公开任务输入。评分材料通过已有后端数据准备流程交付，不在此页面返回。
      </Notice>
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
export function ComponentCatalog({ kind }: { kind: "agent" | "tool" }) {
  return <PackageBrowser role={kind === "tool" ? "tools" : kind} />;
}
function PackageBrowser({ role }: { role: api.PackageRole }) {
  const [search, setSearch] = useState(
      new URLSearchParams(location.hash.split("?")[1]).get("search") || "",
    ),
    [offsets, setOffsets] = useState([0]),
    [revision, refresh] = useState(0);
  const [page, setPage] = useState<api.ReleasePage>(),
    [error, setError] = useState(""),
    [selected, setSelected] = useState<api.PackageRelease>(),
    [upload, setUpload] = useState(false);
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setPage(undefined);
    setError("");
    api
      .listPackages(role, search, offset, 20, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setPage(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [role, search, offset, revision]);
  return (
    <>
      <PageHead
        title={roleName[role]}
        description="按实际包声明查询 Hub 发布目录，保留固定身份与版本。"
        actions={
          <>
            <Button onClick={() => refresh((n) => n + 1)}>刷新</Button>
            <Button onClick={() => setUpload(true)}>上传代码项目</Button>
            <Button
              variant="primary"
              onClick={() =>
                go(
                  role === "dataset"
                    ? "/datasets/new"
                    : role === "agent"
                      ? "/agents/new"
                      : "/tools/new",
                )
              }
            >
              从 SDK 模板开发
            </Button>
          </>
        }
      />
      {role === "dataset" && (
        <Notice>
          导入数据时，先选择已发布的数据集代码版本，再上传包含 dataset.yaml
          的数据目录。
        </Notice>
      )}
      <Panel>
        <div className="table-toolbar">
          <SearchBox
            value={search}
            onChange={(value) => {
              setSearch(value);
              setOffsets([0]);
            }}
            placeholder="搜索代码包 ID"
          />
        </div>
        {error && (
          <Notice tone="red">
            {error}
            <Button onClick={() => refresh((n) => n + 1)}>重试</Button>
          </Notice>
        )}
        {!page && !error && (
          <p className="padded" role="status">
            正在读取发布目录…
          </p>
        )}
        {page && (
          <>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>包 ID</th>
                    <th>版本</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {page.releases.map((item) => (
                    <tr key={JSON.stringify([item.id, item.version])}>
                      <td>{item.id}</td>
                      <td>{item.version}</td>
                      <td>
                        <Button onClick={() => setSelected(item)}>
                          源码、清单与启用
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!page.releases.length && <Empty title="Hub 尚未发布匹配组件" />}
            <div className="table-footer">
              <span>第 {offsets.length} 页</span>
              <div>
                <Button
                  disabled={offsets.length === 1}
                  onClick={() => setOffsets((v) => v.slice(0, -1))}
                >
                  上一页
                </Button>
                <Button
                  disabled={page.next_offset === undefined}
                  onClick={() => {
                    if (page.next_offset !== undefined)
                      setOffsets((v) => [...v, page.next_offset!]);
                  }}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        )}
      </Panel>
      {selected && (
        <PackageSheet
          release={selected}
          role={role}
          onClose={() => setSelected(undefined)}
        />
      )}
      {upload && (
        <ResourceDelivery
          resource={{ kind: scopeOf(role), id: "", version: "" }}
          onClose={() => {
            setUpload(false);
            refresh((n) => n + 1);
          }}
        />
      )}
    </>
  );
}
function PackageSheet({
  release,
  role,
  onClose,
}: {
  release: api.PackageRelease;
  role: api.PackageRole;
  onClose: () => void;
}) {
  const [resolved, setResolved] = useState<api.ResolvedComponent>(),
    [files, setFiles] = useState<Record<string, string>>(),
    [tab, setTab] = useState("manifest"),
    [error, setError] = useState(""),
    [delivery, setDelivery] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    api
      .getPackage(
        { id: release.id, version: release.version },
        controller.signal,
      )
      .then(async (data) => {
        if (controller.signal.aborted) return;
        setResolved(data.component);
        if (tab === "source")
          setFiles(
            await api.getPackageSource(data.component, controller.signal),
          );
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [release, tab]);
  if (delivery && resolved)
    return (
      <ResourceDelivery
        resource={{
          kind: scopeOf(role),
          id: resolved.id,
          version: resolved.version,
        }}
        component={resolved}
        onClose={() => setDelivery(false)}
      />
    );
  return (
    <Modal
      wide
      title={`${release.id}@${release.version}`}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>关闭</Button>
          <Button
            variant="primary"
            disabled={!resolved}
            onClick={() => setDelivery(true)}
          >
            {role === "dataset" ? "发布数据与启用" : "在 Worker 启用"}
          </Button>
        </>
      }
    >
      {resolved && <p className="mono">{resolved.digest}</p>}
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "manifest", label: "发布清单" },
          { id: "source", label: "固定版本源码" },
        ]}
      />
      {error && (
        <Notice tone="red">
          {error} 旧发布没有源码归档时，不会使用当前模板冒充该版本。
        </Notice>
      )}
      {tab === "manifest" && (
        <YamlView value={release.manifest} name="package-manifest.yaml" />
      )}
      {tab === "source" && files && (
        <ComponentSource
          id={release.id}
          files={files}
          origin="Hub 固定版本源码"
        />
      )}
    </Modal>
  );
}

function templateFiles(
  scope: ResourcePublication["kind"],
): Record<string, string> {
  const name =
    scope === "dataset"
      ? "tutorial_qa/code_package"
      : scope === "agent"
        ? "tutorial_agent"
        : "tutorial_tools";
  const prefix = "examples/" + name + "/";
  const result: Record<string, string> = {};
  for (const [path, content] of Object.entries(sources.templates))
    if (path.startsWith(prefix) && typeof content === "string")
      result[path.slice(prefix.length)] = content;
  return result;
}
export function ComponentEditor({
  scope,
}: {
  scope: "dataset" | "agent" | "tool";
}) {
  const { notify } = useStore();
  const key = "uenv-author-draft-" + scope;
  const [files, setFiles] = useState<Record<string, string>>(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(key) || "null");
      if (
        saved &&
        typeof saved === "object" &&
        !Array.isArray(saved) &&
        Object.values(saved).every((v) => typeof v === "string")
      )
        return saved as Record<string, string>;
    } catch {
      /* Retain the SDK template when a local draft is malformed. */
    }
    return templateFiles(scope);
  });
  const [file, setFile] = useState(""),
    [view, setView] = useState("code"),
    [error, setError] = useState(""),
    [delivery, setDelivery] = useState<ResourcePublication>(),
    [validationId, setValidationId] = useState(""),
    [busy, setBusy] = useState(false),
    [newFile, setNewFile] = useState("");
  const { operation, error: opError, refresh } = useOperation(validationId);
  const pending = useRef<{ input: string; id: string }>();
  const current =
    files[file] !== undefined ? file : Object.keys(files)[0] || "";
  const blocked = busy || operation?.state === "running";
  const role: api.PackageRole = scope === "tool" ? "tools" : scope;
  const save = () => {
    localStorage.setItem(key, JSON.stringify(files));
    notify("代码草稿已保存到当前浏览器。");
  };
  let declaration: api.JsonObject | undefined;
  try {
    const value = parse(files[current] || "");
    if (value && typeof value === "object" && !Array.isArray(value))
      declaration = value;
  } catch {
    /* Raw editing is allowed; backend validation is final. */
  }
  return (
    <>
      <button
        className="back"
        onClick={() =>
          go(
            scope === "dataset"
              ? "/datasets"
              : scope === "agent"
                ? "/agents"
                : "/tools",
          )
        }
      >
        <ArrowLeft size={15} />
        返回资源目录
      </button>
      <PageHead
        title={`${roleName[role]}开发`}
        description="从仓库真实 SDK 模板编辑；构建、校验与发布使用同一后端实现。"
        actions={
          <>
            <Button onClick={save}>
              <Save size={15} />
              保存草稿
            </Button>
            <Button
              disabled={blocked}
              onClick={async () => {
                if (blocked) return;
                setBusy(true);
                setError("");
                const input = { role, files },
                  encoded = JSON.stringify(input);
                if (pending.current?.input !== encoded)
                  pending.current = { input: encoded, id: crypto.randomUUID() };
                const id = pending.current.id;
                try {
                  await api.publishPackage(input, id, true);
                  setValidationId(id);
                  refresh();
                } catch (e) {
                  setError(message(e));
                  setValidationId(id);
                } finally {
                  setBusy(false);
                }
              }}
            >
              构建与校验声明
            </Button>
            <Button
              variant="primary"
              disabled={blocked}
              onClick={() => {
                try {
                  const name =
                    scope === "dataset"
                      ? "package.yaml"
                      : scope === "agent"
                        ? "agent.yaml"
                        : "tools.yaml";
                  const value = parse(files[name] || "");
                  if (
                    typeof value?.id !== "string" ||
                    typeof value?.version !== "string"
                  )
                    throw Error("声明中需要有效的 id 和 version。");
                  save();
                  setDelivery({
                    kind: scope,
                    id: value.id,
                    version: value.version,
                    files: structuredClone(files),
                  });
                } catch (e) {
                  setError(message(e));
                }
              }}
            >
              <Upload size={15} />
              发布与启用
            </Button>
          </>
        }
      />
      <Notice>
        构建校验检查作者声明、模型绑定及可发布产物，不冒充真实单样本运行验收。执行验证可在发布并启用后通过运行页完成。
      </Notice>
      {error && <Notice tone="red">{error}</Notice>}
      <div className="editor-layout">
        <Panel className="file-tree" title="项目文件">
          {Object.keys(files)
            .sort()
            .map((path) => (
              <button
                className={path === current ? "active" : ""}
                key={path}
                onClick={() => setFile(path)}
              >
                <FileText size={14} />
                {path}
              </button>
            ))}
          <div className="padded">
            <input
              aria-label="新增相对文件路径"
              value={newFile}
              onChange={(e) => setNewFile(e.target.value)}
              placeholder="src/package/helper.py"
            />
            <Button
              disabled={blocked}
              onClick={() => {
                const name = newFile.trim();
                if (
                  !name ||
                  name.startsWith("/") ||
                  name.includes("\\") ||
                  name.split("/").some((v) => !v || v === "." || v === "..") ||
                  name in files
                ) {
                  setError("请输入尚不存在的项目相对路径。");
                  return;
                }
                setFiles((values) => ({ ...values, [name]: "" }));
                setFile(name);
                setNewFile("");
              }}
            >
              添加文件
            </Button>
          </div>
        </Panel>
        <Panel className="editor-main">
          <div className="code-head">
            <span>{current}</span>
            <div className="actions">
              {current.endsWith(".yaml") && (
                <Button
                  onClick={() =>
                    setView((v) => (v === "code" ? "form" : "code"))
                  }
                >
                  {view === "code" ? "声明表单" : "代码视图"}
                </Button>
              )}
              <Button
                onClick={() =>
                  download(
                    current.split("/").pop() || "source.txt",
                    files[current] || "",
                  )
                }
              >
                <Download size={14} />
              </Button>
            </div>
          </div>
          {view === "form" && declaration && current.endsWith(".yaml") ? (
            <div className="padded">
              <ConfigEditor
                value={declaration}
                onChange={(value) =>
                  setFiles({ ...files, [current]: stringify(value) })
                }
              />
            </div>
          ) : (
            <textarea
              aria-label="组件代码编辑器"
              className="code-editor full"
              spellCheck={false}
              value={files[current] || ""}
              disabled={blocked}
              onChange={(e) =>
                setFiles({ ...files, [current]: e.target.value })
              }
            />
          )}
        </Panel>
        <Panel title="职责">
          <div className="padded">
            <p>
              {scope === "dataset"
                ? "Adapter 转换数据，Environment 初始化环境，Scorer 评估结果。数据版本独立发布并绑定固定代码。"
                : scope === "agent"
                  ? "智能体通过 SDK 使用受管理的模型和工具接口，保留预算、取消与轨迹记录。"
                  : "工具声明参数与配置约束，通过 SDK 上下文执行。"}
            </p>
            <a href="#/help">查看 SDK 手册</a>
          </div>
        </Panel>
      </div>
      {opError && (
        <Notice tone="red">
          {opError}
          <Button onClick={refresh}>查询校验记录</Button>
        </Notice>
      )}
      {operation && (
        <OperationStatus operation={operation} onRefresh={refresh} />
      )}
      {delivery && (
        <ResourceDelivery
          resource={delivery}
          onClose={() => setDelivery(undefined)}
        />
      )}
    </>
  );
}

export function PackagePicker({
  label,
  role = "agent",
  defaultId,
  disabled,
  onSelect,
}: {
  label: string;
  role?: api.PackageRole;
  defaultId: string;
  disabled: boolean;
  onSelect: (
    component: api.ResolvedComponent,
    manifest: api.JsonObject,
  ) => void;
}) {
  const [id, setId] = useState(defaultId),
    [releases, setReleases] = useState<api.PackageRelease[]>([]),
    [offset, setOffset] = useState<number | undefined>(0);
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  return (
    <Panel title={label}>
      <Field
        label="搜索代码包"
        hint="按角色查询真实 Hub 目录，可留空列出全部发布。"
      >
        <input
          value={id}
          disabled={disabled || busy}
          onChange={(e) => {
            setId(e.target.value);
            setReleases([]);
            setOffset(0);
          }}
        />
      </Field>
      <Button
        disabled={disabled || busy}
        onClick={async () => {
          setBusy(true);
          setError("");
          try {
            const page = await api.listPackages(role, id.trim(), 0, 20);
            setReleases(page.releases);
            setOffset(page.next_offset);
          } catch (e) {
            setError(message(e));
          } finally {
            setBusy(false);
          }
        }}
      >
        {busy ? "查询中…" : "查询发布版本"}
      </Button>
      {error && <Notice tone="red">{error}</Notice>}
      {releases.map((release) => (
        <div
          className="wizard-footer"
          key={JSON.stringify([release.id, release.version])}
        >
          <code>
            {release.id} @ {release.version}
          </code>
          <Button
            disabled={disabled || busy}
            onClick={async () => {
              setBusy(true);
              setError("");
              try {
                const selected = await api.getPackage({
                  id: release.id,
                  version: release.version,
                });
                onSelect(selected.component, selected.manifest);
              } catch (e) {
                setError(message(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            选择该版本
          </Button>
        </div>
      ))}
      {!!releases.length && offset !== undefined && (
        <Button
          disabled={disabled || busy}
          onClick={async () => {
            setBusy(true);
            setError("");
            try {
              const page = await api.listPackages(role, id.trim(), offset, 20);
              setReleases(page.releases);
              setOffset(page.next_offset);
            } catch (e) {
              setError(message(e));
            } finally {
              setBusy(false);
            }
          }}
        >
          更多版本
        </Button>
      )}
    </Panel>
  );
}
