from typing import Annotated

from uenv.sdk import ArtifactRef, EvaluationPlan, Field, UEnvModel


class SweSmithInput(UEnvModel):
    """Model-visible SWE-smith task."""

    instruction: Annotated[str, Field("Repository repair request", min_length=1)]
    repo: Annotated[str, Field("Repository identity", min_length=1)]
    base_commit: Annotated[str, Field("Exact starting commit", min_length=1)]
    workspace_path: Annotated[str, Field("Sandbox workspace path", min_length=1)]
    setup_argv: Annotated[
        list[list[str]], Field("Source repository setup before Agent execution")
    ] = []
    runtime_assets: Annotated[
        list[ArtifactRef], Field("Versioned repository and dependency inputs")
    ]


class SweSmithPrivateData(UEnvModel):
    """Scorer-only SWE-smith tests."""

    # 官方 Smith 任务将隐藏测试保存在任务提交的父提交，不提供 test_patch。
    # 显式自带测试补丁的样本仍可提供此字段；不能用空补丁伪造缺失材料。
    test_patch: Annotated[ArtifactRef | None, Field("Explicit hidden test patch, if supplied")] = None
    reference_patch: Annotated[
        ArtifactRef | None, Field("Optional reference patch")
    ] = None
    fail_to_pass: Annotated[
        list[str], Field("Tests that must change from failing to passing")
    ]
    pass_to_pass: Annotated[list[str], Field("Tests that must remain passing")]
    evaluation_plan: Annotated[
        EvaluationPlan, Field("Only test execution configuration")
    ]
