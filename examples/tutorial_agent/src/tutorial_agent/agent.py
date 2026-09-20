from copy import deepcopy
from uenv.sdk import AgentRunner


class TutorialAgent(AgentRunner):
    async def run(self, context) -> list[dict]:
        if context.tools:
            raise ValueError("本示例智能体只支持无工具运行")
        messages = []
        prompt = self.config["system_prompt"]
        if prompt:
            messages.append({
                "role": "system",
                "content": [{"kind": "text", "text": prompt}],
            })
        messages.append({
            "role": "user",
            "content": deepcopy(context.observation.content),
        })
        generation = await context.generate(messages)
        if generation["finish_reason"] not in {"stop", "length"}:
            raise ValueError("单轮智能体没有得到可提交的最终回答")
        return deepcopy(generation["response"])
