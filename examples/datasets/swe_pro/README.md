# swe_pro 全量示例

## 实现文件

路径相对于解压后的安装包根目录：

```text
packages/datasets/swe_pro/src/swe_pro/
├── dataset_adapter.py  # 转换原始样本，区分公开输入与评分材料
├── environment.py      # 准备指定提交的仓库与公开任务资源
├── scorer.py           # 调用官方测试脚本与结果解析逻辑
└── models.py           # 定义任务输入与评分材料类型
```

`packages/datasets/swe_pro/pyproject.toml` 声明实现包版本和依赖；`packages/datasets/swe_pro/src/swe_pro/sources/source.json` 记录完整数据来源及摘要。 `repository.py` 提供 Environment 和 Scorer 共用的原始仓库准备逻辑；`scorer.py` 通过 `self.workspace` 组织测试执行并计算评分。

## 核心代码

`SweProAdapter.normalize()` 分离题目、仓库提交和私有测试计划；`sample_runtime()` 将镜像信息归入 `task.runtime.image`。镜像与样本的关联由这一处确定。

`SweProEnvironment.reset()` 调用 `prepare_repository()`，把任务仓库恢复到固定提交。`SweProScorer.score()` 通过 `self.workspace` 使用系统提供的独立评分工作区，从原始材料准备仓库后应用最终补丁、执行测试并生成评分。

`models.py` 定义公开输入和评分材料的类型。本示例使用 PlainAgent 直接生成候选补丁，`tools: []`；若改用工作区工具或其他智能体，按实际组件配置工具。


## 官方 V2 全集（642 题）

V1 的默认命令和 731 题来源保持不变。V2 使用已发布的 `datasets/swe-pro` **1.0.3** 代码包；来源清单为 `source-v2.json`，固定官方提交及 Hugging Face revision。

```bash
python3 -m pip install ./packages/datasets/swe_pro
python3 -m uenv.sdk.source_files --package swe_pro --version v2 --output ./swe-pro-v2-data
python3 -m swe_pro.prepare_source --version v2 --raw ./swe-pro-v2-data
```

准备入口离线校验原始 Parquet、6436 个官方材料文件和 SHA256SUMS 的完整 642 题集合，并从 `source-v2.json` 的固定镜像元数据生成 `image-bindings.json` 和 `dataset.yaml`。元数据按每题原始镜像 digest 记录平台和仓库目录，其来源是维护者已验真的 OCI 配置；不能把未知目录默认填成 `/app`。缺失、冲突或不完整的声明会拒绝准备。

V2 源准备不拉取镜像、不启动容器，也不需要 Docker/Podman 或 Hub 连接。原始 Parquet 不改写成 JSONL；V2 Adapter 继续核验原始 verifier、gold patch 和材料摘要。镜像由下面的 `data publish` 统一交给 Hub 同步到内部 Registry，已有内容经校验后复用。Worker 执行任务时从 Registry 拉取并缓存；Environment 初始化仓库、恢复 `base_commit` 并核对实际提交。

V2 命令不再接受 `--engine` 或 `--image-mappings`；这些参数仅用于 V1。更新官方镜像版本时，维护者须同时更新固定 digest 与对应的真实目录元数据，不能沿用旧镜像的目录假设。

下面的 `swe_pro-package.json` 是 `uenv package publish packages/datasets/swe_pro --output swe_pro-package.json` 保存的代码包引用文件，两条数据命令使用同一文件。

```bash
uenv data prepare --package swe_pro-package.json --output ./swe-pro-v2-prepared --hub https://HUB_HOST:18099 ./swe-pro-v2-data
uenv data publish --prepared ./swe-pro-v2-prepared --package swe_pro-package.json --hub https://HUB_HOST:18099
```

路径和 Hub 地址替换为实际已安装包及服务。Agent 任务网络与评分网络分别由 V2 数据集声明控制；本示例的 V2 包允许官方评分阶段联网及挂载该题自身材料，Agent 不因此获得网络权限。

## 获取完整输入

以下命令在发行包根目录运行：

```bash
python3 -m uenv.sdk.source_files --package swe_pro --output ./swe-pro-data
```

数据来源：[官方页面](https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro)。原始输入 731 条，当前支持 731 条。文件清单及摘要位于 `packages/datasets/swe_pro/src/swe_pro/sources/source.json`。

| 划分 | 子集 | 用途 | 完整样本数 |
|---|---|---|---:|
| `test` | — | 评测 | 731 |

发布前在有容器引擎及 `pyarrow` 的数据准备机器上固定全部任务镜像：

```bash
python3 -m swe_pro.prepare_source --raw ./swe-pro-data --engine docker
```

程序按任务编号获取官方镜像并验证代码提交，保留原始文件，将固定镜像引用写入准备结果并更新数据目录的 `dataset.yaml`。中途失败时，排除报错后重试同一命令，已核验的镜像映射会复用。评分使用真实测试，Worker 需要 Docker 或 Podman。SWE-Pro 使用下载材料中的官方镜像命名工具和评分脚本。

## 发布代码和数据

```bash
uenv package publish packages/datasets/swe_pro --output swe_pro-package.json
uenv data publish ./swe-pro-data --package swe_pro-package.json
```

发布后通过 `uenv data info full-swe-pro` 查看实际 revision。通用字段和发布规则见[发布代码和数据](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#发布代码和数据)。

发布所需的 Hub Registry 和网络条件见[随数据集发布镜像](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#随数据集发布镜像)。

按[Worker 配置说明](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#在-worker-上启用并验证)在 Worker 上启用已发布数据。运行步骤见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)。

## 示例运行配置

配置文件位于安装包的 `examples/datasets/swe_pro/`，以下展开对应文件并用注释说明字段。将 `revision`、模型地址和模型名称替换为实际值。数据名称、划分和子集已按本页发布示例填写，完整划分不需要设置 `sample_ids`。

### 评测配置：`evaluation.yaml`

使用评测划分并启用评分。

```yaml
# examples/datasets/swe_pro/evaluation.yaml
purpose: evaluation  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-swe-pro  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.4  # 使用已发布的智能体版本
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
  endpoint: http://127.0.0.1:9000/v1  # 必填：Worker 可访问的模型 API 地址；127.0.0.1 指 Worker 自己
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 0  # 采样温度；本示例评测为 0，训练为 1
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

### 轨迹采集配置：`collection.yaml`

采集交互轨迹，关闭评分。

```yaml
# examples/datasets/swe_pro/collection.yaml
purpose: trajectory_collection  # 运行用途：评测、轨迹采集或训练
dataset:  # 选择已发布的数据；不填写 sample_ids，使用该划分的全部样本
  id: full-swe-pro  # 本页发布的数据名称；使用其他名称发布时同步修改
  revision: REPLACE_WITH_PUBLISHED_REVISION  # 必填：替换为 uenv data info 返回的 sha256: 前缀及完整摘要
  split: test  # 本次使用的真实数据划分
  subset: ''  # 该划分的子集；没有子集时留空
agent:  # 执行本次任务的智能体
  implementation:
    id: agents/plain  # PlainAgent：根据下面的提示词调用模型和已配置工具
    version: 1.0.4  # 使用已发布的智能体版本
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
  endpoint: http://127.0.0.1:9000/v1  # 必填：Worker 可访问的模型 API 地址；127.0.0.1 指 Worker 自己
  model_id: REPLACE_WITH_YOUR_MODEL  # 必填：模型服务接受的模型名称
  credential_ref: ''  # 不需要 API Key 时留空；需要时填写 Worker 凭据文件中的名称
  source: real  # 使用实际模型服务
  generation:
    temperature: 0  # 采样温度；本示例评测为 0，训练为 1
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

提交命令与结果读取见[运行评测](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)和[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。
