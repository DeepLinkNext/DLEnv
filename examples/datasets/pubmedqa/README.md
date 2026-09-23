# pubmedqa 全量示例

## 实现文件

路径相对于解压后的安装包根目录：

```text
packages/datasets/pubmedqa/src/pubmedqa/
├── dataset_adapter.py  # 转换原始样本，区分公开输入与评分材料
├── environment.py      # 组合问题与医学摘要上下文
├── scorer.py           # 识别并比较 yes、no、maybe 标签
└── models.py           # 定义任务输入与评分材料类型
```

`packages/datasets/pubmedqa/pyproject.toml` 声明实现包版本和依赖；`examples/datasets/pubmedqa/source.json` 记录完整数据来源及摘要。

## 核心代码

`PubmedqaAdapter.read_rows()` 读取 JSON 中的题目；`normalize()` 将 `QUESTION`、`CONTEXTS` 放入公开输入，将 `final_decision` 放入评分材料。官方十折整理在配套 `prepare.py` 中完成。

`PubmedqaEnvironment.reset()` 将摘要和问题组成提示；`score_pubmedqa()` 将回答归一为 yes、no 或 maybe，再与标准标签比较。

`models.py` 定义公开输入和评分材料的类型。本示例使用 `tools: []`，无需提供数据集工具文件；自定义工具可在数据集的 `tools.py` 中实现。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 examples/datasets/download.py --name pubmedqa --output ./pubmedqa-data
```

数据来源：[官方页面](https://github.com/pubmedqa/pubmedqa)。原始输入 1,000 条，当前支持 1,000 条。文件清单及摘要位于 `examples/datasets/pubmedqa/source.json`。

| 划分 | 子集 | 用途 | 完整样本数 |
|---|---|---|---:|
| `test` | — | 评测 | 500 |
| `train` | fold0 | 训练 | 450 |
| `dev` | fold0 | 评测 | 50 |
| `train` | fold1 | 训练 | 450 |
| `dev` | fold1 | 评测 | 50 |
| `train` | fold2 | 训练 | 450 |
| `dev` | fold2 | 评测 | 50 |
| `train` | fold3 | 训练 | 450 |
| `dev` | fold3 | 评测 | 50 |
| `train` | fold4 | 训练 | 450 |
| `dev` | fold4 | 评测 | 50 |
| `train` | fold5 | 训练 | 450 |
| `dev` | fold5 | 评测 | 50 |
| `train` | fold6 | 训练 | 450 |
| `dev` | fold6 | 评测 | 50 |
| `train` | fold7 | 训练 | 450 |
| `dev` | fold7 | 评测 | 50 |
| `train` | fold8 | 训练 | 450 |
| `dev` | fold8 | 评测 | 50 |
| `train` | fold9 | 训练 | 450 |
| `dev` | fold9 | 评测 | 50 |

下载后运行数据集专用的划分脚本，保留官方测试集和十折 train/dev：

```bash
python3 examples/datasets/pubmedqa/prepare.py ./pubmedqa-data
```

脚本只按官方编号分组，不改写题目和答案。`dataset.yaml` 分别指向这些原始记录文件；训练和评测共用相同的 Adapter、Environment 与 Scorer。

## 发布代码和数据

```bash
uenv package publish packages/datasets/pubmedqa --output pubmedqa-package.json
uenv data publish ./pubmedqa-data --package pubmedqa-package.json
```

发布后通过 `uenv data info full-pubmedqa` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

按[Worker 配置说明](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#在-worker-上启用并验证)在 Worker 上启用已发布数据。运行步骤见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)和[强化学习训练](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md)。

## 示例运行配置

配置文件位于安装包的 `examples/datasets/pubmedqa/`，以下展开对应文件并用注释说明字段。将 `revision`、模型地址和模型名称替换为实际值。数据名称、划分和子集已按本页发布示例填写，完整划分不需要设置 `sample_ids`。

### 评测配置：`evaluation.yaml`

使用评测划分并启用评分。此处使用公共 test；验证某一折时，改为 split: dev，并填写对应的 subset（如 fold0）。

```yaml
# examples/datasets/pubmedqa/evaluation.yaml
purpose: evaluation  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-pubmedqa  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 依据给出的摘要，只回答 yes、no 或 maybe。  # 本数据集要求的回答格式，应与评分规则一致
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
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
  max_generations: 1  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 0  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 1024  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
```

### 轨迹采集配置：`collection.yaml`

采集交互轨迹，关闭评分。

```yaml
# examples/datasets/pubmedqa/collection.yaml
purpose: trajectory_collection  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-pubmedqa  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 依据给出的摘要，只回答 yes、no 或 maybe。  # 本数据集要求的回答格式，应与评分规则一致
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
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
  max_generations: 1  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 0  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 1024  # 整条任务累计生成的 token 上限
retry:  # 任务基础设施失败时的重试设置
  max_attempts: 1  # 含首次执行的最大尝试次数；1 表示不重试
  initial_backoff_ms: 500  # 允许重试时的初始等待，单位毫秒
  max_backoff_ms: 5000  # 允许重试时的最长等待，单位毫秒
trajectory_retention_days: 7  # 结果首次接纳后，Server 保存轨迹的天数
```

### 训练配置：`train.yaml`

使用训练划分并返回奖励；模型服务须支持训练所需的 token 和 logprob。此处使用 fold0；选择其他折时同步修改 subset，并使用同一折的 dev 做验证。

```yaml
# examples/datasets/pubmedqa/train.yaml
purpose: training  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-pubmedqa  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: train  # 本次使用的真实数据划分
  subset: fold0  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.1  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 依据给出的摘要，只回答 yes、no 或 maybe。  # 本数据集要求的回答格式，应与评分规则一致
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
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
  max_generations: 1  # 最多发起多少次模型生成；失败调用也计数
  max_tool_calls: 0  # 最多接受多少次工具调用；0 表示不调用工具
  max_total_output_tokens: 1024  # 整条任务累计生成的 token 上限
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
