# VeRL 原生训练接入

从 VeRL 的训练入口启动，UEnv 作为 AgentLoop 插件执行任务。VeRL 管理模型、优化器、训练批次、检查点与权重同步；Bridge 使用现有 `UEnvClient`、`TrainingSampleBuilder`、`VerlAdapter` 返回真实 token、logprob、奖励和轨迹引用。

## 配置与入口

- `verl_sync.yaml`：同步训练的完整配置。
- `verl_async.yaml`：全异步训练的完整配置，包含独立的训练与采样资源设置。
- `agent-loop.yaml`：由 VeRL 加载的具名 UEnv AgentLoop 注册列表。
- `train.yaml`：用户的 UEnv 任务配置，参照[强化学习训练](../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

两份训练配置相互独立，只需修改和使用所选的一份。`agent-loop.yaml` 是插件注册文件，通常无需修改。

当前原生配方接受 PlainAgent、文本模型、`tools: []`、`max_generations: 1`，拒绝多轮工具和多模态输入。数据集训练模板可以表达更多任务，但不能直接据此认为当前 VeRL 配方已支持这些任务。

## 准备与运行

在匹配 CUDA、Torch 与 vLLM 的 Linux GPU 训练环境中安装 UEnv SDK/Bridge wheel。VeRL 固定为 `v0.7.1`，提交 `bec9ef74768dd201881cd4e54cd0385e87caae27`：

```bash
git clone --branch v0.7.1 --depth 1 https://github.com/volcengine/verl.git verl-source
python -m pip install -e './verl-source[vllm]' -c examples/verl/requirements.txt
python -m pip install --no-build-isolation -r examples/verl/requirements.txt
python -m uenv.bridge.integrations.verl.setup --source ./verl-source
python -m uenv.bridge.integrations.verl.setup --source ./verl-source --check
uenv training prepare --run train.yaml --output training-input
python -m verl.trainer.main_ppo --config-path "$PWD/examples/verl" --config-name verl_sync \
  actor_rollout_ref.model.path=/absolute/path/to/model
```

`train.yaml` 的 `model.model_id` 同样填写该模型目录。准备命令保存 `training-input/train.yaml` 和标准样本，VeRL 使用这份已解析的任务配置；修改任务 YAML 后重新准备。网关地址由 AgentLoop 执行任务时写入请求，用户在 `uenv.listen_host`、`uenv.advertise_host` 和 `uenv.tls` 中配置可达地址及证书。远程 UEnv Worker 要能访问每台 AgentLoop 所在机器；多机 Ray 使用各节点可访问的模型、任务文件和输出目录。

全异步训练复用相同的 `train.yaml`，使用：

```bash
python -m verl.experimental.fully_async_policy.fully_async_main \
  --config-path "$PWD/examples/verl" --config-name verl_async \
  actor_rollout_ref.model.path=/absolute/path/to/model
```

同步配置使用一张训练 GPU；全异步示例为训练和采样各分配一张，设备与批次需要按实际资源调整。全异步保留 `hybrid_engine: false`、`data.train_batch_size: 0` 和 `data.gen_batch_size: 1`；每次更新所需的题目数由 `actor.ppo_mini_batch_size × async_training.require_batches` 控制。VeRL 决定每轮批次及尾批处理，准备完整数据不等于每轮必然使用最后不足一批的样本。

## 职责与版本适配

VeRL 专用代码集中在 `python/uenv_bridge/src/uenv/bridge/integrations/verl/`：`agent_loop.py` 提交并回收任务，`sampling.py` 对接原生采样管理器，`adapter.py` 转换结果，`dataset.py` 读取已准备的标准样本。通用的任务准备、提交、模型网关与记录校验留在 Bridge 原有模块，本目录只保存配置和使用命令。

VeRL 0.7.1 的全异步入口会覆盖已选择的 AgentLoop。`setup` 修正 `detach_utils.py` 中的选择规则，并修正 `fully_async_trainer.py` 的定期检查点保存条件；两处均核对固定源码摘要，拒绝不同版本或其他源码改动。这不修复检查点中在途采样数据的保存与恢复。

同步和全异步都只使用一个 `UEnvAgentLoop`。VeRL 注入原生采样管理器，负责权重切换和部分生成恢复；插件保留真实 token、logprob 和参数版本范围，既不抢先排空模型请求，也不接管队列淘汰或采样额度。

同一采样 Worker 内复用任务配置、tokenizer 快照和已验证的发布信息；每条样本仍独立校验并创建任务、网关和客户端。修改任务配置、连接配置、证书或 tokenizer 后，需重启训练 Worker 使其生效；正常的模型权重更新不需要重启。

## 结果与验证范围

模型检查点和训练指标由 VeRL 保存。UEnv 提交前的运行标识写入 `uenv.output_dir/run-*.json`，可使用 `examples/scripts/export_trajectories.py --training-directory results/uenv-training --output results/trajectories --attachments` 导出。

无 GPU 测试检查原生源码调用边界、版本范围和记录传递、任务取消及固定版本的插件选择修复。GPU 验收需检查真实 VeRL/Ray/vLLM 采样、至少两次参数更新、检查点保存与恢复，并确认后续采样实际使用新版本；CPU 测试不能替代这些检查。

已验证 GSM8K 全部7,473条训练样本的八卡同步训练，以及 PubMedQA train/fold8 的450条样本同步和连续全异步训练。全异步中途检查点恢复尚未通过：模型和优化器可以恢复，但在途样本没有完整保存，可能跳过未训练的数据。不能把恢复进程正常退出当成训练进度恢复成功。
