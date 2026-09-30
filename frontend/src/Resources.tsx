import {
  datasetKey, getDatasetManifest, getSamples, listDatasets, listPackageReleases,
} from "./api";
import type { DatasetPage, DatasetSummary, JsonObject, PublicSample, ReleasePage } from "./api";
import { ComponentSource } from "./ComponentSource";
import {
  importedPublications,
  dataImportErrors,
  mergePublications,
} from "./domain";
import { ResourceDelivery, PublishedResources } from "./ResourceDelivery";
import { ResourcePublication } from "./domain";
import {
  ArrowLeft,
  ArrowRight,
  BookOpen,
  CheckCircle2,
  Code2,
  Download,
  FileText,
  Package,
  Play,
  Plus,
  Save,
  Upload,
} from "lucide-react";
import { useEffect, useState } from "react";
import { parse, stringify } from "yaml";
import {
  byDataset,
  Config,
  datasets,
  datasetResource,
  download,
  go,
  number,
  sources,
} from "./domain";
import { useStore } from "./store";
import {
  Badge,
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
import { Workflow, WorkflowSpec } from "./Workflows";
function DatasetPreview() {
  const { setPublications } = useStore();
  const [query, setQuery] = useState(""),
    [category, setCategory] = useState("全部"),
    [flow, setFlow] = useState<WorkflowSpec | null>(null);
  const items = datasets.filter(
    (d) =>
      (category === "全部" || d.category === category) &&
      `${d.name} ${d.description}`.toLowerCase().includes(query.toLowerCase()),
  );
  return (
    <>
      <PageHead
        title="数据集"
        description="管理 Hub 中的数据集版本，选择 Worker 启用。"
        actions={
          <>
            <Button onClick={() => go("/datasets/new")}>
              <Code2 size={17} />
              开发数据集
            </Button>
            <Button
              variant="primary"
              onClick={() =>
                setFlow(
                  importDataset((records) =>
                    setPublications((items) =>
                      mergePublications(items, records),
                    ),
                  ),
                )
              }
            >
              <Plus size={17} />
              导入数据
            </Button>
          </>
        }
      />
      <div className="resource-toolbar">
        <div className="segmented">
          {["全部", "数学推理", "科学问答", "代码能力", "软件工程"].map((c) => (
            <button
              className={c === category ? "active" : ""}
              onClick={() => setCategory(c)}
              key={c}
            >
              {c}
            </button>
          ))}
        </div>
        <SearchBox value={query} onChange={setQuery} placeholder="搜索数据集" />
      </div>
      <Panel>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>数据集</th>
                <th>领域</th>
                <th>样本数量</th>
                <th>划分 / 子集</th>
                <th>数据版本</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {items.map((d) => (
                <tr key={d.id}>
                  <td>
                    <a className="task-name" href={`#/datasets/${d.id}`}>
                      {d.name}
                    </a>
                    <small className="cell-sub">{d.description}</small>
                  </td>
                  <td>{d.category}</td>
                  <td>
                    {number(d.total)}
                    <small className="cell-sub">
                      {d.id === "pubmedqa" ? "独立样本" : "声明样本"}
                    </small>
                  </td>
                  <td>{d.splits.length}</td>
                  <td>
                    <code>{d.revision.slice(0, 19)}…</code>
                    <small className="cell-sub">演示版本</small>
                  </td>
                  <td>
                    <Button onClick={() => go(`/datasets/${d.id}?enable=1`)}>
                      在 Worker 启用
                    </Button>
                    <a className="text-link" href={`#/datasets/${d.id}`}>
                      详情
                    </a>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!items.length && <Empty />}
        </div>
        <div className="table-footer">共 {items.length} 个数据集</div>
      </Panel>
      <p className="page-note">
        当前展示 Hub 资源的演示列表，数量来自仓库数据配方；尚未读取真实 Hub
        库存。
      </p>
      <PublishedResources kind="dataset" />
      {flow && <Workflow spec={flow} onClose={() => setFlow(null)} />}
    </>
  );
}
function importDataset(
  onPublish: (records: ResourcePublication[]) => void,
  id = "gsm8k",
): WorkflowSpec {
  const configFor = (key: string) => ({
    recipe: key,
    source_directory: "./data/" + key,
    dataset: structuredClone(sources.examples[key].dataset),
    dataset_package: {
      id: `datasets/${key}`,
      version: sources.examples[key].package.version,
    },
    image_engine: key.startsWith("swe") ? "docker" : null,
    output_directory: "./prepared/" + key,
  });
  return {
    title: "准备并发布数据",
    validate: dataImportErrors,
    onDone: (config) => onPublish(importedPublications(config)),
    localFiles: true,
    recipes: datasets.map((d) => ({
      id: d.id,
      label: d.name,
      config: configFor(d.id),
    })),
    description:
      "选择已有数据配方或准备目录，查看划分与代码绑定，然后演示转换、校验和发布。",
    config: {
      recipe: id,
      source_directory: "./data/" + id,
      dataset: structuredClone(sources.examples[id].dataset),
      dataset_package: {
        id: `datasets/${id}`,
        version: sources.examples[id].package.version,
      },
      image_engine: id.startsWith("swe") ? "docker" : null,
      output_directory: "./prepared/" + id,
    },
    steps: [
      "读取来源与摘要",
      "准备划分 / 镜像映射",
      "转换并校验全部样本",
      "发布各划分到 Hub",
    ],
    filename: "dataset-publication.yaml",
  };
}
export function DatasetDetail({ id }: { id: string }) {
  const d = byDataset(id),
    [tab, setTab] = useState("samples"),
    [split, setSplit] = useState(0),
    [privateData, setPrivateData] = useState(false),
    [delivery, setDelivery] = useState(
      new URLSearchParams(location.hash.split("?")[1]).get("enable") === "1",
    );
  const part = d.splits[split] || d.splits[0];
  return (
    <>
      <button className="back" onClick={() => go("/datasets")}>
        <ArrowLeft size={15} />
        返回数据集
      </button>
      <PageHead
        title={d.name}
        description={d.description}
        actions={
          <>
            <Button onClick={() => setDelivery(true)}>
              <Plus size={15} />在 Worker 启用
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                localStorage.removeItem("uenv-run-draft");
                go(`/runs/new?dataset=${d.id}`);
              }}
            >
              <Play size={15} />
              用于新任务
            </Button>
          </>
        }
      />
      <div className="dataset-detail-header">
        <span className={`dataset-symbol large ${d.color}`}>{d.letters}</span>
        <div>
          <div className="inline">
            <Badge value="ready" label="Hub 已发布（演示）" />
            <span>{d.category}</span>
          </div>
          <p className="mono">{d.revision}</p>
          <span className="muted">
            数据代码绑定 datasets/{d.id} · Environment 与 Scorer 随代码版本确定
          </span>
        </div>
        <div className="large-number">
          {number(d.total)}
          <small>来源声明样本</small>
        </div>
      </div>
      <Tabs
        items={[
          { id: "samples", label: "划分与样本" },
          { id: "binding", label: "源码" },
          { id: "files", label: "附件与镜像" },
          { id: "source", label: "来源声明" },
        ]}
        value={tab}
        onChange={setTab}
      />
      {tab === "samples" && (
        <Panel>
          <div className="table-toolbar">
            <Field label="当前划分">
              <select
                value={split}
                onChange={(e) => setSplit(Number(e.target.value))}
              >
                {d.splits.map((s, i) => (
                  <option value={i} key={i}>
                    {s.split}
                    {s.subset ? " / " + s.subset : ""} · {number(s.count)} 条
                  </option>
                ))}
              </select>
            </Field>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={privateData}
                onChange={(e) => setPrivateData(e.target.checked)}
              />
              显示评分材料
            </label>
          </div>
          <Notice>
            下方是界面预览样本，不是从真实 Hub
            拉取的数据。划分数量与选择项来自仓库声明。
          </Notice>
          <div className="sample-cards">
            {Array.from({ length: 3 }, (_, i) => (
              <div key={i}>
                <span className="sample-index">
                  {String(i + 1).padStart(3, "0")}
                </span>
                <div>
                  <b>demo-sample-{String(i + 1).padStart(3, "0")}</b>
                  <p>
                    {d.category === "软件工程"
                      ? [
                          "修复仓库中边界输入的处理逻辑。",
                          "定位测试失败的原因并生成最小补丁。",
                          "补全接口实现并通过对应回归测试。",
                        ][i]
                      : d.category === "数学推理"
                        ? [
                            "有 12 支铅笔，送出 5 支，再买 8 支，现在有多少支？",
                            "每盒有 6 个苹果，4 盒中取走 7 个，还剩多少个？",
                            "一段路长 120 公里，每小时行驶 40 公里，需要几小时？",
                          ][i]
                        : "公开任务输入、背景材料与结构化上下文在这里展示。"}
                  </p>
                  {privateData && (
                    <div className="private-preview">
                      <span>评分材料 · 仅预览</span>
                      <code>
                        {d.category === "数学推理"
                          ? ["15", "17", "3"][i]
                          : "参考答案与评分依据"}
                      </code>
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
          <div className="table-footer">
            <span>
              预览 3 条合成样本 · 划分实际声明 {number(part?.count || 0)} 条
            </span>
          </div>
        </Panel>
      )}
      {tab === "binding" && (
        <Panel
          title="数据集源码"
          extra={
            <Button onClick={() => go("/datasets/new")}>
              从模板开发数据集
            </Button>
          }
        >
          <div className="padded">
            <ComponentSource key={d.id} id={`dataset-${d.id}`} />
          </div>
        </Panel>
      )}
      {tab === "files" && (
        <Panel title="关联资源">
          <div className="padded">
            <Notice>
              {d.id.startsWith("swe")
                ? "每个样本使用固定镜像映射。来源准备、Hub 镜像归档、Worker 下载导入分别展示。"
                : "本配方主要使用文本/结构化输入；附件会按 ArtifactRef 展示。"}
            </Notice>
            <Button onClick={() => setDelivery(true)}>
              <Plus size={15} />在 Worker 启用
            </Button>
          </div>
        </Panel>
      )}
      {tab === "source" && (
        <>
          <Notice>
            来源摘要已随页面加载。完整文件与摘要清单可
            <a
              className="text-link"
              href={`/data-sources/${d.id}.json`}
              download
            >
              下载原始声明 JSON
            </a>
            。
          </Notice>
          <YamlView
            value={sources.examples[d.id].source || {}}
            name={`${d.id}-source.yaml`}
          />
        </>
      )}{" "}
      {delivery && (
        <ResourceDelivery
          published
          resource={datasetResource(d, part)}
          datasetPartitions={d.splits.map((p) => datasetResource(d, p))}
          onClose={() => setDelivery(false)}
        />
      )}
    </>
  );
}
const componentCards = [
  {
    id: "plain",
    name: "PlainAgent",
    kind: "agent",
    desc: "通用模型生成循环，显式调用已授权工具。",
    color: "blue",
  },
  {
    id: "openhands",
    name: "OpenHands",
    kind: "agent",
    desc: "外部软件工程智能体及其原生工具集成。",
    color: "violet",
  },
  {
    id: "arithmetic",
    name: "Arithmetic Tools",
    kind: "tool",
    desc: "整数计算工具；配置与模型调用参数独立。",
    color: "teal",
  },
  {
    id: "workspace",
    name: "Workspace Tools",
    kind: "tool",
    desc: "面向任务工作区的文件与终端工具。",
    color: "orange",
  },
];
function ComponentPreview({ kind }: { kind: "agent" | "tool" }) {
  const label = kind === "agent" ? "智能体" : "工具";
  const base = kind === "agent" ? "/agents" : "/tools";
  const declarations = kind === "agent" ? sources.agents : sources.tools;
  const [query, setQuery] = useState(""),
    [selected, setSelected] = useState<string | null>(null),
    [delivery, setDelivery] = useState<ResourcePublication | null>(null);
  const list = componentCards.filter(
    (c) =>
      c.kind === kind &&
      `${c.id} ${c.name}`.toLowerCase().includes(query.toLowerCase()),
  );
  return (
    <>
      <PageHead
        title={label}
        description={
          kind === "agent"
            ? "管理 Hub 中的智能体版本、配置和工具依赖。"
            : "管理 Hub 中的独立工具包及版本。"
        }
        actions={
          <Button variant="primary" onClick={() => go(`${base}/new`)}>
            <Plus size={17} />
            开发{label}
          </Button>
        }
      />
      <Notice>
        {kind === "agent"
          ? "当前为 Hub 资源的离线演示，尚未读取真实库存。智能体内置工具随所属 Agent 发布。"
          : "当前为 Hub 资源的离线演示，尚未读取真实库存。智能体内置工具在对应智能体详情中查看。"}
      </Notice>
      <Panel>
        <div className="table-toolbar">
          <span className="muted">
            共 {list.length} 个{label}
          </span>
          <SearchBox
            value={query}
            onChange={setQuery}
            placeholder={`搜索${label}`}
          />
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>名称</th>
                <th>能力说明</th>
                <th>版本</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {list.map((c) => (
                <tr key={c.id}>
                  <td>
                    <button
                      className="run-link plain-button"
                      onClick={() => {
                        setSelected(c.id);
                      }}
                    >
                      <span className={`mini-icon ${c.color}`}>
                        <Package size={17} />
                      </span>
                      <b>{c.name}</b>
                    </button>
                  </td>
                  <td className="muted">{c.desc}</td>
                  <td>
                    <span>{declarations[c.id].version}</span>
                    <small className="cell-sub">Hub 已发布（演示）</small>
                  </td>
                  <td>
                    <Button
                      onClick={() =>
                        setDelivery({
                          kind,
                          id: declarations[c.id].id,
                          version: declarations[c.id].version,
                        })
                      }
                    >
                      在 Worker 启用
                    </Button>
                    <Button
                      onClick={() => {
                        setSelected(c.id);
                      }}
                    >
                      详情
                      <ArrowRight size={13} />
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!list.length && <Empty />}
        </div>
      </Panel>
      <PublishedResources kind={kind} />
      {delivery && (
        <ResourceDelivery
          published
          resource={delivery}
          onClose={() => setDelivery(null)}
        />
      )}
      {selected && (
        <Modal
          wide
          title={componentCards.find((c) => c.id === selected)!.name}
          onClose={() => setSelected(null)}
          footer={
            <>
              <Button onClick={() => setSelected(null)}>关闭</Button>
              <Button variant="primary" onClick={() => go(`${base}/new`)}>
                从模板创建
                <ArrowRight size={14} />
              </Button>
            </>
          }
        >
          <div className="review-grid">
            <div>
              <small>组件标识</small>
              <b>{declarations[selected].id}</b>
            </div>
            <div>
              <small>版本</small>
              <b>{declarations[selected].version}</b>
            </div>
          </div>
          <p>{componentCards.find((c) => c.id === selected)!.desc}</p>
          <ComponentSource key={selected} id={selected} />
        </Modal>
      )}
    </>
  );
}
export function ComponentEditor({
  scope,
}: {
  scope: "dataset" | "agent" | "tool";
}) {
  const { notify } = useStore();
  const kind = scope;
  const [file, setFile] = useState(
      "examples/tutorial_qa/code_package/package.yaml",
    ),
    [files, setFiles] = useState<Config>(() => {
      try {
        return {
          ...structuredClone(sources.templates),
          ...JSON.parse(localStorage.getItem("uenv-component-project") || "{}"),
        };
      } catch {
        return structuredClone(sources.templates);
      }
    }),
    [flow, setFlow] = useState<WorkflowSpec | null>(null),
    [view, setView] = useState("code"),
    [delivery, setDelivery] = useState<ResourcePublication | null>(null);
  const paths = Object.keys(sources.templates).filter((p) =>
    p.includes(
      kind === "dataset"
        ? "tutorial_qa"
        : kind === "agent"
          ? "tutorial_agent"
          : "tutorial_tools",
    ),
  );
  const current = paths.includes(file) ? file : paths[0];
  const isYaml = current.endsWith(".yaml");
  let yaml: Config = {};
  try {
    yaml = parse(files[current]) || {};
  } catch {}
  const save = () => {
    localStorage.setItem("uenv-component-project", JSON.stringify(files));
    notify("项目草稿已保存到当前浏览器");
  };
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
        {scope === "dataset"
          ? "返回数据集"
          : scope === "agent"
            ? "返回智能体"
            : "返回工具"}
      </button>
      <PageHead
        title={
          scope === "dataset"
            ? "数据集开发工作台"
            : scope === "agent"
              ? "智能体开发"
              : "工具开发"
        }
        description="从真实 SDK 模板开始，在同一处编辑、验证与发布。"
        actions={
          <>
            <Button onClick={save}>
              <Save size={15} />
              保存项目
            </Button>
            <Button
              onClick={() =>
                setFlow({
                  title: "验证组件项目",
                  description:
                    "声明校验、构建和样本执行属于不同阶段；这里预览各阶段报告。",
                  config: {
                    project: "tutorial-project",
                    template: kind,
                    sample: "demo-sample-001",
                    backend: "process",
                  },
                  steps: [
                    "校验声明与入口",
                    "构建离线组件",
                    "执行单样本测试",
                    "读取评分与轨迹",
                  ],
                })
              }
            >
              <CheckCircle2 size={15} />
              验证项目
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                const manifest = paths.find((p) =>
                  p.endsWith(
                    kind === "dataset"
                      ? "/package.yaml"
                      : kind === "agent"
                        ? "/agent.yaml"
                        : "/tools.yaml",
                  ),
                );
                try {
                  const declaration = parse(files[manifest || ""] || "");
                  if (!declaration?.id || !declaration?.version)
                    throw new Error();
                  save();
                  setDelivery({
                    kind,
                    id: String(declaration.id),
                    version: String(declaration.version),
                    files: structuredClone(
                      Object.fromEntries(paths.map((p) => [p, files[p]])),
                    ),
                  });
                } catch {
                  notify("请先在项目声明中填写有效的组件标识与版本");
                }
              }}
            >
              <Upload size={15} />
              发布与启用
            </Button>
          </>
        }
      />
      {scope === "dataset" && (
        <Notice>
          开发 Adapter、Environment 与 Scorer，发布代码版本后再绑定数据版本。
        </Notice>
      )}
      <div className="editor-layout">
        <Panel className="file-tree" title="项目文件">
          {paths.map((p) => (
            <button
              key={p}
              className={p === current ? "active" : ""}
              onClick={() => setFile(p)}
            >
              <FileText size={14} />
              <span>{p.split("/").pop()}</span>
            </button>
          ))}
          <div className="tree-footer">模板来自当前仓库 examples</div>
        </Panel>
        <Panel className="editor-main">
          <div className="code-head">
            <span>{current.split("/").pop()}</span>
            <div className="actions">
              {isYaml && (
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
                  download(current.split("/").pop()!, files[current])
                }
              >
                <Download size={14} />
              </Button>
            </div>
          </div>
          {isYaml && view === "form" ? (
            <div className="padded">
              <ConfigEditor
                value={yaml}
                onChange={(v) =>
                  setFiles({ ...files, [current]: stringify(v) })
                }
              />
            </div>
          ) : (
            <textarea
              aria-label="组件代码编辑器"
              className="code-editor full"
              spellCheck={false}
              value={files[current]}
              onChange={(e) =>
                setFiles({ ...files, [current]: e.target.value })
              }
            />
          )}
        </Panel>
        <Panel title="开发指引" className="editor-help">
          <div className="padded">
            <BookOpen size={24} />
            <h3>
              {kind === "dataset"
                ? "数据与实现分离"
                : kind === "agent"
                  ? "受管理的模型与工具调用"
                  : kind === "tool"
                    ? "明确输入与执行范围"
                    : "训练框架拥有采样与优化"}
            </h3>
            <p>
              {kind === "dataset"
                ? "Adapter 转换原始数据；Environment 初始化公开环境；Scorer 在独立上下文中评估结果。"
                : kind === "tool"
                  ? "区分任务固定配置、模型生成的参数和系统注入上下文。"
                  : kind === "agent"
                    ? "通过 SDK 模型与工具入口执行，保留取消、预算和轨迹记录。"
                    : "使用真实 token、logprob 和参数版本；不能从文本反推采样记录。"}
            </p>
            <a href="#/help" className="text-link">
              查看 SDK 手册
              <ArrowRight size={14} />
            </a>
            <Notice>当前仅编辑和保存代码。构建、执行及发布均为模拟。</Notice>
          </div>
        </Panel>
      </div>
      {delivery && (
        <ResourceDelivery
          resource={delivery}
          onClose={() => setDelivery(null)}
        />
      )}
      {flow && <Workflow spec={flow} onClose={() => setFlow(null)} />}
    </>
  );
}


// The live queries do not use the preview store or synthesize publication IDs.
// Authoring/delivery remain available only in the explicitly labelled preview.
export function Datasets() {
  const [mode, setMode] = useState("live");
  return <>
    <Tabs value={mode} onChange={setMode} items={[
      { id: "live", label: "Hub 实时查询" },
      { id: "preview", label: "离线功能预览" },
    ]} />
    {mode === "live" ? <DatasetBrowser /> : <DatasetPreview />}
  </>;
}
function DatasetBrowser() {
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offsets, setOffsets] = useState([0]);
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState<DatasetPage | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<DatasetSummary | null>(null);
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setPage(null); setError(""); setLoading(true);
    listDatasets(query, offset, 20, controller.signal).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(error => {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "数据查询失败");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [query, offset, refresh]);
  const searchNow = () => { setQuery(search.trim()); setOffsets([0]); setRefresh(n => n + 1); };
  return <>
    <PageHead title="数据集" description="查询真实 Hub 数据版本、划分、发布清单和公开样本。" />
    <Notice>此页只读真实 Hub。数据导入、项目发布与 Worker 启用尚未接入，位于单独的离线预览中。</Notice>
    <Panel>
      <div className="table-toolbar">
        <SearchBox value={search} onChange={setSearch} placeholder="按数据集 ID 搜索" />
        <Button onClick={searchNow} disabled={loading}>查询</Button>
        <Button onClick={() => setRefresh(n => n + 1)} disabled={loading}>刷新</Button>
      </div>
      {loading && <p className="padded" role="status">正在查询 Hub…</p>}
      {error && <Notice>{error} 本页未使用演示数据替代。<Button onClick={() => setRefresh(n => n + 1)}>重试</Button></Notice>}
      {page && <>
        <div className="table-wrap"><table aria-label="Hub 数据版本"><thead><tr>
          <th>数据集 ID</th><th>固定版本</th><th>划分 / 子集</th><th>样本数</th><th>操作</th>
        </tr></thead><tbody>{page.datasets.map(row => <tr key={datasetKey(row.dataset)}>
          <td>{row.dataset.id}</td>
          <td><code title={row.dataset.revision}>{row.dataset.revision.slice(0, 24)}{row.dataset.revision.length > 24 ? "…" : ""}</code></td>
          <td>{row.dataset.split}{row.dataset.subset ? ` / ${row.dataset.subset}` : ""}</td>
          <td>{number(row.sample_count)}</td>
          <td><Button onClick={() => setSelected(row)}>清单与样本</Button></td>
        </tr>)}</tbody></table></div>
        {!page.datasets.length && <Empty title="Hub 没有返回匹配的数据版本" />}
        <div className="table-footer">
          <span>第 {offsets.length} 页 · 本页 {page.datasets.length} 个数据版本</span>
          <div>
            <Button disabled={offsets.length === 1 || loading} onClick={() => setOffsets(v => v.slice(0, -1))}>上一页</Button>
            <Button disabled={page.next_offset === undefined || loading} onClick={() => {
              if (page.next_offset !== undefined) setOffsets(v => [...v, page.next_offset!]);
            }}>下一页</Button>
          </div>
        </div>
      </>}
    </Panel>
    {selected && <LiveDatasetDetail key={datasetKey(selected.dataset)} row={selected} onClose={() => setSelected(null)} />}
  </>;
}
function LiveDatasetDetail({ row, onClose }: { row: DatasetSummary; onClose: () => void }) {
  const [tab, setTab] = useState("samples");
  const [offset, setOffset] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [samples, setSamples] = useState<PublicSample[] | null>(null);
  const [manifest, setManifest] = useState<JsonObject | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setError(""); setLoading(true); setSamples(null); setManifest(null);
    const read = async () => {
      if (tab === "samples") {
        const value = await getSamples(row.dataset, offset, 20, controller.signal);
        if (!controller.signal.aborted) setSamples(value);
      } else {
        const value = await getDatasetManifest(row.dataset, controller.signal);
        if (!controller.signal.aborted) setManifest(value);
      }
    };
    read().catch(error => {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "读取失败");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [row.dataset, offset, tab, attempt]);
  return <Modal wide title={row.dataset.id} onClose={onClose} footer={<Button onClick={onClose}>关闭</Button>}>
    <div className="review-grid">
      <div><small>固定版本</small><code>{row.dataset.revision}</code></div>
      <div><small>数据划分</small><b>{row.dataset.split}{row.dataset.subset ? ` / ${row.dataset.subset}` : ""}</b></div>
    </div>
    <Tabs value={tab} onChange={setTab} items={[{ id: "samples", label: "公开样本" }, { id: "manifest", label: "发布清单" }]} />
    <Notice>这里只读取公开任务输入；评分材料不会由此接口返回。发布清单来自该固定版本，并非静态源码快照。</Notice>
    {loading && <p role="status">正在读取…</p>}
    {error && <Notice>{error}<Button onClick={() => setAttempt(n => n + 1)}>重试</Button></Notice>}
    {manifest && <YamlView value={manifest} name="dataset-manifest.yaml" />}
    {samples && <>
      {samples.map(sample => <Panel key={sample.task.sample_id} title={sample.task.sample_id}>
        <div className="padded"><YamlView value={sample.task.input} name="task-input.yaml" /></div>
      </Panel>)}
      {!samples.length && <Empty title="本页无公开样本" />}
      <div className="table-footer">
        <span>{samples.length ? offset + 1 : 0}–{offset + samples.length} / {number(row.sample_count)} 条</span>
        <div>
          <Button disabled={loading || offset === 0} onClick={() => setOffset(v => Math.max(0, v - 20))}>上一页</Button>
          <Button disabled={loading || samples.length < 20 || offset + samples.length >= row.sample_count} onClick={() => setOffset(v => v + 20)}>下一页</Button>
        </div>
      </div>
    </>}
  </Modal>;
}
export function ComponentCatalog({ kind }: { kind: "agent" | "tool" }) {
  const [mode, setMode] = useState("live");
  return <>
    <Tabs value={mode} onChange={setMode} items={[{ id: "live", label: "Hub 版本查询" }, { id: "preview", label: "离线功能预览" }]} />
    {mode === "live" ? <PackageBrowser key={kind} kind={kind} /> : <ComponentPreview kind={kind} />}
  </>;
}
function PackageBrowser({ kind }: { kind: "agent" | "tool" }) {
  const [id, setId] = useState("");
  const [query, setQuery] = useState("");
  const [offsets, setOffsets] = useState([0]);
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState<ReleasePage | null>(null);
  const [selected, setSelected] = useState<JsonObject | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const offset = offsets[offsets.length - 1];
  useEffect(() => {
    const controller = new AbortController();
    setPage(null); setError("");
    if (!query) return () => controller.abort();
    setLoading(true);
    listPackageReleases(query, offset, 20, controller.signal).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(error => {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : "版本查询失败");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [query, offset, refresh]);
  return <>
    <PageHead title={kind === "agent" ? "智能体版本" : "工具版本"} description="按已知代码包 ID 查询 Hub 发布版本。" />
    <Notice>当前接入的是按包 ID 查询版本，不是全量组件目录。返回清单保留原始包类型；不根据 ID 前缀推断类型。源码编辑、发布与启用仍在离线预览中。</Notice>
    <Panel>
      <div className="table-toolbar">
        <Field label="代码包 ID"><input value={id} onChange={event => setId(event.target.value)} maxLength={256}
          placeholder={kind === "agent" ? "例如 agents/plain" : "例如 tools/arithmetic"} /></Field>
        <Button disabled={loading || !id.trim()} onClick={() => { setQuery(id.trim()); setOffsets([0]); setRefresh(v => v + 1); }}>查询</Button>
      </div>
      {loading && <p className="padded" role="status">正在查询发布版本…</p>}
      {error && <Notice>{error}<Button onClick={() => setRefresh(v => v + 1)}>重试</Button></Notice>}
      {page && <>
        <div className="table-wrap"><table aria-label="Hub 代码版本"><thead><tr><th>包 ID</th><th>版本</th><th>操作</th></tr></thead>
          <tbody>{page.releases.map(release => <tr key={JSON.stringify([release.id, release.version])}>
            <td>{release.id}</td><td>{release.version}</td><td><Button onClick={() => setSelected(release.manifest)}>查看发布清单</Button></td>
          </tr>)}</tbody></table></div>
        {!page.releases.length && <Empty title="Hub 没有返回该包的发布版本" />}
        <div className="table-footer"><span>第 {offsets.length} 页 · 本页 {page.releases.length} 个版本</span><div>
          <Button disabled={loading || offsets.length === 1} onClick={() => setOffsets(v => v.slice(0, -1))}>上一页</Button>
          <Button disabled={loading || page.next_offset === undefined} onClick={() => {
            if (page.next_offset !== undefined) setOffsets(v => [...v, page.next_offset!]);
          }}>下一页</Button>
        </div></div>
      </>}
    </Panel>
    {selected && <Modal wide title="Hub 发布清单" onClose={() => setSelected(null)}>
      <YamlView value={selected} name="package-manifest.yaml" />
    </Modal>}
  </>;
}
