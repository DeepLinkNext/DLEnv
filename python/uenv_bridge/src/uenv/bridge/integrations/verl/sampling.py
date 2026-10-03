"""Convert native VeRL sampling records; do not control rollout workers or weights."""
from copy import deepcopy
import hashlib
import json
import math
import re
from uuid import uuid4

from uenv.sdk.training_records import parameter_version_bounds


def tokenizer_identity(tokenizer):
    if not tokenizer.is_fast or not tokenizer.chat_template:
        raise ValueError("UEnv training requires a fast tokenizer with a chat template")
    content = json.dumps({"tokenizer": tokenizer.backend_tokenizer.to_str(),
                          "special_tokens": tokenizer.special_tokens_map,
                          "chat_template": tokenizer.chat_template}, sort_keys=True).encode()
    return {"id": "tokenizers/verl", "version": "1.0.0",
            "digest": "sha256:" + hashlib.sha256(content).hexdigest()}


def validate_run(run):
    if run["purpose"] != "training" or run["model"]["source"] != "real":
        raise ValueError("A real-model training RunSpec is required")
    if not run["training"]["require_token_trace"] or not run["scoring"]["enabled"]:
        raise ValueError("Training requires token traces and dataset scoring")
    if run["agent"]["implementation"]["id"] != "agents/plain" or run["limits"]["max_generations"] != 1:
        raise ValueError("Current VeRL integration requires PlainAgent and max_generations: 1")


def validate_chat_template_kwargs(settings):
    """Accept scalar model-template options while fixing native token format."""
    if not isinstance(settings, dict):
        raise ValueError("Chat template settings must be a mapping")
    if settings.keys() & {"tokenize", "add_generation_prompt", "return_dict", "return_tensors",
                          "chat_template", "conversation", "tools", "documents", "continue_final_message",
                          "return_assistant_tokens_mask", "padding", "truncation", "max_length", "tokenizer_kwargs"}:
        raise ValueError("Chat template settings cannot override the native token-record format")
    for key, value in settings.items():
        if (not isinstance(key, str) or not key or type(value) not in (str, bool, int, float, type(None))
                or (isinstance(value, str) and ("${" in value or "\x00" in value))
                or (type(value) is float and not math.isfinite(value))):
            raise ValueError("Invalid scalar chat template setting")
    return deepcopy(settings)


class VerlSampler:
    def __init__(self, manager, tokenizer, *, identity, model_id, prompt_length, response_length, sampling_params,
                 chat_template_kwargs=None, tool_parser_format="hermes"):
        self.manager, self.tokenizer = manager, tokenizer
        self.identity = deepcopy(identity)
        self.model_id = model_id
        self.prompt_length, self.response_length = prompt_length, response_length
        self.sampling_params = deepcopy(sampling_params)
        # VeRL owns these template settings. They affect the real tokenized
        # prompt, not vLLM's generation parameters or postprocessed answers.
        self.chat_template_kwargs = validate_chat_template_kwargs(dict(chat_template_kwargs or {}))
        self.tool_parser_format = tool_parser_format
        self.request_id = uuid4().hex
        if self.sampling_params.get("logprobs") is not True:
            raise ValueError("VeRL calculate_log_probs must be enabled")

    async def generate(self, request):
        if request["model"] != self.model_id:
            raise ValueError("UEnv model_id must equal actor_rollout_ref.model.path")
        if any(not isinstance(m.get("content"), str) for m in request["messages"]):
            raise ValueError("Current VeRL integration supports text messages")
        for key in ("temperature", "top_p"):
            if request[key] != self.sampling_params[key]:
                raise ValueError("UEnv generation settings differ from VeRL sampling parameters")
        # Transformers 5 returns BatchEncoding by default; iteration would yield
        # field names rather than the actual token sequence required by VeRL.
        template_options = deepcopy(self.chat_template_kwargs)
        parser, tools = None, request.get("tools")
        if tools:
            if self.tool_parser_format != "qwen3_coder":
                raise ValueError("Unsupported VeRL tool parser format: " + str(self.tool_parser_format))
            # Reuse the framework's protocol parser. Worker still binds calls to
            # selected tools and validates arguments; this sampler never executes them.
            from verl.experimental.agent_loop.tool_parser import ToolParser
            from verl.tools.schemas import OpenAIFunctionToolSchema
            try:
                parser = ToolParser.get_tool_parser(self.tool_parser_format, self.tokenizer)
            except (ValueError, KeyError) as error:
                raise ValueError("Unsupported VeRL tool parser format: " + str(self.tool_parser_format)) from error
            typed_tools = [OpenAIFunctionToolSchema.model_validate(tool) for tool in tools]
            template_options["tools"] = deepcopy(tools)
        prompt = self.tokenizer.apply_chat_template(
            request["messages"], tokenize=True, add_generation_prompt=True, return_dict=False,
            **template_options)
        if not isinstance(prompt, list) or any(type(token) is not int or token < 0 for token in prompt):
            raise ValueError("Tokenizer must return a list of nonnegative integer token IDs")
        if not prompt or len(prompt) > self.prompt_length or request["max_tokens"] > self.response_length:
            raise ValueError("UEnv token budget exceeds VeRL prompt/response lengths")
        params = deepcopy(self.sampling_params)
        params.update(max_tokens=request["max_tokens"], seed=request["seed"], stop=request.get("stop", []))
        # The supplied manager may implement native partial-rollout resume and
        # mutate its remaining token budget. Never share this request dictionary.
        output = await self.manager.generate(request_id=self.request_id, prompt_ids=prompt, sampling_params=params)
        extra = output.extra_fields
        if "min_global_steps" in extra or "max_global_steps" in extra:
            versions = {"parameter_version_range": {"min": extra.get("min_global_steps"), "max": extra.get("max_global_steps")}}
        else:
            versions = {"parameter_version": extra.get("global_steps")}
        parameter_version_bounds(versions)
        tokens, logs = output.token_ids, output.log_probs
        reason = output.stop_reason
        if (reason not in {"completed", "stop", "length"} or not tokens or logs is None
                or any(type(token) is not int or token < 0 for token in tokens)
                or len(logs) != len(tokens) or not all(math.isfinite(x) for x in logs)):
            raise ValueError("VeRL returned an incomplete generation or invalid log probabilities")
        message = {"role": "assistant", "content": self.tokenizer.decode(tokens, skip_special_tokens=True)}
        finish_reason = reason
        if parser is not None:
            # Keep protocol markers for parsing and for incomplete responses.
            # A length-limited generation is never converted into executable calls.
            decoded = self.tokenizer.decode(tokens, skip_special_tokens=False)
            message["content"] = decoded
            closed = True
            depth = 0
            for boundary in re.finditer(r"</?tool_call>", decoded):
                opening = boundary.group() == "<tool_call>"
                if (opening and depth != 0) or (not opening and depth != 1):
                    closed = False
                    break
                depth = 1 if opening else 0
            closed = closed and depth == 0
            if reason in {"stop", "completed"} and closed:
                content, calls = await parser.extract_tool_calls(list(tokens), typed_tools)
                if calls:
                    message["content"] = content
                    message["tool_calls"] = [
                        {"id": call.tool_call_id or uuid4().hex, "type": "function",
                         "function": {"name": call.name, "arguments": call.arguments}}
                        for call in calls
                    ]
                    finish_reason = "tool_calls"
        return {
            "model": request["model"],
            "choices": [{"finish_reason": finish_reason, "message": message}],
            "usage": {"prompt_tokens": len(prompt), "completion_tokens": len(tokens), "total_tokens": len(prompt)+len(tokens)},
            **versions, "tokenizer": self.identity, "input_token_ids": list(prompt),
            "output_token_ids": list(tokens), "output_logprobs": list(logs), "loss_mask": [1]*len(tokens),
        }
