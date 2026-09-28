import { useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Download,
  Play,
} from "lucide-react";
import { Config, download } from "./domain";
import { useStore } from "./store";
import {
  Button,
  Modal,
  Steps,
  ConfigEditor,
  YamlView,
  Notice,
  Validation,
  Field,
} from "./ui";
import { stringify } from "yaml";
export interface WorkflowSpec {
  title: string;
  description: string;
  config: Config;
  steps: string[];
  filename?: string;
  onDone?: (config: Config) => void;
  validate?: (config: Config) => string[];
  recipes?: { id: string; label: string; config: Config }[];
  localFiles?: boolean;
}
export function Workflow({
  spec,
  onClose,
}: {
  spec: WorkflowSpec;
  onClose: () => void;
}) {
  const { operate, operations } = useStore();
  const [config, setConfig] = useState<Config>(structuredClone(spec.config)),
    [step, setStep] = useState(0),
    [op, setOp] = useState(""),
    [fail, setFail] = useState(false);
  const [files, setFiles] = useState<string[]>([]);
  const operation = operations.find((o) => o.id === op);
  const errors = spec.validate?.(config) || [];
  return (
    <Modal
      wide
      title={spec.title}
      onClose={onClose}
      footer={
        step === 2 ? (
          <>
            <Button
              onClick={() =>
                download(
                  spec.filename || "operation-config.yaml",
                  stringify(config),
                )
              }
            >
              <Download size={15} />
              下载配置
            </Button>
            {operation?.status === "failed" && (
              <Button
                onClick={() => {
                  setStep(0);
                  setFail(false);
                }}
              >
                修改并重试
              </Button>
            )}
            <Button variant="primary" onClick={onClose}>
              完成
            </Button>
          </>
        ) : (
          <>
            <Button onClick={() => (step ? setStep(0) : onClose())}>
              <ArrowLeft size={14} />
              {step ? "返回配置" : "取消"}
            </Button>
            <Button
              onClick={() =>
                download(
                  spec.filename || "operation-config.yaml",
                  stringify(config),
                )
              }
            >
              <Download size={14} />
              导出
            </Button>
            <Button
              variant="primary"
              disabled={!!errors.length}
              onClick={() => {
                if (step === 0) setStep(1);
                else {
                  setStep(2);
                  const id = operate(
                    spec.title,
                    spec.steps,
                    spec.description,
                    () => spec.onDone?.(config),
                    fail,
                  );
                  setOp(id);
                }
              }}
            >
              {step ? "开始演示" : "检查配置"}
              {step ? <Play size={14} /> : <ArrowRight size={14} />}
            </Button>
          </>
        )
      }
    >
      <Steps labels={["配置操作", "检查与确认", "执行结果"]} current={step} />
      {step === 0 && (
        <>
          <p className="workflow-description">{spec.description}</p>
          {spec.recipes && (
            <Field label="数据准备配方">
              <select
                value={config.recipe}
                onChange={(e) => {
                  const r = spec.recipes!.find((x) => x.id === e.target.value);
                  if (r) setConfig(structuredClone(r.config));
                }}
              >
                {spec.recipes.map((r) => (
                  <option value={r.id} key={r.id}>
                    {r.label}
                  </option>
                ))}
              </select>
            </Field>
          )}
          {spec.localFiles && (
            <Field
              label="本地数据文件（可选）"
              hint="仅在浏览器中预览所选文件名；不会上传到远端。"
            >
              <input
                type="file"
                multiple
                onChange={(e) =>
                  setFiles(
                    Array.from(e.target.files || []).map(
                      (f) => `${f.name} · ${f.size.toLocaleString()} bytes`,
                    ),
                  )
                }
              />
              {files.map((f) => (
                <small key={f}>{f}</small>
              ))}
            </Field>
          )}
          <ConfigEditor
            value={
              spec.recipes
                ? Object.fromEntries(
                    Object.entries(config).filter(([k]) => k !== "recipe"),
                  )
                : config
            }
            onChange={(v) =>
              setConfig(spec.recipes ? { ...v, recipe: config.recipe } : v)
            }
          />
          {errors.length > 0 && <Validation errors={errors} />}
        </>
      )}
      {step === 1 && (
        <>
          <Notice>
            执行过程为前端演示。不会修改服务、发布数据或执行代码。
          </Notice>
          <Validation errors={errors} />
          <YamlView
            value={config}
            name={spec.filename || "operation-config.yaml"}
          />
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={fail}
              onChange={(e) => setFail(e.target.checked)}
            />
            演示失败分支（用于检查错误恢复）
          </label>
        </>
      )}
      {step === 2 && (
        <div className="workflow-report">
          <div
            className={`report-icon ${operation?.status === "failed" ? "red" : ""}`}
          >
            <CheckCircle2 size={32} />
          </div>
          <h3>
            {operation?.status === "running"
              ? "正在演示操作…"
              : operation?.status === "failed"
                ? "演示操作未完成"
                : "演示操作已完成"}
          </h3>
          <p>记录已保存到当前浏览器的操作中心。</p>
          <div className="operation-steps">
            {spec.steps.map((s, i) => (
              <div key={s} className={(operation?.at || 0) > i ? "done" : ""}>
                <span>
                  {(operation?.at || 0) > i ? (
                    <CheckCircle2 size={17} />
                  ) : (
                    i + 1
                  )}
                </span>
                <b>{s}</b>
                <small>{(operation?.at || 0) > i ? "演示完成" : "等待"}</small>
              </div>
            ))}
          </div>
          {operation?.status === "failed" && (
            <Notice tone="orange">
              此为手动选择的失败演示；配置已保留，可返回修改并重试。没有执行任何远端操作。
            </Notice>
          )}
        </div>
      )}
    </Modal>
  );
}
