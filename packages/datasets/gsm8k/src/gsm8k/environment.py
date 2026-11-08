# 执行阶段的环境入口：Worker 的 EnvironmentHost 调用 reset 初始化本次任务。
# GSM8K 在这里提供题目及最终答案格式；模型调用和多轮循环由所选 Agent 负责。
# 评分由 Gsm8kScorer 负责，任务进程及执行环境的创建和回收由 Backend 负责。

from uenv.sdk import Environment, Observation, TaskSpec


class Gsm8kEnvironment(Environment):
    """Dataset-specific initial observation."""
    checkpoint_replay_safe = True


    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 均由 Worker 传入，数据集作者只需实现函数体。
        # 本数据集的 task.input 是 models.py:Gsm8kInput；instruction 是公开题目。

        # task.input 是准备阶段生成的 Gsm8kInput，只包含公开题目，不包含标准答案。
        input_data = task.input
        # 数据集的答案格式与题目一同交给 Agent，训练、评测和采集共用此入口。
        # 不修改公开输入或私有答案；通用 Agent 的 system_prompt 无需重复格式要求。
        return Observation(
            input_data.instruction
            + "\n\nPlease solve this problem step by step. Finish with your calculated answer on a separate final line in this format: #### numeric_answer.\nReplace numeric_answer with the number you calculated for this problem. For example, if the calculated answer were 25, the final line would be: #### 25. That number is only a format example; calculate this problem's own answer.\nUse ####, not \\boxed{}. The final line must contain only ####, one space, and the numeric answer. Do not add units, code, or explanation after it."
        )
