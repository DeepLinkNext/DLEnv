import { useState } from "react";
import { Check, Copy, ExternalLink } from "lucide-react";
import { createRequestId, type DatasetRef, type PackageRole } from "./api";
import { Purpose, DOCS_URL } from "./domain";
import { Button, Modal, Notice, Tabs, PageHead, Panel } from "./ui";
import { useStore } from "./store";

const taskFiles: Record<Purpose, string> = {
  evaluation: "evaluate.yaml",
  trajectory_collection: "collect.yaml",
  training: "train.yaml",
};

export function CopyCommand({ command, label = "命令" }: { command: string; label?: string }) {
  const [copiedCommand, setCopiedCommand] = useState("");
  const copied = copiedCommand === command;
  const [error, setError] = useState("");
  return <div className="command-line">
    <code>{command}</code>
    <Button aria-label={copied ? `已复制${label}` : `复制${label}`} onClick={async () => {
      try {
        await navigator.clipboard.writeText(command);
        setCopiedCommand(command); setError("");
      } catch { setError(`复制失败，请选择${label}文本手动复制。`); }
    }}>{copied ? <Check size={16} /> : <Copy size={16} />}</Button>
    {error && <Notice tone="red">{error}</Notice>}
  </div>;
}

export function RunStart({ initialPurpose = "evaluation" }: { initialPurpose?: Purpose }) {
  return <>
    <PageHead title="创建运行" description="准备 YAML 配置，在自己的终端执行命令。" />
    <Panel className="padded"><CommandGuide initialPurpose={initialPurpose} /></Panel>
  </>;
}

export function CommandGuide({ initialPurpose = "evaluation", dataset }: {
  initialPurpose?: Purpose; dataset?: DatasetRef;
}) {
  const [purpose, setPurpose] = useState<Purpose>(initialPurpose);
  const [trainingId] = useState(createRequestId);
  const [requestedFramework, setFramework] = useState("verl");
  const { capabilities } = useStore();
  const frameworks = capabilities?.training_frameworks || {verl: ["sync", "async"]};
  const framework = Object.hasOwn(frameworks, requestedFramework)
    ? requestedFramework : Object.keys(frameworks)[0] || "verl";
  const platform = capabilities?.platform === true;
  const localTraining = capabilities?.local_training === true;
  const filename = taskFiles[purpose];
  const internalTraining = !platform && capabilities?.training === true;
  const command = purpose === "training"
    ? (localTraining || internalTraining
      ? `uenv ${localTraining ? "" : "--config managed-client.yaml "}training start ${localTraining ? "--execution local " : ""}--framework ${framework} --id ${trainingId} --run train.yaml --trainer trainer.yaml --mode sync` : "")
    : platform && !capabilities?.submissions ? ""
      : `uenv ${platform ? "" : "--config managed-client.yaml "}run --run ${filename} --wait --batch-size 10`;
  return <div className="command-guide">
    <Tabs value={purpose} onChange={v => setPurpose(v as Purpose)} items={[
      { id: "evaluation", label: "评测" }, { id: "trajectory_collection", label: "轨迹采集" }, { id: "training", label: "训练" },
    ]} />
    {dataset && <p className="muted">在任务 YAML 中填写数据：{dataset.id} / {dataset.split}{dataset.subset ? " / " + dataset.subset : ""} · {dataset.revision}</p>}
    <section>
      <h3>1. 安装客户端</h3>
      <p>在 Python 3.11 或更高版本的环境中执行：</p>
        <CopyCommand command={'python -m pip install -U uenv-bridge'} />
        {purpose === "training" && <p className="muted">训练请在已准备好所选框架及其采样后端的 Python 环境中安装；GPU 驱动和模型权重按训练手册准备。</p>}
    </section>
    <section>
      <h3>2. 连接平台</h3>
      {platform
        ? <><p>在“账户设置 → API 令牌”创建令牌，执行以下命令并按提示粘贴。</p><CopyCommand command={`uenv login --url ${location.origin}`} /></>
        : <p>使用管理员提供的 managed-client.yaml 连接集群。</p>}
      <p className="muted">首次使用时完成安装与连接，之后可直接运行任务。</p>
    </section>
    <section>
      <h3>3. 配置并执行命令</h3>
      {purpose === "training" && <>
        <Tabs value={framework} onChange={setFramework} items={Object.keys(frameworks).map(name => ({id: name, label: name}))} />
        <p>导出所选框架的配方，填写后保存为 trainer.yaml：</p>
        <CopyCommand command={`python -m uenv.bridge.integrations.${framework}.configuration --output ./training-templates`} />
      </>}
      <p>{purpose === "training"
        ? "准备 train.yaml 和 trainer.yaml，填写训练节点可达的模型、GPU、训练参数与独立验证集。"
        : `准备 ${filename}，填写有权使用的固定环境版本、数据、智能体和模型地址。`}</p>
        {command ? <CopyCommand command={command} />
          : <Notice>{purpose !== "training" ? "当前账号的任务提交尚未开放。" : "本机训练接入尚未开放；可以先准备配置。开放后由一条 CLI 命令完成启动。"}</Notice>}
        <p className="muted">复制命令不会提交任务；在终端执行命令后，可回到运行页查看进度。</p>
        {purpose === "training" && internalTraining && <Notice>训练将在已连接的集群上运行，请填写训练节点可访问的模型路径。</Notice>}
    </section>
    <div><a className="btn" href={DOCS_URL} target="_blank" rel="noopener noreferrer">安装与使用说明</a></div>
  </div>;
}

export function PublicationGuide({ role }: { role: PackageRole }) {
  const [open, setOpen] = useState(false);
  const { capabilities } = useStore();
  if (!capabilities?.environment_publication) return null;
  const publication = {
    dataset: { label: "环境", directory: "my-environment", declaration: "package.yaml 和 dataset.yaml", chapter: "custom-dataset" },
    agent: { label: "智能体", directory: "my-agent", declaration: "agent.yaml", chapter: "custom-agent" },
    tools: { label: "工具", directory: "my-tools", declaration: "tools.yaml", chapter: "custom-tool" },
  }[role];
  const dataset = role === "dataset";
  return <>
    <Button onClick={() => setOpen(true)}>通过 CLI 发布{publication.label}</Button>
    {open && <Modal title={`发布自定义${publication.label}`} onClose={() => setOpen(false)} wide>
      <section className="command-guide">
        <div><a className="btn" href={`${DOCS_URL}?page=${publication.chapter}`} target="_blank" rel="noopener noreferrer"><ExternalLink size={16} />查看{publication.label}{dataset ? "接入" : "开发"}与发布手册</a></div>
        <h3>1. 登录</h3>
        <CopyCommand command={`uenv login --url ${location.origin}`} />
        <h3>2. 创建并填写本地模板</h3>
        <CopyCommand command={`uenv init ${role} ./${publication.directory}`} />
        <p>按手册填写 {publication.declaration} 中的名称，完成模板中的 TODO{dataset ? "并准备原始数据" : ""}后再发布。发布时自动归入你的空间。</p>
        <h3>3. 在本机构建并发布代码包</h3>
        <CopyCommand command={`uenv package publish ./${publication.directory}${dataset ? "/code" : ""} --output component.json`} />
        {dataset && <>
          <h3>4. 发布数据</h3>
          <CopyCommand command={`uenv data publish ./${publication.directory}/data --package component.json`} />
        </>}
        <Notice>在本机构建并发布，发布后默认仅当前空间可见。{dataset && "使用容器镜像时需指定镜像摘要，并确认当前空间已有镜像仓库访问权限。"}</Notice>
        {dataset
          ? <p>发布结果可在“我的数据集”查看。使用 uenv hub visibility --help 查看公开版本的命令。</p>
          : <p>发布结果可在“我的{publication.label}”查看；在任务 YAML 的 {role === "agent" ? "agent" : "tools"} 中选择已发布的{publication.label}。使用 uenv hub visibility --help 查看公开版本的命令。</p>}
      </section>
    </Modal>}
  </>;
}
