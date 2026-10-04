"""CPU integration with the installed VeRL builder/parser and an actual tokenizer.

UENV_VERL_TOKENIZER selects a local model; no weights, GPU or network are used.
The sampler manager is scripted, so this does not establish model quality.
"""
import json
import os
from types import SimpleNamespace
import unittest
from uenv.bridge.integrations.verl.sampling import VerlSampler, tokenizer_identity
from uenv.bridge.integrations.verl.adapter import VerlAdapter


@unittest.skipUnless(os.environ.get("UENV_VERL_TOKENIZER"), "requires local VeRL tokenizer fixture")
class ContinuousRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_qwen_tools_preserve_actual_tokens_across_three_turns(self):
        from transformers import AutoTokenizer
        from verl.utils.tokenizer.continuous_token_wiring import create_continuous_token_builder
        model = os.environ["UENV_VERL_TOKENIZER"]
        tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
        builder = create_continuous_token_builder(tokenizer, model_family="qwen", model_path=model,
                                                  chat_template_kwargs={"enable_thinking": False})
        outputs = [tokenizer.encode(text, add_special_tokens=False) for text in [
            '<tool_call>\n<function=terminal>\n<parameter=command>pwd</parameter>\n</function>\n</tool_call><|im_end|>',
            '<tool_call>\n<function=terminal>\n<parameter=command>git diff --stat</parameter>\n</function>\n</tool_call><|im_end|>',
            '<tool_call>\n<function=submit_patch>\n<parameter=cwd>/workspace/repo</parameter>\n</function>\n</tool_call><|im_end|>']]
        prompts = []
        async def generate(**kwargs):
            prompts.append(list(kwargs["prompt_ids"]))
            tokens = outputs[len(prompts)-1]
            return SimpleNamespace(token_ids=tokens, log_probs=[-.125]*len(tokens),
                                   stop_reason="stop", extra_fields={"global_steps": 2})
        tools = [{"type": "function", "function": {"name": name, "description": name,
                  "parameters": {"type": "object", "properties": {arg: {"type": "string"}}, "required": [arg]}}}
                 for name, arg in [("terminal", "command"), ("submit_patch", "cwd")]]
        sampler = VerlSampler(SimpleNamespace(generate=generate), tokenizer, identity=tokenizer_identity(tokenizer),
            model_id=model, prompt_length=4096, response_length=4096,
            sampling_params={"temperature": 1, "top_p": 1, "logprobs": True},
            chat_template_kwargs={"enable_thinking": False}, tool_parser_format="qwen3_coder",
            continuous_token_builder=builder)
        messages = [{"role": "user", "content": "Inspect the repository and submit its patch."}]
        generations = []
        for i in range(3):
            response = await sampler.generate(dict(model=model, messages=messages, tools=tools,
                temperature=1, top_p=1, seed=0, max_tokens=1024))
            message = response["choices"][0]["message"]
            self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(response["output_token_ids"], outputs[i])
            generations.append({**response, "messages": list(messages), "generation_id": str(i)})
            messages = messages + [message, {"role": "tool", "tool_call_id": message["tool_calls"][0]["id"],
                       "content": "/workspace/repo" if i == 0 else "one file changed"}]
        result = dict(score={"reward": 1}, run_id="fixture", episode_id="episode", attempt_id="attempt",
                      dataset={}, sample_id="sample", trajectory_ref={})
        fields = VerlAdapter.output_fields(result, generations)
        for i in range(1, 3):
            prefix = prompts[i-1]+outputs[i-1]
            self.assertEqual(prompts[i][:len(prefix)], prefix)
        self.assertGreater(fields["response_mask"].count(0), 0)
        self.assertEqual(sum(fields["response_mask"]), sum(map(len, outputs)))
        self.assertEqual([p for p,m in zip(fields["response_logprobs"],fields["response_mask"]) if m],
                         [-.125]*sum(map(len, outputs)))
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "submit_patch")

if __name__ == "__main__":
    unittest.main()
