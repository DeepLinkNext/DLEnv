from copy import deepcopy
from uenv.sdk import AgentRunner, AgentRuntimeError


class ToolLoopAgent(AgentRunner):
    """保留完整历史，复用 Worker 的生成、工具及预算管理。"""

    async def run(self, context) -> list[dict]:
        messages = []
        if self.config["system_prompt"]:
            messages.append({
                "role": "system",
                "content": [{"kind": "text", "text": self.config["system_prompt"]}],
            })
        messages.append({
            "role": "user", "content": deepcopy(context.observation.content)
        })
        last_response = []
        while not (
            context.observation.terminated or context.observation.episode_truncated
        ):
            try:
                generation = await context.generate(deepcopy(messages))
                last_response = deepcopy(generation["response"])
                reason = generation["finish_reason"]
                if reason in {"stop", "length"}:
                    return last_response
                calls = generation.get("tool_calls", [])
                if reason != "tool_calls" or not calls:
                    raise ValueError("生成既不是最终回答，也不含有效工具调用")
                assistant = {
                    "role": "assistant",
                    "content": deepcopy(last_response),
                    "tool_calls": deepcopy(calls),
                }
                if "reasoning_content" in generation:
                    assistant["reasoning_content"] = generation["reasoning_content"]
                messages.append(assistant)
                for call in calls:
                    observation = await context.call_tool(deepcopy(call))
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call["tool_call_id"],
                        "content": deepcopy(observation.content),
                    })
                    if (
                        context.observation.terminated
                        or context.observation.episode_truncated
                    ):
                        return last_response
            except AgentRuntimeError as error:
                if error.code in {
                    "GENERATION_LIMIT", "OUTPUT_TOKEN_LIMIT", "TOOL_CALL_LIMIT",
                    "FINALIZE_RESERVE_REACHED",
                }:
                    return last_response
                raise
        return last_response
