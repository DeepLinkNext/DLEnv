from uenv.sdk import Environment, Observation, TaskSpec, text_part


class OlymmathEnvironment(Environment):
    """Dataset-specific initial observation."""

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 由 Worker 传入，不需要数据集作者构造。
        # task.input 是 models.py:OlymmathInput；这里读取 instruction 作为题目正文。

        input_data = task.input
        return Observation(
            [text_part("Put the final answer in \\boxed{}.\n" + input_data.instruction)]
        )
