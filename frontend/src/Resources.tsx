import { PublicationGuide } from "./CommandGuide";
import { HubViewTabs } from "./HubView";
import { DatasetBrowser } from "./DatasetBrowser";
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
import { download, go, number, sources, DOCS_URL } from "./domain";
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

export function DatasetDetail({ id }: { id: string }) {
  return <Datasets exactId={decodeURIComponent(id)} />;
}

export function Datasets({ exactId }: { exactId?: string } = {}) {
  const [importKind, setImportKind] = useState<"code" | "data">();
  const [component, setComponent] = useState<api.ResolvedComponent>();
  const [revision, refresh] = useState(0);
  const closeImport = () => {
    setImportKind(undefined);
    setComponent(undefined);
    refresh((value) => value + 1);
  };
  return (
    <>
      <DatasetBrowser
        initialSearch={exactId || new URLSearchParams(location.hash.split("?")[1]).get("search") || ""}
        exactId={exactId}
        revision={revision}
        onImportCode={() => setImportKind("code")}
        onImportData={() => setImportKind("data")}
      />
      {importKind === "code" && (
        <ResourceDelivery
          resource={{ kind: "dataset", id: "", version: "" }}
          onClose={closeImport}
        />
      )}
      {importKind === "data" && !component && (
        <Modal wide title="导入数据文件" onClose={closeImport}>
          <p>先选择已发布的数据集代码包版本，再上传包含 dataset.yaml 和原始数据文件的 ZIP。数据版本将绑定所选代码版本。</p>
          <PackagePicker
            label="选择数据集代码包"
            role="dataset"
            defaultId=""
            disabled={false}
            onSelect={(selected) => setComponent(selected)}
          />
        </Modal>
      )}
      {importKind === "data" && component && (
        <ResourceDelivery
          resource={{ kind: "dataset", id: component.id, version: component.version }}
          component={component}
          onClose={closeImport}
        />
      )}
    </>
  );
}
export function ComponentCatalog({ kind }: { kind: "agent" | "tool" }) {
  return <ComponentBrowser role={kind === "tool" ? "tools" : kind} />;
}
function ComponentBrowser({ role }: { role: "agent" | "tools" }) {
  const { identity, capabilities } = useStore();
  const [view, setView] = useState<api.HubView>("public");
  const catalogView = identity ? view : "all";
  const [search, setSearch] = useState(
      new URLSearchParams(location.hash.split("?")[1]).get("search") || "",
    ),
    [offsets, setOffsets] = useState([0]),
    [revision, refresh] = useState(0);
  const [page, setPage] = useState<api.PackageCatalogPage>(),
    [packageId, setPackageId] = useState<string>(),
    [error, setError] = useState(""),
    [selected, setSelected] = useState<api.PackageRelease>(),
    [upload, setUpload] = useState(false);
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setPage(undefined);
    setError("");
    api
      .packageCatalog(role, search, offset, 20, controller.signal, catalogView)
      .then((value) => {
        if (!controller.signal.aborted) setPage(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [role, search, offset, revision, catalogView]);
  return (
    <>
      <PageHead
        title={roleName[role]}
        description="浏览已发布的组件，查看版本、使用说明与源码。"
        actions={
          <>
            <Button onClick={() => refresh((n) => n + 1)}>刷新</Button>
            <PublicationGuide />
            {capabilities?.publication && <Button onClick={() => setUpload(true)}>上传代码项目</Button>}
            <Button
              variant="primary"
              onClick={() =>
                go(
                  role === "agent" ? "/agents/new" : "/tools/new",
                )
              }
            >
              从 SDK 模板开发
            </Button>
          </>
        }
      />
      {identity && <HubViewTabs value={view} onChange={value => { setView(value); setOffsets([0]); setPage(undefined); setPackageId(undefined); setSelected(undefined); }} />}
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
                    <th>可选版本数</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {page.packages.map((item) => (
                    <tr key={item.id}>
                      <td>{item.id}</td>
                      <td>{item.version_count}</td>
                      <td>
                        <Button onClick={() => setPackageId(item.id)}>
                          查看版本
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!page.packages.length && <Empty title="暂无匹配的组件" />}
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
      {packageId && (
        <PackageVersions
          id={packageId}
          view={catalogView}
          onClose={() => setPackageId(undefined)}
          onSelect={(release) => {
            setPackageId(undefined);
            setSelected(release);
          }}
        />
      )}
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
  role: "agent" | "tools";
  onClose: () => void;
}) {
  const { capabilities } = useStore();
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
          {capabilities?.deployment && <Button
            variant="primary"
            disabled={!resolved}
            onClick={() => setDelivery(true)}
          >
            部署到节点
          </Button>}
        </>
      }
    >
      {resolved && <p className="mono">{resolved.digest}</p>}
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "manifest", label: "发布清单" },
          { id: "source", label: "版本源码" },
        ]}
      />
      {error && <Notice tone="red">{error}</Notice>}
      {tab === "manifest" && (
        <YamlView value={release.manifest} name="package-manifest.yaml" />
      )}
      {tab === "source" && files && (
        <ComponentSource
          id={release.id}
          files={files}
          origin="已发布版本源码"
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
  const { notify, capabilities } = useStore();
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
        description="从示例模板创建组件，编辑代码并发布供任务使用。"
        actions={
          <>
            <Button onClick={save}>
              <Save size={15} />
              保存草稿
            </Button>
            {capabilities?.publication && <Button
              disabled={blocked}
              onClick={async () => {
                if (blocked) return;
                setBusy(true);
                setError("");
                const input = { role, files },
                  encoded = JSON.stringify(input);
                if (pending.current?.input !== encoded)
                  pending.current = { input: encoded, id: api.createRequestId() };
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
            </Button>}
            {capabilities?.publication && <Button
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
              发布组件
            </Button>}
            {!capabilities?.publication && <PublicationGuide />}
          </>
        }
      />
      <Notice>
        {capabilities?.publication ? "发布后可在运行页配置任务，检查组件效果。" : "代码草稿保存在当前浏览器。将项目文件保存到本机后，可按 CLI 发布指引构建和发布。"}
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
                  ? "通过 SDK 调用模型和工具，支持预算限制、任务取消与轨迹记录。"
                  : "工具声明参数与配置约束，通过 SDK 上下文执行。"}
            </p>
            <a href={DOCS_URL} target="_blank" rel="noopener noreferrer">查看 SDK 手册</a>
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
  selected,
  onSelect,
}: {
  label: string;
  role?: api.PackageRole;
  defaultId: string;
  disabled: boolean;
  selected?: Pick<api.ResolvedComponent, "id" | "version">;
  onSelect: (
    component: api.ResolvedComponent,
    manifest: api.JsonObject,
  ) => void;
}) {
  const [id, setId] = useState(defaultId),
    [releases, setReleases] = useState<api.PackageRelease[]>([]),
    [offset, setOffset] = useState<number | undefined>(0);
  const [error, setError] = useState(""),
    [busy, setBusy] = useState("");
  return (
    <Panel title={label} className="package-picker">
      <div className="padded form-stack">
        <div className="package-picker-search">
          <Field label="搜索代码包">
            <input
              value={id}
              placeholder="输入名称，留空查看全部版本"
              disabled={disabled || !!busy}
              onChange={(e) => {
                setId(e.target.value);
                setReleases([]);
                setOffset(0);
              }}
            />
          </Field>
          <Button
            disabled={disabled || !!busy}
            onClick={async () => {
              setBusy("query");
              setError("");
              try {
                const page = await api.listPackages(role, id.trim(), 0, 20);
                setReleases(page.releases);
                setOffset(page.next_offset);
              } catch (e) {
                setError(message(e));
              } finally {
                setBusy("");
              }
            }}
          >
            {busy === "query" ? "查询中…" : "查询发布版本"}
          </Button>
        </div>
        {selected?.id && selected.version && (
          <p role="status" aria-live="polite">
            已选择：<strong>{selected.id} @ {selected.version}</strong>
          </p>
        )}
        {error && <Notice tone="red">{error}</Notice>}
        {releases.map((release) => {
          const key = JSON.stringify([release.id, release.version]);
          const isSelected = selected?.id === release.id && selected.version === release.version;
          return (
          <div
            className="package-picker-result"
            key={key}
          >
            <code>
              {release.id} @ {release.version}
            </code>
            <Button
              variant={isSelected ? "primary" : ""}
              aria-pressed={isSelected}
              disabled={disabled || !!busy || isSelected}
              onClick={async () => {
                setBusy(key);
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
                  setBusy("");
                }
              }}
            >
              {busy === key ? "正在选择…" : isSelected ? "已选择" : "选择该版本"}
            </Button>
          </div>
          );
        })}
        {!!releases.length && offset !== undefined && (
          <Button
            disabled={disabled || !!busy}
            onClick={async () => {
              setBusy("query");
              setError("");
              try {
                const page = await api.listPackages(
                  role,
                  id.trim(),
                  offset,
                  20,
                );
                setReleases(page.releases);
                setOffset(page.next_offset);
              } catch (e) {
                setError(message(e));
              } finally {
                setBusy("");
              }
            }}
          >
            更多版本
          </Button>
        )}
      </div>
    </Panel>
  );
}

function PackageVersions({
  id,
  view,
  onClose,
  onSelect,
}: {
  id: string;
  view: api.HubView;
  onClose: () => void;
  onSelect: (release: api.PackageRelease) => void;
}) {
  const [offsets, setOffsets] = useState([0]);
  const [page, setPage] = useState<api.ReleasePage>();
  const [error, setError] = useState("");
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setPage(undefined);
    setError("");
    api
      .listPackageReleases(id, offset, 20, controller.signal, view)
      .then((value) => {
        if (!controller.signal.aborted) setPage(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [id, offset, view]);
  return (
    <Modal title={id + " · 代码版本"} onClose={onClose}>
      {error && <Notice tone="red">{error}</Notice>}
      {!page && !error && <p role="status">正在读取版本…</p>}
      {page && (
        <>
          <Notice>
            选择版本，查看对应的发布信息与源码。
          </Notice>
          {page.releases.map((release) => (
            <div key={release.version} className="table-toolbar">
              <span>{release.version}</span>
              <Button onClick={() => onSelect(release)}>
                查看版本详情
              </Button>
            </div>
          ))}
          {!page.releases.length && <Empty title="没有可选代码版本" />}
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
        </>
      )}
    </Modal>
  );
}
