import { HubViewTabs } from "./HubView";
import { useStore } from "./store";
import { useEffect, useState } from "react";
import * as api from "./api";
import { go, number, resourceName } from "./domain";
import { ResourceDelivery } from "./ResourceDelivery";
import { ComponentSource } from "./ComponentSource";
import { CommandGuide, CopyCommand, PublicationGuide } from "./CommandGuide";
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
} from "./ui";
const message = (e: unknown) => (e instanceof Error ? e.message : "读取失败。");
const shortRevision = (value: string) =>
  value.replace(/^sha256:/, "").slice(0, 12);
const statusLabels = {
  complete: "发布完整",
  publishing: "发布中",
  legacy_unknown: "历史完整性未知",
};

// Selection uses the directory first; only the chosen dataset's versions are read.
// Transport pages are collected before showing options, never exposed as form pages.
async function choicePages<T>(
  read: (offset: number) => Promise<{ rows: T[]; next_offset?: number }>,
  key: (row: T) => string,
  signal: AbortSignal,
): Promise<T[]> {
  const rows: T[] = [], seen = new Set<string>();
  let offset = 0;
  while (!signal.aborted) {
    const page = await read(offset);
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    for (const row of page.rows) {
      const identity = key(row);
      if (seen.has(identity)) throw Error("数据集目录包含重复记录，请重新读取。");
      seen.add(identity); rows.push(row);
    }
    if (page.next_offset === undefined) return rows;
    if (!Number.isSafeInteger(page.next_offset) || page.next_offset <= offset || !page.rows.length)
      throw Error("数据集目录返回了无效的后续位置，请重新读取。");
    offset = page.next_offset;
  }
  throw new DOMException("Aborted", "AbortError");
}

export function DatasetPicker({ label, selected, exclude, disabled = false, hint, onSelect }: {
  label: string;
  selected?: api.DatasetRef;
  exclude?: api.DatasetRef;
  disabled?: boolean;
  hint?: string;
  onSelect: (row: api.DatasetSummary) => Promise<void>;
}) {
  const { identity } = useStore();
  const [search, setSearch] = useState("");
  const [directory, setDirectory] = useState<api.DatasetCatalogPage["datasets"]>([]);
  const [id, setId] = useState(selected?.id || "");
  const [revision, setRevision] = useState(selected?.revision || "");
  const [versions, setVersions] = useState<api.DatasetVersion[]>([]);
  const [directoryError, setDirectoryError] = useState("");
  const [versionError, setVersionError] = useState("");
  const [directoryLoading, setDirectoryLoading] = useState(true);
  const [versionLoading, setVersionLoading] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    if (selected?.id) { setId(selected.id); setRevision(selected.revision); }
  }, [selected?.id, selected?.revision]);
  useEffect(() => {
    const controller = new AbortController();
    setDirectoryLoading(true); setDirectoryError(""); setDirectory([]);
    choicePages(async offset => {
      const page = await api.listDatasetCatalog("", offset, controller.signal);
      return { rows: page.datasets, next_offset: page.next_offset };
    }, row => row.id, controller.signal)
      .then(rows => { if (!controller.signal.aborted) setDirectory(rows); })
      .catch(e => { if (!controller.signal.aborted) setDirectoryError(message(e)); })
      .finally(() => { if (!controller.signal.aborted) setDirectoryLoading(false); });
    return () => controller.abort();
  }, [attempt]);
  useEffect(() => {
    const controller = new AbortController();
    setVersions([]); setVersionError(""); setVersionLoading(!!id);
    if (id) choicePages(async offset => {
      const page = await api.listDatasetVersions(id, offset, controller.signal);
      return { rows: page.versions, next_offset: page.next_offset };
    }, row => row.revision, controller.signal)
      .then(rows => {
        if (controller.signal.aborted) return;
        setVersions(rows);
        setRevision(current => rows.some(row => row.revision === current) ? current :
          rows.length === 1 && rows[0].publication_status !== "publishing" ? rows[0].revision : "");
      })
      .catch(e => { if (!controller.signal.aborted) setVersionError(message(e)); })
      .finally(() => { if (!controller.signal.aborted) setVersionLoading(false); });
    return () => controller.abort();
  }, [id, attempt]);
  const options = directory.filter(row => row.id.toLowerCase().includes(search.trim().toLowerCase()));
  const version = versions.find(row => row.revision === revision);
  const partitions = version?.publication_status === "publishing" ? [] : version?.partitions || [];
  const selectedKey = selected?.id ? api.datasetKey(selected) : "";
  const excludeKey = exclude?.id ? api.datasetKey(exclude) : "";
  return <section className="form-stack" aria-label={label}>
    <h3>{label}</h3>
    {hint && <p className="muted">{hint}</p>}
    <SearchBox value={search} onChange={setSearch} placeholder={"搜索" + label + "名称"} />
    {directoryError && <Notice tone="red">{directoryError}</Notice>}
    {versionError && <Notice tone="red">{versionError}</Notice>}
    {(directoryError || versionError) && <Button disabled={disabled} onClick={() => retry(v => v + 1)}>重新读取数据集</Button>}
    <div className="form-grid">
      <Field label="数据集">
        <select aria-label={label + "：数据集"} value={id} disabled={disabled || directoryLoading || !!directoryError}
          onChange={e => { setId(e.target.value); setRevision(""); }}>
          <option value="">{directoryLoading ? "正在读取数据集…" : "请选择数据集"}</option>
          {id && !options.some(row => row.id === id) && <option value={id}>{resourceName(id, identity?.workspace_id)}（当前选择）</option>}
          {options.map(row => <option key={row.id} value={row.id} title={row.id}>{resourceName(row.id, identity?.workspace_id)}</option>)}
        </select>
      </Field>
      <Field label="版本">
        <select aria-label={label + "：版本"} value={revision} disabled={disabled || !id || versionLoading || !!versionError}
          onChange={e => setRevision(e.target.value)}>
          <option value="">{versionLoading ? "正在读取版本…" : "请选择版本"}</option>
          {versions.map(row => <option key={row.revision} value={row.revision} disabled={row.publication_status === "publishing"}>
            {row.dataset_package.version} · {shortRevision(row.revision)} · {statusLabels[row.publication_status]}
          </option>)}
        </select>
      </Field>
      <Field label="划分">
        <select aria-label={label + "：划分"}
          value={partitions.some(row => api.datasetKey(row.dataset) === selectedKey) ? selectedKey : ""}
          disabled={disabled || versionLoading || !version || version.publication_status === "publishing" || !!versionError}
          onChange={e => {
            const row = partitions.find(row => api.datasetKey(row.dataset) === e.target.value);
            if (row && api.datasetKey(row.dataset) !== excludeKey) void onSelect(row);
          }}>
          <option value="">请选择划分</option>
          {partitions.map(row => <option key={api.datasetKey(row.dataset)} value={api.datasetKey(row.dataset)}
            disabled={api.datasetKey(row.dataset) === excludeKey}>
            {row.dataset.split}{row.dataset.subset ? " / " + row.dataset.subset : ""}（{number(row.sample_count)} 条）
          </option>)}
        </select>
      </Field>
    </div>
    {!directoryLoading && !directoryError && !options.length && <p className="muted">没有匹配的数据集。</p>}
    {version?.publication_status === "legacy_unknown" && <Notice>此历史版本的发布状态尚未确认，运行前会再次检查。</Notice>}
    {selected?.id && <p role="status" aria-live="polite" title={selected.revision}>
      已选择：<strong title={selected.id}>{resourceName(selected.id, identity?.workspace_id)} / {selected.split}{selected.subset ? " / " + selected.subset : ""}</strong> · {shortRevision(selected.revision)}
    </p>}
  </section>;
}

export function DatasetBrowser({
  initialSearch = "",
  exactId,
  revision = 0,
  onImportCode,
  onImportData,
}: {
  initialSearch?: string;
  exactId?: string;
  revision?: number;
  onImportCode: () => void;
  onImportData: () => void;
}) {
  const { identity, capabilities } = useStore();
  const [view, setView] = useState<api.HubView>("public");
  const catalogView = identity ? view : "all";
  const [search, setSearch] = useState(initialSearch);
  const [offset, setOffset] = useState(0);
  const [catalog, setCatalog] = useState<api.DatasetCatalogPage>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [attempt, refresh] = useState(0);
  const [selected, setSelected] = useState<string | undefined>(exactId);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const timer = setTimeout(() => {
      api
        .listDatasetCatalog(search, offset, controller.signal, catalogView)
        .then((page) => {
          if (!controller.signal.aborted) setCatalog(page);
        })
        .catch((e) => {
          if (!controller.signal.aborted) setError(message(e));
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoading(false);
        });
    }, 200);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [search, offset, attempt, revision, catalogView]);
  const changePage = (value: number) => {
    setCatalog(undefined);
    setOffset(value);
  };
  return (
    <>
      <PageHead
        title="数据集"
        description="按数据名称浏览；每个发布版本固定样本内容和代码包。"
        actions={
          <>
            <PublicationGuide role="dataset" />
            {capabilities?.publication && <Button onClick={onImportCode}>导入代码包</Button>}
            {capabilities?.publication && <Button variant="primary" onClick={onImportData}>导入数据文件</Button>}
            <Button disabled={loading} onClick={() => refresh((v) => v + 1)}>
              刷新
            </Button>
          </>
        }
      />
      {identity && <HubViewTabs resourceLabel="数据集" value={view} onChange={value => { setView(value); setOffset(0); setCatalog(undefined); setSelected(undefined); }} />}
      <Panel>
        <div className="table-toolbar">
          <SearchBox
            value={search}
            onChange={(value) => {
              setSearch(value);
              setOffset(0);
              setCatalog(undefined);
            }}
            placeholder="搜索数据名称（数据 ID）"
          />
        </div>
        {loading && (
          <p className="padded" role="status">
            {catalog ? "正在刷新当前页…" : "正在读取当前页…"}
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
              <table aria-label="数据集">
                <thead>
                  <tr>
                    <th>数据名称</th>
                    <th>发布版本数</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {catalog.datasets.map((row) => (
                    <tr key={row.id}>
                      <td>
                        <strong title={row.id}>{resourceName(row.id, identity?.workspace_id)}</strong>
                      </td>
                      <td>{row.version_count} 个发布版本</td>
                      <td>
                        <Button onClick={() => setSelected(row.id)}>
                          查看版本与划分
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!catalog.datasets.length && <Empty title="没有匹配的数据集" />}
            <div className="table-footer">
              <span>
                第 {Math.floor(offset / 20) + 1} 页 · 本页{" "}
                {catalog.datasets.length} 个数据集
              </span>
              <div>
                <Button
                  disabled={loading || offset === 0}
                  onClick={() => changePage(Math.max(0, offset - 20))}
                >
                  上一页
                </Button>
                <Button
                  disabled={loading || catalog.next_offset === undefined}
                  onClick={() => changePage(catalog.next_offset!)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </>
        )}
      </Panel>
      {selected && (
        <DatasetVersions
          key={selected}
          id={selected}
          view={catalogView}
          onClose={() => setSelected(undefined)}
        />
      )}
    </>
  );
}
function DatasetVersions({ id, view, onClose }: { id: string; view: api.HubView; onClose: () => void }) {
  const { identity } = useStore();
  const [page, setPage] = useState<api.DatasetVersionPage>();
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState("");
  const [selected, setSelected] = useState<api.DatasetSummary>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [attempt, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    api
      .listDatasetVersions(id, offset, controller.signal, view)
      .then((value) => {
        if (controller.signal.aborted) return;
        setPage(value);
        setRevision((previous) =>
          value.versions.some((v) => v.revision === previous)
            ? previous
            : value.versions.length === 1
              ? value.versions[0].revision
              : "",
        );
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [id, offset, attempt, view]);
  const version = page?.versions.find((v) => v.revision === revision);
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
      title={resourceName(id, identity?.workspace_id)}
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <details>
        <summary>完整 ID</summary>
        <CopyCommand command={id} label="ID" />
      </details>
      <p>
        先选择数据版本，再查看该版本的划分与子集。版本标识固定内容，不表示发布时间。
      </p>
      <Button disabled={loading} onClick={() => refresh((v) => v + 1)}>
        刷新版本
      </Button>
      {loading && <p role="status">正在读取版本…</p>}
      {error && (
        <Notice tone="red">
          {error}
          <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
        </Notice>
      )}
      {page && (
        <>
          <Field label="数据版本">
            <select
              value={revision}
              onChange={(e) => setRevision(e.target.value)}
            >
              <option value="">请选择版本</option>
              {page.versions.map((v) => (
                <option key={v.revision} value={v.revision}>
                  {shortRevision(v.revision)}… · {resourceName(v.dataset_package.id, identity?.workspace_id)}@
                  {v.dataset_package.version} ·{" "}
                  {statusLabels[v.publication_status]}
                </option>
              ))}
            </select>
          </Field>
          <div className="table-footer">
            <span>版本第 {Math.floor(offset / 20) + 1} 页</span>
            <div>
              <Button
                disabled={loading || offset === 0}
                onClick={() => {
                  setPage(undefined);
                  setOffset(Math.max(0, offset - 20));
                }}
              >
                上一页
              </Button>
              <Button
                disabled={loading || page.next_offset === undefined}
                onClick={() => {
                  setOffset(page.next_offset!);
                  setPage(undefined);
                }}
              >
                下一页
              </Button>
            </div>
          </div>
          {!page.versions.length && <Empty title="没有已登记的版本" />}
        </>
      )}
      {version && (
        <>
          <div className="dataset-revision">
            <strong>版本：</strong>
            <code>{version.revision}</code>
          </div>
          <p>
            <strong>绑定代码包：</strong>
            <span title={version.dataset_package.id}>{resourceName(version.dataset_package.id, identity?.workspace_id)}@{version.dataset_package.version}</span>
          </p>
          <details>
            <summary>代码包摘要</summary>
            <code>{version.dataset_package.digest}</code>
          </details>
          <DatasetCodeSource
            key={version.revision}
            component={version.dataset_package}
          />
          <p>
            <strong>发布状态：</strong>
            {statusLabels[version.publication_status]} · 已发布{" "}
            {version.partitions.length}
            {version.expected_partitions
              ? ` / ${version.expected_partitions}`
              : ""}{" "}
            个划分 / 子集
          </p>
          {version.publication_status === "publishing" && (
            <Notice>
              部分划分尚未发布。发布者可重试原发布操作；全部完成后才能使用。
            </Notice>
          )}
          {version.publication_status === "legacy_unknown" && (
            <Notice>
              历史发布未记录预期划分。以下是实际已发布内容，可继续使用，但无法确认是否包含作者计划的全部划分。
            </Notice>
          )}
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
                      <Button
                        disabled={version.publication_status === "publishing"}
                        onClick={() => setSelected(row)}
                      >
                        查看样本
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Modal>
  );
}
function DatasetCodeSource({
  component,
}: {
  component: api.ResolvedComponent;
}) {
  const [open, setOpen] = useState(false);
  const [files, setFiles] = useState<Record<string, string>>();
  const [error, setError] = useState("");
  const [attempt, retry] = useState(0);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setFiles(undefined);
    setError("");
    api.getPackageSource(component, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setFiles(value);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e));
      });
    return () => controller.abort();
  }, [open, component, attempt]);
  return (
    <div>
      <Button onClick={() => setOpen((value) => !value)}>
        {open ? "收起绑定代码" : "查看绑定代码"}
      </Button>
      {open && (
        <>
          {error && (
            <Notice tone="red">
              {error}
              <Button onClick={() => retry((value) => value + 1)}>重试读取代码</Button>
            </Notice>
          )}
          {!files && !error && <p role="status">正在读取绑定版本的源码…</p>}
          {files && (
            <ComponentSource
              id={component.id}
              files={files}
              origin="当前数据版本绑定的代码"
            />
          )}
        </>
      )}
    </div>
  );
}

function DatasetSheet({
  row,
  onClose,
}: {
  row: api.DatasetSummary;
  onClose: () => void;
}) {
  const { capabilities, identity } = useStore();
  const [commands, setCommands] = useState(false);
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
  if (commands) return <Modal wide title="使用此数据集" onClose={() => setCommands(false)}>
    <CommandGuide dataset={row.dataset} />
  </Modal>;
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
      title={resourceName(row.dataset.id, identity?.workspace_id)}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>返回版本与划分</Button>
          <Button disabled={!manifest} onClick={() => setCommands(true)}>用于运行</Button>
          {capabilities?.deployment && <Button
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
                  throw Error("此版本缺少配套代码信息，请联系发布者。");
                const resolved = await api.getPackage({
                  id: ref.id,
                  version: ref.version,
                });
                if (resolved.component.digest !== ref.digest)
                  throw Error("配套代码与数据版本不匹配，请联系发布者检查。");
                setDelivery(resolved.component);
              } catch (e) {
                setError(message(e));
              }
            }}
          >
            部署到节点
          </Button>}
        </>
      }
    >
      <details>
        <summary>完整 ID</summary>
        <CopyCommand command={row.dataset.id} label="ID" />
      </details>
      <p>
        <strong>数据版本：</strong>
        <code>{row.dataset.revision}</code>
      </p>
      <p>
        划分：{row.dataset.split} · 子集：{row.dataset.subset || "全部"} ·{" "}
        {number(row.sample_count)} 个样本
      </p>
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { id: "samples", label: "公开样本" },
          { id: "manifest", label: "发布信息" },
        ]}
      />
      {error && (
        <Notice tone="red">
          {error}
          <Button onClick={() => refresh((v) => v + 1)}>重试</Button>
        </Notice>
      )}
      {tab === "manifest" && manifest && (
        <>
          <p>
            此版本的代码、数据划分和文件信息。
          </p>
          <pre className="code-view">{JSON.stringify(manifest, null, 2)}</pre>
        </>
      )}
      {!samples && !error && <p role="status">正在读取样本…</p>}
      {tab === "samples" && samples && (
        <>
          {samples.map((sample) => (
            <Panel key={sample.task.sample_id} title={sample.task.sample_id}>
              <div className="padded">
                <p>提供给智能体的公开输入</p>
                <pre className="code-view">
                  {JSON.stringify(
                    sample.task.input.data ?? sample.task.input,
                    null,
                    2,
                  )}
                </pre>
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
