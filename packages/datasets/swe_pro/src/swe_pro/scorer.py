# Worker 的 ScorerHost 调用本类的 score；这里负责进入系统统一的测试评分流程。
# 调用关系：score → SDK.evaluate_tests → context.run_tests → Worker/Runtime
#          → 私有测试进程 TestHost.run → 本包 evaluation.evaluate。
# context.run_tests 由 Worker 注入；数据集作者实现的是 evaluation.py 中的测试逻辑。
# Backend 负责创建执行环境和管理进程，本类不自行启动 Docker 或再创建一条评分路径。

from uenv.sdk import ScoreInput, Scorer, ScoreResult, ScoringContext, evaluate_tests


class SweProScorer(Scorer):
    """Dataset-specific scoring using the Worker-bound test execution function."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        # request 包含 Agent 提交的 final_answer 和私有测试材料。
        # SDK 校验测试计划、限制剩余时间、请求执行测试，并验证返回报告。
        # 测试执行成功后，将 success 转为 0/1 奖励，报告引用作为评分证据。
        # 执行错误会向上报告，不应作为“模型回答错误、奖励为 0”静默处理。
        return evaluate_tests(request, context)
