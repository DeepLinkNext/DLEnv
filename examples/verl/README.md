# VeRL 训练接入

`train.py` 是独立训练环境中的最小单设备训练入口：真实 Transformers 模型采样，经 UEnv 完成 Agent/评分/轨迹，再调用 VeRL 0.7.1 的 `compute_policy_loss_vanilla` 和 PyTorch 优化器更新同一个模型。它复用 `ModelGateway`、`VerlAdapter` 和 `TrainingSampleBuilder`，不修改 Server/Worker 协议，也不把模拟生成当训练数据。

这个示例是单轮文本、同步训练的完整连接示例，不是 VeRL Ray/FSDP 分布式训练器替代品。支持 PlainAgent、空工具列表、`max_generations=1`、正温度、`top_p=1` 和空 stop 列表；其他配置在加载模型或提交前拒绝。使用零基线的 Monte Carlo reward 作为 advantage，不声称与某个 GRPO/PPO 生产配方等价。

## 准备与运行

使用独立 CPython 3.12 环境，安装 `requirements.txt` 及与 Server/Worker 配套的 UEnv SDK、Bridge wheels。GPU 驱动、Torch CUDA 轮子和本地模型权重由训练环境提供；默认不会下载模型或运行远程模型代码。该依赖集合是版本约束，需要在目标硬件完成安装及采样验收，不代表 GPU 已验收。

输入：

- `run.yaml`：公共配置或完整 RunSpec；`purpose: training`，`model.source: real`，真实 `model_id` 与可达 `/v1` 端点、明确端口、credential_ref；`training.parallel_mode: sync`、`version_policy: fixed_episode`、`require_token_trace: true`。初始 `requested_policy_version: policy-0`；每轮训练器从真实已加载模型版本生成新的 run_id 和策略版本。
- 客户端 YAML：默认使用本机安装配置；通过 `--config` 可选择其他集群，同时提供 Server 和 Hub 地址。
- `samples.jsonl`：用现有 Hub `data fetch` 或 `prepare_hub()` 获取的标准 `{task, private_data?}` 行，保留原列，不重新拼接数据集 prompt 或奖励。含附件的数据先经过 `prepare_hub()` 上传授权输入材料。
- 模型目录：本地文本因果模型与带 chat_template/EOS 的 tokenizer；tokenizer 身份按实际词表、特殊 token 与模板计算。

```bash
python -m pip install -r examples/verl/requirements.txt
# 再安装本次构建的 uenv_sdk / uenv_bridge wheel。
uenv config validate --run run.yaml
python examples/verl/train.py --config client.yaml \
  --run run.yaml --samples samples.jsonl \
  --model /models/local-instruct --output training-run-1 --epochs 1 --batch-size 2 \
  --bind 0.0.0.0 --tls-certificate /private/model.crt --tls-key /private/model.key
```

上面的 HTTPS 示例要求运行 YAML 的 `model.endpoint` 为 Worker 可访问且与证书对应的地址，例如 `https://trainer.example.org:9001/v1`。同机 HTTP 使用 `http://127.0.0.1:9001/v1`，将监听参数换成 `--bind 127.0.0.1` 并去掉两项证书参数。

训练网关无需访问令牌，`credential_ref` 留空。Worker 必须能访问 RunSpec 中的模型地址，远程网关强制 TLS。模型地址不被示例偷偷覆盖，`--bind` 只选择本地监听网卡。

模型生成和更新共用锁：生成结束前不切换权重，版本在成功优化器步骤后递增。取消传播到 UEnv 本批 episode，Torch 在途计算完成后再关闭网关。日志 `steps.jsonl` 记录实际采样版本、奖励、损失、梯度范数及更新版本；末尾保存模型和 tokenizer。至少运行两轮，确认第二轮使用新版本；梯度为零不能用作权重实际改变的证据。

默认执行一个完整 epoch，最后不足一个 batch 的数据仍参与训练，不循环补齐。`--epochs N` 执行 N 遍完整数据；`--steps N` 仅用于明确指定步数的冒烟检查，两者互斥。全量数据输入按 `examples/datasets/README.md` 准备，不能把评测划分传入训练。

## 接入 VeRL AgentLoop 与异步训练器

`uenv.bridge.verl_agent_loop.UEnvAgentLoop` 继承真实 VeRL `AgentLoopBase`。现有 `python/uenv_bridge/configs/uenv-agent-loop.yaml` 由训练器传入 VeRL 的 tokenizer、server_manager 等构造参数，以及真实 `current_parameter_version` 回调；`run_spec_path` 现在也接受公共 YAML，展开逻辑与 CLI 相同。任务仍通过 `task` / `private_data` 列传入，框架 bookkeeping 字段不能替代任务。`client_config: null` 使用安装的客户端配置；连接其他集群时填写客户端 YAML 路径，并保证创建 AgentLoop 的进程能够读取该文件。

需要流式消费时使用 `VerlAdapter.iter_batch()`：

```python
from contextlib import aclosing
from uenv.bridge.verl_adapter import VerlAdapter

async def consume(client, run, samples, version_reader, tokenizer_identity, trainer):
    async with aclosing(VerlAdapter.iter_batch(
        client, run, samples, current_parameter_version=version_reader,
        tokenizer=tokenizer_identity,
    )) as outputs:
        async for output in outputs:
            await trainer.consume(output)
```

非同步模式逐个返回完成的 episode；`sync` 保留整批屏障。接口只保留一个在途读取，以消费速度施加背压；结束迭代用 `aclosing`，提前关闭会取消本批任务。`run_batch` 仍返回完整列表，保持旧调用方式。

`fully_async` 不会自动创建 VeRL 的训练调度器、跨进程样本队列或权重同步。训练器负责持续提交、更新时机和采样权重切换；UEnv 负责按消费时的实际版本检查 `max_policy_lag`。本目录没有把同步示例标为完整异步 GPU 验收。

接口依据固定在 VeRL [v0.7.1 AgentLoop](https://github.com/volcengine/verl/blob/v0.7.1/verl/experimental/agent_loop/agent_loop.py) 与 [策略损失](https://github.com/volcengine/verl/blob/v0.7.1/verl/trainer/ppo/core_algos.py)。升级 VeRL 时应重新验证构造参数、sampling_params、输出字段和真实参数更新。

训练入口逐批读取 JSONL，每个 epoch 重新遍历文件；内存只保留当前批次及其训练输出，不一次性载入整个完整数据集。

完整操作、训练环境安装和按所有批次导出轨迹见[训练指南](../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。
