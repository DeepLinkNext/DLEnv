"""CPU tests of the VeRL extension boundary; framework doubles are explicit.

These exercise UEnv lifecycle/configuration, not GPU sampling or a real VeRL
optimizer. The production module imports the actual AgentLoopBase without a
fallback implementation.
"""

import asyncio
from copy import deepcopy
import importlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from uenv.bridge.verl_adapter import VerlAdapter

ROOT = Path(__file__).resolve().parents[1]


class VerlAgentLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        class FrameworkBase:
            def __init__(self, *args, **kwargs):
                self.framework_arguments = kwargs

        framework = types.ModuleType("verl.experimental.agent_loop.agent_loop")
        framework.AgentLoopBase = FrameworkBase
        with patch.dict(
            sys.modules, {"verl.experimental.agent_loop.agent_loop": framework}
        ):
            sys.modules.pop("uenv.bridge.verl_agent_loop", None)
            self.module = importlib.import_module("uenv.bridge.verl_agent_loop")
        sys.modules.pop("uenv.bridge.verl_agent_loop", None)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        batch = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_text()
        )
        self.run = batch["run_spec"]
        self.run["purpose"] = "training"
        self.run["model"]["source"] = "real"
        self.run["training"] = {
            "parallel_mode": "sync",
            "require_token_trace": True,
            "version_policy": "fixed_episode",
            "requested_policy_version": "policy-4",
            "max_policy_lag": 0,
        }
        self.path = Path(self.directory.name) / "run.json"
        self.path.write_text(json.dumps(self.run))
        self.identity = {
            "id": "tokenizers/test",
            "version": "1.0.0",
            "digest": "sha256:" + "1" * 64,
        }
        self.task = batch["episodes"][0]["task"]
        self.private = batch["episodes"][0]["private_data"]
        self.version = Mock(return_value=4)
        self.agent = self.module.UEnvAgentLoop(
            endpoint="http://127.0.0.1:9999",
            run_spec_path=self.path,
            tokenizer_identity=self.identity,
            current_parameter_version=self.version,
            trainer_config=object(),
            server_manager=object(),
            tokenizer=object(),
        )
        self.sampling = {
            "temperature": self.run["model"]["generation"]["temperature"],
            "top_p": self.run["model"]["generation"]["top_p"],
            "top_k": -1,
            "repetition_penalty": 1.0,
            "logprobs": True,
        }

    async def test_explicit_client_yaml_resolves_connections_without_environment(self):
        config = Path(self.directory.name) / "client.yaml"
        config.write_text("server: http://other:19100\nhub: http://hub:19120\n")
        with patch.object(self.module, "prepare_run", return_value=self.run):
            agent = self.module.UEnvAgentLoop(
                client_config=config, index={}, run_spec_path=self.path,
                tokenizer_identity=self.identity, current_parameter_version=self.version,
            )
        self.assertEqual(agent.endpoint, "http://other:19100")
        self.assertEqual(agent.hub.origin.geturl(), "http://hub:19120")

    async def test_canonical_sample_and_run_use_existing_batch_entry(self):
        client = Mock()
        batch_call = AsyncMock(return_value=["framework-output"])
        with (
            patch.object(self.module, "UEnvClient", return_value=client),
            patch.object(VerlAdapter, "run_batch", batch_call),
        ):
            output = await self.agent.run(
                self.sampling,
                task=self.task,
                private_data=self.private,
                raw_prompt="must not replace the canonical task",
                extra_info={"answer": "must not replace private_data"},
            )
        self.assertEqual(output, "framework-output")
        args, kwargs = batch_call.call_args
        self.assertEqual(args[1], self.run)
        self.assertEqual(args[2], [{"task": self.task, "private_data": self.private}])
        self.assertIs(kwargs["current_parameter_version"], self.version)
        client.close.assert_called_once()

    async def test_real_client_needs_no_credentials_and_receives_dataset_schemas(self):
        index = {"schemas": [
            json.loads(path.read_text()) for path in
            (ROOT / "tests/fixtures/contracts/packages/gsm8k/schemas").glob("*.json")
        ]}
        from tests.dataset_fixtures import release_for
        index["datasets"] = [release_for(self.run["dataset_package"], [{"task":self.task,"private_data":self.private}])]
        agent = self.module.UEnvAgentLoop(
            endpoint="http://127.0.0.1:9999", run_spec_path=self.path,
            tokenizer_identity=self.identity, current_parameter_version=self.version,
             index=index,
        )

        async def consume(client, run, samples, **kwargs):
            self.assertFalse(hasattr(client, "metadata"))
            prepared = client.prepare(run, samples)
            self.assertEqual(prepared["episodes"][0]["task"], self.task)
            return ["prepared"]

        with patch.object(VerlAdapter, "run_batch", consume):
            self.assertEqual(await agent.run(
                self.sampling, task=self.task, private_data=self.private), "prepared")

    async def test_sampling_mismatch_fails_before_submission(self):
        for change in [
            {"top_k": 10},
            {"logprobs": False},
            {"seed": 9},
            {"temperature": True},
        ]:
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "SAMPLING_DIFFERS"),
            ):
                self.agent.check_sampling({**self.sampling, **change})

    async def test_failure_closes_client_without_replacing_error(self):
        client = Mock()
        with (
            patch.object(self.module, "UEnvClient", return_value=client),
            patch.object(
                VerlAdapter, "run_batch", AsyncMock(side_effect=ValueError("failure"))
            ),
        ):
            with self.assertRaisesRegex(ValueError, "failure"):
                await self.agent.run(
                    self.sampling, task=self.task, private_data=self.private
                )
        client.close.assert_called_once()

    async def test_current_version_must_be_a_reader_not_a_fixed_requested_label(self):
        with self.assertRaisesRegex(TypeError, "callable"):
            self.module.UEnvAgentLoop(
                endpoint="http://127.0.0.1:9999",
                run_spec_path=self.path,
                tokenizer_identity=self.identity,
                current_parameter_version=4,
            )

    async def test_cancel_waits_for_submission_then_cancels_only_own_episodes(self):
        started, release = threading.Event(), threading.Event()
        client = Mock()
        client.prepare.return_value = {
            "run_spec": {"purpose": "training"},
            "episodes": [{"episode_id": "owned"}],
        }

        def submit(prepared):
            started.set()
            if not release.wait(2):
                raise TimeoutError("test submit")

        client.submit_prepared.side_effect = submit
        task = asyncio.create_task(
            VerlAdapter.run_batch(
                client,
                {},
                [],
                current_parameter_version=lambda: 4,
                tokenizer=self.identity,
            )
        )
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            client.cancel.assert_not_called()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            client.cancel.assert_called_once_with(
                "owned", reason="Trainer cancelled its rollout"
            )
            client.training_results.assert_not_called()
        finally:
            release.set()
            if not task.done():
                task.cancel()

    async def test_stream_yields_before_later_results_and_close_cancels_owned_batch(self):
        from contextlib import aclosing
        client = Mock()
        client.prepare.return_value = {'run_spec': {'purpose': 'training'}, 'episodes': [{'episode_id': 'owned'}]}
        consumed = []
        def results(*args, **kwargs):
            consumed.append(1)
            yield ('first', [])
            consumed.append(2)
            yield ('second', [])
        client.training_results.side_effect = results
        with patch.object(VerlAdapter, 'to_framework_output', side_effect=lambda r, g: r):
            async with aclosing(VerlAdapter.iter_batch(client, {}, [], current_parameter_version=lambda: 0, tokenizer={})) as stream:
                self.assertEqual(await anext(stream), 'first')
                self.assertEqual(consumed, [1])
            client.cancel.assert_called_once_with('owned', reason='Trainer cancelled its rollout')

    async def test_cancel_stops_reader_before_client_can_be_closed(self):
        started, finished = threading.Event(), threading.Event()
        client = Mock()
        client.prepare.return_value = {'run_spec': {'purpose': 'training'}, 'episodes': [{'episode_id': 'owned'}]}
        def results(*args, stop_event, **kwargs):
            started.set()
            try:
                stop_event.wait(2)
                raise InterruptedError('stopped')
                yield
            finally:
                finished.set()
        client.training_results.side_effect = results
        task = asyncio.create_task(VerlAdapter.run_batch(client, {}, [], current_parameter_version=lambda: 0, tokenizer={}))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        self.assertTrue(finished.is_set())
        client.cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
