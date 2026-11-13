"""Built-in generic agents; budgets and tool routing belong to Worker."""

from copy import deepcopy

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import AgentRunner, AgentRuntimeError, model_json_schema
from .models import PlainAgentConfig


class PlainAgent(AgentRunner):
    checkpoint_replay_safe = True

    def __init__(self, config):
        schema = model_json_schema(PlainAgentConfig)
        # Submission fills defaults. Direct construction must also receive a complete config.
        schema["required"] = list(schema["properties"])
        try:
            Draft202012Validator(schema).validate(config)
        except ValidationError as error:
            raise ValueError("UNSUPPORTED_PLAIN_AGENT_CONFIGURATION") from error
        super().__init__(config)

    def prepare(self, context, bindings, native_factories, python_definitions, workspace, model_id):
        final_tool = self.config["final_answer_tool"]
        if final_tool and final_tool not in {binding["name"] for binding in bindings}:
            raise ValueError("FINAL_ANSWER_TOOL_NOT_SELECTED")
        return {}

    async def run(self, context):
        base_messages = []
        if self.config["system_prompt"]:
            base_messages.append(
                {
                    "role": "system",
                    "content": [{"kind": "text", "text": self.config["system_prompt"]}],
                }
            )
        base_messages.append(
            {"role": "user", "content": deepcopy(context.observation.content)}
        )
        messages = deepcopy(base_messages)
        last_response = []
        # The Worker owns all counters. No second max_rounds/max_generations here.
        while True:
            observation = context.observation
            if observation.terminated or observation.episode_truncated:
                return last_response
            try:
                generation = await context.generate(deepcopy(messages))
                last_response = deepcopy(generation["response"])
                reason = generation["finish_reason"]
                if reason in {"stop", "length", "completed"}:
                    return last_response
                if reason != "tool_calls" or not generation.get("tool_calls"):
                    raise ValueError("PLAIN_AGENT_REQUIRES_FINAL_ANSWER_OR_TOOL_CALLS")
                # ToolCall is normalized and checked by Worker before reaching Agent.
                calls = deepcopy(generation["tool_calls"])
                final_tool = self.config["final_answer_tool"]
                # Finishing must not silently discard later model-requested actions.
                if final_tool and any(call["name"] == final_tool for call in calls[:-1]):
                    raise ValueError("FINAL_ANSWER_TOOL_MUST_BE_LAST")
                exchange = [
                    {"role": "assistant", "content": last_response, "tool_calls": calls}
                ]
                if "reasoning_content" in generation:
                    exchange[0]["reasoning_content"] = generation["reasoning_content"]
                for call in calls:
                    observation = await context.call_tool(deepcopy(call))
                    if final_tool and call["name"] == final_tool:
                        # The actual admitted tool result is the answer, not a
                        # synthetic model generation. Token/logprob records stay intact.
                        return deepcopy(observation.content)
                    exchange.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["tool_call_id"],
                            "content": deepcopy(observation.content),
                        }
                    )
                    observation = context.observation
                    if observation.terminated or observation.episode_truncated:
                        return last_response
                if self.config["history_policy"] == "last_generation":
                    messages = deepcopy(base_messages)
                messages.extend(exchange)
            except AgentRuntimeError as error:
                if error.error["code"] in {
                    "GENERATION_LIMIT",
                    "OUTPUT_TOKEN_LIMIT",
                    "TOOL_CALL_LIMIT",
                    "FINALIZE_RESERVE_REACHED",
                }:
                    return last_response
                # Cancellation, model/IPC failures and authorization errors stay failures.
                raise
