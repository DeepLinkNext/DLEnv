# 数据集包模板

每个数据集拥有一个独立包。四个 SWE 数据集分别是 swe_verified、swe_lite、swe_smith、swe_pro。
数据集专用代码全部位于对应包内，不设置共享数据集包；系统提供进程、文件、超时和隔离执行能力。

~~~text
my_dataset/
  dataset.yaml
  pyproject.toml
  src/my_dataset/
    __init__.py
    models.py
    dataset_adapter.py
    environment.py
    scorer.py
    evaluation.py       # 需要隔离执行测试时才添加
    tools.py            # 需要数据集专有操作时才添加
~~~

models.py 定义本数据集的业务字段，系统从类型标注生成 schema。已有系统字段直接引用 SDK 类型。
Adapter、Environment、Scorer 分别直接继承 SDK 同名基类。测试和示例不属于运行接口，可在包的 tests、examples 中维护。

| 文件 | 作者填写什么 | 谁调用 | 具体作用 |
|---|---|---|---|
| dataset.yaml | 包 ID、版本、类入口；按需声明 evaluation 函数 | 发布工具和包加载器 | 生成并验证 manifest，固定所选实现；用户运行时只选择数据集包 |
| dataset_adapter.py | normalize(row)；原文件不是 JSONL 时覆盖 read_rows(path) | Bridge 的统一准备流程 | 返回 PreparedSample，分开公开输入和私有评分材料 |
| environment.py | reset；按需 state_snapshot、close | Worker 的环境进程 | 准备任务工作区并返回公开 Observation |
| scorer.py | score(request) | Worker 的评分进程 | 对单条 episode 返回 ScoreResult，可读取已记录生成进行过程评分 |
| evaluation.py | evaluate(request, context) | Worker 的隔离评分进程 | 在任务后端内执行测试，返回测试结果和报告，供 Scorer 生成分数 |
| tools.py | SDK @tool 函数 | 系统统一工具调用路径 | 实现数据集专有操作，不增加作者自定义 step 路径 |

## 实现 Environment.reset

使用已有数据集的用户不需要实现或调用 `reset()`。新增数据集的作者实现函数体，
Worker 在 Agent 开始前自动调用，并传入 `task` 和 `seed`。

```python
from uenv.sdk import Environment, Observation, TaskSpec, text_part


class MyDatasetEnvironment(Environment):
    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 均由系统传入；self.session 和 self.artifacts 已在创建环境时提供。
        # 示例假定本包 models.py 的公开输入模型定义了 instruction 字段。
        # 在这里完成本数据集需要的初始化；纯问答任务无需额外准备。
        return Observation(content=[text_part(task.input.instruction)])
```

作者只需完成“初始化本次任务”和“返回 Agent 的初始观察”两件事。纯问答可直接返回题目；
SWE 需要先准备仓库。Backend 创建、Worker 调度及底层资源回收由系统负责。

参数的完整说明集中在 SDK，不在每个数据集复制一份字段表：

- [`TaskSpec`、`Environment`](../../python/uenv_sdk/src/uenv/sdk/__init__.py)：字段来源、类型、用途，以及哪些方法必须实现、哪些可选。
- [`Session`](../../python/uenv_sdk/src/uenv/sdk/session.py)：`self.session` 可调用的命令执行和工作区文件读写接口。
- 本包 `models.py`：`task.input` 的具体业务字段。它已经还原为该模型对象，不需要处理传输层的 `schema_ref/data`。

创建环境的调用只有一处：Worker 执行 `environment_class(config, session=session, artifacts=artifacts)`。
作者通常沿用基类构造函数，不实现容器创建、文件服务或超时管理。

| 内容 | 唯一入口 | 用途 |
|---|---|---|
| 环境配置 | 创建时注入的 `self.config` | 本包的环境设置 |
| 工作区执行能力 | 创建时注入的 `self.session` | 执行命令、读写工作区 |
| 系统文件访问 | 创建时注入的 `self.artifacts` | 按引用读取公开材料、保存文件 |
| 本次任务 | `reset` 的 `task` | 读取 `task.input` 中的题目 |
| 本次随机种子 | `reset` 的关键字参数 `seed` | 作者按需初始化随机数发生器 |

`self.session.run(argv)` 自动沿用当前生命周期调用的剩余预算；可指定更短的
`timeout_ms`，但不能延长系统限制。Worker 每次调用重新绑定预算，结束后移除，
不会在环境对象上保存过期截止时间。输入/输出 schema 校验仍在 Worker；取消及失控进程回收
仍由 Runtime/Backend 负责。工具函数和 Agent 使用各自原有接口，不重新定义环境初始化路径。

```mermaid
flowchart TD
  A[Worker EnvironmentHost.prepare] --> B[从数据集包加载 Environment 类]
  B --> C[创建实例：注入 config、session、artifacts]
  C --> D[EnvironmentHost.reset：校验任务、绑定本次超时预算]
  D --> E[数据集 Environment.reset：接收 task 和 seed]
  E --> F[按需使用 self.session 和 self.artifacts 准备任务]
  F --> G[返回 Observation，Worker 校验]
```

公共流程只加载类、传参和校验；题目拼接、仓库准备等业务逻辑只写在各数据集包内。
当前 `TaskSpec.input` 的类型标注仍是 `UEnvModel`；具体数据集类型在各示例注释中标明，未引入泛型或新的上下文类。
`reset` 必须实现；`state_snapshot(self)` 和 `close(self)` 按需重写，不需要为可选方法填写空函数。

## 准备数据

所有原始格式都走 DatasetAdapter.read_rows → normalize → PreparedSample → TaskSpec。
直接传入行时从 normalize 开始；标准化样本校验后进入同一提交路径。
不提供要求调用方另外执行的 prepare_rows 方法。

需要上传原始补丁、测试脚本或标准答案时，Adapter 调用基类的 store_text。
Bridge 绑定实际上传能力；Adapter 不接收 Hub 密钥，也不解析另一份评分组件目录。
GSM8K 的 VeRL 原始行包含 system 消息时，Adapter 校验它与本次 RunSpec 中 system_prompt 一致；
不修改 RunSpec，不把它塞进用户消息。此格式无 ID 时使用源行内容摘要作为稳定样本 ID。
DSCodeBench 在 normalize 内转换原始 test_script、ground_truth_code；已经提供文件引用时直接校验。
同一材料同时使用原始字段和标准字段时拒绝，避免两个来源覆盖。

## 实现 Scorer.score

数据集作者只实现 `score(self, request: ScoreInput) -> ScoreResult`。
Worker 创建评分器时注入经过权限限制的能力，作者通常不重写构造函数。

```python
from uenv.sdk import Scorer, ScoreInput, ScoreResult


class MyDatasetScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        # 测试型数据集可以复用默认规则：测试成功为 1，失败为 0。
        return self.evaluate_tests(request)
```

| 内容 | 谁提供、谁使用 | 具体作用 |
|---|---|---|
| `request` | Worker 构造，作者读取 | 本次题目、提交回答、可选私有材料/环境状态和轨迹引用 |
| `self.config` | 用户运行配置，经 Worker 校验后注入 | 本包评分规则需要的配置 |
| `self.run_tests(request)` | SDK 基类提供，Worker 执行 | 请求隔离测试，返回经过校验的测试报告，供作者自定义计分 |
| `self.evaluate_tests(request)` | SDK 基类提供，作者按需调用 | 调用同一个 `run_tests`，将报告转换为默认 0/1 `ScoreResult` |
| `self.read_artifact(reference)` | SDK 基类提供，Worker 执行 | 读取本次评分获授权的文件，包括私有材料；不开放任意路径 |
| `self.read_trajectory(request)` | SDK 基类提供，Worker 执行 | 读取并校验本任务评分检查点中的事件，支持按模型生成给过程奖励 |

普通数学/分类评分直接比较 `request` 中的回答和标准答案，不必调用以上执行方法。
过程奖励仍通过同一次 `ScoreResult.generation_rewards` 返回，不新增评分调度路径。
`score` 不接收 context；超时、取消和协议校验由系统控制。文件和测试能力仅在本次
评分调用期间有效。评分器不获得 Environment 的可写工作区，也不自行启动 Backend。
隔离测试进程的 `evaluate(request, context)` 保留现有接口，其 context 提供测试工作区操作，
与数据集 Scorer 的接口和权限不同。

## 隔离评分

简单数学、分类评分直接写在 scorer.py，不必增加 evaluation.py。
需要运行测试时，在同一个 dataset.yaml 中增加可选入口：

~~~yaml
entrypoints:
  dataset_adapter: my_dataset.dataset_adapter:MyDatasetAdapter
  environment: my_dataset.environment:MyDatasetEnvironment
  scorer: my_dataset.scorer:MyDatasetScorer
  evaluation: my_dataset.evaluation:evaluate
~~~

调用链是：

~~~text
Worker → Scorer.score
       → self.evaluate_tests → self.run_tests → Worker 的 ScorerHost._run_tests
       → TestHost 评分测试进程
       → 已验证数据集 wheel 中的 evaluate(request, context)
       → 测试结果和报告 → Scorer → ScoreResult
~~~

entrypoints.evaluation 由包作者填写，发布时检查函数签名和归属；执行时从同一已验证 wheel 加载。
它不是单独的 UEnv 组件。Worker 不维护评分函数注册表，样本也不能选择评分实现。
EvaluationPlan 只包含 setup_argv、test_argv、cwd、timeout_ms 和可选 pre_test_argv。
实际执行时间受该评测预算和 episode 剩余预算共同约束。
Scorer 通过 SDK 申请执行，不能自行创建 Docker/Podman 或把候选代码放到评分控制进程运行。

SWE 各包的 Adapter 决定源格式和命令，Environment 准备仓库，evaluation.py 应用补丁、执行测试、解析日志。
DSCodeBench 的 evaluation.py 和 test_runner.py 负责可信的评分编排。参考程序生成一次测试输入；候选程序使用同一批输入，
两者通过 `context.run_program(argv=..., files=...)` 分别进入同一 Backend 下的独立进程和工作区。每次调用结束后清理子进程和临时文件。
program.py 在任务环境的 Python 中执行计算，value_codec.py 仅转换数据；对候选结果不使用 pickle，也不接受候选自报的通过率或奖励。
比较程序独立运行，最终由可信评价函数生成报告。这些辅助文件随同一 wheel 发布，不是新组件，也不需要额外登记。
当前单次调用沿用后端的 1 MiB 命令输出上限，输入文件合计最多 4 MiB；超限或遇到不支持的运行时对象时显式失败。
传输支持常用 Python 容器以及 NumPy、Pandas、Torch、SciPy 数据值，不传输函数、类实例或可执行反序列化对象。

新增数据集只需编写、校验并发布本包；沿用统一的包安装与调度流程，不修改 Server/Worker。

## 固定运行镜像

需要默认容器镜像的包在 `dataset.yaml` 声明 `runtime.image`，其值必须是 `repository@sha256:` 加 64 位小写十六进制摘要。发布工具校验并将原值写入版本化 manifest，Worker 从已验证包直接读取。无需容器镜像的包省略该项，不新增占位字段或虚构摘要。

SWE 等每条任务使用不同镜像的数据集，在发布样本的 `task.runtime.image` 中记录各自摘要；原始样本 Adapter 只做字段转换，不拼接 `:latest`。用户显式镜像覆盖同样必须固定。Server 不参与镜像选择、解析、下载或缓存管理。

## 工具返回值

所有 UEnv Python 工具必须标注 `-> Observation`，并显式返回该类型；无反馈时返回
`Observation(content=[])`。`content` 中每项必须符合系统 `ContentPart` 规范，文本用
`text_part()` 构造，结构化业务内容用 `structured_part()`，文件使用 artifact 内容块。
`@tool` 在加载时检查返回类型标注，调用后检查实际返回类型；Worker 的 `ToolHost` 再校验
统一 Observation 协议，包括直接构造的工具定义和原生工具回调。系统不再把字符串、数字、
字典或 None 自动包装成观察。框架原生结果由 Agent 接入层转换为 Observation，MCP 只负责传输。

```python
from uenv.sdk import Observation, text_part
from uenv.sdk.tools import tool

@tool(side_effect="read_only")
def add(left: int, right: int) -> Observation:
    """计算两个整数之和。"""
    return Observation(content=[text_part(str(left + right))])
```
