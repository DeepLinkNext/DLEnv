# 本文件只定义数据字段，不下载仓库、不运行模型，也不执行测试。
# Adapter 填写这些模型；SDK 根据类型标注生成 schema，校验准备和传输的数据。
# 类说明字符串及 Field 描述参与 schema 生成，因此中文解释写在独立注释中。

from typing import Annotated

from uenv.sdk import ArtifactRef, EvaluationPlan, Field, UEnvModel


# 公开任务输入：Environment 用它准备仓库，reset 再将其作为结构化 Observation 返回。
# 因而这里的字段可被 Agent 看到，不能混入标准补丁或隐藏测试。
class SweProInput(UEnvModel):
    """Model-visible SWE-bench Pro task."""

    # 要修复的问题描述，来自源样本的 problem_statement。
    instruction: Annotated[str, Field("Repository repair request", min_length=1)]
    # 仓库标识，例如 owner/project；当前 Environment 不依据此字段在线克隆仓库。
    repo: Annotated[str, Field("Repository identity", min_length=1)]
    # 精确提交编号：所有候选补丁都以同一个代码版本为起点，不能填写分支名。
    base_commit: Annotated[str, Field("Exact starting commit", min_length=1)]
    # 仓库在任务工作区中的位置；Environment 会检查它没有越出平台分配的工作区。
    workspace_path: Annotated[str, Field("Sandbox workspace path", min_length=1)]
    # Agent 开始前的准备命令；每个内层列表是一条命令的程序名及参数。
    # 私有测试重建仓库时也会执行它，和 evaluation_plan 中的评分准备命令用途不同。
    repo_source_path: Annotated[str, Field("Verified immutable image repository path", min_length=1)]
    setup_argv: Annotated[
        list[list[str]], Field("Source repository setup before Agent execution")
    ] = []
    # 可选的仓库归档等运行资源引用；当前 Environment 将非空列表中的 tar 文件解压到仓库。
    # 列表为空时改用镜像 /app 中预置的仓库。ArtifactRef 是文件引用，不是文件字节本身。
    runtime_assets: Annotated[
        list[ArtifactRef], Field("Versioned repository and dependency inputs")
    ]


# 私有评分输入：准备时与公开题目分开保存，由系统交给 Scorer 和私有测试执行环境。
# 不进入 Environment.reset 返回的 Observation；访问隔离依赖系统执行边界，而非类名。
class SweProPrivateData(UEnvModel):
    """Scorer-only SWE-bench Pro tests."""

    verifier_script: Annotated[ArtifactRef, Field("Original V2 verifier script")]
    verifier_config: Annotated[ArtifactRef, Field("Original V2 verifier configuration")]
    verifier_hashes: Annotated[dict[str, str], Field("Pinned original verifier file SHA256 values")]
    source_commit: Annotated[str, Field("Official V2 source commit")]
    dataset_revision: Annotated[str, Field("Official dataset revision")]
    # 隐藏测试补丁；scorer.py 在应用 Agent 的候选补丁之后再应用它。
    test_patch: Annotated[ArtifactRef, Field("Hidden test patch")]
    # 官方每题各有一份测试脚本与日志解析器；通过附件发布，仅评分进程读取。
    test_script: Annotated[ArtifactRef | None, Field("Official test runner script")] = (
        None
    )
    test_parser: Annotated[ArtifactRef | None, Field("Official test log parser")] = None
    # 可选标准修复补丁。当前 scorer.py 不应用它，也不拿它和 Agent 补丁逐字比较。
    reference_patch: Annotated[
        ArtifactRef | None, Field("Optional reference patch")
    ] = None
    # 数据集规定需要修复的测试编号；评分检查这些测试在候选补丁下是否通过。
    # 当前实现不额外运行一次未修复版本来验证“原先失败”，该属性由数据集提供。
    fail_to_pass: Annotated[
        list[str], Field("Tests that must change from failing to passing")
    ]
    # 数据集规定不能被改坏的测试编号；也必须在候选补丁下通过。
    pass_to_pass: Annotated[list[str], Field("Tests that must remain passing")]
    # 评分命令唯一来源：包含准备命令、测试前命令、测试命令、工作目录和超时。
    # 复用 SDK 的 EvaluationPlan，不在本包重复定义同一组系统字段。
    evaluation_plan: Annotated[
        EvaluationPlan, Field("Only test execution configuration")
    ]
