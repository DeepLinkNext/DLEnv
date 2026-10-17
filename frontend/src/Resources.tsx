import { CopyCommand, PublicationGuide } from "./CommandGuide";
import { HubViewTabs } from "./HubView";
import { DatasetBrowser } from "./DatasetBrowser";
import { useEffect, useState } from "react";
import * as api from "./api";
import { ComponentSource } from "./ComponentSource";
import {
  ResourceDelivery,
  OperationStatus,
  useOperation,
} from "./ResourceDelivery";
import { number, resourceName } from "./domain";
import type { ResourcePublication } from "./domain";
import { useStore } from "./store";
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
            <PublicationGuide role={role} />
            {capabilities?.publication && <Button onClick={() => setUpload(true)}>上传代码项目</Button>}
          </>
        }
      />
      {identity && <HubViewTabs mineLabel={`我的${roleName[role]}`} value={view} onChange={value => { setView(value); setOffsets([0]); setPage(undefined); setPackageId(undefined); setSelected(undefined); }} />}
      <Panel>
        <div className="table-toolbar">
          <SearchBox
            value={search}
            onChange={(value) => {
              setSearch(value);
              setOffsets([0]);
            }}
            placeholder="搜索名称或 ID"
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
                    <th>名称</th>
                    <th>可选版本数</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {page.packages.map((item) => (
                    <tr key={item.id}>
                      <td title={item.id}>{resourceName(item.id, identity?.workspace_id)}</td>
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
  const { capabilities, identity } = useStore();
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
      title={`${resourceName(release.id, identity?.workspace_id)}@${release.version}`}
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
      <details>
        <summary>完整 ID</summary>
        <CopyCommand command={release.id} label="ID" />
      </details>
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
  const { identity } = useStore();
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
            已选择：<strong title={selected.id}>{resourceName(selected.id, identity?.workspace_id)} @ {selected.version}</strong>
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
            <code title={release.id}>
              {resourceName(release.id, identity?.workspace_id)} @ {release.version}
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
  const { identity } = useStore();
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
    <Modal title={resourceName(id, identity?.workspace_id) + " · 代码版本"} onClose={onClose}>
      <details>
        <summary>完整 ID</summary>
        <CopyCommand command={id} label="ID" />
      </details>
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
