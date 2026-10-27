"""CPU behavior checks; real native loading and GPU updates are separate acceptance."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import yaml
from uenv.bridge.integrations import get_framework
from uenv.bridge.integrations.sampling import tokenizer_identity
from uenv.bridge.integrations.slime import configuration, dataset, rollout
from uenv.bridge.integrations.slime.adapter import to_sample
from uenv.bridge.integrations.slime.sampling import SlimeSampler
from uenv.bridge.training_data import PreparedTrainingInput
from uenv.bridge.training_configuration import launch_request
from uenv.bridge.web_state import SubmissionJournal

ROOT = Path(__file__).resolve().parents[1]


class NativePortCompatibilityTests(unittest.TestCase):
    def fixture(self, directory):
        from importlib.resources import files
        spec = json.loads(files('uenv.bridge.integrations.slime').joinpath('compat.json').read_text())
        relative, change = next(iter(spec['files'].items()))
        path = Path(directory) / relative
        path.parent.mkdir(parents=True)
        path.write_text(change['replacements'][0][0])
        return path

    def test_exact_source_patch_check_and_rejection(self):
        from uenv.bridge.integrations.slime.setup import configure
        with tempfile.TemporaryDirectory() as directory:
            path = self.fixture(directory)
            with self.assertRaisesRegex(ValueError, 'patch is not installed'):
                configure(directory, check=True)
            self.assertEqual(configure(directory), 1)
            self.assertEqual(configure(directory, check=True), 0)
            self.assertEqual(configure(directory), 0)
            path.write_text(path.read_text() + '\n# unrelated local modification\n')
            with self.assertRaisesRegex(ValueError, 'Unsupported or locally modified slime source'):
                configure(directory)

    def test_port_ranges_are_exclusive_before_bind_and_released_after_actor_crash(self):
        from uenv.bridge.integrations.slime.setup import configure
        # Execute the actual patched native module in separate actor processes.
        # Only node discovery and the existing socket probe are isolated here;
        # no Ray/GPU execution is claimed by this CPU regression.
        script = '''
import importlib.util, json, socket, sys, types
def available(port):
    with socket.socket() as sock:
        try:
            sock.bind(('127.0.0.1', port)); sock.listen(1)
            return True
        except OSError:
            return False
http = types.ModuleType('slime.utils.http_utils')
http.is_port_available = available
misc = types.ModuleType('slime.utils.misc')
misc.get_current_node_ip = lambda: '127.0.0.1'
misc.get_free_port = lambda start_port, consecutive: start_port
sys.modules.update({'slime.utils.http_utils': http, 'slime.utils.misc': misc})
spec = importlib.util.spec_from_file_location('native_actor', sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
address, port = module.RayActor._get_current_node_ip_and_free_port(23000, 4)
print(json.dumps([address, port]), flush=True)
sys.stdin.readline()
'''
        with tempfile.TemporaryDirectory() as directory:
            path = self.fixture(directory)
            configure(directory)
            children = []
            def actor():
                child = subprocess.Popen([sys.executable, '-c', script, str(path)],
                    env=dict(os.environ, TMPDIR=directory), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                children.append(child)
                self.assertTrue(select.select([child.stdout], [], [], 10)[0], 'Actor did not allocate ports')
                line = child.stdout.readline()
                self.assertTrue(line, 'Actor exited before allocation')
                return child, json.loads(line)[1]
            try:
                first, a = actor()
                second, b = actor()
                self.assertTrue(set(range(a, a+4)).isdisjoint(range(b, b+4)))
                first.kill(); first.wait(timeout=10)
                third, c = actor()
                self.assertEqual(c, a)
                self.assertIsNone(second.poll())
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=10)
                    for stream in (child.stdin, child.stdout, child.stderr):
                        stream.close()


def task_config():
    run = yaml.safe_load((ROOT / "examples/quickstart/train.yaml").read_text())
    run["model"]["model_id"] = "/models/qwen"
    run["model"]["generation"]["max_output_tokens"] = 256
    run["limits"]["max_total_output_tokens"] = 256
    return run


class InputAndConfigurationTests(unittest.TestCase):
    def test_native_launch_disables_router_retries_for_uncertain_generations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / 'model'; model.mkdir()
            (model / 'config.json').write_text(json.dumps({
                'model_type': 'qwen2', 'num_hidden_layers': 24, 'hidden_size': 896,
                'intermediate_size': 4864, 'num_attention_heads': 14,
                'num_key_value_heads': 2, 'vocab_size': 151936}))
            cfg = configuration.load_template('sync')
            cfg['slime']['hf_checkpoint'] = str(model)
            cfg['uenv'].update(train_projection='train.jsonl', validation_projection='val.jsonl',
                               training_id='training-no-replay')
            with patch.object(configuration, 'native_repository', return_value=root):
                command = configuration.native_command(root, cfg)
            # The production argv must override the native router's default
            # retries. This policy applies to every generated training command.
            self.assertEqual(command.count('--router-disable-retries'), 1)

    def test_local_ray_lifetime_uses_owned_cluster_for_cleanup_even_after_driver_failure(self):
        import os
        from uenv.bridge.integrations.slime import jobs
        ray = Mock()
        ray.is_initialized.return_value = False
        def init(**kwargs):
            self.assertEqual(os.environ['TENSORBOARD_DIR'], '/private/training/events')
            return NS(address_info={'address':'127.0.0.1:12345'})
        ray.init.side_effect = init
        ray.get_runtime_context.return_value = NS(gcs_address='127.0.0.1:12345')
        previous = os.environ.get('TENSORBOARD_DIR')
        with patch.dict(sys.modules, {'ray': ray}), patch('subprocess.run') as cleanup:
            with self.assertRaisesRegex(RuntimeError, 'native failure'):
                with jobs.local_runtime(Path('/private/training')) as environment:
                    self.assertEqual(environment, {'RAY_ADDRESS':'127.0.0.1:12345'})
                    ray.is_initialized.return_value = True
                    jobs.cleanup_local(Path('/private/training'))
                    self.assertEqual(cleanup.call_args.kwargs['env']['RAY_ADDRESS'], '127.0.0.1:12345')
                    ray.shutdown.assert_not_called()
                    raise RuntimeError('native failure')
            ray.init.assert_called_once_with(address='local', include_dashboard=False)
            ray.shutdown.assert_called_once_with()
            self.assertEqual(os.environ.get('TENSORBOARD_DIR'), previous)
            with self.assertRaisesRegex(ValueError, 'LOCAL_TRAINING_REQUIRES_OWN_RAY_RUNTIME'):
                with jobs.local_runtime(Path('/private/other')):
                    self.fail('must not take over an already initialized runtime')
            ray.shutdown.assert_called_once_with()

    def test_metrics_keep_real_rewards_and_count_only_completed_native_updates(self):
        from uenv.bridge.integrations.slime.jobs import metric_summary
        self.assertEqual(metric_summary({'step':0,'data':{'rollout/rewards':0.0}}), {'step':0})
        self.assertEqual(metric_summary({'step':3,'data':{'rollout/raw_reward':0.25,
            'rollout/rewards':0.0,'train/pg_loss':-0.02,'train/grad_norm':1.5}}),
            {'step':4,'mean_reward':0.25,'loss':-0.02})
        self.assertEqual(metric_summary({'step':0,'data':{'train/grad_norm':0.0}}), {'step':1})

    def test_explicit_default_framework_retry_preserves_historical_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SubmissionJournal(directory, "http://server")
            try:
                original = {"run": {"model": "fixed"}, "trainer": {}, "mode": "sync"}
                journal.begin_operation("training-old", "training", "original-fingerprint", original)
                current, created = journal.begin_operation("training-old", "training", "new-fingerprint",
                                                          {**original, "framework": "verl"})
                self.assertFalse(created)
                self.assertEqual(journal.operation_request("training-old"), ("training", original))
                self.assertFalse(journal.begin_operation("training-old", "training", "original-fingerprint", original)[1])
                for change in ({"framework": "slime"}, {"framework": "verl", "mode": "async"}):
                    with self.assertRaises(FileExistsError):
                        journal.begin_operation("training-old", "training", "changed", {**original, **change})
            finally:
                journal.close()

    def test_cli_file_paths_resolve_against_each_authored_file(self):
        from uenv.bridge.training_configuration import load_training_files
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runs").mkdir(); (root / "recipes").mkdir()
            run = task_config(); run["model"]["model_id"] = "../model"
            validation = deepcopy(run); validation["dataset"]["split"] = "test"
            trainer = configuration.load_template("sync")
            trainer["slime"]["hf_checkpoint"] = "../model"
            trainer["uenv"].update(validation_run=validation, tls={"cert":"tls/cert.pem","key":"tls/key.pem"})
            run_path, trainer_path = root / "runs/run.yaml", root / "recipes/trainer.yaml"
            run_path.write_text(yaml.safe_dump(run)); trainer_path.write_text(yaml.safe_dump(trainer))
            actual_run, actual_trainer = load_training_files(run_path, trainer_path, framework="slime")
            self.assertEqual(actual_run["model"]["model_id"], str(root / "model"))
            self.assertEqual(actual_trainer["slime"]["hf_checkpoint"], str(root / "model"))
            self.assertEqual(actual_trainer["uenv"]["validation_run"]["model"]["model_id"], str(root / "model"))
            self.assertEqual(actual_trainer["uenv"]["tls"]["cert"], str(root / "recipes/tls/cert.pem"))
            self.assertEqual(yaml.safe_load(run_path.read_text()), run)

    def test_prepared_run_restores_exact_dataset_metadata_before_client_creation(self):
        from types import ModuleType
        tokenizer_module = ModuleType("slime.utils.processing_utils")
        tokenizer_module.load_tokenizer = lambda *args, **kwargs: NS(
            is_fast=True, chat_template="template", special_tokens_map={},
            backend_tokenizer=NS(to_str=lambda:"vocabulary"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authored = task_config(); authored.pop("dataset")
            paths = {}
            identities = {}
            for partition in ("train", "validation"):
                target=root/partition; target.mkdir()
                identity={"id":"existing-data","revision":"fixed","split":partition,"subset":""}
                identities[partition]=identity
                (target/"samples.jsonl").write_text(json.dumps({"task":{"dataset":identity,"sample_id":"one"}})+"\n")
                paths[partition]=str(target/"train.yaml")
                (target/"train.yaml").write_text(yaml.safe_dump(authored))
            def resolve(value, hub, registry):
                self.assertIn(value["dataset"],list(identities.values()))
                return value, "resolved-publication-index"
            args=NS(hf_checkpoint="model",uenv={"run_spec_path":paths["train"],
                "validation_run_spec_path":paths["validation"],"client_config":"client.yaml","output_dir":directory})
            with patch.dict(sys.modules,{"slime":ModuleType("slime"),"slime.utils":ModuleType("slime.utils"),
                    "slime.utils.processing_utils":tokenizer_module}),\
                 patch.object(rollout,"load_client_settings",return_value=NS(platform=False,hub="http://hub")),\
                 patch.object(rollout,"HubClient"),patch.object(rollout,"resolve_hub_run",side_effect=resolve):
                prepared=rollout.Preparation(args)
            self.assertEqual(prepared.indices,{"train":"resolved-publication-index","validation":"resolved-publication-index"})

    def test_validation_is_extracted_without_mutation_and_required(self):
        run = task_config()
        validation = deepcopy(run)
        validation["dataset"]["split"] = "test"
        cfg = configuration.load_template("sync")
        cfg["slime"]["hf_checkpoint"] = run["model"]["model_id"]
        cfg["uenv"]["validation_run"] = validation
        original = deepcopy(cfg)
        request = launch_request(run, cfg)
        self.assertNotIn("validation_run", request["trainer"]["uenv"])
        self.assertEqual(configuration.validate_config({}, request)["model_recipe"], "qwen2.5-0.5B")
        self.assertEqual(cfg, original)
        request.pop("validation_run")
        with self.assertRaisesRegex(ValueError, "HELD_OUT_VALIDATION_INPUT_REQUIRED"):
            configuration.validate_config({}, request)

    def test_invalid_modes_identity_budgets_and_native_hooks_are_rejected(self):
        run = task_config()
        validation = deepcopy(run); validation["dataset"]["split"] = "test"
        cfg = configuration.load_template("sync"); cfg["slime"]["hf_checkpoint"] = run["model"]["model_id"]
        body = {"run":run, "trainer":cfg, "mode":"sync", "validation_run":validation}
        for mutate in (
            lambda b: b.update(mode="async"),
            lambda b: b["trainer"]["slime"].update(hf_checkpoint="wrong"),
            lambda b: b["trainer"]["slime"].update(global_batch_size=16),
            lambda b: b["trainer"]["slime"].update(custom_generate_function_path="arbitrary.code"),
            lambda b: b["trainer"]["slime"].update(rollout_max_response_len=1),
            lambda b: b.update(validation_run=deepcopy(run)),
        ):
            changed = deepcopy(body); mutate(changed)
            with self.subTest(changed=changed["mode"]), self.assertRaises(ValueError):
                configuration.validate_config({}, changed)
        with self.assertRaises(ValueError): get_framework("arbitrary.module")

    def test_projection_keeps_private_data_out_and_checks_partition_and_input_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "samples.jsonl"
            row = {"task":{"sample_id":"one"}, "private_data":{"answer":"secret"}}
            source.write_text(json.dumps(row) + "\n")
            projection = root / "projection.jsonl"
            self.assertEqual(dataset.project(source, projection, partition="train"), 1)
            text = projection.read_text(); self.assertNotIn("secret", text)
            sample = NS(metadata=json.loads(text)["metadata"])
            partitions = {"train":PreparedTrainingInput(source)}
            self.assertEqual(dataset.read_sample(partitions, sample), row)
            with self.assertRaisesRegex(ValueError, "PARTITION_MISMATCH"):
                dataset.read_sample(partitions, sample, evaluation=True)
            source.write_text(json.dumps({"task":{"sample_id":"changed"}}) + "\n")
            with self.assertRaisesRegex(ValueError, "INPUT_CHANGED"):
                dataset.read_sample(partitions, sample)

    def test_execution_binding_survives_changed_defaults_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SubmissionJournal(directory, "http://server")
            identity = {"settings":{"release_directory":"/release", "training":{"python":"/old/python", "ray_endpoint":"http://old:8265", "shared_directory":"/old/jobs"}}, "hub":"http://hub"}
            journal.bind_management(identity)
            binding = {"python":"/old/python", "ray_endpoint":"http://old:8265"}
            journal.begin_operation("training-one", "training", "fingerprint", {"framework":"slime"}, training_environment=binding)
            changed = deepcopy(identity); changed["settings"]["training"]["ray_endpoint"] = "http://new:8265"
            journal.bind_management(changed)
            self.assertEqual(journal.training_environment("training-one"), binding)
            journal.close()
            journal = SubmissionJournal(directory, "http://server")
            try:
                journal.bind_management(changed)
                self.assertEqual(journal.training_environment("training-one"), binding)
                with self.assertRaises(FileExistsError):
                    journal.begin_operation("training-one", "training", "different", {})
            finally:
                journal.close()


class SamplingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tokenizer = NS(is_fast=True, chat_template="template", special_tokens_map={},
            backend_tokenizer=NS(to_str=lambda:"vocabulary"),
            apply_chat_template=Mock(return_value=[10,11]), decode=Mock(return_value="answer"))
        self.identity = tokenizer_identity(self.tokenizer, identifier="tokenizers/slime")
        self.args = NS(hf_checkpoint="model", sglang_router_ip="localhost", sglang_router_port=1234,
                       uenv={"prompt_length":8}, rollout_max_response_len=8)
        self.output = {"meta_info":{"weight_version":"3", "output_token_logprobs":[[-.2,12],[-.3,13]],
            "completion_tokens":2, "finish_reason":{"type":"stop"}}}
        self.post = AsyncMock(return_value=self.output)
        self.get = AsyncMock(return_value={'workers': [{'url': 'http://engine-one'}, {'url': 'http://engine-two/'}]})
        self.sampler = SlimeSampler(self.args, self.tokenizer, self.identity,
            {"temperature":1.0,"top_p":1.0}, post=self.post, get=self.get)
        self.request = {"model":"model", "messages":[{"role":"user","content":"question"}],
                        "temperature":1.0,"top_p":1.0,"max_tokens":4,"seed":7}

    async def test_preserves_actual_tokens_probabilities_version_and_group_identity(self):
        response = await self.sampler.generate(self.request)
        payload = self.post.call_args.args[1]
        self.assertEqual(payload["input_ids"], [10,11])
        self.assertEqual(payload["sampling_params"]["sampling_seed"], 7)
        self.assertEqual(response["output_token_ids"], [12,13])
        self.assertEqual(response["output_logprobs"], [-.2,-.3])
        sample = NS(metadata={"uenv_input":{"row":0}}, group_index=5, index=7,
                    Status=NS(COMPLETED="completed",TRUNCATED="truncated"))
        result = dict(run_id="run",episode_id="episode",attempt_id="attempt",dataset={},sample_id="one",
                      score={"reward":0.0,"status":"ok"},trajectory_ref={})
        actual = to_sample(sample, result, [{**response,"generation_id":"g","finish_reason":"stop"}], self.tokenizer)
        self.assertIs(actual, sample)
        self.assertEqual((actual.group_index,actual.index), (5,7))
        self.assertEqual(actual.tokens,[10,11,12,13])
        self.assertEqual(actual.reward,0.0)
        self.assertEqual(actual.weight_versions,["3"])
        await self.sampler.close()
        self.assertEqual(self.post.await_count,1)

    async def test_uncertain_delivery_and_cancellation_abort_only_owned_request(self):
        self.post.side_effect = [asyncio.CancelledError(), {}, {}]
        with self.assertRaises(asyncio.CancelledError):
            await self.sampler.generate(self.request)
        request_id = self.post.call_args.args[1]["rid"]
        await self.sampler.close()
        self.get.assert_awaited_once_with('http://localhost:1234/workers', timeout=5)
        self.assertEqual({call.args[0] for call in self.post.await_args_list[1:]},
                         {'http://engine-one/abort_request', 'http://engine-two/abort_request'})
        for call in self.post.await_args_list[1:]:
            self.assertEqual(call.args[1], {'rid':request_id})
            self.assertEqual(call.kwargs, {'max_retries':1, 'timeout':5})
        self.assertFalse(self.sampler.active)

    async def test_unconfirmed_engine_abort_keeps_owned_request_for_cleanup(self):
        self.sampler.active.add('owned-rid')
        self.post.side_effect = [RuntimeError('engine unavailable'), {}]
        with self.assertRaisesRegex(RuntimeError, 'SLIME_REQUEST_CANCELLATION_UNCONFIRMED'):
            await self.sampler.close()
        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(self.sampler.active, {'owned-rid'})
        self.post.side_effect = None
        await self.sampler.close()
        self.assertFalse(self.sampler.active)

    async def test_missing_engine_discovery_cannot_confirm_cancellation(self):
        self.sampler.active.add('owned-rid')
        self.get.return_value = {'workers':[]}
        with self.assertRaisesRegex(RuntimeError, 'SLIME_REQUEST_CANCELLATION_UNCONFIRMED'):
            await self.sampler.close()
        self.post.assert_not_awaited()
        self.assertEqual(self.sampler.active, {'owned-rid'})

    async def test_generation_finishing_during_abort_keeps_cleanup_idempotent(self):
        response = asyncio.get_running_loop().create_future()
        async def post(url, payload, **kwargs):
            if url.endswith('/generate'):
                return await response
            if not response.done():
                response.set_result(self.output)
            await asyncio.sleep(0)
            return {}
        self.sampler.post = post
        generating = asyncio.create_task(self.sampler.generate(self.request))
        await asyncio.sleep(0)
        await self.sampler.close()
        self.assertEqual((await generating)['output_token_ids'], [12,13])
        self.assertFalse(self.sampler.active)

    async def test_missing_version_and_invalid_probabilities_fail(self):
        for change in ({"weight_version":None}, {"weight_version":"step-three"},
                       {"output_token_logprobs":[[float("nan"),12]],"completion_tokens":1},
                       {"completion_tokens":3}):
            self.post.return_value = {"meta_info":{**self.output["meta_info"],**change}}
            with self.assertRaises(ValueError): await self.sampler.generate(self.request)

    async def test_budget_and_sampling_conflicts_do_not_call_model(self):
        for change in ({"max_tokens":20}, {"model":"other"}, {"temperature":0.2}, {"tools":[{}]}):
            with self.assertRaises(ValueError): await self.sampler.generate({**self.request,**change})
        self.post.assert_not_awaited()


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_closes_before_sampler_gateway_and_client_on_success_and_error(self):
        for fail in (False,True):
            events=[]
            gateway=NS(start=AsyncMock(return_value="http://127.0.0.1:9001/v1"),
                       close=AsyncMock(side_effect=lambda:events.append("gateway")))
            sampler=NS(generate=AsyncMock(), close=AsyncMock(side_effect=lambda:events.append("sampler")))
            client=NS(management=NS(register_run=Mock()),close=Mock(side_effect=lambda:events.append("client")))
            template={"dataset_package":{},"model":{"endpoint":"old","generation":{}},"dataset":{}}
            preparation=NS(connection=NS(platform=False,server="http://server"),registry=object(),
                indices={"train":None},rows={},templates={"train":template},tls=None,
                identity={"id":"tokenizer"},tokenizer=object())
            args=NS(hf_checkpoint="model",uenv={"listen_host":"127.0.0.1","advertise_host":"localhost",
                    "training_id":"training-one","timeout":5})
            async def batch(*args,**kwargs):
                try:
                    if fail: raise RuntimeError("task failed")
                    yield ({},[])
                finally: events.append("batch")
            rollout._preparations.clear()
            with patch.object(rollout,"Preparation",return_value=preparation),\
                 patch.object(rollout,"read_sample",return_value={"task":{"dataset":{}}}),\
                 patch.object(rollout,"SlimeSampler",return_value=sampler),\
                 patch.object(rollout,"ModelGateway",return_value=gateway),\
                 patch.object(rollout,"UEnvClient",return_value=client),\
                 patch.object(rollout,"iter_training_batch",batch),\
                 patch.object(rollout,"to_sample",return_value="sample"):
                if fail:
                    with self.assertRaisesRegex(RuntimeError,"task failed"):
                        await rollout.generate(args,object(),{"temperature":1,"top_p":1})
                else:
                    self.assertEqual(await rollout.generate(args,object(),{"temperature":1,"top_p":1}),"sample")
            self.assertEqual(events,["batch","sampler","gateway","client"])


if __name__ == "__main__":
    unittest.main()
