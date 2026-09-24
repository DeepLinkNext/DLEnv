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

`packages/datasets/swe_smith/pyproject.toml` 声明实现包版本和依赖；`examples/datasets/swe_smith/source.json` 记录完整数据来源及摘要。 `scorer.py` 通过 `self.sandbox()` 组织测试执行并计算评分。 `prepare_source.py` 生成源码锁，`official.py` 对接官方任务与测试信息。

## 核心代码

`SweSmithAdapter.normalize()` 分离题目、仓库提交和私有测试计划；`sample_runtime()` 将镜像信息归入 `task.runtime.image`。镜像与样本的关联由这一处确定。

`SweSmithEnvironment.reset()` 调用 `prepare_repository()`，把任务仓库恢复到固定提交。`SweSmithScorer.score()` 通过 `self.sandbox()` 准备隔离评分环境， 应用候选修改、执行测试并生成评分。

`models.py` 定义公开输入和评分材料的类型。本示例使用 PlainAgent 直接生成候选补丁，`tools: []`；若改用工作区工具或其他智能体，按实际组件配置工具。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 examples/datasets/download.py --name swe_smith --output ./swe-smith-data
```

数据来源：[官方页面](https://huggingface.co/datasets/SWE-bench/SWE-smith)。原始输入 59,136 条，当前支持 41,103 条。文件清单及摘要位于 `examples/datasets/swe_smith/source.json`。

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

生成器只解析提交和镜像摘要，不拉取镜像。发布数据时，Hub 根据固定镜像引用拉取并保存归档。Worker 的评分依赖由代码包声明，发布工具自动准备所需 Python 依赖。

## 发布代码和数据

```bash
uenv package publish packages/datasets/swe_smith --output swe_smith-package.json
uenv data publish ./swe-smith-data --package swe_smith-package.json
```

发布后通过 `uenv data info full-swe-smith` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

发布所需的 Hub 容器引擎和网络条件见[随数据集发布镜像](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#随数据集发布镜像)。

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
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 只返回可被 git apply 应用的 unified diff，不使用 Markdown 围栏。  # 本数据集要求的回答格式，应与评分规则一致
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
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 只返回可被 git apply 应用的 unified diff，不使用 Markdown 围栏。  # 本数据集要求的回答格式，应与评分规则一致
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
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
  max_generations: 1  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 0  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 4096  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
training:  # 训练框架消费任务结果时的要求
  parallel_mode: sync  # 同步提交、消费模式；需与训练框架的接入方式一致
  require_token_trace: true  # 训练结果必须包含真实 token 与 logprob
  version_policy: fixed_episode  # 同一条任务使用固定的模型版本
  requested_policy_version: policy-0  # 替换为训练框架登记的当前模型版本，示例值为 policy-0
  max_policy_lag: 0  # 允许模型版本落后的数量；0 表示不接受落后版本
```

本数据集提供训练划分；轨迹采集的提交与结果读取见[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。训练配置由训练框架接入流程读取，启动方式见[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。
