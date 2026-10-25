"""Convert native VeRL sampling records; do not control rollout workers or weights."""
from copy import deepcopy
import hashlib
import json
import logging
import math
import re
from uuid import uuid4

from uenv.sdk.training_records import parameter_version_bounds
from uenv.bridge.model_gateway import ContinuationBudgetExhausted


def tokenizer_identity(tokenizer):
    if not tokenizer.is_fast or not tokenizer.chat_template:
        raise ValueError("UEnv training requires a fast tokenizer with a chat template")
    content = json.dumps({"tokenizer": tokenizer.backend_tokenizer.to_str(),
                          "special_tokens": tokenizer.special_tokens_map,
                          "chat_template": tokenizer.chat_template}, sort_keys=True).encode()
    return {"id": "tokenizers/verl", "version": "1.0.0",
            "digest": "sha256:" + hashlib.sha256(content).hexdigest()}


def training_agent_id(run):
    """Recognize the supported agent within its published workspace namespace.

    The original versioned component reference is retained for Hub authorization
    and Worker loading; this only selects the existing training protocol.
    """
    identifier = run["agent"]["implementation"]["id"]
    parts = identifier.split("/")
    if len(parts) == 4 and parts[0] == "workspaces" and parts[1]:
        return "/".join(parts[2:])
    return identifier


def validate_run(run):
    if run["purpose"] != "training" or run["model"]["source"] != "real":
        raise ValueError("A real-model training RunSpec is required")
    if not run["training"]["require_token_trace"] or not run["scoring"]["enabled"]:
        raise ValueError("Training requires token traces and dataset scoring")
    agent = training_agent_id(run)
    if agent not in {"agents/plain", "agents/openhands"}:
        raise ValueError("VeRL supports PlainAgent or OpenHands")
    if agent == "agents/plain" and run["limits"]["max_generations"] != 1:
        raise ValueError("PlainAgent requires max_generations: 1")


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


def _tool_parser_schema(tool):
    """Project nullable parameter types for VeRL's XML value coercion only.

    The native parser accepts flat property types, unlike the full JSON Schema
    used by OpenHands. It already handles null explicitly. Keep the original
    schema in the model prompt and in Worker validation; do not erase any of
    those constraints or guess a type for ambiguous unions.
    """
    projected = deepcopy(tool)
    properties = projected.get("function", {}).get("parameters", {}).get("properties", {})
    for schema in properties.values():
        branches = schema.get("anyOf", [])
        if "type" not in schema and len(branches) == 2:
            types = [branch.get("type") for branch in branches]
            if "null" in types:
                concrete = [kind for kind in types if kind != "null"]
                if len(concrete) == 1 and concrete[0] in (
                    "string", "integer", "number", "boolean", "array", "object"
                ):
                    schema["type"] = concrete[0]
    return projected


class VerlSampler:
    def __init__(self, manager, tokenizer, *, identity, model_id, prompt_length, response_length, sampling_params,
                 chat_template_kwargs=None, tool_parser_format="hermes", continuous_token_builder=None):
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
        self.continuous_token_builder = continuous_token_builder
        self._history = None
        self._assistant = None
        self._runtime_tokens = None
        self._initial_prompt_length = None
        if self.sampling_params.get("logprobs") is not True:
            raise ValueError("VeRL calculate_log_probs must be enabled")

    async def generate(self, request):
        if request["model"] != self.model_id:
            raise ValueError("UEnv model_id must equal actor_rollout_ref.model.path")
        if any(not isinstance(m.get("content"), str) and not (m.get("role") == "assistant" and m.get("content") is None) for m in request["messages"]):
            raise ValueError("Current VeRL integration supports text messages")
        for key in ("temperature", "top_p"):
            if request[key] != self.sampling_params[key]:
                raise ValueError("UEnv generation settings differ from VeRL sampling parameters")
        # Transformers 5 returns BatchEncoding by default; iteration would yield
        # field names rather than the actual token sequence required by VeRL.
        template_options = deepcopy(self.chat_template_kwargs)
        parser, tools = None, request.get("tools")
        if tools:
            if self.tool_parser_format not in {"qwen3_coder", "hermes"}:
                raise ValueError("Unsupported VeRL tool parser format: " + str(self.tool_parser_format))
            # Reuse the framework's protocol parser. Worker still binds calls to
            # selected tools and validates arguments; this sampler never executes them.
            from verl.experimental.agent_loop.tool_parser import ToolParser
            from verl.tools.schemas import OpenAIFunctionToolSchema
            try:
                parser = ToolParser.get_tool_parser(self.tool_parser_format, self.tokenizer)
            except (ValueError, KeyError) as error:
                raise ValueError("Unsupported VeRL tool parser format: " + str(self.tool_parser_format)) from error
            typed_tools = [OpenAIFunctionToolSchema.model_validate(_tool_parser_schema(tool)) for tool in tools]
            template_options["tools"] = deepcopy(tools)
        messages = self._canonical_messages(request["messages"])
        if self.continuous_token_builder is None:
            prompt = self.tokenizer.apply_chat_template(
                request["messages"], tokenize=True, add_generation_prompt=True, return_dict=False,
                **template_options)
        elif self._history is None:
            prompt = self.continuous_token_builder.build_initial_tokens(messages, tools=tools)
        else:
            prefix = self._history + [self._assistant]
            if messages[:len(prefix)] != prefix or len(messages) <= len(prefix):
                raise ValueError("VERL_NON_APPEND_ONLY_MESSAGE_HISTORY")
            if request.get("tools") != self._tools:
                raise ValueError("VERL_TOOL_TABLE_CHANGED")
            merged = self.continuous_token_builder.merge_non_assistant_tokens(
                prefix, messages, self._runtime_tokens, tools=tools)
            prompt = merged.token_ids
            if prompt[:len(self._runtime_tokens)] != self._runtime_tokens:
                raise ValueError("VERL_NONCONTIGUOUS_TOKEN_HISTORY")
        if not isinstance(prompt, list) or any(type(token) is not int or token < 0 for token in prompt):
            raise ValueError("Tokenizer must return a list of nonnegative integer token IDs")
        initial = self._initial_prompt_length if self._initial_prompt_length is not None else len(prompt)
        remaining = self.response_length - (len(prompt) - initial)
        if (not prompt or initial > self.prompt_length
                or request["max_tokens"] > self.response_length):
            raise ValueError("UEnv token budget exceeds VeRL prompt/response lengths")
        if remaining <= 0:
            if self.continuous_token_builder is not None and self._history is not None:
                # No manager call, generation, token record or history mutation occurred.
                raise ContinuationBudgetExhausted()
            raise ValueError("UEnv token budget exceeds VeRL prompt/response lengths")
        params = deepcopy(self.sampling_params)
        params.update(max_tokens=min(request["max_tokens"], remaining), seed=request["seed"], stop=request.get("stop", []))
        # The supplied manager may implement native partial-rollout resume and
        # mutate its remaining token budget. Never share this request dictionary.
        max_tokens = params["max_tokens"]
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
                or len(tokens) > max_tokens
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
                    # Keep unknown calls intact for Worker admission. Only hash
                    # names here: model-supplied identifiers may contain private
                    # content, and full responses/arguments are not diagnostics.
                    selected = {tool["function"]["name"] for tool in tools}
                    unknown = {call.name for call in calls if call.name not in selected}
                    if unknown:
                        logging.getLogger(__name__).warning(
                            "VERL_UNSELECTED_TOOL_CALL name_sha256=%s selected_count=%s call_count=%s",
                            ",".join(sorted(hashlib.sha256(name.encode()).hexdigest() for name in unknown)),
                            len(selected), len(calls),
                        )
                    message["content"] = content
                    message["tool_calls"] = [
                        {"id": call.tool_call_id or uuid4().hex, "type": "function",
                         "function": {"name": call.name, "arguments": call.arguments}}
                        for call in calls
                    ]
                    finish_reason = "tool_calls"
        if self.continuous_token_builder is not None:
            self._history = deepcopy(messages)
            self._assistant = self._canonical_messages([message])[0]
            self._runtime_tokens = list(prompt) + list(tokens)
            self._initial_prompt_length = initial
            self._tools = deepcopy(tools)
        return {
            "model": request["model"],
            "choices": [{"finish_reason": finish_reason, "message": message}],
            "usage": {"prompt_tokens": len(prompt), "completion_tokens": len(tokens), "total_tokens": len(prompt)+len(tokens)},
            **versions, "tokenizer": self.identity, "input_token_ids": list(prompt),
            "output_token_ids": list(tokens), "output_logprobs": list(logs), "loss_mask": [1]*len(tokens),
        }

    @staticmethod
    def _canonical_messages(messages):
        """Normalize transport-equivalent tool calls, never rewrite model tokens."""
        normalized = deepcopy(messages)
        for message in normalized:
            if message.get("role") == "assistant" and message.get("content") is None:
                message["content"] = ""
            if message.get("reasoning_content") is None:
                message.pop("reasoning_content", None)
            if not message.get("tool_calls"):
                message.pop("tool_calls", None)
            for call in message.get("tool_calls", []):
                args = call["function"]["arguments"]
                if isinstance(args, str):
                    call["function"]["arguments"] = json.loads(args)
        return normalized
