from uenv.sdk import Environment, Observation, TaskSpec, structured_part, text_part


class DscodebenchEnvironment(Environment):
    """Code submission task; tests execute only in the private scoring role."""

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 由 Worker 传入，不需要数据集作者构造。
        # task.input 是 models.py:DscodebenchInput，包含 instruction、library、entry_point。
        # 作者这里只提供编程要求和公开题目；测试文件及参考代码不在 task 中。

        input_data = task.input
        return Observation(
            content=[
                text_part("Generate a Python solution."),
                structured_part(input_data),
            ]
        )
