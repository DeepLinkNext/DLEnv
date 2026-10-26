# VeRL 原生训练接入


从 VeRL 的训练入口启动，UEnv 作为 AgentLoop 插件执行任务。VeRL 管理模型、优化器、训练批次、检查点与权重同步；Bridge 使用现有 `UEnvClient`、`TrainingSampleBuilder`、`VerlAdapter` 返回真实 token、logprob、奖励和轨迹引用。

## 配置与入口

- [`training-config/verl_sync.yaml`](../../training-config/verl_sync.yaml)：同步训练的完整配置。
- [`training-config/verl_async.yaml`](../../training-config/verl_async.yaml)：全异步训练的完整配置，包含独立的训练与采样资源设置。
- `train.yaml`：用户的 UEnv 任务配置，参照[强化学习训练](../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

仓库和发行包根目录已经提供这两份文件，无需先导出。两份训练配置相互独立，只需修改和使用所选的一份。UEnv 采样插件的注册配置由 Bridge 包自动提供，无需导出或维护额外文件。

PlainAgent 使用文本消息与 `max_generations: 1`。OpenHands 多轮训练需要含原生 continuous-token builder 的 VeRL 0.9 环境，设置 `data.continuous_token.enable: true`、Qwen 模型的 `data.continuous_token.model_family: qwen` 和 `actor_rollout_ref.rollout.multi_turn.enable: true`。`multi_turn.format` 按模型原生工具协议选择：Qwen2.5/Qwen3 JSON 调用使用 `hermes`，Qwen Coder XML 调用使用 `qwen3_coder`；均复用 VeRL 解析器，由 Worker 校验和执行工具。截断或未闭合的工具输出不执行。连续轨迹保留真实生成 token/logprob，工具反馈参与后续上下文但不计入模型输出损失。当前不接受多模态输入。安装步骤统一使用 VeRL 0.9.0；完整配置见 [SWE-Smith 示例](../datasets/swe_smith/README.md)。

## 准备与运行

在匹配 CUDA、Torch 与 vLLM 的 Linux GPU 训练环境中安装 UEnv SDK/Bridge wheel。VeRL 固定为 `v0.9.0`，提交 `483b8a009ba3a97563edee3a19887e4862b8094a`：

```bash
git clone --branch v0.9.0 --depth 1 https://github.com/volcengine/verl.git verl-source
python -m pip install -e './verl-source[vllm]' -c deploy/training/verl-requirements.txt
python -m pip install --no-build-isolation -r deploy/training/verl-requirements.txt
python -m uenv.bridge.integrations.verl.setup --source ./verl-source
python -m uenv.bridge.integrations.verl.setup --source ./verl-source --check
uenv training prepare --run train.yaml --output training-input
python -m verl.trainer.main_ppo --config-path "$PWD/training-config" --config-name verl_sync \
  actor_rollout_ref.model.path=/absolute/path/to/model \
  actor_rollout_ref.rollout.agent.agent_loop_config_path="$(python -m uenv.bridge.integrations.verl.configuration --agent-loop-path)"
```

从仓库或发行包根目录执行上述命令。先编辑 `training-config/` 中所选文件的模型、资源与输入路径；启动命令自动查询当前 Python 环境中的注册文件，多机节点使用相同的 Bridge 安装路径。

`train.yaml` 的 `model.model_id` 同样填写该模型目录。准备命令保存 `training-input/train.yaml` 和标准样本，VeRL 使用这份已解析的任务配置；修改任务 YAML 后重新准备。网关地址由 AgentLoop 执行任务时写入请求，用户在 `uenv.listen_host`、`uenv.advertise_host` 和 `uenv.tls` 中配置可达地址及证书。远程 UEnv Worker 要能访问每台 AgentLoop 所在机器；多机 Ray 使用各节点可访问的模型、任务文件和输出目录。

全异步训练复用相同的 `train.yaml`，使用：

```bash
python -m verl.experimental.fully_async_policy.fully_async_main \
  --config-path "$PWD/training-config" --config-name verl_async \
  actor_rollout_ref.model.path=/absolute/path/to/model \
  actor_rollout_ref.rollout.agent.agent_loop_config_path="$(python -m uenv.bridge.integrations.verl.configuration --agent-loop-path)"
```

同步配置使用一张训练 GPU；全异步示例为训练和采样各分配一张，设备与批次需要按实际资源调整。VeRL 决定每轮批次及尾批处理，准备完整数据不等于每轮必然使用最后不足一批的样本。

## 职责与版本适配

VeRL 专用代码集中在 `python/uenv_bridge/src/uenv/bridge/integrations/verl/`：`agent_loop.py` 提交并回收任务，`sampling.py` 对接原生采样管理器，`adapter.py` 转换结果，`dataset.py` 读取已准备的标准样本。通用的任务准备、提交、模型网关与记录校验留在 Bridge 原有模块，本目录只保存配置和使用命令。

`setup` 核对 VeRL 0.9.0 的固定源码摘要，统一应用 AgentLoop 选择、异步检查点、在途样本恢复和尾批适配；拒绝其他源码改动。VeRL 0.7.1 环境需重新按上述版本准备，不能在原依赖环境只替换版本名称。配方默认丢弃不足整批的尾批；设置 `data.drop_last: false` 后，原生训练器保留真实样本，通信填充位置的损失为零。修复位于 VeRL 原生实现中，不增加另一套训练器。

异步检查点在完成参数同步的优化步骤边界保存：包含数据读取进度、尚未完成生成的输入和已经生成但未训练的结果。恢复时，已生成结果保留原 token、logprob 和参数版本，未完成的生成重新执行，已被优化器消费的样本不再加入队列。旧版只保存数据游标的异步检查点会明确报错，需从头训练；不能安全补回其中丢失的在途数据。队列满时会报错，不再静默删除未训练样本。

同步和全异步都只使用一个 `UEnvAgentLoop`。VeRL 注入原生采样管理器，负责权重切换和部分生成恢复；插件保留真实 token、logprob 和参数版本范围，既不抢先排空模型请求，也不接管队列淘汰或采样额度。

## 结果与验证范围

模型检查点和训练指标由 VeRL 保存。UEnv 提交前的运行标识写入 `uenv.output_dir/run-*.json`，可使用 `examples/scripts/export_trajectories.py --training-directory results/uenv-training --output results/trajectories --attachments` 导出。

无 GPU 测试检查原生源码调用边界、版本范围和记录传递、任务取消及固定版本的插件选择修复。GPU 验收需检查真实 VeRL/Ray/vLLM 采样、至少两次参数更新、检查点保存与恢复，并确认后续采样实际使用新版本；CPU 测试不能替代这些检查。
