"""One connection source across installed commands, direct CLI and examples."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from uenv.bridge.client_settings import load_client_settings
from uenv.bridge.commands import main
from uenv.bridge.cli import main as run
from uenv.bridge.evaluation import evaluate_prepared

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deploy.installer.node as deploy


class ClientSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "client.yaml"
        self.config.write_text("server: http://localhost:19100\nhub: https://hub.example\n")

    def test_explicit_file_never_merges_environment_or_default(self):
        with patch.dict(os.environ, {"UENV_ENDPOINT": "http://wrong", "UENV_HUB_URL": "http://wrong"}), \
             patch("uenv.bridge.client_settings.default_config_path", side_effect=AssertionError):
            settings = load_client_settings(self.config)
            self.assertEqual(settings.server, "http://localhost:19100")
            self.assertEqual(settings.hub, "https://hub.example")
            for text in ("server: [", "server: http://other\n", "server: null\nhub: http://other\n", "[]", "server: a\nhub: b\nwork_dir: c\n"):
                self.config.write_text(text)
                with self.assertRaises(ValueError): load_client_settings(self.config)

    def test_missing_file_and_mixed_sources_fail_without_fallback(self):
        with self.assertRaises(ValueError): load_client_settings(self.root / "missing.yaml")
        with self.assertRaises(ValueError): load_client_settings(self.config, server="http://other")
        with self.assertRaises(ValueError): load_client_settings(server="http://other")
        self.assertEqual(load_client_settings(server="http://other", require_hub=False).server, "http://other")

    def test_training_two_yaml_command_extracts_validation_without_changing_files(self):
        import yaml
        self.config.write_text("server: http://server\nhub: http://hub\nmanagement: https://web.example\n")
        task = {'purpose':'training', 'dataset':{'id':'data','split':'train'}}
        validation = {**task, 'dataset':{'id':'data','split':'test'}}
        recipe = {'uenv':{'validation_run':validation,'timeout':900}, 'trainer':{'n_gpus_per_node':1}}
        task_path, recipe_path = self.root/'train.yaml', self.root/'trainer.yaml'
        task_path.write_text(yaml.safe_dump(task)); recipe_path.write_text(yaml.safe_dump(recipe))
        before = (task_path.read_bytes(), recipe_path.read_bytes())
        with patch('uenv.bridge.management_gateway.ManagementGatewayClient.request', return_value={'id':'training-example'}) as request, redirect_stdout(io.StringIO()):
            main(['--config',str(self.config),'training','start','--id','training-example',
                  '--run',str(task_path),'--trainer',str(recipe_path),'--name','my training'])
        self.assertEqual(request.call_args.args, ('/trainings', {'run':task, 'trainer':{
            'uenv':{'timeout':900}, 'trainer':{'n_gpus_per_node':1}}, 'mode':'sync',
            'validation_run':validation, 'name':'my training'}))
        self.assertEqual(request.call_args.kwargs, {'identifier':'training-example'})
        self.assertEqual((task_path.read_bytes(),recipe_path.read_bytes()),before)

    def test_installed_interpreter_uses_its_own_configuration(self):
        venv = self.root / "nondefault-install/release/venv"
        venv.mkdir(parents=True)
        (venv / "uenv-client.yaml").symlink_to(self.config)
        with patch("uenv.bridge.client_settings.sys.prefix", str(venv)):
            self.assertEqual(load_client_settings().hub, "https://hub.example")
            self.config.unlink()
            with self.assertRaises(ValueError): load_client_settings()

    def test_top_level_and_direct_commands_share_status_and_cancel(self):
        for entry, prefix in ((main, ["--config", str(self.config), "run"]), (run, ["--config", str(self.config)])):
            for action, method in (("--status", "run_status"), ("--cancel-run", "stop")):
                instance=Mock()
                target=instance.management if method=="stop" else instance
                getattr(target, method).return_value={"completed": 1}
                with patch("uenv.bridge.cli.UEnvClient") as client, redirect_stdout(io.StringIO()):
                    client.return_value.__enter__.return_value=instance
                    entry([*prefix, action, "run-id"])
                    client.assert_called_once_with("http://localhost:19100")
                    getattr(target, method).assert_called_once_with(*(("run","run-id") if method=="stop" else ("run-id",)))

    def test_export_uses_same_config_and_creates_output_parent(self):
        results=self.root/'results.jsonl';results.write_text('')
        output=self.root/'new-parent/archive'
        with patch('uenv.bridge.client.UEnvClient') as client, redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--config',str(self.config),'export','--results',str(results),'--output',str(output)]),0)
            self.assertEqual(client.call_args.args, ('http://localhost:19100',))
            self.assertEqual(client.call_args.kwargs['hub'].origin.geturl(), 'https://hub.example')
        self.assertEqual(json.loads((output/'index.json').read_text())['exit_code'],0)

    def test_management_rejects_submission_options(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            run(['--endpoint','http://server','--hub-endpoint','http://hub','--status','id'])
        self.assertEqual(error.exception.code,2)

    def test_evaluation_creates_parent_but_never_overwrites_results(self):
        client=Mock()
        client.submit_prepared.side_effect = lambda chunk: {"batch_id": chunk["batch_id"],
            "episode_ids": [e["episode_id"] for e in chunk["episodes"]]}
        client.results.return_value=[{'sequence':1,'result':{'episode_id':'episode','run_id':'run','sample_id':'one','dataset':{},'execution_status':'completed','score':{'status':'ok','reward':0}}}]
        prepared={'batch_id':'batch','run_spec':{'run_id':'run'},'episodes':[{'episode_id':'episode','task':{'sample_id':'one','dataset':{}}}]}
        output=self.root/'nested/results.jsonl'
        result=evaluate_prepared(client,prepared,output=output)
        self.assertEqual(result['episodes'],1)
        original=output.read_bytes();client.reset_mock()
        with self.assertRaises(FileExistsError): evaluate_prepared(client,prepared,output=output)
        client.submit_prepared.assert_not_called()
        self.assertEqual(output.read_bytes(),original)

    def test_default_evaluation_waits_past_ten_minutes_and_submits_later_batches(self):
        from types import SimpleNamespace, MethodType
        from uenv.bridge.client import UEnvClient
        prepared = {"batch_id": "batch", "run_spec": {"run_id": "run"}, "episodes": [
            {"episode_id": str(i), "task": {"sample_id": str(i), "dataset": {"id": "example", "revision": "v1", "split": "test", "subset": ""}}} for i in range(2)]}
        submitted, polls = [], []
        def results(*args, **kwargs):
            polls.append(True)
            if len(polls) % 2:
                return []
            episode = submitted[-1]["episodes"][0]
            return [{"sequence": 1, "result": {"episode_id": episode["episode_id"],
                "dataset":episode["task"]["dataset"],"sample_id":episode["task"]["sample_id"], "run_id": "run", "execution_status": "completed"}}]
        def submit(chunk):
            submitted.append(chunk)
            return {"batch_id": chunk["batch_id"], "episode_ids": [e["episode_id"] for e in chunk["episodes"]]}
        client = SimpleNamespace(registry=Mock(), submit_prepared=submit, results=results)
        client.iter_results = MethodType(UEnvClient.iter_results, client)
        with patch("uenv.bridge.client.time.monotonic", side_effect=[0, 601, 1202, 1803]), \
             patch("uenv.bridge.client.time.sleep"), redirect_stdout(io.StringIO()):
            summary = evaluate_prepared(client, prepared, batch_size=1)
        self.assertEqual(summary["episodes"], 2)
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(len(submitted), 2)

    def test_result_reader_keeps_repeated_samples_separate_and_checks_dataset(self):
        from copy import deepcopy
        from uenv.bridge.client import UEnvClient
        dataset = dict(id="example", revision="v1", split="test", subset="")
        task = dict(dataset=dataset, sample_id="one")
        prepared = dict(run_spec=dict(run_id="run"), episodes=[
            dict(episode_id=episode, task=deepcopy(task)) for episode in ("first", "second")])
        records = [dict(sequence=i, result=dict(run_id="run", episode_id=episode,
            dataset=deepcopy(dataset), sample_id="one"))
            for i, episode in enumerate(("first", "second"), 1)]
        client = Mock()
        client.results.return_value = records
        self.assertEqual([r["episode_id"] for r in UEnvClient.iter_results(client, prepared)],
                         ["first", "second"])
        for field in ("id", "revision", "split", "subset"):
            with self.subTest(field=field):
                wrong = deepcopy(records)
                wrong[0]["result"]["dataset"][field] = "other"
                client.results.return_value = wrong
                with self.assertRaisesRegex(ValueError, "Result identity"):
                    list(UEnvClient.iter_results(client, prepared))

    def test_result_wait_keeps_explicit_timeout_and_interruption(self):
        from types import SimpleNamespace
        from uenv.bridge.client import UEnvClient
        client = SimpleNamespace(registry=Mock(), results=Mock(return_value=[]))
        prepared = {"run_spec": {"run_id": "run"}, "episodes": [{"episode_id": "one"}]}
        with patch("uenv.bridge.client.time.monotonic", side_effect=[0, 601]):
            with self.assertRaisesRegex(TimeoutError, "execution was not cancelled"):
                list(UEnvClient.iter_results(client, prepared, timeout=600))
        with self.assertRaises(InterruptedError):
            list(UEnvClient.iter_results(client, prepared, timeout=None, stop_event=SimpleNamespace(is_set=lambda: True)))
        client.results.assert_not_called()

    def test_run_receipt_is_flushed_before_results_in_both_modes(self):
        from types import MethodType
        from uenv.bridge.client import UEnvClient

        class FlushedOutput(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushed = []

            def flush(self):
                self.flushed.append(self.getvalue())
                super().flush()

        config = self.root / "run.yaml"
        config.write_text('{"dataset": {}}')
        prepared = {"batch_id": "batch", "run_spec": {"run_id": "run-now"},
                    "episodes": [{"episode_id": eid,"task":{"sample_id":eid,"dataset":{}}} for eid in ("one","two")]}
        for wait, output in ((False, False), (True, False), (True, True)):
            with self.subTest(wait=wait, output=output):
                stdout, stderr = FlushedOutput(), FlushedOutput()
                client = Mock()
                client.prepare_hub.return_value = prepared
                client.submit_prepared.side_effect = lambda chunk: {
                    "batch_id": chunk["batch_id"],
                    "episode_ids": [item["episode_id"] for item in chunk["episodes"]]}
                client.evaluate_prepared = MethodType(UEnvClient.evaluate_prepared, client)

                def results(run_id, after_sequence=0):
                    # The receipt must already be visible even while no result exists.
                    self.assertTrue(stderr.flushed)
                    notices = [json.loads(line) for line in stderr.getvalue().splitlines()]
                    self.assertEqual(len(notices), 1)
                    self.assertEqual(notices[0]["run_id"], "run-now")
                    self.assertEqual(notices[0]["receipt"]["episode_ids"], ["one"])
                    for i,item in enumerate(prepared["episodes"], 1):
                        if i > after_sequence:
                            yield {"sequence":i,"result":{"run_id":run_id,"episode_id":item["episode_id"],
                                **item["task"], "execution_status":"completed"}}

                client.results.side_effect = results
                arguments = ["--config", str(self.config), "run", "--direct", "--run", str(config)]
                if wait:
                    arguments += ["--wait", "--batch-size", "1"]
                result_file = self.root / "evaluated.jsonl"
                if output:
                    arguments += ["--output", str(result_file)]
                with patch("uenv.bridge.cli.UEnvClient") as constructor, \
                     redirect_stdout(stdout), redirect_stderr(stderr):
                    constructor.return_value.__enter__.return_value = client
                    status = main(arguments)
                if wait:
                    self.assertEqual(status, 0)
                    records = [json.loads(line) for line in stderr.getvalue().splitlines()]
                    self.assertEqual(len([row for row in records if "receipt" in row]), 1)
                    self.assertEqual(records[-1]["episodes"], 2)
                    raw = result_file.read_text() if output else stdout.getvalue()
                    rows = [json.loads(line) for line in raw.splitlines()]
                    self.assertEqual([row["episode_id"] for row in rows], ["one", "two"])
                    self.assertTrue(all("receipt" not in row for row in rows))
                    self.assertEqual(client.submit_prepared.call_count, 2)
                    if output:
                        self.assertEqual(stdout.getvalue(), "")
                else:
                    self.assertTrue(stdout.flushed)
                    self.assertEqual(json.loads(stdout.getvalue())["run_id"], "run-now")
                    self.assertEqual(stderr.getvalue(), "")
                    client.iter_results.assert_not_called()
                    client.submit_prepared.assert_called_once_with(prepared)

    def test_rejected_run_does_not_print_a_submission_receipt(self):
        from types import MethodType
        from uenv.bridge.client import UEnvClient
        config = self.root / "rejected.yaml"
        config.write_text('{"dataset": {}}')
        prepared = {"batch_id": "batch", "run_spec": {"run_id": "rejected"},
                    "episodes": [{"episode_id": "one"}]}
        for wait in (False, True):
            with self.subTest(wait=wait):
                client = Mock()
                client.prepare_hub.return_value = prepared
                client.submit_prepared.side_effect = RuntimeError("submission rejected")
                client.evaluate_prepared = MethodType(UEnvClient.evaluate_prepared, client)
                stdout, stderr = io.StringIO(), io.StringIO()
                arguments = ["--config", str(self.config), "run", "--direct", "--run", str(config)]
                if wait:
                    arguments.append("--wait")
                with patch("uenv.bridge.cli.UEnvClient") as constructor, \
                     redirect_stdout(stdout), redirect_stderr(stderr):
                    constructor.return_value.__enter__.return_value = client
                    with self.assertRaisesRegex(RuntimeError, "submission rejected"):
                        main(arguments)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), "")
                client.iter_results.assert_not_called()

    def test_python_evaluation_example_uses_the_public_wait_policy(self):
        import runpy
        from types import MethodType
        from uenv.bridge.client import UEnvClient
        (self.root / "config").mkdir()
        (self.root / "config/evaluation.yaml").write_text("{}")
        prepared = {"batch_id": "batch", "run_spec": {"run_id": "run", "purpose": "evaluation",
                    "dataset_package": {"id": "datasets/example", "version": "1.0.0"},
                    "limits": {"total_timeout_ms": 600000}},
                    "episodes": [{"episode_id": "one", "task": {"sample_id": "task", "dataset": {"id": "example", "revision": "v1", "split": "test", "subset": ""}}}]}
        client = Mock()
        from uenv.bridge.management_client import run_registration
        client.management.get.return_value = {"target": {"kind": "run", "id": "run"},
            "run": run_registration(prepared), "stop_requested": False}
        client.prepare_hub.return_value = prepared
        client.results.return_value = [{"sequence": 1, "result": {"episode_id": "one",
            "sample_id": "task", "dataset": {"id": "example", "revision": "v1", "split": "test", "subset": ""}, "run_id": "run", "execution_status": "completed"}}]
        client.iter_results = MethodType(UEnvClient.iter_results, client)
        client.evaluate_prepared = lambda request, **kwargs: evaluate_prepared(client, request, **kwargs)
        with patch("uenv.bridge.UEnvClient") as constructor, \
             patch("uenv.bridge.management_gateway.ManagementGatewayClient") as gateway, \
             patch("sys.argv", ["evaluate.py", "--directory", str(self.root), "--config", str(self.config)]), \
             patch("uenv.bridge.client.time.monotonic", side_effect=[0, 0, 601]), redirect_stdout(io.StringIO()):
            constructor.return_value.__enter__.return_value = client
            gateway.return_value.registry = client.registry
            gateway.return_value.management = client.management
            gateway.return_value.results = client.results
            gateway.return_value.run_status = client.run_status
            runpy.run_path(str(ROOT / "examples/scripts/evaluate.py"), run_name="__main__")
        result = json.loads((self.root / "results/evaluation-python.jsonl").read_text())
        self.assertEqual(result["execution_status"], "completed")
        gateway.return_value.submit_prepared.assert_called_once_with(prepared,batch_size=100)
        client.submit_prepared.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux', 'Installed Linux filesystem semantics')
class InstalledClientConfigurationTests(unittest.TestCase):
    def test_configuration_follows_active_generation_and_detects_edits(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary);release=home/'releases/version';(release/'venv').mkdir(parents=True)
            first=home/'generations/first';second=home/'generations/second'
            settings={'client':{'server':'http://server:19100','hub':'http://hub:19120'}}
            with patch.object(deploy,'load_configurations',return_value=({},{})):
                deploy.build_configuration(home,release,first,settings,{})
                deploy.switch_link(home/'config',first/'config')
                self.assertEqual((first/'config/client.yaml').stat().st_mode & 0o777,0o644)
                with patch('uenv.bridge.client_settings.sys.prefix',str(release/'venv')):
                    self.assertEqual(load_client_settings().server,'http://server:19100')
                    changed={'client':{'server':'http://new:19100','hub':'http://newhub:19120'}}
                    deploy.build_configuration(home,release,second,changed,{})
                    deploy.switch_link(home/'config',second/'config')
                    self.assertEqual(load_client_settings().hub,'http://newhub:19120')
                    deploy.switch_link(home/'config',first/'config')
                    self.assertEqual(load_client_settings().hub,'http://hub:19120')
            state={'configuration_hashes':deploy.configuration_hashes(first)}
            (first/'config/client.yaml').write_text('server: http://user\nhub: http://hub\n')
            with self.assertRaisesRegex(ValueError,'User-modified'):deploy.check_configuration(state)

    def test_public_command_is_idempotent_and_preserves_other_installations(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary)/'home';commands=Path(temporary)/'bin'
            with patch.object(deploy,'COMMAND_DIRECTORY',commands):
                deploy.publish_client_command(home)
                deploy.publish_client_command(home)
                self.assertEqual((commands/'uenv').readlink(),home/'current/bin/uenv')
                with self.assertRaisesRegex(ValueError,'Existing command retained'):
                    deploy.publish_client_command(Path(temporary)/'other')
                (commands/'uenv').unlink();(commands/'uenv').write_text('unrelated executable')
                with self.assertRaises(ValueError):deploy.publish_client_command(home)
                self.assertEqual((commands/'uenv').read_text(),'unrelated executable')

    def test_shared_command_survives_peer_and_owner_uninstallation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = root / 'units'; units.mkdir()
            commands = root / 'bin'

            def installed(name):
                home = root / name
                release = home / 'releases/v1'
                (release / 'bin').mkdir(parents=True)
                (release / 'bin/uenv').write_text('#!/bin/sh\nprintf "' + name + '\\n"\n')
                (release / 'bin/uenv').chmod(0o755)
                (release / 'venv').mkdir()
                generation = home / 'generations/first'
                settings = {'client': {'server': 'http://server:19100', 'hub': 'http://hub:19120'}}
                with patch.object(deploy, 'load_configurations', return_value=({}, {})):
                    deploy.build_configuration(home, release, generation, settings, {})
                deploy.switch_link(home / 'config', generation / 'config')
                (home / 'current').symlink_to(release)
                unit = units / ('uenv-' + name + '-worker.service')
                unit.write_text('[Service]\nEnvironment=UENV_INSTALL_ROOT=' + str(home) + '\n')
                state = {'active': {'release': str(release)}, 'settings': {'client': {'server': 'server', 'hub': 'hub'}},
                         'units': {'worker': unit.name}, 'unit_hashes': {unit.name: deploy.file_digest(unit)}}
                (home / 'deployment-state.json').write_text(json.dumps(state))
                return home, unit

            first, first_unit = installed('first')
            second, second_unit = installed('second')
            third, third_unit = installed('third')
            import subprocess
            with patch.object(deploy, 'COMMAND_DIRECTORY', commands), patch.object(deploy, 'UNIT_DIRECTORY', units):
                for home in (first, second, third, second):
                    deploy.publish_client_command(home)
                    deploy.check_client_command(home)
                self.assertEqual(subprocess.check_output([commands/'uenv'], text=True), 'first\n')
                # The actual uninstall removes the owning units before commands.
                second_unit.unlink()
                deploy.remove_client_command(second)
                self.assertEqual((commands/'uenv').readlink(), first/'current/bin/uenv')
                first_unit.unlink()
                deploy.remove_client_command(first)
                self.assertEqual(subprocess.check_output([commands/'uenv'], text=True), 'third\n')
                third_unit.unlink()
                deploy.remove_client_command(third)
                self.assertFalse((commands/'uenv').is_symlink())
                deploy.remove_client_command(third)

    def test_shared_command_does_not_trust_changed_or_missing_installations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); commands=root/'bin'; commands.mkdir()
            units=root/'units'; units.mkdir()
            home=root/'owner'; home.mkdir()
            unit=units/'uenv-owner-worker.service'
            unit.write_text('[Service]\nEnvironment=UENV_INSTALL_ROOT='+str(home)+'\n')
            state={'active':None, 'settings':{'client':{}}, 'units':{'worker':unit.name}, 'unit_hashes':{}}
            (home/'deployment-state.json').write_text(json.dumps(state))
            entry=commands/'uenv'; entry.symlink_to(home/'current/bin/uenv')
            with patch.object(deploy,'COMMAND_DIRECTORY',commands), patch.object(deploy,'UNIT_DIRECTORY',units):
                with self.assertRaisesRegex(ValueError,'Existing command retained'):
                    deploy.publish_client_command(root/'new')
                deploy.remove_client_command(root/'new')
                self.assertEqual(entry.readlink(),home/'current/bin/uenv')
                release=home/'releases/v1';(release/'bin').mkdir(parents=True)
                (release/'bin/uenv').write_text('client')
                (release/'venv').mkdir()
                (release/'venv/uenv-client.yaml').write_text('server: http://server\nhub: http://hub\n')
                (home/'current').symlink_to(release)
                state.update(active={'release':str(release)},settings={'client':{'server':'server','hub':'hub'}},
                             unit_hashes={unit.name:deploy.file_digest(unit)})
                (home/'deployment-state.json').write_text(json.dumps(state))
                deploy.publish_client_command(root/'new')
                unit.write_text(unit.read_text()+'# edited outside the installer\n')
                with self.assertRaisesRegex(ValueError,'Existing command retained'):
                    deploy.publish_client_command(root/'new')


if __name__ == '__main__': unittest.main()


class RpcBudgetTests(unittest.TestCase):
    def client(self):
        from uenv.bridge.client import UEnvClient
        client = UEnvClient.__new__(UEnvClient)
        client.rpc_timeout = 30
        client.registry = Mock()
        client.stub = Mock()
        return client

    def test_optional_rpc_overrides_only_shorten_each_formal_operation(self):
        client = self.client()
        with patch('uenv.bridge.client.encode', side_effect=lambda value, *args: value), \
             patch('uenv.bridge.client.decode', side_effect=lambda value, *args: value), \
             patch('uenv.bridge.client.time.monotonic', return_value=0):
            for override, expected in ((None, 30), (1, 1), (60, 30)):
                client.stub.SubmitBatch.return_value = {}
                client.submit_prepared({}, timeout=override)
                self.assertEqual(client.stub.SubmitBatch.call_args.kwargs['timeout'], expected)
                client.stub.ReadResults.return_value = []
                client.results('run', timeout=override)
                self.assertEqual(client.stub.ReadResults.call_args.kwargs['timeout'], expected)
                client.cancel_run('run', timeout=override)
                self.assertEqual(client.stub.CancelRun.call_args.kwargs['timeout'], expected)
                self.assertEqual(client.rpc_timeout, 30)

    def test_invalid_rpc_overrides_fail_before_wire_or_rpc(self):
        client = self.client()
        for invalid in (-1, 0, True, float('nan'), float('inf'), '1'):
            for method, value in ((client.submit_prepared, {}), (client.results, 'run'), (client.cancel_run, 'run')):
                with self.subTest(invalid=invalid, method=method.__name__), \
                     patch('uenv.bridge.client.encode') as encode, self.assertRaises(ValueError):
                    method(value, timeout=invalid)
                encode.assert_not_called()
        self.assertFalse(client.stub.mock_calls)

    def test_submission_override_bounds_existing_capacity_retries_without_ambiguous_retry(self):
        import grpc
        class Refused(grpc.RpcError):
            def __init__(self, code, details):
                self._code, self._details = code, details
            def code(self): return self._code
            def details(self): return self._details
        client = self.client()
        now = [0.0]
        refused = Refused(grpc.StatusCode.RESOURCE_EXHAUSTED, 'SUBMISSION_CAPACITY')
        client.stub.SubmitBatch.side_effect = refused
        with patch('uenv.bridge.client.encode', side_effect=lambda value, *args: value), \
             patch('uenv.bridge.client.time.monotonic', lambda: now[0]), \
             patch('uenv.bridge.client.time.sleep', lambda delay: now.__setitem__(0, now[0]+delay)), \
             patch('uenv.bridge.client.random.uniform', side_effect=lambda low, high: low):
            with self.assertRaises(grpc.RpcError) as caught:
                client.submit_prepared({}, timeout=.2)
        self.assertIs(caught.exception, refused)
        self.assertAlmostEqual(now[0], .2)
        budgets = [call.kwargs['timeout'] for call in client.stub.SubmitBatch.call_args_list]
        self.assertGreater(len(budgets), 1)
        self.assertEqual(budgets, sorted(budgets, reverse=True))
        self.assertTrue(all(0 < value <= .2 for value in budgets))
        self.assertEqual(client.rpc_timeout, 30)
        client.stub.SubmitBatch.reset_mock()
        ambiguous = Refused(grpc.StatusCode.UNAVAILABLE, 'lost reply')
        client.stub.SubmitBatch.side_effect = ambiguous
        with patch('uenv.bridge.client.encode', return_value={}), self.assertRaises(grpc.RpcError):
            client.submit_prepared({}, timeout=.2)
        client.stub.SubmitBatch.assert_called_once()

    def test_exhausted_override_during_encoding_does_not_dispatch_any_rpc(self):
        client = self.client()
        for method, value in ((client.submit_prepared, {}), (client.results, 'run'), (client.cancel_run, 'run')):
            now = [0.0]
            def encode(value, *args):
                now[0] += 1
                return value
            with self.subTest(method=method.__name__), \
                 patch('uenv.bridge.client.time.monotonic', lambda: now[0]), \
                 patch('uenv.bridge.client.encode', side_effect=encode), \
                 self.assertRaisesRegex(TimeoutError, 'before dispatch'):
                method(value, timeout=.1)
        self.assertFalse(client.stub.mock_calls)
        self.assertEqual(client.rpc_timeout, 30)
