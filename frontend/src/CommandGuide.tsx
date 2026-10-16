import { useState } from "react";
import { Check, Copy } from "lucide-react";
import type { DatasetRef } from "./api";
import { Purpose, go } from "./domain";
import { Button, Modal, Notice, Tabs } from "./ui";
import { useStore } from "./store";

export const taskFiles: Record<Purpose, string> = {
  evaluation: "evaluate.yaml",
  trajectory_collection: "collect.yaml",
  training: "train.yaml",
};

export function CopyCommand({ command }: { command: string }) {
  const [copiedCommand, setCopiedCommand] = useState("");
  const copied = copiedCommand === command;
  const [error, setError] = useState("");
  return <div className="command-line">
    <code>{command}</code>
    <Button aria-label={copied ? "已复制命令" : "复制命令"} onClick={async () => {
      try {
        await navigator.clipboard.writeText(command);
        setCopiedCommand(command); setError("");
      } catch { setError("复制失败，请选择命令文本手动复制。"); }
    }}>{copied ? <Check size={16} /> : <Copy size={16} />}</Button>
    {error && <Notice tone="red">{error}</Notice>}
  </div>;
}

const shellArgument = (value: string) => "'" + value.replace(/'/g, "'\"'\"'") + "'";

export function CommandGuide({ initialPurpose = "evaluation", trainingId, mode = "sync", name = "", assistant = true, dataset }: {
  initialPurpose?: Purpose; trainingId?: string; mode?: "sync" | "async"; name?: string; assistant?: boolean; dataset?: DatasetRef;
}) {
  const [purpose, setPurpose] = useState<Purpose>(initialPurpose);
  const { capabilities } = useStore();
  const platform = capabilities?.platform === true;
  const localTraining = capabilities?.local_training === true;
  const filename = taskFiles[purpose];
  const internalTraining = !platform && capabilities?.training === true;
  const named = name ? ` --name ${shellArgument(name)}` : "";
  const command = purpose === "training"
    ? (trainingId && (localTraining || internalTraining)
      ? `uenv ${localTraining ? "" : "--config managed-client.yaml "}training start ${localTraining ? "--execution local " : ""}--id ${trainingId} --run train.yaml --trainer trainer.yaml --mode ${mode}${named}` : "")
    : platform && !capabilities?.submissions ? ""
      : `uenv ${platform ? "" : "--config managed-client.yaml "}run --run ${filename} --wait --batch-size 10${named}`;
  return <div className="command-guide">
    {assistant && <Tabs value={purpose} onChange={v => setPurpose(v as Purpose)} items={[
      { id: "evaluation", label: "评测" }, { id: "trajectory_collection", label: "轨迹采集" }, { id: "training", label: "训练" },
    ]} />}
    {dataset && <p className="muted">使用：{dataset.id} / {dataset.split}{dataset.subset ? " / " + dataset.subset : ""} · {dataset.revision}</p>}
    <section>
      <h3>1. 安装客户端</h3>
      <p>在 Python 3.12 环境中，进入匹配服务端版本的发行包目录执行：</p>
        <CopyCommand command={'python -m pip install --no-index --find-links ./wheels --force-reinstall "uenv-bridge[training]"'} />
        {purpose === "training" && <p className="muted">训练还需按手册准备 GPU 驱动、PyTorch、VeRL、vLLM 和模型权重。</p>}
    </section>
    <section>
      <h3>2. 连接平台</h3>
      {platform
        ? <CopyCommand command={`uenv login --url ${location.origin}`} />
        : <p>按部署说明准备 managed-client.yaml；平台账号登录尚未开放。</p>}
      {platform && <><p>开始前可查看当前空间配额与占用：</p><CopyCommand command="uenv quota" /></>}
      <p className="muted">安装和连接只需准备一次。网页登录状态不能替代 CLI 的连接配置。</p>
    </section>
    <section>
      <h3>3. 配置并执行命令</h3>
      <p>{purpose === "training"
        ? "准备 train.yaml 和 trainer.yaml，填写训练节点可达的模型、GPU、训练参数与独立验证集。"
        : `准备 ${filename}，填写有权使用的固定环境版本、数据、智能体和模型地址。`}</p>
        {assistant && <Button onClick={() => go("/runs/new?purpose=" + purpose + (dataset ? "&dataset=" + encodeURIComponent(JSON.stringify(dataset)) : ""))}>打开配置助手</Button>}
        {command ? <CopyCommand command={command} />
          : <Notice>{purpose !== "training" ? "当前账号的任务提交尚未开放。" : localTraining ? "先用配置助手生成两份 YAML 和本次训练命令。" : "本机训练接入尚未开放；可以先准备配置。开放后由一条 CLI 命令完成启动。"}</Notice>}
        <p className="muted">复制和下载不会提交任务；在终端执行命令后，可回到运行页查看进度。</p>
        {purpose === "training" && (localTraining || internalTraining) && <Notice>{internalTraining
          ? "当前为内部受管 Ray 训练：命令提交到已配置的训练集群，模型路径必须从训练节点可达；不是在运行 CLI 的本机启动训练。"
          : "训练期间保持本地进程和网络在线，可以关闭网页。模型权重与检查点保存在本机。"}</Notice>}
    </section>
    <div><Button onClick={() => go("/help")}>安装与使用说明</Button></div>
  </div>;
}

export function PublicationGuide() {
  const [open, setOpen] = useState(false);
  const { capabilities } = useStore();
  if (!capabilities?.environment_publication) return null;
  return <>
    <Button onClick={() => setOpen(true)}>通过 CLI 发布环境</Button>
    {open && <Modal title="发布自定义环境" onClose={() => setOpen(false)} wide>
      <section className="command-guide">
        <h3>1. 登录并查看当前空间命名空间</h3>
        <CopyCommand command={`uenv login --url ${location.origin}`} />
        <CopyCommand command="uenv hub namespace" />
        <p>将返回的前缀用于代码包声明和 dataset.yaml 中的实际 ID，然后按手册准备环境代码与数据。</p>
        <h3>2. 在本机构建并发布代码包</h3>
        <CopyCommand command="uenv package publish ./my-environment --output component.json" />
        <h3>3. 准备固定数据，再发布</h3>
        <CopyCommand command="uenv data prepare ./my-data --package component.json --output ./prepared-data" />
        <CopyCommand command="uenv data publish ./prepared-data --prepared --package component.json" />
        <Notice>构建和数据适配在本机执行；文件与清单通过 Web 上传，默认仅当前空间可见。容器镜像需固定摘要，并由维护者授权当前空间使用对应镜像仓库。</Notice>
        <p>发布结果可在“当前空间”查看；需要重试时，复用已保存的 component.json 和 prepared-data。使用 uenv hub visibility --help 查看公开版本的命令。</p>
      </section>
    </Modal>}
  </>;
}
