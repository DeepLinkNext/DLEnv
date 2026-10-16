import { useEffect, useState } from "react";
import { Github, KeyRound, LogOut, UserRound, HardDrive, Copy, Check } from "lucide-react";
import { createPersonalToken, listPersonalTokens, revokePersonalToken, revokeSession, type PlatformIdentity, type PersonalToken } from "./api";
import { useStore } from "./store";
import { Button, Modal, Notice } from "./ui";
import { StorageQuota } from "./StorageQuota";
import { CopyCommand } from "./CommandGuide";

export const accountName = (identity: PlatformIdentity) => identity.github ? identity.github.login || "GitHub 用户" : identity.user_name;
const date = (value: number) => new Date(value * 1000).toLocaleDateString("zh-CN");

export function AccountAvatar({ identity }: { identity: PlatformIdentity }) {
  const [failed, setFailed] = useState(false);
  return <span className="account-avatar">{identity.github && !failed
    ? <img src={identity.github.avatar_url} alt="" referrerPolicy="no-referrer" onError={() => setFailed(true)} />
    : <UserRound size={22} />}</span>;
}

function TokenSettings() {
  const { notify } = useStore();
  const [name, setName] = useState("");
  const [issued, setIssued] = useState<Awaited<ReturnType<typeof createPersonalToken>>>();
  const [items, setItems] = useState<PersonalToken[]>([]);
  const [total, setTotal] = useState(0), [offset, setOffset] = useState(0);
  const [revision, refresh] = useState(0), [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  const [confirm, setConfirm] = useState(""), [copied, setCopied] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(""); setConfirm("");
    listPersonalTokens(offset, controller.signal).then(value => {
      if (controller.signal.aborted) return;
      setItems(value.items); setTotal(value.total); setLoading(false);
    }).catch(() => { if (!controller.signal.aborted) { setError("无法读取令牌列表，请重试。"); setLoading(false); } });
    return () => controller.abort();
  }, [offset, revision]);
  const create = async (event: React.FormEvent) => {
    event.preventDefault(); setBusy(true); setError("");
    try {
      setIssued(await createPersonalToken(name.trim())); setCopied(false); setName("");
      setOffset(0); refresh(v => v + 1);
    } catch { setError("令牌创建未确认，请先刷新列表检查，再决定是否重试。"); }
    finally { setBusy(false); }
  };
  const revoke = async (token: PersonalToken) => {
    setBusy(true); setError("");
    try {
      await revokePersonalToken(token.id);
      if (issued?.token_id === token.id) setIssued(undefined);
      setConfirm(""); setOffset(0); refresh(v => v + 1); notify("令牌已撤销");
    } catch { setError("撤销未确认，请重试。"); }
    finally { setBusy(false); }
  };
  return <section className="settings-section">
    <div className="settings-heading"><h3>API 令牌</h3><p>用于在自己的机器上登录 UEnv CLI，有效期为 30 天。</p></div>
    <form className="token-create" onSubmit={create}>
      <label htmlFor="token-name">令牌名称<input id="token-name" value={name} maxLength={64} placeholder="例如：实验室 GPU" onChange={e => setName(e.target.value)} required /></label>
      <Button variant="primary" disabled={busy || !name.trim()} type="submit">{busy ? "处理中…" : "创建令牌"}</Button>
    </form>
    {error && <Notice tone="red">{error} <button className="text-button" onClick={() => refresh(v => v + 1)}>刷新列表</button></Notice>}
    {issued && <div className="token-receipt" aria-live="polite">
      <strong>令牌已创建，请现在复制</strong><p>有效至 {date(issued.expires_at)}。离开此设置窗口后无法再次查看。</p>
      <div className="token-secret"><input aria-label="新建的 API 令牌" type="password" value={issued.token} readOnly autoComplete="off" />
        <Button onClick={async () => { try { await navigator.clipboard.writeText(issued.token); setCopied(true); } catch { notify("复制失败，请选择令牌后手动复制。"); } }}>{copied ? <Check size={16} /> : <Copy size={16} />}{copied ? "已复制" : "复制令牌"}</Button></div>
    </div>}
    <div className="token-list" aria-busy={loading}>
      <div className="settings-row"><h4>我的令牌</h4><Button disabled={loading || busy} onClick={() => refresh(v => v + 1)}>刷新</Button></div>
      {loading ? <p className="muted">正在读取…</p> : !error && !items.length ? <div className="settings-empty"><KeyRound size={24} /><p>还没有 API 令牌</p><span>创建一个令牌，即可连接命令行。</span></div> : items.map(token => <div className="token-row" key={token.id}>
        <div><strong>{token.name || (token.purpose === "legacy" ? "历史访问令牌" : "未命名令牌")}</strong><p>创建于 {date(token.created_at)} · {token.expires_at <= Date.now() / 1000 ? "已过期" : "有效至"} {date(token.expires_at)}</p></div>
        {confirm === token.id ? <div className="token-confirm"><span>撤销后，使用它的 CLI 将无法继续访问。</span><Button disabled={busy} variant="danger" onClick={() => revoke(token)}>确认撤销</Button><Button disabled={busy} onClick={() => setConfirm("")}>取消</Button></div>
          : <Button disabled={busy} onClick={() => setConfirm(token.id)}>撤销</Button>}
      </div>)}
      {total > 20 && <div className="settings-row"><Button disabled={loading || offset === 0} onClick={() => setOffset(v => Math.max(0, v - 20))}>上一页</Button><span>{Math.floor(offset / 20) + 1} / {Math.ceil(total / 20)}</span><Button disabled={loading || offset + 20 >= total} onClick={() => setOffset(v => v + 20)}>下一页</Button></div>}
    </div>
    <div className="settings-help"><h4>连接命令行</h4><p>在 GPU 机器的终端执行，按提示粘贴令牌。</p><CopyCommand command={`uenv login --url ${location.origin}`} /><p className="muted">退出网页不会撤销 API 令牌。当前用于登录网页的凭据不在此列表中。</p></div>
  </section>;
}

export function Settings({ onClose }: { onClose: () => void }) {
  const { identity, capabilities, setToken, notify } = useStore();
  const [tab, select] = useState("account"), [busy, setBusy] = useState(false);
  if (!identity) return null;
  const tabs = [{ id: "account", label: "账户", icon: UserRound }, { id: "tokens", label: "API 令牌", icon: KeyRound }, { id: "storage", label: "用量与存储", icon: HardDrive }];
  return <Modal title="设置" onClose={onClose} wide>
    <div className="account-settings">
      <nav className="settings-nav" aria-label="设置分类">{tabs.map(item => <button key={item.id} aria-current={tab === item.id ? "page" : undefined} className={tab === item.id ? "active" : ""} onClick={() => select(item.id)}><item.icon size={18} />{item.label}</button>)}</nav>
      <div className="settings-content">
        {tab === "account" && <section className="settings-section">
          <div className="settings-heading"><h3>账户</h3><p>管理你的个人信息和网页登录。</p></div>
          <div className="account-summary"><AccountAvatar identity={identity} /><div><strong>{accountName(identity)}</strong><span>{identity.github ? <><Github size={14} /> GitHub 账户</> : "UEnv 账户"}</span></div></div>
          <dl className="account-details"><div><dt>工作空间</dt><dd>{identity.personal ? "个人空间" : identity.workspace_name}</dd></div><div><dt>角色</dt><dd>{({ reader: "只读成员", member: "成员", admin: "空间管理员" })[identity.role]}</dd></div></dl>
          <div className="settings-signout"><div><h4>退出登录</h4><p>{capabilities?.session_authenticated ? "结束当前网页登录，其他 API 令牌继续有效。" : "结束当前连接。"}</p></div><Button disabled={busy} onClick={async () => {
            setBusy(true);
            try { await revokeSession(); onClose(); setToken(""); notify("已退出登录"); }
            catch { notify("退出未确认，请重试。"); setBusy(false); }
          }}><LogOut size={16} />退出登录</Button></div>
        </section>}
        <div hidden={tab !== "tokens"}><TokenSettings /></div>
        {tab === "storage" && <StorageQuota onNavigate={onClose} />}
      </div>
    </div>
  </Modal>;
}
