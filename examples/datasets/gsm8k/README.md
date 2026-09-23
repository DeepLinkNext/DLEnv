# GSM8K 全量示例

## 实现文件

以下为 GSM8K 的主要实现文件，路径相对于解压后的安装包根目录：

```text
packages/datasets/gsm8k/src/gsm8k/
├── dataset_adapter.py  # 转换原始样本，区分公开输入与评分材料
├── environment.py      # 提供数学题作为初始观察
├── tools.py            # 本数据集的加、减、乘、除工具
├── scorer.py           # 提取并比较数值答案
└── models.py           # 定义任务输入与评分材料类型
```

`packages/datasets/gsm8k/pyproject.toml` 声明实现包版本和依赖；`examples/datasets/gsm8k/source.json` 记录完整数据来源及摘要。

## 核心代码

`Gsm8kAdapter.normalize()` 把 `question` 转为公开的 `instruction`，把 `answer` 中 `####` 后的标准答案交给评分器。同一划分内按读取顺序生成缺失的样本编号。

`Gsm8kEnvironment.reset()` 返回题目作为初始观察；`score_gsm8k()` 提取最终答案并进行精确数值比较，支持整数、小数与分数。

`tools.py` 中的 `add`、`subtract`、`multiply`、`divide` 随 GSM8K 代码包发布。工具只接收整数参数；除法返回精确整数或约分后的分数，除零时返回可供智能体修正的提示。

```python
# dataset_adapter.py：题目与标准答案分别保存
input=Gsm8kInput(instruction=row["question"])
private_data=Gsm8kPrivateData(answer=row["answer"].rsplit("####", 1)[-1].strip())
```

```python
# tools.py：由 SDK 从类型标注生成工具参数 schema
@tool(execution_scope="sandbox", side_effect="read_only")
def multiply(left: int, right: int) -> Observation:
    return Observation(content=[text_part(str(left * right))])
```

例如 `multiply(3, 12)`、`subtract(36, 6)`、`divide(30, 5)` 可辅助求出最终答案 `#### 6`。实际是否调用工具由智能体和模型决定。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 examples/datasets/download.py --name gsm8k --output ./gsm8k-data
```

数据来源：[官方页面](https://huggingface.co/datasets/openai/gsm8k)。原始输入 8,792 条，当前支持 8,792 条。文件清单及摘要位于 `examples/datasets/gsm8k/source.json`。

| 划分 | 子集 | 用途 | 完整样本数 |
|---|---|---|---:|
| `test` | — | 评测 | 1,319 |
| `train` | — | 训练 | 7,473 |

## 发布代码和数据

```bash
uenv package publish packages/datasets/gsm8k --output gsm8k-package.json
uenv data publish ./gsm8k-data --package gsm8k-package.json
```

发布后通过 `uenv data info full-gsm8k` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

按[Worker 配置说明](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#在-worker-上启用并验证)在 Worker 上启用已发布数据。运行步骤见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)和[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

## 示例运行配置

配置文件位于安装包的 `examples/datasets/gsm8k/`，以下展开对应文件并用注释说明字段。将 `revision`、模型地址和模型名称替换为实际值。数据名称、划分和子集已按本页发布示例填写，完整划分不需要设置 `sample_ids`。

### 评测配置：`evaluation.yaml`

使用评测划分并启用评分。

```yaml
# examples/datasets/gsm8k/evaluation.yaml
purpose: evaluation  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-gsm8k  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: '使用 add、subtract、multiply、divide 工具辅助整数计算；工具结果用于推理，最后一行写 #### 数值。'  # 本数据集要求的回答格式，应与评分规则一致
tools:  # 本次允许智能体使用的工具；空列表表示不提供工具
  - name: add  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/add  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: subtract  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/subtract  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: multiply  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/multiply  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: divide  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/divide  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: true  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/process  # 执行后端；目标 Worker 需支持并准备好此后端
    version: 1.0.0  # 后端组件版本
  resources:
    cpu_cores: 1  # 每条任务申请的 CPU 核数
    memory_bytes: 2147483648  # 内存上限，单位字节；这里为 2 GiB
    process_limit: 128  # 每条任务的进程数上限
    disk_bytes: 2147483648  # 每条任务的工作区容量预算，单位字节；这里为 2 GiB
model:  # 任务调用的模型服务
  endpoint: http://127.0.0.1:9000/v1  # 必填：Worker 可访问的模型 API 地址；127.0.0.1 指 Worker 自己
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 0  # 采样温度；本示例评测为 0，训练为 1
    top_p: 1  # 采样概率范围；1 表示不按累计概率缩小候选范围
    max_output_tokens: 1024  # 单次模型生成允许的最大 token 数
    stop: []  # 额外停止字符串；空列表表示不设置
  max_transport_retries: 0  # 当前保持为 0，不自动重发模型请求
limits:  # 每条任务的执行预算
  total_timeout_ms: 900000  # 总超时，单位毫秒；包含排队、执行和评分
  finalize_reserve_ms: 240000  # 为结果保存和可选评分预留的毫秒数，计入总超时
  max_generations: 8  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 6  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 8192  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
```

### 轨迹采集配置：`collection.yaml`

采集交互轨迹，关闭评分。

```yaml
# examples/datasets/gsm8k/collection.yaml
purpose: trajectory_collection  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-gsm8k  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: '使用 add、subtract、multiply、divide 工具辅助整数计算；工具结果用于推理，最后一行写 #### 数值。'  # 本数据集要求的回答格式，应与评分规则一致
tools:  # 本次允许智能体使用的工具；空列表表示不提供工具
  - name: add  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/add  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: subtract  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/subtract  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: multiply  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/multiply  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: divide  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/divide  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: false  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/process  # 执行后端；目标 Worker 需支持并准备好此后端
    version: 1.0.0  # 后端组件版本
  resources:
    cpu_cores: 1  # 每条任务申请的 CPU 核数
    memory_bytes: 2147483648  # 内存上限，单位字节；这里为 2 GiB
    process_limit: 128  # 每条任务的进程数上限
    disk_bytes: 2147483648  # 每条任务的工作区容量预算，单位字节；这里为 2 GiB
model:  # 任务调用的模型服务
  endpoint: http://127.0.0.1:9000/v1  # 必填：Worker 可访问的模型 API 地址；127.0.0.1 指 Worker 自己
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 0  # 采样温度；本示例评测为 0，训练为 1
    top_p: 1  # 采样概率范围；1 表示不按累计概率缩小候选范围
    max_output_tokens: 1024  # 单次模型生成允许的最大 token 数
    stop: []  # 额外停止字符串；空列表表示不设置
  max_transport_retries: 0  # 当前保持为 0，不自动重发模型请求
limits:  # 每条任务的执行预算
  total_timeout_ms: 900000  # 总超时，单位毫秒；包含排队、执行和评分
  finalize_reserve_ms: 240000  # 为结果保存和可选评分预留的毫秒数，计入总超时
  max_generations: 8  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 6  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 8192  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
```

### 训练配置：`train.yaml`

使用训练划分并返回奖励；模型服务须支持训练所需的 token 和 logprob。

```yaml
# examples/datasets/gsm8k/train.yaml
purpose: training  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-gsm8k  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: train  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: '使用 add、subtract、multiply、divide 工具辅助整数计算；工具结果用于推理，最后一行写 #### 数值。'  # 本数据集要求的回答格式，应与评分规则一致
tools:  # 本次允许智能体使用的工具；空列表表示不提供工具
  - name: add  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/add  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: subtract  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/subtract  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: multiply  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/multiply  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
  - name: divide  # 模型调用时使用的工具名
    implementation:
      id: datasets/gsm8k/tools/divide  # 随 GSM8K 代码包发布的工具
      version: 1.0.4  # 与已发布的 GSM8K 工具版本一致
    config: {}  # 该工具无需额外配置
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: true  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/process  # 执行后端；目标 Worker 需支持并准备好此后端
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
    max_output_tokens: 1024  # 单次模型生成允许的最大 token 数
    stop: []  # 额外停止字符串；空列表表示不设置
  max_transport_retries: 0  # 当前保持为 0，不自动重发模型请求
limits:  # 每条任务的执行预算
  total_timeout_ms: 900000  # 总超时，单位毫秒；包含排队、执行和评分
  finalize_reserve_ms: 240000  # 为结果保存和可选评分预留的毫秒数，计入总超时
  max_generations: 8  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 6  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 8192  # 整条任务累计生成的 token 上限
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

提交命令与结果读取见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)和[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。训练配置由训练框架接入流程读取，启动方式见[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。
