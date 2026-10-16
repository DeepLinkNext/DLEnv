import { StorageQuota } from "./StorageQuota";
import { Login } from './Login';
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
import { Config, go, sources } from "./domain";
import {
  ComponentEditor,
  ComponentCatalog,
  DatasetDetail,
  Datasets,
} from "./Resources";
import { Episode, RunDetail, Runs, RunWizard } from "./Runs";
import { Store, useStore } from "./store";
import { revokeSession, createPersonalToken } from "./api";
import { OperationStatus } from "./ResourceDelivery";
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
  const {
    operations,
    toast,
    notify,
    operationError,
    refreshOperations,
    operationOffset,
    nextOperationOffset,
    setOperationOffset,
    capabilities,
    identity,
    capabilityError,
    setToken,
    tokenPresent,
    tokenRevision,
  } = useStore();
  const [tokenInput, setTokenInput] = useState("");
  const [cliToken, setCliToken] = useState('');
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
      location.replace("#/runs");
      return;
    }
    if (route === "/training") location.replace("#/runs");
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
  const routeIdentity = (part: string | undefined) => {
    try {
      return decodeURIComponent(part || "");
    } catch {
      return "";
    }
  };
  let view: React.ReactNode;
  if (page === "runs")
    view =
      parts[1] === "training" ? (
        parts[2] === "new" ? (
          <TrainingNew key={route} />
        ) : parts[2] === "integration" ? (
          <Runs key={route} />
        ) : parts[2] ? (
          <TrainingDetail key={route} id={routeIdentity(parts[2])} />
        ) : (
          <Runs key={route} />
        )
      ) : parts[1] === "new" ? (
        new URLSearchParams(route.split("?")[1]).get("purpose") ===
        "training" ? (
          <TrainingNew key={route} />
        ) : (
          <RunWizard key={route} />
        )
      ) : parts[2] === "episodes" ? (
        <Episode
          key={route}
          runId={routeIdentity(parts[1])}
          id={routeIdentity(parts[3])}
        />
      ) : parts[1] ? (
        <RunDetail key={route} id={routeIdentity(parts[1])} />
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
        <Datasets key={route} />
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
          key={route}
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
  if (capabilities?.platform && !identity && !capabilities.management) return <Login/>;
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
            <b>{identity ? identity.personal ? `${identity.user_name} 的个人空间` : identity.workspace_name : capabilities?.platform ? "待登录" : connectionConfig.name}</b>
            <small>管理入口 /api</small>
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
              </a>
            </React.Fragment>
          ))}
        </nav>
        <div className="sidebar-bottom">
          <a
            className="help-link"
            href="http://uenv.io"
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
              <b>{identity?.user_name || (capabilities?.platform ? "待登录" : "研究工作空间")}</b>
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
              <span>定位任务与资源</span>
              <kbd>Ctrl K</kbd>
            </button>
            <span className="demo-pill">
              <span />
              真实后端
            </span>
            <button
              className={`operation-button ${drawer ? "active" : ""}`}
              onClick={() => setDrawer((v) => !v)}
              aria-label="操作中心"
            >
              <Clock size={18} />
              {operations.some((o) => o.state === "running") && <i />}
            </button>
            <span className="avatar">研</span>
          </div>
        </header>
        <main key={`${page}:${tokenRevision}:${capabilities ? capabilities.platform ? identity?.user_id + ":" + identity?.workspace_id : "internal" : "checking"}`}>{view}</main>
        <footer className="app-footer">
          <span>UEnv Console</span>
          <span>任务、资源与训练状态来自后端服务</span>
        </footer>
      </div>
      {toast && (
        <div className="toast" role="status">
          <CheckCircle2 size={17} />
          {toast}
          <button aria-label="关闭提示" onClick={() => notify("")} />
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
              操作记录保存在服务端。界面刷新不改变任务执行，成功状态由所属模块确认。
            </p>
            {!tokenPresent && (
              <Notice>查看管理操作需要在工作空间设置中提供管理令牌。</Notice>
            )}
            {operationError && <Notice tone="red">{operationError}</Notice>}
            <Button
              onClick={() => {
                setDrawer(false);
                go("/runs?tab=submissions");
              }}
            >
              查看任务提交记录
            </Button>
            <Button onClick={refreshOperations}>刷新</Button>
            {operations.map((operation) => (
              <OperationStatus
                key={operation.id}
                operation={operation}
                onRefresh={refreshOperations}
              />
            ))}
            {tokenPresent && !operations.length && !operationError && (
              <Empty title="本页暂无操作" />
            )}
            <div className="padded">
              <Button
                disabled={operationOffset === 0}
                onClick={() =>
                  setOperationOffset(Math.max(0, operationOffset - 20))
                }
              >
                上一页
              </Button>
              <Button
                disabled={nextOperationOffset === undefined}
                onClick={() => setOperationOffset(nextOperationOffset!)}
              >
                下一页
              </Button>
            </div>
          </aside>
        </>
      )}
      {search && (
        <Modal title="定位任务与资源" onClose={() => setSearch(false)}>
          <SearchBox
            value={q}
            onChange={setQ}
            placeholder="输入任务或数据集名称"
          />
          <Notice>
            输入完整运行 ID 可直接查询；资源按关键词打开对应的真实目录。
          </Notice>
          <div className="search-results">
            {q.trim() &&
              [
                {
                  label: "按 ID 查询运行",
                  path: "/runs/" + encodeURIComponent(q.trim()),
                },
                {
                  label: "搜索数据集",
                  path: "/datasets?search=" + encodeURIComponent(q.trim()),
                },
                {
                  label: "搜索智能体",
                  path: "/agents?search=" + encodeURIComponent(q.trim()),
                },
                {
                  label: "搜索工具",
                  path: "/tools?search=" + encodeURIComponent(q.trim()),
                },
              ].map((item) => (
                <button
                  key={item.path}
                  onClick={() => {
                    go(item.path);
                    setSearch(false);
                  }}
                >
                  <Search size={16} />
                  <span>
                    {item.label}：{q.trim()}
                  </span>
                </button>
              ))}
          </div>
        </Modal>
      )}
      {connection && (
        <Modal
          title="工作空间设置"
          onClose={() => setConnection(false)}
          footer={<Button onClick={() => setConnection(false)}>关闭</Button>}
        >
          <Notice>
            服务连接与管理目标由后端配置。
            {capabilities?.authorization_required &&
              (capabilities.session_authenticated ? "网页登录状态由安全会话保存。" : "手动输入的令牌仅保留在当前标签页内存。")}
          </Notice>
          {capabilityError && <Notice tone="red">{capabilityError}</Notice>}
          {identity && <p>当前账号：{identity.user_name}；工作空间：{identity.personal ? "个人空间" : identity.workspace_name}；角色：{({reader:"只读成员",member:"成员",admin:"空间管理员"})[identity.role]}。</p>}
          {identity && <section><Button onClick={async()=>{
            try { const issued=await createPersonalToken(); setCliToken(issued.token); }
            catch { notify('创建 CLI 令牌失败，请重试。'); }
          }}>创建 CLI 登录令牌</Button>
          {cliToken && <label>仅显示本次创建的令牌（30 天有效）<input readOnly type="password" value={cliToken}/><Button onClick={async()=>{await navigator.clipboard.writeText(cliToken);notify('已复制');}}>复制</Button></label>}
          </section>}
          {capabilities && (
            <p>
              任务提交：{capabilities.submissions ? "已配置" : "未配置"}；发布：
              {capabilities.publication ? "已配置" : "未启用"}；节点维护：
              {capabilities.deployment ? "已配置" : "未配置"}；训练：
              {capabilities.training ? "已配置" : "未配置"}。
            </p>
          )}
          {(capabilities?.authorization_required || capabilityError) && (
            <>
              <label>
                {capabilities?.platform ? "个人访问令牌" : "访问令牌"}
                <input
                  type="password"
                  autoComplete="off"
                  value={tokenInput}
                  onChange={(event) => setTokenInput(event.target.value)}
                />
              </label>
              <Button
                onClick={() => {
                  setToken(tokenInput);
                  setTokenInput("");
                  refreshOperations();
                }}
              >
                应用到当前标签页
              </Button>
              <Button
                disabled={!tokenPresent}
                onClick={() => {
                  setToken("");
                  setTokenInput("");
                }}
              >
                清除令牌
              </Button>
              {tokenPresent && <p>已提供令牌，每次请求仍由服务端校验权限。</p>}
              {identity && <Button onClick={async () => {
                try { await revokeSession(); setToken(""); setTokenInput(""); setCliToken(''); notify("已退出当前登录。"); }
                catch { notify("撤销未确认，请重试；当前连接仍保留。"); }
              }}>退出并撤销此令牌</Button>}
            </>
          )}
          {identity && capabilities?.platform && <StorageQuota key={identity.workspace_id} />}
          {!capabilities?.platform && <ConfigEditor
            value={connectionConfig}
            onChange={setConnectionConfig}
          />}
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
