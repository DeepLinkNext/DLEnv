import {
  AlertCircle,
  ArrowUpRight,
  CheckCircle2,
  Download,
  Info,
  Search,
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
