# 数据集包模板

每个数据集拥有一个独立包。四个 SWE 数据集分别是 swe_verified、swe_lite、swe_smith、swe_pro。
数据集专用代码全部位于对应包内，不设置共享数据集包；系统提供进程、文件、超时和隔离执行能力。

~~~text
my_dataset/
  package.yaml
  pyproject.toml
  src/my_dataset/
    __init__.py
    models.py
    dataset_adapter.py
    environment.py
    scorer.py
    tools.py            # 需要数据集专有操作时才添加
~~~

models.py 定义本数据集的业务字段，系统从类型标注生成 schema。已有系统字段直接引用 SDK 类型。
Adapter、Environment、Scorer 分别直接继承 SDK 同名基类。测试和示例不属于运行接口，可在包的 tests、examples 中维护。

| 文件 | 作者填写什么 | 谁调用 | 具体作用 |
|---|---|---|---|
| package.yaml | 包 ID、版本、类入口；按需声明 evaluation 函数 | 发布工具和包加载器 | 生成并验证 manifest，固定所选实现；用户运行时只选择数据集包 |
| dataset_adapter.py | normalize(row)；原文件不是 JSONL 时覆盖 read_rows(path) | Bridge 的统一准备流程 | 返回 PreparedSample，分开公开输入和私有评分材料 |
| environment.py | reset；按需 close | Worker 的环境进程 | 准备任务工作区并返回公开 Observation |
| scorer.py | score(request) | Worker 的评分进程 | 对单条 episode 返回 ScoreResult，可读取已记录生成进行过程评分 |
| tools.py | SDK @tool 函数 | 系统统一工具调用路径 | 实现数据集专有操作，不增加作者自定义 step 路径 |

## 实现 Environment.reset

使用已有数据集的用户不需要实现或调用 `reset()`。新增数据集的作者实现函数体，
Worker 在 Agent 开始前自动调用，并传入 `task` 和 `seed`。

```python
from uenv.sdk import Environment, Observation, TaskSpec


class MyDatasetEnvironment(Environment):
    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 均由系统传入；self.workspace 和 self.artifacts 已在创建环境时提供。
        # 示例假定本包 models.py 的公开输入模型定义了 instruction 字段。
        # 在这里完成本数据集需要的初始化；纯问答任务无需额外准备。
        return Observation(content=task.input.instruction)
```

作者只需完成“初始化本次任务”和“返回 Agent 的初始观察”两件事。纯问答可直接返回题目；
SWE 需要先准备仓库。Backend 创建、Worker 调度及底层资源回收由系统负责。

参数的完整说明集中在 SDK，不在每个数据集复制一份字段表：

- [`TaskSpec`、`Environment`](../../python/uenv_sdk/src/uenv/sdk/__init__.py)：字段来源、类型、用途，以及哪些方法必须实现、哪些可选。
- [`Workspace`](../../python/uenv_sdk/src/uenv/sdk/session.py)：`self.workspace` 可调用的命令执行和工作区文件读写接口。
- 本包 `models.py`：`task.input` 的具体业务字段。它已经还原为该模型对象，不需要处理传输层的 `schema_ref/data`。

创建环境的调用只有一处：Worker 执行 `environment_class(session=session, artifacts=artifacts)`。
作者通常沿用基类构造函数，不实现容器创建、文件服务或超时管理。

| 内容 | 唯一入口 | 用途 |
|---|---|---|
| 工作区执行能力 | 创建时注入的 `self.workspace` | 执行命令、读写工作区 |
| 系统文件访问 | 创建时注入的 `self.artifacts` | 按引用读取公开材料、保存文件 |
| 本次任务 | `reset` 的 `task` | 读取 `task.input` 中的题目 |
| 本次随机种子 | `reset` 的关键字参数 `seed` | 作者按需初始化随机数发生器 |

`self.workspace.run(argv)` 自动沿用当前生命周期调用的剩余预算；可指定更短的
`timeout_ms`，但不能延长系统限制。Worker 每次调用重新绑定预算，结束后移除，
不会在环境对象上保存过期截止时间。输入/输出 schema 校验仍在 Worker；取消及失控进程回收
仍由 Runtime/Backend 负责。工具函数和 Agent 使用各自原有接口，不重新定义环境初始化路径。

```mermaid
flowchart TD
  A[Worker EnvironmentHost.prepare] --> B[从数据集包加载 Environment 类]
  B --> C[创建实例：注入 session、artifacts]
  C --> D[EnvironmentHost.reset：校验任务、绑定本次超时预算]
  D --> E[数据集 Environment.reset：接收 task 和 seed]
  E --> F[按需使用 self.workspace 和 self.artifacts 准备任务]
  F --> G[返回 Observation，Worker 校验]
```

公共流程只加载类、传参和校验；题目拼接、仓库准备等业务逻辑只写在各数据集包内。
当前 `TaskSpec.input` 的类型标注仍是 `UEnvModel`；具体数据集类型在各示例注释中标明，未引入泛型或新的上下文类。
`reset` 必须实现；`close(self)` 按需重写，不需要为可选方法填写空函数。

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

作者实现 `score(self, request: ScoreInput) -> ScoreResult`，根据任务、回答、私有材料和可选轨迹计算分数。系统维护评分状态与错误字段；发生执行异常时抛出，正常零分仍返回有效 `ScoreResult`。


`self.read_artifact(ref)` 读取本次评分获授权的文件；`self.read_trajectory(request)` 读取评分前记录的事件。过程奖励通过同一个 `ScoreResult.generation_rewards` 返回。

工作区统一提供 `read_file`、`write_file`、`run` 和 `export_file`。Environment 和 Scorer 均使用 `self.workspace`，由系统提供各自独立的工作区；评分工作区按需创建并在评分结束时回收。SWE 从原始材料准备仓库后应用最终补丁；DSCodeBench 分别执行参考程序与候选程序。

## 隔离评分

调用链为：

```text
Scorer.score → SDK RemoteWorkspace → Worker ScorerHost
            → Runtime 预算与文件权限校验 → RoleBackend
            → LinuxBackend 创建 Process/Docker/Podman 评分环境
            → RemoteWorkspaceHost / SandboxWorkspace 执行命令
```

评分判断留在数据集 Scorer；Runtime 不读取数据集专有的测试计划，也不根据数据集名称分支。评分环境只收到作者显式写入的文件和可选工作区副本。私有材料不自动传给候选程序，候选程序不能直接决定最终奖励。

SWE 的 Dataset Adapter 提供命令与材料，Environment 准备仓库，Scorer 应用补丁、执行测试并解析日志。DSCodeBench 的 Scorer 与 `test_runner.py` 组织参考程序、候选程序、结果比较三个独立 sandbox；`program.py` 与 `value_codec.py` 随同一 wheel 提供计算与安全数据编码。

这些数据集仍使用 `EvaluationPlan` 描述自己的测试命令和预算，由各自 Scorer 消费。其他数据集无需声明此结构即可使用 sandbox。实际执行受任务剩余预算与资源约束限制。

文件读写按 256 KiB 分块传输，单文件最多 64 MiB；命令输出沿用 Workspace 的上限。目录与文件访问拒绝越界、符号链接、硬链接和特殊文件。候选数据不使用 pickle 反序列化。

新增数据集只需编写、校验并发布本包，沿用统一安装与执行流程，无需修改 Server 或 Worker。完整代码示例见[接入新的数据集](../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#section-4-1-6)。

## 固定运行镜像

需要默认容器镜像的包在 `package.yaml` 声明 `runtime.image`，其值必须是 `repository@sha256:` 加 64 位小写十六进制摘要。发布工具校验并将原值写入版本化 manifest，Worker 从已验证包直接读取。无需容器镜像的包省略该项，不新增占位字段或虚构摘要。

SWE 等每条任务使用不同镜像的数据集，在发布样本的 `task.runtime.image` 中记录各自摘要；原始样本 Adapter 只做字段转换，不拼接 `:latest`。用户显式镜像覆盖同样必须固定。Server 不参与镜像选择、解析、下载或缓存管理。

## 工具返回值

所有 UEnv Python 工具必须标注 `-> Observation`，并显式返回该类型；无反馈时返回
`Observation(content=[])`。`content` 的文本直接传入字符串，结构化业务内容直接传入已声明的 `UEnvModel`，文件直接传入 `ArtifactRef`；多项内容按顺序放入列表。SDK 统一转换为内部内容项。
`@tool` 在加载时检查返回类型标注，调用后检查实际返回类型；Worker 的 `ToolHost` 再校验
统一 Observation 协议，包括直接构造的工具定义和原生工具回调。系统不再把字符串、数字、
字典或 None 自动包装成观察。框架原生结果由 Agent 接入层转换为 Observation，MCP 只负责传输。

```python
from uenv.sdk import Observation
from uenv.sdk.tools import tool

@tool(side_effect="read_only")
def add(left: int, right: int) -> Observation:
    """计算两个整数之和。"""
    return Observation(content=str(left + right))
```

## 数据源准备

各包的 `src/<包名>/sources/` 保存固定来源清单、数据声明及必要官方划分，并作为 wheel 资源交付。
安装对应包后，使用 `python -m uenv.sdk.source_files --package <Python包名> --output <原始数据目录>` 下载并校验来源。
SWE-Pro V2 额外指定 `--version v2`，随后执行 `python -m swe_pro.prepare_source --raw <目录> --version v2`；此步骤只校验材料和生成固定声明，不传输镜像。
SWE Verified/Lite 的准备入口是各包的 `prepare_source` 模块；PubMedQA 同模块负责官方划分。
准备后的目录统一使用 `uenv data prepare/publish --package <精确代码引用>`，不要重新实现归一化、发布身份或镜像导入。
