import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  Bot,
  Wrench,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleHelp,
  Clock,
  Database,
  Home,
  Layers,
  Menu,
  Search,
  Server,
  Settings2,
  X,
} from "lucide-react";
import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Cluster } from "./Cluster";
import { Config, datasets, go, sources } from "./domain";
import {
  ComponentEditor,
  ComponentCatalog,
  DatasetDetail,
  Datasets,
} from "./Resources";
import { Episode, RunDetail, Runs, RunWizard } from "./Runs";
import { Store, useStore } from "./store";
import "./styles.css";
import { TrainingDetail, TrainingNew } from "./Training";
import {
  Badge,
  Button,
  ConfigEditor,
  Empty,
  Modal,
  Notice,
  PageHead,
  Panel,
  Progress,
  SearchBox,
} from "./ui";
const nav = [
  { id: "runs", label: "运行", icon: Layers, group: "任务" },
  { id: "datasets", label: "数据集", icon: Database, group: "资源" },
  { id: "agents", label: "智能体", icon: Bot, group: "资源" },
  { id: "tools", label: "工具", icon: Wrench, group: "资源" },
  { id: "cluster", label: "集群", icon: Server, group: "系统" },
];
function Help() {
  const [manual, setManual] = useState<Record<string, string>>({}),
    [error, setError] = useState("");
  useEffect(() => {
    fetch("/manual/content.json")
      .then((r) => {
        if (!r.ok) throw Error("手册读取失败");
        return r.json();
      })
      .then(setManual)
      .catch(() => setError("手册暂时无法读取，请刷新页面重试。"));
  }, []);
  const [query, setQuery] = useState(""),
    [selected, setSelected] = useState(
      Object.keys(sources.manual).find((k) => k.includes("3.2-")) ||
        Object.keys(sources.manual)[0],
    );
  const entries = Object.keys(sources.manual).filter(
    (p) =>
      !p.startsWith("维护者") && p.toLowerCase().includes(query.toLowerCase()),
  );
  const text = manual[selected] || error || "正在读取本地手册…";
  const pieces = text.split(/```/);
  return (
    <>
      <PageHead
        title="使用指南"
        description="当前源码随附的用户手册，结合页面操作阅读。"
      />
      <div className="help-layout">
        <Panel className="help-nav">
          <div className="padded">
            <SearchBox
              value={query}
              onChange={setQuery}
              placeholder="搜索章节"
            />
          </div>
          {entries.map((p) => (
            <button
              className={p === selected ? "active" : ""}
              key={p}
              onClick={() => setSelected(p)}
            >
              <BookOpen size={14} />
              <span>{p.split("/").pop()?.replace(".md", "")}</span>
            </button>
          ))}
        </Panel>
        <Panel className="manual-article">
          <div className="manual-origin">
            <span>源码用户手册</span>
            <span>{selected}</span>
          </div>
          {pieces.map((part, i) =>
            i % 2 ? (
              <pre key={i}>{part.replace(/^\w*\n/, "")}</pre>
            ) : (
              part.split("\n").map((line, j) =>
                line.startsWith("# ") ? (
                  <h1 key={`${i}-${j}`}>{line.slice(2)}</h1>
                ) : line.startsWith("## ") ? (
                  <h2 key={`${i}-${j}`}>{line.slice(3)}</h2>
                ) : line.startsWith("### ") ? (
                  <h3 key={`${i}-${j}`}>{line.slice(4)}</h3>
                ) : line.startsWith("- ") ? (
                  <p className="manual-bullet" key={`${i}-${j}`}>
                    • {line.slice(2)}
                  </p>
                ) : line.trim() ? (
                  <p key={`${i}-${j}`}>{line.replace(/\*\*/g, "")}</p>
                ) : null,
              )
            ),
          )}
        </Panel>
      </div>
    </>
  );
}
function App() {
  const { operations, toast, reset, runs, training } = useStore();
  const [route, setRoute] = useState(location.hash.slice(1) || "/runs"),
    [drawer, setDrawer] = useState(false),
    [search, setSearch] = useState(false),
    [q, setQ] = useState(""),
    [connection, setConnection] = useState(false),
    [mobile, setMobile] = useState(false);
  const [connectionConfig, setConnectionConfig] = useState<Config>({
    name: "研究工作空间",
  });
  useEffect(() => {
    const fn = () => {
      setRoute(location.hash.slice(1) || "/runs");
      setMobile(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", fn);
    return () => window.removeEventListener("hashchange", fn);
  }, []);
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "k") {
        e.preventDefault();
        setSearch((v) => !v);
      }
      if (e.key === "Escape") {
        setDrawer(false);
        setMobile(false);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);
  useEffect(() => {
    if (
      route.split("?")[0] === "/components" ||
      route.split("?")[0] === "/components/new"
    ) {
      const kind = new URLSearchParams(route.split("?")[1]).get("kind");
      location.replace(
        `#/${kind === "tool" ? "tools" : "agents"}${route.split("?")[0].endsWith("/new") ? "/new" : ""}`,
      );
    }
    if (route.split("?")[0] === "/overview" || route === "/")
      location.replace("#/runs");
    if (
      ["/runs/training/integration", "/training/integration"].includes(
        route.split("?")[0],
      )
    ) {
      location.replace("#/runs?type=training");
      return;
    }
    if (route === "/training") location.replace("#/runs?type=training");
    else if (route.startsWith("/training/")) location.replace("#/runs" + route);
  }, [route]);
  const parts = route.split("?")[0].split("/").filter(Boolean),
    page = parts[0] || "runs";
  const title =
    nav.find((n) => n.id === page)?.label ||
    (page === "help" ? "使用指南" : "运行");
  useEffect(() => {
    document.title = `UEnv · ${title}`;
  }, [title]);
  let view: React.ReactNode;
  if (page === "runs")
    view =
      parts[1] === "training" ? (
        parts[2] === "new" ? (
          <TrainingNew key={route} />
        ) : parts[2] === "integration" ? (
          <Runs key={route} />
        ) : parts[2] ? (
          <TrainingDetail key={route} id={parts[2]} />
        ) : (
          <Runs key={route} />
        )
      ) : parts[1] === "new" ? (
        <RunWizard key={route} />
      ) : parts[2] === "episodes" ? (
        <Episode key={route} runId={parts[1]} n={Number(parts[3]) || 1} />
      ) : parts[1] ? (
        <RunDetail key={route} id={parts[1]} />
      ) : (
        <Runs key={route} />
      );
  else if (page === "datasets")
    view =
      parts[1] === "new" ? (
        <ComponentEditor key={route} scope="dataset" />
      ) : parts[1] ? (
        <DatasetDetail key={route} id={parts[1]} />
      ) : (
        <Datasets />
      );
  else if (page === "agents" || page === "tools")
    view =
      parts[1] === "new" ? (
        <ComponentEditor
          key={route}
          scope={page === "agents" ? "agent" : "tool"}
        />
      ) : (
        <ComponentCatalog
          key={page}
          kind={page === "agents" ? "agent" : "tool"}
        />
      );
  else if (page === "training" || page === "components" || page === "overview")
    view = null;
  else if (page === "cluster") view = <Cluster key={route} />;
  else if (page === "help") view = <Help />;
  else
    view = (
      <Empty
        title="页面不存在"
        action={<Button onClick={() => go("/runs")}>返回运行</Button>}
      />
    );
  return (
    <div className="app-shell">
      <aside className={`sidebar ${mobile ? "mobile-open" : ""}`}>
        <a className="brand" href="#/runs">
          <img src="/favicon.svg" alt="" />
          <span>
            UEnv<small>CONSOLE</small>
          </span>
          <span className="version">v2</span>
        </a>
        <button
          className="workspace-switch"
          onClick={() => setConnection(true)}
        >
          <span className="workspace-icon">研</span>
          <span>
            <b>{connectionConfig.name}</b>
            <small>本地演示空间</small>
          </span>
          <ChevronDown size={14} />
        </button>
        <nav>
          {nav.map((n, i) => (
            <React.Fragment key={n.id}>
              {(i === 0 || n.group !== nav[i - 1].group) && (
                <div className={`nav-label ${i ? "separator" : ""}`}>
                  {n.group}
                </div>
              )}
              <a className={page === n.id ? "active" : ""} href={`#/${n.id}`}>
                <n.icon size={18} />
                <span>{n.label}</span>
                {n.id === "runs" && (
                  <small>
                    {runs.filter(
                      (r) =>
                        r.state === "dispatched" &&
                        !training.some((t) => t.runIds.includes(r.id)),
                    ).length +
                      training.filter((t) => t.state === "running").length}
                  </small>
                )}
              </a>
            </React.Fragment>
          ))}
        </nav>
        <div className="sidebar-bottom">
          <a
            className="help-link"
            href="https://uenv.io"
            target="_blank"
            rel="noopener noreferrer"
          >
            <CircleHelp size={17} />
            使用指南
            <ArrowUpRight size={14} />
          </a>
          <div className="profile">
            <span>研</span>
            <div>
              <b>研究工作空间</b>
              <small>UEnv Console</small>
            </div>
            <button
              onClick={() => setConnection(true)}
              aria-label="工作空间设置"
            >
              <Settings2 size={16} />
            </button>
          </div>
        </div>
      </aside>
      {mobile && (
        <div className="mobile-scrim" onClick={() => setMobile(false)} />
      )}
      <div className="main-shell">
        <header className="topbar">
          <div className="breadcrumbs">
            <button
              className="mobile-menu"
              onClick={() => setMobile((v) => !v)}
              aria-label="打开导航"
            >
              <Menu size={20} />
            </button>
            <Home size={15} />
            <ChevronRight size={13} />
            <span>{title}</span>
            {parts[1] && (
              <>
                <ChevronRight size={13} />
                <b>
                  {parts[1] === "training"
                    ? parts[2] === "new"
                      ? "创建训练"
                      : "训练详情"
                    : parts[1] === "new"
                      ? "创建"
                      : parts[2] === "episodes"
                        ? "轨迹详情"
                        : "详情"}
                </b>
              </>
            )}
          </div>
          <div className="topbar-actions">
            <button className="global-search" onClick={() => setSearch(true)}>
              <Search size={15} />
              <span>搜索任务与资源</span>
              <kbd>Ctrl K</kbd>
            </button>
            <span className="demo-pill">
              <span />
              演示模式
            </span>
            <button
              className={`operation-button ${drawer ? "active" : ""}`}
              onClick={() => setDrawer((v) => !v)}
              aria-label="操作中心"
            >
              <Clock size={18} />
              {operations.some((o) => o.status === "running") && <i />}
            </button>
            <span className="avatar">研</span>
          </div>
        </header>
        <main key={page}>{view}</main>
        <footer className="app-footer">
          <span>UEnv Console</span>
          <span>前端预览 · 未连接后端</span>
        </footer>
      </div>
      {toast && (
        <div className="toast" role="status">
          <CheckCircle2 size={17} />
          {toast}
          <button aria-label="关闭提示" onClick={() => {}} />
        </div>
      )}
      {drawer && (
        <>
          <div className="drawer-scrim" onClick={() => setDrawer(false)} />
          <aside className="operations-drawer">
            <div className="panel-head">
              <h2>操作中心</h2>
              <Button
                onClick={() => setDrawer(false)}
                aria-label="关闭操作中心"
              >
                <X size={17} />
              </Button>
            </div>
            <p className="padded muted small">
              当前浏览器的模拟执行记录。关闭标签页会中断未完成的演示。
            </p>
            {operations.length ? (
              operations.map((o) => (
                <div className="operation-item" key={o.id}>
                  <div>
                    <b>{o.title}</b>
                    <Badge
                      value={o.status === "running" ? "dispatched" : o.status}
                    />
                  </div>
                  <p>{o.detail}</p>
                  <Progress value={o.at} total={o.steps.length} />
                  <ol>
                    {o.steps.map((s, i) => (
                      <li className={i < o.at ? "done" : ""} key={s}>
                        {i < o.at ? (
                          <CheckCircle2 size={13} />
                        ) : (
                          <Clock size={13} />
                        )}{" "}
                        {s}
                      </li>
                    ))}
                  </ol>
                  <small>{o.created} · 演示操作</small>
                </div>
              ))
            ) : (
              <Empty
                title="还没有操作记录"
                detail="数据准备、发布、导出和部署操作会出现在这里。"
              />
            )}
          </aside>
        </>
      )}
      {search && (
        <Modal title="搜索任务与资源" onClose={() => setSearch(false)}>
          <SearchBox
            value={q}
            onChange={setQ}
            placeholder="输入任务或数据集名称"
          />
          <div className="search-results">
            {[
              ...runs.map((r) => ({
                label: r.name,
                sub: r.id,
                path: "/runs/" + r.id,
              })),
              ...training.map((t) => ({
                label: t.name,
                sub: `训练 · ${t.id}`,
                path: "/runs/training/" + t.id,
              })),
              ...datasets.map((d) => ({
                label: d.name,
                sub: "数据集",
                path: "/datasets/" + d.id,
              })),
            ]
              .filter((x) =>
                `${x.label} ${x.sub}`.toLowerCase().includes(q.toLowerCase()),
              )
              .slice(0, 10)
              .map((x) => (
                <button
                  key={x.path}
                  onClick={() => {
                    go(x.path);
                    setSearch(false);
                  }}
                >
                  <Search size={16} />
                  <div>
                    <b>{x.label}</b>
                    <small>{x.sub}</small>
                  </div>
                  <ArrowRight size={15} />
                </button>
              ))}
          </div>
        </Modal>
      )}
      {connection && (
        <Modal
          title="工作空间设置"
          onClose={() => setConnection(false)}
          footer={
            <>
              <Button
                onClick={() => {
                  if (confirm("重置演示运行、训练和操作记录？")) reset();
                }}
              >
                重置演示数据
              </Button>
              <Button variant="primary" onClick={() => setConnection(false)}>
                保存预览设置
              </Button>
            </>
          }
        >
          <Notice>当前为离线前端预览。</Notice>
          <ConfigEditor
            value={connectionConfig}
            onChange={setConnectionConfig}
          />
        </Modal>
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(
  <Store>
    <App />
  </Store>,
);
