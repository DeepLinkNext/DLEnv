import json

from uenv.sdk import Environment, Observation, TaskSpec


class ScitabEnvironment(Environment):
    """Dataset-specific initial observation."""
    checkpoint_replay_safe = True


    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 由 Worker 传入，不需要数据集作者构造。
        # task.input 是 models.py:ScitabInput，保存 claim、columns、rows 等公开表格信息。
        # 本函数把公开模型转成 JSON 文本给 Agent，返回 Observation；不含私有标签。

        input_data = task.input
        prompt = "Classify as supports, refutes, or not enough info.\n" + json.dumps(
            input_data.model_dump(), ensure_ascii=False
        )
        return Observation(prompt)
