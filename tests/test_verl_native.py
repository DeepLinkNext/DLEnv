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


class WorkerPreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Only VeRL's constructor is doubled; the UEnv preparation/lifecycle
        # below is real. GPU acceptance separately uses the pinned framework.
        native = ModuleType("verl.experimental.agent_loop.agent_loop")

        class AgentLoopBase:
            def __init__(self, **values):
                self.__dict__.update(values)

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
            actor_rollout_ref=dict(model=dict(path="model"))))
        self.tokenizer = SimpleNamespace(is_fast=True, chat_template="template", special_tokens_map={},
                                        backend_tokenizer=SimpleNamespace(to_str=lambda: "vocabulary"))
        self.run = dict(model=dict(model_id="model", generation=dict(max_output_tokens=4)),
                        purpose="training")
        self.dataset = dict(id="data", revision="v1", split="train", subset="")
        self.yaml = self.enterContext(patch.object(self.module, "load_yaml", return_value=self.run))
        self.enterContext(patch.object(self.module, "load_client_settings",
                                      return_value=SimpleNamespace(hub="http://127.0.0.1:1", server="http://127.0.0.1:2")))

    def loop(self, manager):
        return self.module.UEnvAgentLoop(config=self.config, server_manager=manager,
                                        tokenizer=self.tokenizer, processor=None,
                                        rollout_config=SimpleNamespace(prompt_length=8, response_length=8))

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
