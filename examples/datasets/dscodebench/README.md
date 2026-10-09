# dscodebench 全量示例

## 实现文件

路径相对于解压后的安装包根目录：

```text
packages/datasets/dscodebench/src/dscodebench/
├── dataset_adapter.py  # 转换原始样本，区分公开输入与评分材料
├── environment.py      # 提供代码任务描述
├── scorer.py           # 调用测试执行逻辑计算结果
└── models.py           # 定义任务输入与评分材料类型
```

`packages/datasets/dscodebench/pyproject.toml` 声明实现包版本和依赖；`packages/datasets/dscodebench/src/dscodebench/sources/source.json` 记录完整数据来源及摘要。 `scorer.py` 使用额外工作区隔离各次程序执行，并通过 `self.workspace` 保存评分报告。 `program.py`、`test_runner.py` 和 `value_codec.py` 分别处理待测程序、测试运行及测试数据的编码。

## 核心代码

`DscodebenchAdapter.normalize()` 分离编程要求、入口函数信息与私有测试材料。`models.py` 约束输入及测试计划的字段。

`DscodebenchEnvironment.reset()` 提供 Python 编程题；`DscodebenchScorer.score()` 通过 `self.create_workspace()` 分别执行参考程序、候选程序和比较程序，并生成评分。

`models.py` 定义公开输入和评分材料的类型。本示例使用 `tools: []`，无需提供数据集工具文件；自定义工具可在数据集的 `tools.py` 中实现。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 -m pip install ./packages/datasets/dscodebench
python3 -m uenv.sdk.source_files --package dscodebench --output ./dscodebench-raw
# 准备离线科学库资源需要匹配评分环境的 scikit-learn 版本
python3 -m pip install scikit-learn==1.6.1
python3 packages/datasets/dscodebench/src/dscodebench/prepare_source.py --source ./dscodebench-raw --output ./dscodebench-data
```

数据来源：[官方页面](https://github.com/ShuyinOuyang/DSCodeBench)。原始输入 1,000 条，当前支持 1,000 条。文件清单及摘要位于 `packages/datasets/dscodebench/src/dscodebench/sources/source.json`。

本示例发布明确标记的**源数据修正版**，不是未经修改的官方基准。`prepare_source.py` 校验固定原始摘要，保留完整 1,000 条记录和公开题目，并修正三处源材料：pandas_43 的 XGBoost 特征数、sklearn_71 的聚类输入有效域、matplotlib_104 的参考绘图文件输出。测试数量仍为 200，种子仍为 42；输出的 `provenance.json` 记录逐项变更摘要。已有目录不会被覆盖，原始下载文件保留在 `dscodebench-raw`。

20 Newsgroups、IMDB、Reuters 和 VGG16 官方 ImageNet 权重 资源由同一下载入口校验后装配为私有评分附件；发布继续使用 SDK 的资源上传和摘要校验。评分环境仍需科学库运行时；1.0.12 的评分子进程在导入 TensorFlow 前统一启用 CPU oneDNN，以支持 `channels_first` 卷积。VGG16 权重按 32 MiB 分块上传，在私有沙箱中按官方摘要校验重组；模型计算仍使用原权重。每个 TensorFlow 输出完成序列化后回收不可达模型循环引用，避免 200 次模型构造累积内存，不重置 Keras 会话或随机状态。准备成功只表示数据可供发布，不代表已完成模型评测。

| 划分 | 子集 | 用途 | 完整样本数 |
|---|---|---|---:|
| `test` | — | 评测 | 1,000 |

## 发布代码和数据

```bash
uenv package publish packages/datasets/dscodebench --output dscodebench-package.json
uenv data publish ./dscodebench-data --package dscodebench-package.json
```

发布后通过 `uenv data info full-dscodebench-repaired` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

按[Worker 配置说明](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#在-worker-上启用并验证)在 Worker 上启用已发布数据。运行步骤见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)。

## 示例运行配置

配置文件位于安装包的 `examples/datasets/dscodebench/`，以下展开对应文件并用注释说明字段。将 `revision`、模型地址和模型名称替换为实际值。数据名称、划分和子集已按本页发布示例填写，完整划分不需要设置 `sample_ids`。

### 评测配置：`evaluation.yaml`

使用评测划分并启用评分。每条样本默认生成 200 个测试，参考执行、候选执行、比较及文件传输共用 30 分钟评分上限；提前完成即返回，不固定等待。原始记录可用 `evaluation_plan.timeout_ms` 显式覆盖此上限，运行配置的 `finalize_reserve_ms` 还需覆盖评分与收尾，`total_timeout_ms` 则包含全部阶段。已有发布数据保留原预算；采用新默认值需重新发布数据并更新 revision。全量科学测试按每任务 4 CPU、16 GiB 内存和 4 GiB 工作区上限配置，宿主需按实际并发提供资源；工作区配额不代表任务始终占满磁盘。

```yaml
# examples/datasets/dscodebench/evaluation.yaml
purpose: evaluation  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-dscodebench-repaired  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.2  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 只返回完整 Python 代码，遵循题目指定的函数名称、参数和输出要求，不使用 Markdown 围栏。  # 不同题目有不同入口函数
tools: []  # 本次允许智能体使用的工具；空列表表示不提供工具
scoring:  # 是否根据回答计算分数或训练奖励
  enabled: true  # true 启用评分；false 只采集轨迹
backend:  # 单条任务的执行环境及资源预算
  implementation:
    id: backends/process  # 执行后端；目标 Worker 需支持并准备好此后端
    version: 1.0.0  # 后端组件版本
  resources:
    cpu_cores: 4  # 每条任务申请的 CPU 核数
    memory_bytes: 17179869184  # 原200个科学测试的内存上限；16 GiB
    process_limit: 512  # 每条任务的进程数上限
    disk_bytes: 4294967296  # 每条任务工作区上限；4 GiB，不代表持续占用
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
  total_timeout_ms: 2400000  # 每条任务最多40分钟，包含生成、评分和结果保存
  finalize_reserve_ms: 1860000  # 为默认30分钟评分及1分钟收尾预留；计入总超时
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
# examples/datasets/dscodebench/collection.yaml
purpose: trajectory_collection  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-dscodebench-repaired  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.2  # 使用已发布的智能体版本
  config:
    history_policy: full  # 每次生成携带完整交互历史
    system_prompt: 只返回完整 Python 代码，遵循题目指定的函数名称、参数和输出要求，不使用 Markdown 围栏。  # 不同题目有不同入口函数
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

提交命令与结果读取见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)和[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。

需要外部公开数据的题目，应由作者在发布前准备并核验离线资源，而不是允许评分沙箱临时联网。数据集包从 1.0.3 起支持源记录中的可选 `scoring_assets` 列表：每项为作者侧文件路径或已发布的 `ArtifactRef`。Adapter 通过 SDK 上传文件到 Hub，私有评分数据保存固定摘要。Scorer 在每个独立评分工作区内读取并校验资源，写到 `asset-<SHA256的64位十六进制值>`；作者可以在该记录的 `evaluation_plan.setup_argv` 中把它复制到科学库所需的缓存路径。

这些资源仅用于隔离评分，不出现在 Agent 的公开题目输入里；它们应为公开依赖数据，不包含参考答案或评分结果。`scoring_assets` 省略时为空列表，已有无需外部资源的题目保持原流程。准备命令失败或资源无法校验仍是执行失败，不会降为模型错误或放宽评分。
