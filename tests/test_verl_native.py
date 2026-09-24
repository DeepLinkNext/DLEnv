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

from uenv.bridge.integrations.verl.sampling import VerlSampler, validate_run
from uenv.bridge.integrations.verl.setup import configure


class SamplingTests(unittest.IsolatedAsyncioTestCase):
    def test_documented_gsm8k_training_recipe_matches_verl_constraints(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        run = yaml.safe_load((root/'examples/datasets/gsm8k/train.yaml').read_text())
        validate_run(run)
        invalid = {**run, 'limits': {**run['limits'], 'max_generations': 2}}
        with self.assertRaisesRegex(ValueError, 'max_generations: 1'):
            validate_run(invalid)

    def setUp(self):
        self.tokenizer = SimpleNamespace(is_fast=True, chat_template="template", special_tokens_map={},
            backend_tokenizer=SimpleNamespace(to_str=lambda: "vocabulary"),
            apply_chat_template=Mock(return_value=[10, 11]), decode=Mock(return_value="answer"))
        self.output = SimpleNamespace(token_ids=[12, 13], log_probs=[-0.2, -0.3], stop_reason="completed",
                                      extra_fields={"global_steps": 5, "finish_reason": "stop"})
        self.manager = SimpleNamespace(generate=AsyncMock(return_value=self.output))
        self.sampler = VerlSampler(self.manager, self.tokenizer, model_id="model", prompt_length=4, response_length=8, sampling_params={"temperature":1,"top_p":0.9,"top_k":-1,"logprobs":True})
        self.request = {"model": "model", "messages": [{"role": "user", "content": "question"}],
                        "temperature": 1, "top_p": 0.9, "max_tokens": 4, "seed": 17}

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
        for change in ({"model": "other"}, {"tools": [{"name": "tool"}]}, {"max_tokens": 9},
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


class CompatibilityTests(unittest.TestCase):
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
            with self.assertRaisesRegex(ValueError, "not installed"):
                configure(directory, check=True)
            self.assertEqual(configure(directory), 1)
            self.assertEqual(configure(directory, check=True), 0)
            self.assertEqual(configure(directory), 0)
            target.write_text(target.read_text() + "\n# unrelated edit\n")
            with self.assertRaisesRegex(ValueError, "locally modified"):
                configure(directory)
