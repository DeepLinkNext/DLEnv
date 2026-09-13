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
| scorer.py | score(request, context) | Worker 的评分进程 | 对单条 episode 返回 ScoreResult，可读取已记录生成进行过程评分 |
| evaluation.py | evaluate(request, context) | SDK 隔离评分进程 | 在任务后端内执行测试，返回测试结果和报告，供 Scorer 生成分数 |
| tools.py | SDK @tool 函数 | 系统统一工具调用路径 | 实现数据集专有操作，不增加作者自定义 step 路径 |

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
       → SDK evaluate_harness → Worker 通用隔离执行
       → 已验证数据集 wheel 中的 evaluate(request, context)
       → 测试结果和报告 → Scorer → ScoreResult
~~~

entrypoints.evaluation 由包作者填写，发布时检查函数签名和归属；执行时从同一已验证 wheel 加载。
它不是单独的 UEnv 组件。Worker 不维护评分函数注册表，样本也不能选择评分实现。
EvaluationPlan 只包含 setup_argv、test_argv、cwd、timeout_ms 和可选 pre_test_argv。
实际执行时间受该评测预算和 episode 剩余预算共同约束。
Scorer 通过 SDK 申请执行，不能自行创建 Docker/Podman 或把候选代码放到评分控制进程运行。

SWE 各包的 Adapter 决定源格式和命令，Environment 准备仓库，evaluation.py 应用补丁、执行测试、解析日志。
DSCodeBench 的 test_runner.py 是包内辅助脚本；系统加载 wheel 后将脚本放到评分工作区，
由任务环境的 Python 执行，从而使用任务依赖。它不是新组件，也不需要额外部署登记。

新增数据集只需编写、校验并发布本包；沿用统一的包安装与调度流程，不修改 Server/Worker。
