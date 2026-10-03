import {
  AlertCircle,
  ArrowUpRight,
  Check,
  CheckCircle2,
  ChevronRight,
  Download,
  Info,
  Plus,
  Search,
  Trash2,
  X,
} from "lucide-react";
import React, { useEffect, useRef, useState } from "react";
import { parse, stringify, YAMLParseError } from "yaml";
import { Config, download, stateColor, stateNames } from "./domain";
export const IconArrow = ArrowUpRight;
export function Button({
  children,
  variant = "",
  ...p
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: string }) {
  return (
    <button {...p} className={`btn ${variant} ${p.className || ""}`}>
      {children}
    </button>
  );
}
export function Badge({ value, label }: { value: string; label?: string }) {
  return (
    <span className={`badge ${stateColor[value] || value}`}>
      <i />
      {label || stateNames[value] || value}
    </span>
  );
}
export function PageHead({
  title,
  description,
  actions,
}: {
  title: string;
  description?: string;
  actions?: React.ReactNode;
}) {
  return (
    <div className="page-head">
      <div>
        <h1>{title}</h1>
        {description && <p>{description}</p>}
      </div>
      <div className="actions">{actions}</div>
    </div>
  );
}
export function Panel({
  title,
  extra,
  children,
  className = "",
}: {
  title?: string;
  extra?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <section className={`panel ${className}`}>
      {title && (
        <div className="panel-head">
          <h2>{title}</h2>
          {extra}
        </div>
      )}
      {children}
    </section>
  );
}
export function Metric({
  label,
  value,
  sub,
  icon,
  color = "blue",
}: {
  label: string;
  value: React.ReactNode;
  sub?: React.ReactNode;
  icon?: React.ReactNode;
  color?: string;
}) {
  return (
    <div className="metric">
      <div className="metric-top">
        {label}
        <span className={`metric-icon ${color}`}>{icon}</span>
      </div>
      <div className="metric-value">{value}</div>
      <div className="metric-sub">{sub}</div>
    </div>
  );
}
export function Tabs({
  items,
  value,
  onChange,
}: {
  items: { id: string; label: string; count?: number }[];
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div className="tabs">
      {items.map((t) => (
        <button
          key={t.id}
          className={value === t.id ? "active" : ""}
          onClick={() => onChange(t.id)}
        >
          {t.label}
          {t.count !== undefined && <span>{t.count}</span>}
        </button>
      ))}
    </div>
  );
}
export function SearchBox({
  value,
  onChange,
  placeholder = "搜索…",
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
}) {
  return (
    <label className="search">
      <Search size={16} />
      <input
        aria-label={placeholder}
        placeholder={placeholder}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      {value && (
        <button onClick={() => onChange("")} aria-label="清空搜索">
          <X size={13} />
        </button>
      )}
    </label>
  );
}
export function Progress({
  value,
  total,
  label = true,
}: {
  value: number;
  total: number;
  label?: boolean;
}) {
  const ratio = Math.min(100, total > 0 ? (value / total) * 100 : 0);
  return (
    <div className="progress-wrap">
      <div className="progress">
        <span style={{ width: `${ratio}%` }} />
      </div>
      {label && (
        <div className="progress-caption">
          <span>
            {value.toLocaleString()} / {total.toLocaleString()}
          </span>
          <b>{ratio.toFixed(0)}%</b>
        </div>
      )}
    </div>
  );
}
export function Empty({
  title = "暂无数据",
  detail,
  action,
}: {
  title?: string;
  detail?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="empty">
      <Search size={27} />
      <h3>{title}</h3>
      <p>{detail || "试试调整筛选条件。"}</p>
      {action}
    </div>
  );
}
export function Notice({
  children,
  tone = "blue",
}: {
  children: React.ReactNode;
  tone?: string;
}) {
  return (
    <div className={`notice ${tone}`}>
      <Info size={16} />
      <div>{children}</div>
    </div>
  );
}
export function Field({
  label,
  hint,
  children,
  className = "",
}: {
  label: string;
  hint?: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <label className={`field ${className}`}>
      <span>{label}</span>
      {children}
      {hint && <small>{hint}</small>}
    </label>
  );
}
export function Toggle({
  label,
  checked,
  onChange,
  hint,
  disabled = false,
}: {
  label: string;
  checked: boolean;
  onChange: (v: boolean) => void;
  hint?: string;
  disabled?: boolean;
}) {
  return (
    <label className="toggle-row">
      <span>
        <b>{label}</b>
        {hint && <small>{hint}</small>}
      </span>
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        disabled={disabled}
      />
      <span className="switch" />
    </label>
  );
}
export function Modal({
  title,
  children,
  onClose,
  footer,
  wide = false,
}: {
  title: string;
  children: React.ReactNode;
  onClose: () => void;
  footer?: React.ReactNode;
  wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    ref.current?.showModal();
    return () => ref.current?.close();
  }, []);
  return (
    <dialog
      ref={ref}
      onCancel={onClose}
      className={wide ? "wide" : ""}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="modal-head">
        <div>
          <h2>{title}</h2>
        </div>
        <Button aria-label="关闭" onClick={onClose}>
          <X size={18} />
        </Button>
      </div>
      <div className="modal-body">{children}</div>
      {footer && <div className="modal-foot">{footer}</div>}
    </dialog>
  );
}
export function RunCreationLayout({
  steps,
  current,
  children,
  summary,
  footer,
}: {
  steps: string[];
  current: number;
  children: React.ReactNode;
  summary: React.ReactNode;
  footer: React.ReactNode;
}) {
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "smooth" });
  }, [current]);
  return (
    <>
      <Steps labels={steps} current={current} />
      <div className="wizard-layout">
        <Panel className="wizard-body">
          {children}
          <div className="wizard-footer">{footer}</div>
        </Panel>
        <aside className="wizard-summary">
          <h3>本次运行</h3>
          {summary}
        </aside>
      </div>
    </>
  );
}
export function Steps({
  labels,
  current,
}: {
  labels: string[];
  current: number;
}) {
  return (
    <div className="steps">
      {labels.map((s, i) => (
        <React.Fragment key={s}>
          <div
            className={i === current ? "current" : i < current ? "done" : ""}
          >
            <span>
              {i < current ? (
                <Check size={14} />
              ) : (
                String(i + 1).padStart(2, "0")
              )}
            </span>
            {s}
          </div>
          {i < labels.length - 1 && <ChevronRight size={15} />}
        </React.Fragment>
      ))}
    </div>
  );
}
const labels: Record<string, string> = {
  temperature: "温度",
  top_p: "Top P",
  max_output_tokens: "单次输出 token 上限",
  stop: "停止字符串",
  total_timeout_ms: "总超时（毫秒）",
  finalize_reserve_ms: "收尾预留（毫秒）",
  max_generations: "生成次数上限",
  max_tool_calls: "工具调用上限",
  max_total_output_tokens: "累计输出 token 上限",
  max_attempts: "最大尝试次数",
  initial_backoff_ms: "初始退避（毫秒）",
  max_backoff_ms: "最大退避（毫秒）",
  cpu_cores: "CPU 核数",
  memory_bytes: "内存（字节）",
  disk_bytes: "工作区容量（字节）",
  process_limit: "进程数",
  model_id: "模型名称",
  endpoint: "服务地址",
  credential_ref: "凭据引用",
  source: "采样来源",
  system_prompt: "系统提示词",
  history_policy: "历史保留策略",
  implementation: "实现引用",
  config: "配置",
  resources: "资源预算",
  generation: "生成参数",
  limits: "执行预算",
  retry: "基础设施重试",
  training: "训练记录",
  require_token_trace: "要求真实 token 记录",
  schema_version: "契约版本",
  trajectory_retention_days: "轨迹保留天数",
  max_transport_retries: "模型传输重试（固定为 0）",
  queue_capacity: "队列容量",
  capacity: "并发槽位",
  components: "组件声明",
  rate_limit: "限流",
  enabled: "启用",
  nnodes: "节点数",
  n_gpus_per_node: "每节点 GPU",
  train_batch_size: "训练批大小",
  max_prompt_length: "Prompt 长度",
  max_response_length: "Response 长度",
  path: "路径",
  total_epochs: "Epoch 数",
  save_freq: "保存频率",
  n: "每题采样数",
  default_local_dir: "检查点目录",
  staleness_threshold: "陈旧度阈值",
  partial_rollout: "允许部分 rollout",
  output_dir: "输出目录",
  listen_host: "网关监听地址",
  advertise_host: "Worker 可达地址",
  timeout: "等待时间（秒）",
};
export function ConfigEditor({
  value,
  onChange,
  path = "",
  depth = 0,
}: {
  value: any;
  onChange: (v: any) => void;
  path?: string;
  depth?: number;
}) {
  const key = path.split(".").pop() || "";
  const label = labels[key] || key;
  if (Array.isArray(value))
    return (
      <div className="config-group">
        <div className="config-label">
          {label || "列表"} <code>{path}</code>
        </div>
        {value.map((v, i) => (
          <div className="array-row" key={i}>
            {v && typeof v === "object" && !Array.isArray(v) ? (
              <details className="array-detail">
                <summary>
                  {v.name || v.id || v.split || `第 ${i + 1} 项`}
                  <code>{v.implementation?.id || v.subset || ""}</code>
                </summary>
                <ConfigEditor
                  value={v}
                  onChange={(n) =>
                    onChange(value.map((x, j) => (j === i ? n : x)))
                  }
                  path={`${path}.${i}`}
                  depth={depth + 1}
                />
              </details>
            ) : (
              <ConfigEditor
                value={v}
                onChange={(n) =>
                  onChange(value.map((x, j) => (j === i ? n : x)))
                }
                path={`${path}.${i}`}
                depth={depth + 1}
              />
            )}
            <Button
              aria-label={`移除 ${path} 第 ${i + 1} 项`}
              onClick={() => onChange(value.filter((_, j) => j !== i))}
            >
              <Trash2 size={14} />
            </Button>
          </div>
        ))}
        <Button
          onClick={() =>
            onChange([...value, value.length ? structuredClone(value[0]) : ""])
          }
        >
          <Plus size={13} />
          添加一项
        </Button>
      </div>
    );
  if (value !== null && typeof value === "object")
    return (
      <div className={depth ? "config-group" : "config-root"}>
        {depth > 0 && (
          <div className="config-label">
            {label}
            <code>{path}</code>
          </div>
        )}
        <div className="config-fields">
          {Object.entries(value).map(([k, v]) => (
            <ConfigEditor
              key={k}
              value={v}
              onChange={(n) => onChange({ ...value, [k]: n })}
              path={path ? `${path}.${k}` : k}
              depth={depth + 1}
            />
          ))}
        </div>
        {Object.keys(value).length === 0 && (
          <small className="muted">无需额外配置</small>
        )}
        {key === "hosts" && (
          <Button
            onClick={() => {
              const sample = Object.values(value)[0];
              if (sample)
                onChange({
                  ...value,
                  [`node-${Object.keys(value).length + 1}`]:
                    structuredClone(sample),
                });
            }}
          >
            <Plus size={14} />
            添加节点（请调整地址与目录）
          </Button>
        )}
      </div>
    );
  if (typeof value === "boolean")
    return (
      <Toggle label={label} hint={path} checked={value} onChange={onChange} />
    );
  const enums =
    key === "source"
      ? ["real", "simulated"]
      : key === "history_policy"
        ? ["full", "last_generation"]
        : null;
  return (
    <Field label={label} hint={path}>
      {enums ? (
        <select value={value} onChange={(e) => onChange(e.target.value)}>
          {enums.map((x) => (
            <option key={x}>{x}</option>
          ))}
        </select>
      ) : typeof value === "number" ? (
        <input
          type="number"
          step="any"
          value={value}
          readOnly={key === "max_transport_retries"}
          onChange={(e) => onChange(Number(e.target.value))}
        />
      ) : String(value || "").length > 95 || key === "system_prompt" ? (
        <textarea
          rows={3}
          value={value || ""}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : (
        <input
          value={value === null ? "" : String(value)}
          placeholder={value === null ? "null / 未设置" : ""}
          onChange={(e) => onChange(e.target.value || null)}
        />
      )}
    </Field>
  );
}
export function YamlView({
  value,
  name = "config.yaml",
  editable = false,
  onApply,
  applyLabel = "确认修改",
  appliedMessage = "修改已应用。",
  onDirtyChange,
  disabled = false,
}: {
  value: Config;
  name?: string;
  editable?: boolean;
  onApply?: (c: Config) => void | boolean;
  applyLabel?: string;
  appliedMessage?: string;
  onDirtyChange?: (dirty: boolean) => void;
  disabled?: boolean;
}) {
  const [text, setText] = useState(stringify(value)),
    [error, setError] = useState(""),
    [appliedValue, setAppliedValue] = useState<string>();
  const dirty = text !== stringify(value);
  useEffect(() => {
    setText(stringify(value));
    onDirtyChange?.(false);
  }, [value, onDirtyChange]);
  return (
    <div className="yaml-view">
      <div className="code-head">
        <span>{name}</span>
        <Button
          onClick={() => download(name, editable ? text : stringify(value))}
        >
          <Download size={14} />
          下载 YAML
        </Button>
      </div>
      {editable ? (
        <textarea
          aria-label={name + " 配置编辑器"}
          className="code-editor"
          value={text}
          disabled={disabled}
          onChange={(e) => {
            setText(e.target.value);
            setAppliedValue(undefined);
            setError("");
            onDirtyChange?.(e.target.value !== stringify(value));
          }}
          spellCheck={false}
        />
      ) : (
        <pre>{stringify(value)}</pre>
      )}
      {editable && (
        <div className="code-foot">
          <span
            className={error ? "error-text" : "editor-status"}
            role="status"
          >
            {error ||
              (dirty
                ? "有未应用的修改"
                : appliedValue === stringify(value)
                  ? appliedMessage
                  : "当前配置")}
          </span>
          <Button
            disabled={disabled || !onApply}
            variant="primary"
            onClick={() => {
              if (disabled || !onApply) return;
              try {
                const c = parse(text);
                if (!c || typeof c !== "object" || Array.isArray(c))
                  throw Error("配置必须是一个对象");
                if (onApply(c) === false)
                  throw Error("配置未通过检查，请根据提示修改。");
                setText(stringify(c));
                onDirtyChange?.(false);
                setAppliedValue(stringify(c));
                setError("");
              } catch (e) {
                setError(
                  e instanceof YAMLParseError
                    ? `YAML 格式有误${e.linePos?.[0] ? `（第 ${e.linePos[0].line} 行）` : ""}，请检查缩进、括号和冒号。`
                    : e instanceof Error
                      ? e.message
                      : "修改未能应用，请检查配置。",
                );
              }
            }}
          >
            {applyLabel}
          </Button>
        </div>
      )}
    </div>
  );
}
export function Trend({
  values,
  color = "#4584ee",
  height = 130,
}: {
  values: number[];
  color?: string;
  height?: number;
}) {
  const w = 600,
    h = height,
    pad = 12,
    min = Math.min(...values),
    max = Math.max(...values);
  const pts = values
    .map(
      (v, i) =>
        `${pad + (i * (w - 2 * pad)) / (values.length - 1)},${h - pad - ((v - min) / (max - min || 1)) * (h - pad * 2)}`,
    )
    .join(" ");
  return (
    <svg
      className="trend"
      viewBox={`0 0 ${w} ${h}`}
      role="img"
      aria-label="已读取指标记录趋势图"
    >
      {[0, 1, 2, 3].map((i) => (
        <line
          key={i}
          x1="0"
          y1={pad + (i * (h - 2 * pad)) / 3}
          x2={w}
          y2={pad + (i * (h - 2 * pad)) / 3}
          stroke="#e9eef5"
          strokeDasharray="4 5"
        />
      ))}
      <polygon
        points={`${pad},${h} ${pts} ${w - pad},${h}`}
        fill={color}
        opacity=".07"
      />
      <polyline
        points={pts}
        fill="none"
        stroke={color}
        strokeWidth="2.5"
        strokeLinejoin="round"
      />
    </svg>
  );
}
export function Validation({ errors }: { errors: string[] }) {
  return errors.length ? (
    <div className="validation error">
      <AlertCircle size={17} />
      <div>
        {errors.map((e) => (
          <div key={e}>{e}</div>
        ))}
      </div>
    </div>
  ) : (
    <div className="validation success">
      <CheckCircle2 size={17} />
      前端字段检查通过；组件解析和执行条件需在后续接入时由系统确认。
    </div>
  );
}
