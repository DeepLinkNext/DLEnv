"""Convert native VeRL sampling records; do not control rollout workers or weights."""
from copy import deepcopy
import hashlib
import json
import math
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
    if run["agent"]["implementation"]["id"] != "agents/plain" or run["tools"] or run["limits"]["max_generations"] != 1:
        raise ValueError("Current VeRL integration requires PlainAgent, tools: [] and max_generations: 1")


class VerlSampler:
    def __init__(self, manager, tokenizer, *, identity, model_id, prompt_length, response_length, sampling_params):
        self.manager, self.tokenizer = manager, tokenizer
        self.identity = deepcopy(identity)
        self.model_id = model_id
        self.prompt_length, self.response_length = prompt_length, response_length
        self.sampling_params = deepcopy(sampling_params)
        self.request_id = uuid4().hex
        if self.sampling_params.get("logprobs") is not True:
            raise ValueError("VeRL calculate_log_probs must be enabled")

    async def generate(self, request):
        if request["model"] != self.model_id:
            raise ValueError("UEnv model_id must equal actor_rollout_ref.model.path")
        if request.get("tools") or any(not isinstance(m.get("content"), str) for m in request["messages"]):
            raise ValueError("Current VeRL integration supports text messages without tools")
        for key in ("temperature", "top_p"):
            if request[key] != self.sampling_params[key]:
                raise ValueError("UEnv generation settings differ from VeRL sampling parameters")
        prompt = self.tokenizer.apply_chat_template(request["messages"], tokenize=True, add_generation_prompt=True)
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
                or len(logs) != len(tokens) or not all(math.isfinite(x) for x in logs)):
            raise ValueError("VeRL returned an incomplete generation or invalid log probabilities")
        return {
            "model": request["model"],
            "choices": [{"finish_reason": reason, "message": {"role": "assistant",
                         "content": self.tokenizer.decode(tokens, skip_special_tokens=True)}}],
            "usage": {"prompt_tokens": len(prompt), "completion_tokens": len(tokens), "total_tokens": len(prompt)+len(tokens)},
            **versions, "tokenizer": self.identity, "input_token_ids": list(prompt),
            "output_token_ids": list(tokens), "output_logprobs": list(logs), "loss_mask": [1]*len(tokens),
        }
