import { useEffect, useRef, useState } from "react";
import { ComponentSource } from "./ComponentSource";
import type { ResourcePublication } from "./domain";
import { useStore } from "./store";
import * as api from "./api";
import {
  Badge,
  Button,
  Empty,
  Field,
  Modal,
  Notice,
  Panel,
  YamlView,
} from "./ui";

const errorText = (error: unknown) =>
  error instanceof Error ? error.message : "操作失败。";
const stages: Record<string, string> = {
  received: "请求已登记",
  building: "构建并校验代码包",
  publishing: "发布固定代码版本",
  preparing_data: "转换并校验数据",
  publishing_data: "发布固定数据版本",
  applying_configuration: "应用节点配置并检查准备状态",
  delivering_credential: "交付模型凭据",
  preparing_and_submitting: "准备并提交训练",
  submitted: "训练已提交",
  finished: "处理完成",
};

// Three current callers (editor, publication and credentials) query the same
// durable operation. This hook does not advance or persist business status.
export function useOperation(id: string) {
  const [operation, setOperation] = useState<api.Operation>(),
    [error, setError] = useState(""),
    [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    setOperation(undefined);
    setError("");
    if (!id) return () => controller.abort();
    async function read() {
      let again = true;
      try {
        const value = await api.getOperation(id, controller.signal);
        if (!controller.signal.aborted) {
          setOperation(value);
          setError("");
          again = value.state === "running";
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(errorText(e));
      }
      if (again && !controller.signal.aborted) timer = setTimeout(read, 2500);
    }
    void read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, revision]);
  return { operation, error, refresh: () => setRevision((v) => v + 1) };
}

export function OperationStatus({
  operation,
  onRefresh,
}: {
  operation: api.Operation;
  onRefresh: () => void;
}) {
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const deliveries =
    operation.kind === "resource_enable" ||
    operation.kind === "credential_register"
      ? operation.result?.workers
      : undefined;
  return (
    <Panel
      title={api.operationLabels[operation.kind]}
      extra={
        <Badge
          value={operation.state}
          label={api.operationStates[operation.state]}
        />
      }
    >
      <div className="padded">
        <code>{operation.id}</code>
        <p>{stages[operation.stage] || api.operationStates[operation.state]}</p>
        {!stages[operation.stage] && operation.stage && <details><summary>处理详情</summary><code>{operation.stage}</code></details>}
        {operation.error && <Notice tone="red">{operation.error}</Notice>}
        {operation.state === "unknown" && (
          <Notice>提交结果暂未确认，请点击下方按钮查询。</Notice>
        )}
        {operation.kind === "training" && operation.state === "succeeded" && (
          <Notice>训练已提交，可在训练详情查看进度。</Notice>
        )}
        {deliveries && (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>节点</th>
                  <th>结果</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {deliveries.map((worker) => (
                  <tr key={worker.worker_id}>
                    <td>{worker.worker_id}</td>
                    <td>{worker.state === "succeeded" ? "已确认" : "失败"}</td>
                    <td>{worker.error || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {error && <Notice tone="red">{error}</Notice>}
        {(["failed", "partial_failed", "unknown"].includes(operation.state) ||
          (operation.kind === "credential_register" &&
            operation.state === "succeeded")) && (
          <Button
            disabled={busy}
            onClick={async () => {
              if (busy) return;
              setBusy(true);
              setError("");
              try {
                await api.retryOperation(operation.id);
                onRefresh();
              } catch (e) {
                setError(errorText(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "核对中…" : "核对并重试原操作"}
          </Button>
        )}
      </div>
    </Panel>
  );
}

export function ResourceDelivery({
  resource,
  component,
  onClose,
}: {
  resource: ResourcePublication;
  component?: api.ResolvedComponent;
  onClose: () => void;
}) {
  const { notify, capabilities } = useStore();
  const role: api.PackageRole =
    resource.kind === "tool" ? "tools" : resource.kind;
  const [released, setReleased] = useState(component);
  const [data, setData] = useState<api.DatasetRef | undefined>(
    resource.data && {
      id: resource.data.id,
      revision: resource.data.revision,
      split: resource.data.split,
      subset: resource.data.subset,
    },
  );
  const [partitions, setPartitions] = useState<api.DatasetRef[]>([]);
  const [codeUpload, setCodeUpload] = useState<api.UploadedFile>(),
    [dataUpload, setDataUpload] = useState<api.UploadedFile>();
  const [targets, setTargets] = useState<api.DeploymentTargets>(),
    [selected, setSelected] = useState<string[]>([]),
    [profiles, setProfiles] = useState<string[]>([]);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [targetError, setTargetError] = useState(""),
    [targetAttempt, setTargetAttempt] = useState(0);
  const [operationId, setOperationId] = useState("");
  const {
    operation,
    error: operationError,
    refresh,
  } = useOperation(operationId);
  // Reuse the HTTP id for the same input after a lost response. A synchronous
  // ref lock also covers double clicks before React has committed busy=true.
  const pending = useRef<{ input: string; id: string }>();
  const submitting = useRef(false);
  const blocked = busy || operation?.state === "running";
  const commonProfiles =
    targets?.workers
      .filter((w) => selected.includes(w.worker_id))
      .reduce<
        string[] | undefined
      >((values, worker) => (values === undefined ? worker.process_profiles : values.filter((p) => worker.process_profiles.includes(p))), undefined) ||
    [];
  useEffect(() => {
    if (!released || !capabilities?.deployment) return;
    const controller = new AbortController();
    setTargetError("");
    api
      .getDeploymentTargets(controller.signal)
      .then(setTargets)
      .catch((e) => {
        if (!controller.signal.aborted) setTargetError(errorText(e));
      });
    return () => controller.abort();
  }, [released, targetAttempt, capabilities?.deployment]);
  useEffect(() => {
    if (operation?.state !== "succeeded") return;
    if (operation.kind === "package_publish" && operation.result)
      setReleased(operation.result.component);
    if (operation.kind === "dataset_publish" && operation.result) {
      setReleased(operation.result.component);
      setPartitions(operation.result.datasets);
      setData(operation.result.datasets[0]);
    }
  }, [operation]);
  async function perform(
    input: unknown,
    run: (key: string) => Promise<api.Operation>,
  ) {
    if (submitting.current || blocked) return;
    submitting.current = true;
    setBusy(true);
    setError("");
    const encoded = JSON.stringify(input);
    if (pending.current?.input !== encoded)
      pending.current = { input: encoded, id: api.createRequestId() };
    const key = pending.current.id;
    try {
      await run(key);
      setOperationId(key);
      refresh();
      notify("操作已提交，可在操作中心查看进度。");
    } catch (e) {
      setError(errorText(e));
      setOperationId(key);
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }
  async function upload(file: File | undefined, forData: boolean) {
    if (!file || blocked) return;
    setBusy(true);
    setError("");
    try {
      const value = await api.uploadArchive(file);
      if (forData) setDataUpload(value);
      else setCodeUpload(value);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      wide
      title={released ? "发布数据与启用资源" : "发布代码包"}
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <div className="resource-delivery-form">
        <Notice>构建会执行上传的代码，请仅使用可信来源。</Notice>
        {error && <Notice tone="red">{error}</Notice>}
        <div className="review-grid">
          <div>
            <small>类型</small>
            <b>{role}</b>
          </div>
          <div>
            <small>代码版本</small>
            <code>
              {released
                ? `${released.id}@${released.version}`
                : resource.id
                  ? `${resource.id}@${resource.version}`
                  : "上传后读取声明"}
            </code>
          </div>
        </div>
        {released && <p className="mono small">{released.digest}</p>}
        {!released && (
          <Panel title="代码来源" className="delivery-section">
            <div className="padded">
              {resource.files ? (
                <ComponentSource id={resource.id} files={resource.files} />
              ) : (
                <Field
                  label="代码项目 ZIP"
                  hint="项目应包含 pyproject.toml 及 package.yaml、agent.yaml 或 tools.yaml。"
                >
                  <input
                    type="file"
                    accept=".zip"
                    disabled={blocked}
                    onChange={(e) => void upload(e.target.files?.[0], false)}
                  />
                </Field>
              )}
              {codeUpload && (
                <p>
                  已上传：{codeUpload.name} · {codeUpload.size_bytes} 字节
                  <Button
                    disabled={blocked}
                    onClick={async () => {
                      try {
                        await api.deleteUpload(codeUpload.id);
                        setCodeUpload(undefined);
                      } catch (e) {
                        setError(errorText(e));
                      }
                    }}
                  >
                    删除上传
                  </Button>
                </p>
              )}
              <Button
                variant="primary"
                disabled={blocked || (!resource.files && !codeUpload)}
                onClick={() => {
                  const input: api.AuthorInput = resource.files
                    ? { role, files: resource.files }
                    : { role, upload_id: codeUpload!.id };
                  void perform(input, (key) => api.publishPackage(input, key));
                }}
              >
                构建并发布代码
              </Button>
            </div>
          </Panel>
        )}
        {released && role === "dataset" && (
          <Panel title="固定数据版本" className="delivery-section">
            <div className="padded">
              <Notice>上传包含 dataset.yaml 和原始数据文件的 ZIP。</Notice>
              <Field label="数据目录 ZIP">
                <input
                  type="file"
                  accept=".zip"
                  disabled={blocked}
                  onChange={(e) => void upload(e.target.files?.[0], true)}
                />
              </Field>
              {dataUpload && (
                <p>
                  已上传：{dataUpload.name}
                  <Button
                    disabled={blocked}
                    onClick={async () => {
                      try {
                        await api.deleteUpload(dataUpload.id);
                        setDataUpload(undefined);
                      } catch (e) {
                        setError(errorText(e));
                      }
                    }}
                  >
                    删除上传
                  </Button>
                </p>
              )}
              <Button
                disabled={blocked || !dataUpload}
                onClick={() =>
                  void perform(
                    { upload_id: dataUpload!.id, component: released },
                    (key) => api.publishDataset(dataUpload!.id, released, key),
                  )
                }
              >
                准备并发布数据
              </Button>
              {partitions.length > 0 && (
                <Field label="选择已发布划分">
                  <select
                    value={data ? api.datasetKey(data) : ""}
                    disabled={blocked}
                    onChange={(e) =>
                      setData(
                        partitions.find(
                          (p) => api.datasetKey(p) === e.target.value,
                        ),
                      )
                    }
                  >
                    {partitions.map((p) => (
                      <option key={api.datasetKey(p)} value={api.datasetKey(p)}>
                        {p.id} / {p.split} {p.subset}
                      </option>
                    ))}
                  </select>
                </Field>
              )}
              {data && <p>数据：{data.id} · 版本：<code>{data.revision}</code> · 划分：{data.split} · 子集：{data.subset || "全部"}</p>}
            </div>
          </Panel>
        )}
        {released && capabilities?.deployment && (
          <Panel title="部署到节点" className="delivery-section">
            <div className="padded">
              {targetError && (
                <Notice tone="red">
                  {targetError}
                  <Button onClick={() => setTargetAttempt((n) => n + 1)}>
                    重新读取节点
                  </Button>
                </Notice>
              )}
              {targets && (
                <>
                  {!targets.workers.length && (
                    <Empty title="暂无可部署的节点" detail="请联系平台管理员添加执行节点。" />
                  )}
                  {targets.workers.map((worker) => (
                    <label className="toggle-row" key={worker.worker_id}>
                      <input
                        type="checkbox"
                        disabled={blocked}
                        checked={selected.includes(worker.worker_id)}
                        onChange={(e) => {
                          setSelected((values) =>
                            e.target.checked
                              ? [...values, worker.worker_id]
                              : values.filter((v) => v !== worker.worker_id),
                          );
                          setProfiles([]);
                        }}
                      />
                      <span>
                        {worker.worker_id} · {worker.node}
                      </span>
                    </label>
                  ))}
                  {role === "dataset" && (
                    <Field
                      label="已有运行环境（process profile，可选）"
                      hint="选择所有目标节点均已准备好的运行环境。使用容器镜像时无需选择。"
                    >
                      <select
                        multiple
                        disabled={blocked}
                        value={profiles}
                        onChange={(e) =>
                          setProfiles(
                            Array.from(
                              e.target.selectedOptions,
                              (option) => option.value,
                            ),
                          )
                        }
                      >
                        {commonProfiles.map((p) => (
                          <option key={p}>{p}</option>
                        ))}
                      </select>
                    </Field>
                  )}
                  <Button
                    variant="primary"
                    disabled={
                      blocked ||
                      !selected.length ||
                      (role === "dataset" && !data)
                    }
                    onClick={() => {
                      const input = {
                        role,
                        component: released,
                        worker_ids: selected,
                        ...(role === "dataset"
                          ? {
                              dataset: data!,
                              ...(profiles.length
                                ? { process_profiles: profiles }
                                : {}),
                            }
                          : {}),
                      };
                      void perform(input, (key) =>
                        api.enableResource(input, key),
                      );
                    }}
                  >
                    启用所选固定版本
                  </Button>
                </>
              )}
            </div>
          </Panel>
        )}
        {operationError && (
          <Notice tone="red">
            {operationError}
            <Button onClick={refresh}>查询原操作</Button>
          </Notice>
        )}
        {operation && (
          <OperationStatus operation={operation} onRefresh={refresh} />
        )}
      </div>
    </Modal>
  );
}

export function CredentialRegistration({
  onRegistered,
}: {
  onRegistered: (reference: string) => void;
}) {
  const [secret, setSecret] = useState(""),
    [id, setId] = useState(""),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const pending = useRef<{ secret: string; id: string }>();
  const { operation, error: queryError, refresh } = useOperation(id);
  useEffect(() => {
    if (
      operation?.kind === "credential_register" &&
      operation.state === "succeeded" &&
      operation.result
    ) {
      onRegistered(operation.result.credential_ref);
      setSecret("");
      pending.current = undefined;
    }
  }, [operation]);
  return (
    <Panel title="登记并交付模型密钥">
      <div className="padded">
        <Notice>登记模型服务的访问密钥，供执行任务的节点使用。</Notice>
        <Field label="API Key">
          <input
            type="password"
            autoComplete="off"
            disabled={busy || operation?.state === "running"}
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
          />
        </Field>
        <Button
          disabled={!secret || busy || operation?.state === "running"}
          onClick={async () => {
            if (busy || !secret) return;
            setBusy(true);
            setError("");
            if (pending.current?.secret !== secret)
              pending.current = { secret, id: api.createRequestId() };
            const key = pending.current.id;
            try {
              await api.registerCredential(secret, key);
              setId(key);
              refresh();
            } catch (e) {
              setError(errorText(e));
              setId(key);
            } finally {
              setBusy(false);
            }
          }}
        >
          保存到执行节点
        </Button>
        {(error || queryError) && (
          <Notice tone="red">{error || queryError}</Notice>
        )}
        {operation && (
          <OperationStatus operation={operation} onRefresh={refresh} />
        )}
      </div>
    </Panel>
  );
}
