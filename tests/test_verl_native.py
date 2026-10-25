"""CPU contract tests; doubles never stand in for GPU training acceptance."""
import asyncio
import ast
import importlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from copy import deepcopy
from uenv.bridge.client_settings import ClientSettings

from uenv.bridge.integrations.verl.sampling import VerlSampler, validate_run, tokenizer_identity
from uenv.bridge.integrations.verl.setup import configure


class SamplingTests(unittest.IsolatedAsyncioTestCase):
    def test_tokenizer_identity_observes_content_changes_and_returns_owned_values(self):
        import hashlib
        from concurrent.futures import ThreadPoolExecutor
        def expected():
            content = json.dumps({"tokenizer": self.tokenizer.backend_tokenizer.to_str(),
                                  "special_tokens": self.tokenizer.special_tokens_map,
                                  "chat_template": self.tokenizer.chat_template}, sort_keys=True).encode()
            return "sha256:" + hashlib.sha256(content).hexdigest()
        first = tokenizer_identity(self.tokenizer)
        self.assertEqual(first['digest'], expected())
        with ThreadPoolExecutor(max_workers=4) as pool:
            identities = list(pool.map(lambda _: tokenizer_identity(self.tokenizer), range(8)))
        self.assertEqual(identities, [first] * 8)
        identities[0]['digest'] = 'changed by caller'
        self.assertEqual(tokenizer_identity(self.tokenizer), first)
        for mutate in (
            lambda: setattr(self.tokenizer, 'chat_template', '另一个模板'),
            lambda: self.tokenizer.special_tokens_map.update(eos_token='<end>'),
            lambda: setattr(self.tokenizer.backend_tokenizer, 'to_str', lambda: 'changed vocabulary'),
        ):
            previous = tokenizer_identity(self.tokenizer)
            mutate()
            actual = tokenizer_identity(self.tokenizer)
            self.assertNotEqual(actual, previous)
            self.assertEqual(actual['digest'], expected())

    def test_documented_gsm8k_training_recipe_matches_verl_constraints(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        run = yaml.safe_load((root/'examples/datasets/gsm8k/train.yaml').read_text())
        validate_run(run)
        invalid = {**run, 'limits': {**run['limits'], 'max_generations': 2}}
        with self.assertRaisesRegex(ValueError, 'max_generations: 1'):
            validate_run(invalid)
        # A single tool generation is eligible; Worker owns execution/admission.
        validate_run({**run, 'tools': [{'implementation': {'id': 'tools/workspace'}}]})
        validate_run({**run, 'agent': {'implementation': {'id': 'agents/openhands'}},
                      'limits': {**run['limits'], 'max_generations': 32}})
        with self.assertRaisesRegex(ValueError, 'PlainAgent or OpenHands'):
            validate_run({**run, 'agent': {'implementation': {'id': 'agents/unknown'}}})

    def test_workspace_agents_use_the_same_training_protocol_without_rewriting_identity(self):
        from uenv.bridge.integrations.verl.sampling import training_agent_id
        run = {"purpose": "training", "model": {"source": "real"},
               "training": {"require_token_trace": True}, "scoring": {"enabled": True},
               "agent": {"implementation": {"id": "workspaces/alice/agents/openhands", "version": "1"}},
               "limits": {"max_generations": 6}}
        before = deepcopy(run)
        validate_run(run)
        self.assertEqual(training_agent_id(run), "agents/openhands")
        self.assertEqual(run, before)
        for identifier in ["workspaces/alice/agents/plain", "agents/plain"]:
            run["agent"]["implementation"]["id"] = identifier
            with self.assertRaisesRegex(ValueError, "max_generations: 1"):
                validate_run(run)
        for identifier in ["workspaces//agents/openhands", "other/alice/agents/openhands",
                           "workspaces/alice/nested/agents/openhands", "workspaces/alice/agents/unknown"]:
            run["agent"]["implementation"]["id"] = identifier
            with self.assertRaisesRegex(ValueError, "PlainAgent or OpenHands"):
                validate_run(run)

    def test_parser_projection_preserves_original_nullable_schema_and_ambiguous_unions(self):
        from uenv.bridge.integrations.verl.sampling import _tool_parser_schema
        tool = {"type": "function", "function": {"name": "terminal", "parameters": {
            "type": "object", "properties": {
                "timeout": {"anyOf": [{"type": "number", "minimum": 0}, {"type": "null"}]},
                "ambiguous": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}}}}
        before = deepcopy(tool)
        projected = _tool_parser_schema(tool)
        self.assertEqual(tool, before)
        self.assertEqual(projected["function"]["parameters"]["properties"]["timeout"]["type"], "number")
        self.assertNotIn("type", projected["function"]["parameters"]["properties"]["ambiguous"])

    def setUp(self):
        self.tokenizer = SimpleNamespace(is_fast=True, chat_template="template", special_tokens_map={},
            backend_tokenizer=SimpleNamespace(to_str=lambda: "vocabulary"),
            apply_chat_template=Mock(return_value=[10, 11]), decode=Mock(return_value="answer"))
        self.output = SimpleNamespace(token_ids=[12, 13], log_probs=[-0.2, -0.3], stop_reason="completed",
                                      extra_fields={"global_steps": 5, "finish_reason": "stop"})
        self.manager = SimpleNamespace(generate=AsyncMock(return_value=self.output))
        self.sampler = VerlSampler(self.manager, self.tokenizer, identity=tokenizer_identity(self.tokenizer), model_id="model", prompt_length=4, response_length=8, sampling_params={"temperature":1,"top_p":0.9,"top_k":-1,"logprobs":True})
        self.request = {"model": "model", "messages": [{"role": "user", "content": "question"}],
                        "temperature": 1, "top_p": 0.9, "max_tokens": 4, "seed": 17}

    def continuous_sampler(self, response_length=8):
        builder = SimpleNamespace(
            build_initial_tokens=Mock(return_value=[10, 11]),
            merge_non_assistant_tokens=Mock(side_effect=lambda previous, current, tokens, **kw:
                SimpleNamespace(token_ids=list(tokens) + [20, 21])))
        sampler = VerlSampler(self.manager, self.tokenizer, identity=self.sampler.identity,
            model_id="model", prompt_length=4, response_length=response_length,
            sampling_params=self.sampler.sampling_params, continuous_token_builder=builder)
        return sampler, builder

    async def test_continuous_turns_keep_generated_tokens_probabilities_and_mask_context(self):
        from uenv.bridge.integrations.verl.adapter import VerlAdapter
        sampler, builder = self.continuous_sampler()
        first = await sampler.generate(self.request)
        request = {**self.request, "messages": self.request["messages"] +
                   [first["choices"][0]["message"], {"role": "user", "content": "continue"}]}
        second = await sampler.generate(request)
        self.assertEqual(second["input_token_ids"], [10, 11, 12, 13, 20, 21])
        builder.merge_non_assistant_tokens.assert_called_once()
        generations = []
        for i, (response, req) in enumerate([(first, self.request), (second, request)]):
            generations.append({**response, "messages": req["messages"], "generation_id": str(i)})
        result = dict(score={"reward": 1}, run_id="run", episode_id="ep", attempt_id="attempt",
                      dataset={}, sample_id="sample", trajectory_ref={})
        fields = VerlAdapter.output_fields(result, generations)
        self.assertEqual(fields["response_ids"], [12, 13, 20, 21, 12, 13])
        self.assertEqual(fields["response_mask"], [1, 1, 0, 0, 1, 1])
        self.assertEqual(fields["response_logprobs"], [-.2, -.3, 0, 0, -.2, -.3])

    async def test_continuous_budget_counts_tool_context_and_caps_next_generation(self):
        sampler, _ = self.continuous_sampler(response_length=6)
        first = await sampler.generate(self.request)
        req = {**self.request, "messages": self.request["messages"] +
               [first["choices"][0]["message"], {"role": "user", "content": "continue"}]}
        await sampler.generate(req)
        self.assertEqual(self.manager.generate.call_args.kwargs["sampling_params"]["max_tokens"], 2)
        req["messages"] += [{"role": "assistant", "content": "answer"}, {"role": "user", "content": "more"}]
        with self.assertRaisesRegex(ValueError, "token budget"):
            await sampler.generate(req)
        self.assertEqual(self.manager.generate.await_count, 2)

    async def test_continuation_admission_exhaustion_preserves_history_without_sampling(self):
        from uenv.bridge.model_gateway import ContinuationBudgetExhausted
        sampler, builder = self.continuous_sampler(response_length=4)
        first = await sampler.generate(self.request)
        previous = list(sampler._runtime_tokens)
        history = deepcopy(sampler._history)
        req = {**self.request, "messages": self.request["messages"] +
               [first["choices"][0]["message"], {"role": "user", "content": "continue"}]}
        with self.assertRaises(ContinuationBudgetExhausted):
            await sampler.generate(req)
        self.assertEqual(self.manager.generate.await_count, 1)
        self.assertEqual(sampler._runtime_tokens, previous)
        self.assertEqual(sampler._history, history)
        self.assertEqual(sampler._initial_prompt_length, 2)

    async def test_invalid_initial_prompt_is_never_continuation_budget_termination(self):
        from uenv.bridge.model_gateway import ContinuationBudgetExhausted
        sampler, builder = self.continuous_sampler()
        builder.build_initial_tokens.return_value = [1] * 5
        with self.assertRaises(ValueError) as failure:
            await sampler.generate(self.request)
        self.assertNotIsInstance(failure.exception, ContinuationBudgetExhausted)
        self.manager.generate.assert_not_awaited()

    async def test_continuous_history_rejects_edited_or_missing_assistant_before_sampling(self):
        sampler, _ = self.continuous_sampler()
        await sampler.generate(self.request)
        for messages in ([{"role": "user", "content": "changed"}, {"role": "assistant", "content": "answer"},
                          {"role": "user", "content": "next"}],
                         self.request["messages"] + [{"role": "assistant", "content": "rewritten"},
                                                     {"role": "user", "content": "next"}],
                         self.request["messages"]):
            with self.assertRaisesRegex(ValueError, "APPEND_ONLY"):
                await sampler.generate({**self.request, "messages": messages})
        self.assertEqual(self.manager.generate.await_count, 1)

    async def test_continuous_builder_cannot_rewrite_native_token_prefix(self):
        sampler, builder = self.continuous_sampler()
        first = await sampler.generate(self.request)
        builder.merge_non_assistant_tokens.return_value = SimpleNamespace(token_ids=[99, 20])
        builder.merge_non_assistant_tokens.side_effect = None
        req = {**self.request, "messages": self.request["messages"] +
               [first["choices"][0]["message"], {"role": "user", "content": "next"}]}
        with self.assertRaisesRegex(ValueError, "NONCONTIGUOUS"):
            await sampler.generate(req)
        self.assertEqual(self.manager.generate.await_count, 1)

    async def test_continuous_tool_history_accepts_json_transport_but_rejects_tool_change(self):
        sampler, _ = self.continuous_sampler(response_length=16)
        sampler.tool_parser_format = "qwen3_coder"
        self.tokenizer.decode.return_value = "<tool_call><function=edit_file></function></tool_call>"
        _, _, dependency_patch = self.tool_dependencies()
        with dependency_patch:
            request = self.tool_request()
            first = await sampler.generate(request)
            message = deepcopy(first["choices"][0]["message"])
            message["content"] = ""
            message["tool_calls"][0]["function"]["arguments"] = {"path": "main.py"}
            req = {**request, "messages": request["messages"] + [message,
                    {"role": "tool", "tool_call_id": "native-call-1", "content": "edited"}]}
            changed = deepcopy(req); changed["tools"][0]["function"]["name"] = "different"
            with self.assertRaisesRegex(ValueError, "TOOL_TABLE_CHANGED"):
                await sampler.generate(changed)
            second = await sampler.generate(req)
            self.assertEqual(second["input_token_ids"][:4], [10, 11, 12, 13])

    async def test_real_tokens_probabilities_and_actual_version_are_preserved(self):
        response = await self.sampler.generate(self.request)
        self.assertEqual(response["input_token_ids"], [10, 11])
        self.assertEqual(response["output_token_ids"], self.output.token_ids)
        self.assertEqual(response["output_logprobs"], self.output.log_probs)
        self.assertEqual(response["parameter_version"], 5)
        self.assertNotIn("policy_version", response)
        self.assertEqual(response["choices"][0]["finish_reason"], "completed")
        self.assertEqual(self.manager.generate.call_args.kwargs["sampling_params"]["seed"], 17)
        self.assertEqual(self.manager.generate.call_args.kwargs["sampling_params"]["top_p"], 0.9)

    async def test_native_version_range_and_sampling_parameters_are_preserved(self):
        self.output.extra_fields = {"global_steps":5,"min_global_steps":4,"max_global_steps":5}
        response = await self.sampler.generate(self.request)
        self.assertEqual(response["parameter_version_range"], {"min":4,"max":5})
        self.assertNotIn("parameter_version", response)
        params = self.manager.generate.call_args.kwargs["sampling_params"]
        self.assertEqual(params["top_k"], -1)
        params["max_tokens"] = 0
        await self.sampler.generate(self.request)
        self.assertEqual(self.manager.generate.call_args.kwargs["sampling_params"]["max_tokens"], 4)

    async def test_chat_template_uses_actual_ids_when_default_returns_an_encoding(self):
        def tokenize(messages, *, tokenize, add_generation_prompt, return_dict=True):
            return {"input_ids": [10, 11], "attention_mask": [1, 1]} if return_dict else [10, 11]
        self.tokenizer.apply_chat_template.side_effect = tokenize
        response = await self.sampler.generate(self.request)
        self.assertEqual(response["input_token_ids"], [10, 11])
        self.assertEqual(self.manager.generate.call_args.kwargs["prompt_ids"], [10, 11])

    async def test_invalid_tokenizer_ids_fail_before_native_sampling(self):
        for value in ({"input_ids": [10]}, ["input_ids"], [10.0], [True], [-1]):
            with self.subTest(value=value):
                self.tokenizer.apply_chat_template.return_value = value
                with self.assertRaisesRegex(ValueError, "nonnegative integer token IDs"):
                    await self.sampler.generate(self.request)
        self.manager.generate.assert_not_awaited()

    async def test_template_settings_change_actual_prompt_without_changing_output_records(self):
        def tokenize(messages, *, tokenize, add_generation_prompt, return_dict, enable_thinking=True):
            return [10, 11] if enable_thinking else [10, 14, 15]
        self.tokenizer.apply_chat_template.side_effect = tokenize
        options = {"enable_thinking": False}
        sampler = VerlSampler(self.manager, self.tokenizer, identity=self.sampler.identity,
            model_id="model", prompt_length=4, response_length=8,
            sampling_params=self.sampler.sampling_params, chat_template_kwargs=options)
        options["enable_thinking"] = True
        response = await sampler.generate(self.request)
        self.assertEqual(response["input_token_ids"], [10, 14, 15])
        self.assertEqual(self.manager.generate.call_args.kwargs["prompt_ids"], [10, 14, 15])
        self.assertNotIn("enable_thinking", self.manager.generate.call_args.kwargs["sampling_params"])
        self.assertEqual(response["output_token_ids"], self.output.token_ids)
        self.assertEqual(response["output_logprobs"], self.output.log_probs)
        self.assertEqual(response["loss_mask"], [1, 1])
        self.assertEqual(response["choices"][0]["message"]["content"], "answer")

    def test_template_settings_cannot_override_training_token_format(self):
        for field in ["tokenize", "add_generation_prompt", "return_dict", "return_tensors"]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "token-record format"):
                VerlSampler(self.manager, self.tokenizer, identity=self.sampler.identity,
                    model_id="model", prompt_length=4, response_length=8,
                    sampling_params=self.sampler.sampling_params, chat_template_kwargs={field: True})

    async def test_invalid_native_token_ids_are_not_coerced_into_training_records(self):
        for tokens in ([12.0, 13], [True, 13], [-1, 13]):
            with self.subTest(tokens=tokens):
                self.output.token_ids = tokens
                with self.assertRaisesRegex(ValueError, "incomplete generation"):
                    await self.sampler.generate(self.request)

    async def test_text_only_boundary_rejects_multimodal_content_before_generation(self):
        for request in ({**self.request, "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": "image"}]}]},):
            with self.assertRaisesRegex(ValueError, "text messages"):
                await self.sampler.generate(request)
        self.manager.generate.assert_not_awaited()

    def tool_dependencies(self):
        parser = SimpleNamespace(extract_tool_calls=AsyncMock(return_value=(None, [
            SimpleNamespace(name="edit_file", arguments='{"path":"main.py"}', tool_call_id="native-call-1")
        ])))
        parsers = ModuleType("verl.experimental.agent_loop.tool_parser")
        parsers.ToolParser = SimpleNamespace(get_tool_parser=Mock(return_value=parser))
        schemas = ModuleType("verl.tools.schemas")
        schemas.OpenAIFunctionToolSchema = SimpleNamespace(model_validate=Mock(side_effect=deepcopy))
        return parser, parsers, patch.dict(sys.modules, {parsers.__name__: parsers, schemas.__name__: schemas})

    def tool_request(self):
        return {**self.request, "tools": [{"type": "function", "function": {
            "name": "edit_file", "description": "Edit a selected public file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        }}]}

    async def test_hermes_tool_projection_preserves_tokens_and_uses_real_tool_template(self):
        await self._assert_native_tool_projection("hermes")

    async def test_native_tool_projection_preserves_tokens_and_uses_real_tool_template(self):
        await self._assert_native_tool_projection("qwen3_coder")

    async def _assert_native_tool_projection(self, parser_format):
        parser, parsers, dependency_patch = self.tool_dependencies()
        self.sampler.tool_parser_format = parser_format
        self.tokenizer.decode.return_value = "<tool_call><function=edit_file></function></tool_call>"
        request = self.tool_request()
        with dependency_patch:
            response = await self.sampler.generate(request)
        parsers.ToolParser.get_tool_parser.assert_called_once_with(parser_format, self.tokenizer)
        parser.extract_tool_calls.assert_awaited_once_with(self.output.token_ids, request["tools"])
        self.assertEqual(self.tokenizer.apply_chat_template.call_args.kwargs["tools"], request["tools"])
        self.assertNotIn("tools", self.manager.generate.call_args.kwargs["sampling_params"])
        message = response["choices"][0]["message"]
        self.assertIsNone(message["content"])
        self.assertEqual(message["tool_calls"][0]["id"], "native-call-1")
        self.assertEqual(message["tool_calls"][0]["function"], {"name": "edit_file", "arguments": '{"path":"main.py"}'})
        self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(response["output_token_ids"], self.output.token_ids)
        self.assertEqual(response["output_logprobs"], self.output.log_probs)
        self.assertEqual(response["loss_mask"], [1, 1])
        self.assertEqual(response["parameter_version"], 5)
        self.assertEqual(response["usage"]["completion_tokens"], 2)

    async def test_unknown_native_calls_are_preserved_with_private_safe_diagnostics(self):
        import hashlib
        parser, _, dependency_patch = self.tool_dependencies()
        name = "private-model-name\nnot-a-log-line"
        arguments = '{"private_argument":"do-not-log"}'
        parser.extract_tool_calls.return_value = ("private-model-response", [
            SimpleNamespace(name=name, arguments=arguments, tool_call_id="call-unknown"),
            SimpleNamespace(name=name, arguments=arguments, tool_call_id="call-unknown2"),
        ])
        self.sampler.tool_parser_format = "qwen3_coder"
        self.tokenizer.decode.return_value = "<tool_call></tool_call>"
        with dependency_patch, self.assertLogs("uenv.bridge.integrations.verl.sampling", level="WARNING") as logged:
            response = await self.sampler.generate(self.tool_request())
        self.assertEqual(len(logged.output), 1)
        line = logged.output[0]
        self.assertIn(hashlib.sha256(name.encode()).hexdigest(), line)
        self.assertIn("selected_count=1 call_count=2", line)
        for private in [name, "private_argument", "do-not-log", "private-model-response", "not-a-log-line"]:
            self.assertNotIn(private, line)
        self.assertEqual(response["choices"][0]["message"]["tool_calls"][0]["function"],
                         {"name": name, "arguments": arguments})
        self.assertEqual(response["output_token_ids"], self.output.token_ids)
        self.assertEqual(response["output_logprobs"], self.output.log_probs)
        self.assertEqual(response["loss_mask"], [1, 1])
        self.manager.generate.assert_awaited_once()

    async def test_selected_native_call_does_not_emit_unknown_tool_diagnostics(self):
        parser, _, dependency_patch = self.tool_dependencies()
        self.sampler.tool_parser_format = "qwen3_coder"
        self.tokenizer.decode.return_value = "<tool_call><function=edit_file></function></tool_call>"
        with dependency_patch, self.assertNoLogs("uenv.bridge.integrations.verl.sampling", level="WARNING"):
            response = await self.sampler.generate(self.tool_request())
        self.assertEqual(response["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "edit_file")

    async def test_length_or_unclosed_tool_output_is_retained_without_executable_calls(self):
        for reason, text in [("length", "<tool_call><function=edit_file></function></tool_call>"),
                             ("completed", "<tool_call><function=edit_file></function>"),
                             ("completed", "</tool_call><tool_call>"),
                             ("completed", "<tool_call><tool_call></tool_call></tool_call>")]:
            with self.subTest(reason=reason):
                parser, _, dependency_patch = self.tool_dependencies()
                self.sampler.tool_parser_format = "qwen3_coder"
                self.output.stop_reason = reason
                self.tokenizer.decode.return_value = text
                with dependency_patch:
                    response = await self.sampler.generate(self.tool_request())
                parser.extract_tool_calls.assert_not_awaited()
                self.assertNotIn("tool_calls", response["choices"][0]["message"])
                self.assertEqual(response["choices"][0]["message"]["content"], text)
                self.assertEqual(response["choices"][0]["finish_reason"], reason)
                self.assertEqual(response["output_token_ids"], self.output.token_ids)

    async def test_tool_parser_unknown_format_fails_before_native_sampling(self):
        _, parsers, dependency_patch = self.tool_dependencies()
        parsers.ToolParser.get_tool_parser.side_effect = ValueError("Unknown tool parser")
        self.sampler.tool_parser_format = "not-a-parser"
        with dependency_patch, self.assertRaisesRegex(ValueError, "Unsupported VeRL tool parser format: not-a-parser"):
            await self.sampler.generate(self.tool_request())
        self.manager.generate.assert_not_awaited()

    async def test_tool_call_id_is_assigned_only_to_parsed_native_call(self):
        parser, _, dependency_patch = self.tool_dependencies()
        self.sampler.tool_parser_format = "qwen3_coder"
        parser.extract_tool_calls.return_value[1][0].tool_call_id = None
        with dependency_patch:
            response = await self.sampler.generate(self.tool_request())
        self.assertTrue(response["choices"][0]["message"]["tool_calls"][0]["id"])

    async def test_tool_capable_prompt_can_still_return_text_without_fabricated_calls(self):
        parser, _, dependency_patch = self.tool_dependencies()
        self.sampler.tool_parser_format = "qwen3_coder"
        parser.extract_tool_calls.return_value = ("answer", [])
        with dependency_patch:
            response = await self.sampler.generate(self.tool_request())
        self.assertNotIn("tool_calls", response["choices"][0]["message"])
        self.assertEqual(response["choices"][0]["finish_reason"], "completed")
        self.assertEqual(response["output_token_ids"], self.output.token_ids)

    def test_recipes_expose_one_framework_parser_setting_without_enabling_multi_turn(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        for mode in ("sync", "async"):
            from uenv.bridge.integrations.verl.configuration import load_template
            recipe = load_template(mode)
            self.assertEqual(recipe["actor_rollout_ref"]["rollout"]["multi_turn"], {"enable": False, "format": "hermes"})

    async def test_rejects_missing_version_aborts_and_invalid_logprobs(self):
        for field, value in [("extra_fields", {}), ("stop_reason", "aborted"), ("log_probs", None),
                             ("log_probs", [float("nan"), 0]), ("token_ids", [])]:
            old = getattr(self.output, field)
            with self.subTest(field=field):
                setattr(self.output, field, value)
                with self.assertRaises(ValueError):
                    await self.sampler.generate(self.request)
                setattr(self.output, field, old)

    async def test_rejects_unsupported_input_before_sampling(self):
        for change in ({"model": "other"}, {"max_tokens": 9},
                       {"messages": [{"role": "user", "content": []}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                await self.sampler.generate({**self.request, **change})
        self.manager.generate.assert_not_called()

class DatasetTests(unittest.TestCase):
    def test_offsets_preserve_every_row_and_private_material(self):
        # Dataset logic is exercised without installing a tensor engine.
        fake = ModuleType("torch")
        fake.tensor = lambda value, **kwargs: value
        fake.uint8 = "uint8"
        dataset = ModuleType("torch.utils.data")
        dataset.Dataset = object
        with patch.dict(sys.modules, {"torch": fake, "torch.utils.data": dataset}):
            sys.modules.pop("uenv.bridge.integrations.verl.dataset", None)
            cls = importlib.import_module("uenv.bridge.integrations.verl.dataset").UEnvDataset
        sys.modules.pop("uenv.bridge.integrations.verl.dataset", None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.jsonl"
            rows = [{"task": {"sample_id": str(i)}, "private_data": {"answer": "secret"}} for i in range(7473)]
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            data = cls([path], None, {})
            self.assertEqual(len(data), 7473)
            self.assertEqual([data[i]["task"] for i in range(len(data))], [r["task"] for r in rows])
            self.assertEqual(data[7472]["private_data"], rows[-1]["private_data"])
            self.assertEqual(data[7472]["raw_prompt"], [])
            self.assertEqual(len(cls([path], None, {}, max_samples=3)), 3)
            path.write_text('{"task": {"sample_id": "no-private"}}\n', encoding="utf-8")
            self.assertIsNone(cls([path], None, {})[0]["private_data"])


class WorkerPreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Only VeRL's constructor is doubled; the UEnv preparation/lifecycle
        # below is real. GPU acceptance separately uses the pinned framework.
        native = ModuleType("verl.experimental.agent_loop.agent_loop")

        class AgentLoopBase:
            def __init__(self, **values):
                self.__dict__.update(values)
                self.apply_chat_template_kwargs = self.config.data.get("apply_chat_template_kwargs", {})

        native.AgentLoopBase = AgentLoopBase
        path = "uenv.bridge.integrations.verl.agent_loop"
        previous = sys.modules.pop(path, None)
        with patch.dict(sys.modules, {native.__name__: native}):
            self.module = importlib.import_module(path)

        def restore():
            sys.modules.pop(path, None)
            parent = sys.modules["uenv.bridge.integrations.verl"]
            if previous is not None:
                sys.modules[path] = previous
                parent.agent_loop = previous
            elif hasattr(parent, "agent_loop"):
                del parent.agent_loop

        self.addCleanup(restore)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        from omegaconf import OmegaConf
        self.settings = dict(run_spec_path="train.yaml", output_dir=self.directory.name,
                             listen_host="127.0.0.1", advertise_host="127.0.0.1", timeout=30)
        self.config = OmegaConf.create(dict(uenv=self.settings,
            data=dict(apply_chat_template_kwargs={"enable_thinking": False}),
            actor_rollout_ref=dict(model=dict(path="model"))))
        self.tokenizer = SimpleNamespace(is_fast=True, chat_template="template", special_tokens_map={},
                                        backend_tokenizer=SimpleNamespace(to_str=lambda: "vocabulary"))
        self.run = dict(model=dict(model_id="model", generation=dict(max_output_tokens=4)),
                        agent=dict(implementation=dict(id="agents/plain")), purpose="training")
        self.dataset = dict(id="data", revision="v1", split="train", subset="")
        self.yaml = self.enterContext(patch.object(self.module, "load_yaml", return_value=self.run))
        self.enterContext(patch.object(self.module, "load_client_settings",
                                      return_value=ClientSettings(hub="http://127.0.0.1:1", server="http://127.0.0.1:2")))

    def loop(self, manager, processor=None):
        return self.module.UEnvAgentLoop(config=self.config, server_manager=manager,
                                        tokenizer=self.tokenizer, processor=processor,
                                        rollout_config=SimpleNamespace(prompt_length=8, response_length=8))

    async def test_text_model_with_processor_keeps_tokenizer_owned_preparation(self):
        class Manager:
            pass
        manager = Manager()
        processor = SimpleNamespace(chat_template="multimodal template")
        loop = self.loop(manager, processor=processor)
        self.assertIs(loop.processor, processor)
        self.assertEqual(loop.preparation.tokenizer.chat_template, "template")
        self.assertEqual(processor.chat_template, "multimodal template")

    async def test_worker_reuses_snapshot_and_releases_it_with_owner(self):
        import gc
        import weakref
        class Manager:
            pass
        manager = Manager()
        first, second = self.loop(manager), self.loop(manager)
        self.assertIs(first.preparation, second.preparation)
        self.yaml.assert_called_once()
        self.tokenizer.chat_template = "modified upstream"
        self.assertEqual(first.preparation.tokenizer.chat_template, "template")
        other = self.loop(Manager())
        self.assertIsNot(first.preparation, other.preparation)
        self.assertEqual(other.preparation.tokenizer.chat_template, "modified upstream")
        reference = weakref.ref(first.preparation)
        del first, second, manager
        gc.collect()
        self.assertIsNone(reference())

    async def test_parallel_resolution_runs_once_and_cancelled_waiter_does_not_abort_it(self):
        import threading
        preparation = self.module._WorkerPreparation(self.settings, self.tokenizer)
        started, release = threading.Event(), threading.Event()
        resolved = (self.run, {}, Mock())
        def resolve(dataset):
            started.set()
            if not release.wait(3):
                raise TimeoutError("test resolution")
            return resolved
        with patch.object(preparation, "_resolve", side_effect=resolve) as resolve_mock:
            first = asyncio.create_task(preparation.resolve(self.dataset))
            second = asyncio.create_task(preparation.resolve(self.dataset))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            finally:
                release.set()
            self.assertIs(await second, resolved)
            self.assertIs(await preparation.resolve(self.dataset), resolved)
            resolve_mock.assert_called_once()
            await preparation.resolve({**self.dataset, "revision": "v2"})
            self.assertEqual(resolve_mock.call_count, 2)

    async def test_failed_resolution_retries_and_dataset_selection_is_not_overridden(self):
        preparation = self.module._WorkerPreparation(self.settings, self.tokenizer)
        with patch.object(preparation, "_resolve", side_effect=[ValueError("invalid release"), (1, 2, 3)]) as resolve:
            with self.assertRaisesRegex(ValueError, "invalid release"):
                await preparation.resolve(self.dataset)
            self.assertEqual(await preparation.resolve(self.dataset), (1, 2, 3))
            self.assertEqual(resolve.call_count, 2)
        preparation.authored["dataset"] = {**self.dataset, "id": "other"}
        with self.assertRaisesRegex(ValueError, "DATASET_IDENTITY_MISMATCH"):
            preparation._resolve(self.dataset)

    async def test_openhands_requires_native_continuous_tokens_before_gateway_start(self):
        class Manager:
            pass
        loop = self.loop(Manager())
        loop.data_config = self.config.data
        template = deepcopy(self.run)
        for identifier in ["agents/openhands", "workspaces/alice/agents/openhands"]:
            template["agent"]["implementation"]["id"] = identifier
            with self.subTest(identifier=identifier), \
                 patch.object(loop.preparation, "resolve", new=AsyncMock(return_value=(template, {}, Mock()))), \
                 patch.object(self.module, "ModelGateway") as gateway:
                with self.assertRaisesRegex(ValueError, "continuous_token.enable"):
                    await loop.run(dict(temperature=1, top_p=1, logprobs=True), task={"dataset": self.dataset})
            gateway.assert_not_called()

    async def test_tasks_keep_independent_gateway_parameters_and_client_cleanup(self):
        class Manager:
            pass
        manager = Manager()
        first, second = self.loop(manager), self.loop(manager)
        template = deepcopy(self.run)
        registry, index = Mock(), {"datasets": []}
        preparation = first.preparation
        gateways = [SimpleNamespace(start=AsyncMock(return_value=f"http://127.0.0.1:{port}/v1"),
                                   close=AsyncMock()) for port in (8011, 8012)]
        clients = [Mock(), Mock()]
        runs = []
        async def batch(client, run, samples, **kwargs):
            runs.append(deepcopy(run))
            await asyncio.sleep(0)
            return [run["run_id"]]
        with patch.object(preparation, "resolve", new=AsyncMock(return_value=(template, index, registry))), \
             patch.object(self.module, "ModelGateway", side_effect=gateways), \
             patch.object(self.module, "UEnvClient", side_effect=clients) as make_client, \
             patch.object(self.module, "VerlSampler", wraps=self.module.VerlSampler) as make_sampler, \
             patch.object(self.module.VerlAdapter, "run_batch", side_effect=batch):
            outputs = await asyncio.gather(*[
                loop.run(dict(temperature=t, top_p=1, logprobs=True), task={"dataset": self.dataset})
                for loop, t in ((first, 0.5), (second, 0.9))])
        self.assertEqual(len(set(outputs)), 2)
        self.assertEqual([r["model"]["generation"]["temperature"] for r in runs], [0.5, 0.9])
        self.assertNotEqual(runs[0]["model"]["endpoint"], runs[1]["model"]["endpoint"])
        self.assertEqual(template, self.run)
        for client, gateway in zip(clients, gateways):
            client.close.assert_called_once()
            gateway.close.assert_awaited_once()
        for call in make_client.call_args_list:
            self.assertNotIn("hub", call.kwargs)
            self.assertIs(call.kwargs["index"], index)
        for call in make_sampler.call_args_list:
            self.assertEqual(call.kwargs["chat_template_kwargs"], {"enable_thinking": False})
            self.assertNotIn("enable_thinking", call.kwargs["sampling_params"])


class CompatibilityTests(unittest.TestCase):
    @staticmethod
    def pristine(content, change):
        import hashlib
        digest = hashlib.sha256(content.encode()).hexdigest()
        if digest == change["before_sha256"]:
            return content
        count = (len(change["replacements"]) if digest == change["after_sha256"]
                 else change.get("previous_replacements", {})[digest])
        for old, new in reversed(change["replacements"][:count]):
            content = content.replace(new, old)
        return content

    def test_previous_exact_patch_upgrades_and_verifies_result_hash(self):
        upstream = os.environ.get("UENV_VERL_SOURCE")
        if not upstream:
            self.skipTest("Set UENV_VERL_SOURCE to the pinned VeRL checkout")
        from importlib.resources import files
        import hashlib
        spec = json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            for name, change in spec["files"].items():
                content = (Path(upstream) / name).read_text(encoding="utf-8")
                content = self.pristine(content, change)
                previous = change.get("previous_replacements", {})
                if previous:
                    digest, count = next(iter(previous.items()))
                    for old, new in change["replacements"][:count]:
                        content = content.replace(old, new)
                    self.assertEqual(hashlib.sha256(content.encode()).hexdigest(), digest)
                target = Path(directory) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            self.assertGreater(configure(directory), 0)
            for name, change in spec["files"].items():
                content = (Path(directory) / name).read_text(encoding="utf-8")
                self.assertEqual(hashlib.sha256(content.encode()).hexdigest(), change["after_sha256"])
            self.assertEqual(configure(directory, check=True), 0)

    def test_exact_upstream_patch_idempotence_and_rejection(self):
        upstream = os.environ.get("UENV_VERL_SOURCE")
        if not upstream:
            self.skipTest("Set UENV_VERL_SOURCE to the pinned VeRL checkout")
        from importlib.resources import files
        spec = json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            for name in spec["files"]:
                target = Path(directory) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(upstream) / name, target)
                # Exercise installation from pristine source even when the
                # supplied checkout already has the declared compatibility fixes.
                content = self.pristine(target.read_text(encoding="utf-8"), spec["files"][name])
                target.write_text(content, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not installed"):
                configure(directory, check=True)
            self.assertEqual(configure(directory), len(spec["files"]))
            self.assertEqual(configure(directory, check=True), 0)
            self.assertEqual(configure(directory), 0)
            target.write_text(target.read_text(encoding="utf-8") + "\n# unrelated edit\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "locally modified"):
                configure(directory)
