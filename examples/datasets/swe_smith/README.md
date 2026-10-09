# swe_smith 全量示例

## 实现文件

路径相对于解压后的安装包根目录：

```text
packages/datasets/swe_smith/src/swe_smith/
├── dataset_adapter.py  # 转换原始样本，区分公开输入与评分材料
├── environment.py      # 准备固定提交的仓库与初始任务信息
├── scorer.py           # 调用 SWE-Smith 测试评分逻辑
└── models.py           # 定义任务输入与评分材料类型
```

`packages/datasets/swe_smith/pyproject.toml` 声明实现包版本和依赖；`packages/datasets/swe_smith/src/swe_smith/sources/source.json` 记录完整数据来源及摘要。 `repository.py` 提供 Environment 和 Scorer 共用的原始仓库准备逻辑；`scorer.py` 通过 `self.workspace` 组织测试执行并计算评分。 `prepare_source.py` 生成源码锁，`official.py` 对接官方任务与测试信息。

## 核心代码

`SweSmithAdapter.normalize()` 分离题目、仓库提交和私有测试计划；`sample_runtime()` 将镜像信息归入 `task.runtime.image`。镜像与样本的关联由这一处确定。

`SweSmithEnvironment.reset()` 调用 `prepare_repository()`，把任务仓库恢复到固定提交。`SweSmithScorer.score()` 通过 `self.workspace` 使用系统提供的独立评分工作区，从原始材料准备仓库后应用最终补丁、执行测试并生成评分。

从数据集包 1.0.4 起，默认任务准备与补丁评分使用固定官方 profile 的安装命令，把仓库依赖绑定到当前工作区，避免测试仍导入镜像中 `/testbed` 的原始代码。旧 revision 中的准备命令不会自动更新；升级时需用同一原始数据重新发布，并在 Worker 上启用新的代码包和数据 revision。

`models.py` 定义公开输入和评分材料的类型。训练示例使用 OpenHands 1.0.3、工作区工具 1.0.3 和数据集包 1.0.5：多轮读取、编辑与验证仓库，最后调用 submit_patch 导出 Git 产生的补丁附件。附件直接送入原评分器，不经模型复写。VeRL 使用实际生成的 token 和 logprob，工具反馈只作为后续输入，loss mask 为 0。采集示例仍保留无工具的直接补丁方式。

多轮训练需要包含原生 continuous_token_builder 的 VeRL 0.9 环境。在训练器配置设置 `data.continuous_token.enable: true`、`data.continuous_token.model_family: qwen`（Qwen 模型），以及 `actor_rollout_ref.rollout.multi_turn.enable: true` 和 `format: qwen3_coder`。初始提示词须容纳 OpenHands 工具定义；`data.max_response_length` 限制整条展开轨迹，包括工具反馈，不只是模型输出。`data.max_prompt_length` 包含系统提示、全部工具定义和初始任务信息，不应沿用单轮任务的小输入上限；例如可从 32768 输入、32768 累计响应预算开始按实际轨迹检查。两者之和须在模型支持的上下文范围内，并与训练显存预算相符。原 GSM8K 单轮配置仍可使用默认关闭值。CPU 回归不能替代真实 GPU 训练与效果验收。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 -m pip install ./packages/datasets/swe_smith
python3 -m uenv.sdk.source_files --package swe_smith --output ./swe-smith-data
```

数据来源：[官方页面](https://huggingface.co/datasets/SWE-bench/SWE-smith)。原始输入 59,136 条，当前支持 41,103 条。文件清单及摘要位于 `packages/datasets/swe_smith/src/swe_smith/sources/source.json`。

| 划分 | 子集 | 用途 | 完整样本数 |
|---|---|---|---:|
| `train` | with-problem-statement | 训练 | 41,103 |

SWE-Smith 仅发布 `with-problem-statement` 子集。全部 11 个分片中的 59,136 条原始记录都会保留；Adapter 跳过没有题目描述的 18,033 条，发布 41,103 条训练样本。

数据集专用的源码锁生成器位于 `packages/datasets/swe_smith/src/swe_smith/prepare_source.py`，固定各任务的代码提交和镜像摘要。它需要 Parquet 读取依赖 `pyarrow`，在准备机器执行：

```bash
python3 packages/datasets/swe_smith/src/swe_smith/prepare_source.py ./swe-smith-data/data/*.parquet \
  --source-revision ea6d7173829c7ec8fa16c22055699ff2e9188091 \
  --output ./swe-smith-data/data/uenv-source-lock.json
```

生成器只解析提交和镜像摘要，不拉取镜像。发布数据时，Hub 通过 Skopeo 将固定镜像同步到内部 Registry，校验摘要和平台，并复用已同步的内容。发布工具在作者环境准备代码包声明的 Python 依赖，不会将这些依赖自动安装到 Worker 的隔离角色运行库。

Smith 的角色运行库还必须包含 `swesmith[validate]==0.0.9`、`swebench==4.1.0` 及其传递依赖，并通过 `swesmith.profiles` 导入检查。仅准备任务镜像或在发布客户端安装依赖不满足评分要求；缺库会在进入官方评分逻辑时报错。完整依赖锁、离线运行库构建与切换步骤见[自定义部署与源码构建](../../../docs/user/维护者说明/自定义部署与源码构建.md)。

## 发布代码和数据

```bash
uenv package publish packages/agents/plain_agent --output plain-agent-package.json
uenv package publish packages/agents/openhands --output openhands-agent-package.json
uenv package publish packages/tools/workspace --output workspace-tools-package.json
uenv package publish packages/datasets/swe_smith --output swe_smith-package.json
uenv data publish ./swe-smith-data --package swe_smith-package.json
```

发布后通过 `uenv data info full-swe-smith` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

发布所需的 Hub Skopeo、Registry 和网络条件见[随数据集发布镜像](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#随数据集发布镜像)。

按[Worker 配置说明](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#在-worker-上启用并验证)在 Worker 上启用已发布数据。训练启动方式见[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

## 示例运行配置

配置文件位于安装包的 `examples/datasets/swe_smith/`，以下展开对应文件并用注释说明字段。将 `revision`、模型地址和模型名称替换为实际值。数据名称、划分和子集已按本页发布示例填写，完整划分不需要设置 `sample_ids`。

### 轨迹采集配置：`collection.yaml`

采集交互轨迹，关闭评分。

```yaml
# examples/datasets/swe_smith/collection.yaml
purpose: trajectory_collection  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-swe-smith  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: train  # 本次使用的真实数据划分
  subset: with-problem-statement  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.2  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: ""  # 补丁格式和公开源码摘录由数据集 Environment 提供
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: false  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/docker  # 使用 Docker 容器；每条样本的固定镜像由已发布的数据指定
    version: 1.0.0  # 后端组件版本
  resources:
    cpu_cores: 1  # 每条任务申请的 CPU 核数
    memory_bytes: 2147483648  # 内存上限，单位字节；这里为 2 GiB
    process_limit: 128  # 每条任务的进程数上限
    disk_bytes: 2147483648  # 每条任务的工作区容量预算，单位字节；这里为 2 GiB
model:  # 任务调用的模型服务
  endpoint: http://127.0.0.1:9001/v1  # 必填：Worker 可访问的模型 API 地址；127.0.0.1 指 Worker 自己
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 1  # 采样温度；本示例评测为 0，训练为 1
    top_p: 1  # 采样概率范围；1 表示不按累计概率缩小候选范围
    max_output_tokens: 4096  # 单次模型生成允许的最大 token 数
    stop: []  # 额外停止字符串；空列表表示不设置
  max_transport_retries: 0  # 当前保持为 0，不自动重发模型请求
limits:  # 每条任务的执行预算
  total_timeout_ms: 3600000  # 总超时，单位毫秒；包含排队、执行和评分
  finalize_reserve_ms: 1800000  # 为结果保存和可选评分预留的毫秒数，计入总超时
  max_generations: 1  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 0  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 4096  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
```

### 训练配置：`train.yaml`

使用训练划分并返回奖励；模型服务须支持训练所需的 token 和 logprob。

```yaml
# examples/datasets/swe_smith/train.yaml
purpose: training  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-swe-smith  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: train  # 本次使用的真实数据划分
  subset: with-problem-statement  # 该划分的子集；没有子集时留空
agent:  # OpenHands 多轮读取、编辑与验证实际仓库
  implementation:
    id: agents/openhands
    version: 1.0.3
  config:
    system_prompt: >-
      Repair the public issue in the repository identified by workspace_path.
      Inspect actual source using terminal and file editor, make a concrete correction,
      and use tool feedback to verify it. Do not modify tests. After editing and checking
      the repository, call submit_patch with cwd set to workspace_path. This exports
      the actual Git patch as an attachment and ends the task. Do not handwrite or
      copy a diff into finish.message, and do not call finish to submit the patch.
      If new source files are required, add them to the Git index before submit_patch.
      The original tests determine success.
    final_answer_tool: submit_patch  # 使用工具产生的附件原始字节作为最终补丁
tools:
- name: terminal
  implementation:
    id: agents/openhands/tools/terminal
    version: 1.0.3
  config: {}
- name: file_editor
  implementation:
    id: agents/openhands/tools/file_editor
    version: 1.0.3
  config: {}
- name: task_tracker
  implementation:
    id: agents/openhands/tools/task_tracker
    version: 1.0.3
  config: {}
- name: finish
  implementation:
    id: agents/openhands/tools/finish
    version: 1.0.3
  config: {}
- name: submit_patch
  implementation:
    id: tools/workspace/tools/export_git_diff
    version: 1.0.3
  config: {}
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: true  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/docker  # 使用 Docker 容器；每条样本的固定镜像由已发布的数据指定
    version: 1.0.0  # 后端组件版本
  resources:
    cpu_cores: 1  # 每条任务申请的 CPU 核数
    memory_bytes: 2147483648  # 内存上限，单位字节；这里为 2 GiB
    process_limit: 128  # 每条任务的进程数上限
    disk_bytes: 2147483648  # 每条任务的工作区容量预算，单位字节；这里为 2 GiB
model:  # 任务调用的模型服务
  endpoint: http://127.0.0.1:9001/v1  # 必填：训练框架提供的模型网关地址，必须能被 Worker 访问
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 1  # 采样温度；本示例评测为 0，训练为 1
    top_p: 1  # 采样概率范围；1 表示不按累计概率缩小候选范围
    max_output_tokens: 4096  # 单次模型生成允许的最大 token 数
    stop: []  # 额外停止字符串；空列表表示不设置
  max_transport_retries: 0  # 当前保持为 0，不自动重发模型请求
limits:  # 每条任务的执行预算
  total_timeout_ms: 3600000  # 总超时，单位毫秒；包含排队、执行和评分
  finalize_reserve_ms: 1800000  # 为结果保存和可选评分预留的毫秒数，计入总超时
  max_generations: 32  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 64  # 包括读取、编辑、验证与最终导出
  max_total_output_tokens: 32768  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
training:
  require_token_trace: true  # 训练结果必须包含真实 token 与 logprob
```

本数据集提供训练划分；轨迹采集的提交与结果读取见[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。训练配置由训练框架接入流程读取，启动方式见[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

此训练配置允许 OpenHands 在 Worker 的 32 次生成、64 次工具预算内多轮检索、编辑和纠错，最后通过 submit_patch 提交实际 Git 补丁附件。Worker 必须启用上述 Agent、工具和数据集版本。Git 导出涵盖相对 HEAD 的已跟踪文件变化；新文件需先显式加入索引。训练器的输入与累计响应 token 预算单独限制完整轨迹，不能只增加 RunSpec 的轮数。
