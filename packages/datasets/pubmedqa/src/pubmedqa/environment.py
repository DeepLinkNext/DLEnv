from uenv.sdk import Environment, Observation, TaskSpec


class PubmedqaEnvironment(Environment):
    """Dataset-specific initial observation."""
    checkpoint_replay_safe = True


    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 由 Worker 传入，不需要数据集作者构造。
        # task.input 是 models.py:PubmedqaInput；contexts 是摘要段落，instruction 是问题。
        # 作者负责把公开信息组织成初始观察；标准答案不在 task 中，不在此处评分。

        input_data = task.input
        prompt = (
            "Read the abstract and answer yes, no, or maybe.\n"
            + "\n".join(input_data.contexts)
            + "\n"
            + input_data.instruction
        )
        return Observation(prompt)
