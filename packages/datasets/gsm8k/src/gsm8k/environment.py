# 执行阶段的环境入口：Worker 的 EnvironmentHost 调用 reset 初始化本次任务。
# GSM8K 在这里所需的初始化就是提供题目；模型调用和多轮循环由所选 Agent 负责。
# 评分由 Gsm8kScorer 负责，任务进程及执行环境的创建和回收由 Backend 负责。

from uenv.sdk import Environment, Observation, TaskSpec, text_part


class Gsm8kEnvironment(Environment):
    """Dataset-specific initial observation."""

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 均由 Worker 传入，数据集作者只需实现函数体。
        # 本数据集的 task.input 是 models.py:Gsm8kInput；instruction 是公开题目。

        # task.input 是准备阶段生成的 Gsm8kInput，只包含公开题目，不包含标准答案。
        input_data = task.input
        # text_part 把题目包装为统一的文本内容块；Observation 是 Agent 接收的初始反馈。
        # 此处不额外拼接系统提示词；系统提示词使用运行配置中的 Agent 参数。
        return Observation([text_part(input_data.instruction)])
