# 使用 slime 训练 UEnv 任务

本例使用 slime 原生 Megatron 训练与 SGLang 采样，UEnv 执行 PlainAgent 单轮任务并评分。当前接入提供 Qwen2.5-0.5B、BF16、同步文本配方。训练、采样依赖与模型权重由训练环境准备，UEnv 服务和数据按既有流程准备。

`train.yaml` 是公开 UEnv 任务配置；`trainer.yaml` 是 Bridge 的 slime 配方，其中 `slime` 使用原生参数名，`uenv.validation_run` 保存完整独立验证任务。这是 UEnv 配置适配器提供的 YAML 格式。用户可以填写已发布身份、模型路径及资源；原生 Python 扩展路径由安装包管理。

1. 在 Python 3.12 的独立 slime 环境安装匹配的 `uenv-sdk` 和 `uenv-bridge`，准备固定版本 slime v0.4.0 及其配套 Megatron/SGLang，下载 Qwen2.5-0.5B-Instruct。
2. 复用已发布的 `full-gsm8k` 数据：在两份 YAML 中填写准确 revision，在任务与验证任务中填写实际 Agent 版本。两者使用官方 train/test 划分，保持独立；不需要再发布小样本数据集。
3. 同步填写两份 YAML 里的模型路径。CLI 中相对模型路径以各自 YAML 目录解析，HTTP/Python 直接调用须提供绝对路径；TLS 路径以训练器 YAML 目录解析。任务输出预算为 256 tokens，训练器上限与之对应。个人本地训练无需开放入站端口；托管跨机训练须填写 Worker 可达的网关地址与 TLS 证书。

固定版 slime 需要在启动 Ray 和训练之前安装随 Bridge 提供的兼容补丁。它为原生 Ray actor 分配的端口保留进程级租约，避免同一节点上两个训练在引擎尚未监听时选中相同端口。安装匹配的 UEnv 包后，在 slime 训练环境执行：

```sh
python -m uenv.bridge.integrations.slime.setup --source /path/to/slime
python -m uenv.bridge.integrations.slime.setup --source /path/to/slime --check
```

`/path/to/slime` 是固定提交的源码根目录。补丁按文件摘要校验；未知的本地修改会被拒绝。训练预检也会核对补丁，已有 Ray 集群应在安装后重新启动，使原生 actor 加载修复。无需为每项训练手工指定引擎端口。

## 启动与查看

个人用户在 GPU 机器完成 `uenv login --url https://platform.example` 后执行：

```sh
uenv training start --execution local --framework slime --mode sync \
  --id gsm8k-slime-001 --run examples/slime/train.yaml \
  --trainer examples/slime/trainer.yaml --output ./results/gsm8k-slime-001
```

内部托管训练使用管理员提供的连接配置和已准备好的独立 Ray 环境：

```sh
uenv --config managed-client.yaml training start --framework slime --mode sync \
  --id gsm8k-slime-001 --run examples/slime/train.yaml \
  --trainer examples/slime/trainer.yaml
```

查询、停止沿用启动时的客户端连接；本地入口打印实际 training_id，以下用它替换示例值：

```sh
uenv training status --id TRAINING_ID
uenv training stop --id TRAINING_ID
```

托管方式在命令前加 `--config managed-client.yaml`。提交接纳只表示训练已登记；运行页展示实际状态与指标，检查点、日志和权重保存在所属训练环境。停止后继续查看真实终态及资源清理结果。

## 配方与数据范围

本例不指定 `sample_ids`，使用全部 7,473 条训练题。每轮 3 题、每题 4 次采样、原生 global batch 12，共 2,491 轮，每轮一次更新；每 100 轮验证和保存检查点。验证使用官方测试划分，结果单独统计。这些值是本例选择，可以按资源和任务调整，配置须满足 `rollout_batch_size × n_samples_per_prompt = global_batch_size`。

快速验证时，可在已有数据身份下指定互不重叠的训练与验证 `sample_ids`，例如 8 道训练题、每轮 2 题、每题 4 次采样、4 轮、global batch 8。此时明确记录为小样本接入检查，不作为完整训练或效果结论。

其他模型配方、多轮工具、partial rollout、异步和 slime 检查点恢复尚未开放；不能仅修改原生参数启用。单次生成的输出 token、logprob 和权重版本来自真实采样，奖励来自 UEnv 正式评分；评分缺失或轨迹不完整会使任务失败。
