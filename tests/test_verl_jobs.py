"""CPU-only contract tests for Ray submission identity and native VeRL outputs."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml
from uenv.bridge.integrations.verl import jobs
from uenv.bridge.integrations.verl.configuration import export_templates, launch_request
from uenv.bridge.result_export import training_results, training_run_ids

ROOT = Path(__file__).resolve().parents[1]


class VeRLJobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = {'python': sys.executable, 'release_directory': str(ROOT),
            'shared_directory': str(self.root / 'shared'), 'ray_endpoint': 'http://ray:8265',
            'server': 'http://server', 'hub': 'http://hub'}
        cfg = jobs.template(self.settings, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model with spaces'
        validation = self.root / 'shared/heldout/input'
        validation.mkdir(parents=True, mode=0o700)
        for directory in (validation.parent, validation.parent.parent): directory.chmod(0o700)
        (validation / 'samples.jsonl').write_text(json.dumps({'task': {'dataset': {'id': 'dataset', 'split': 'train'}, 'sample_id': 'heldout'}}) + '\n')
        (validation / 'train.yaml').write_text(yaml.safe_dump({'purpose': 'training', 'model': {'model_id': '/shared/model with spaces'}}))
        for path in validation.iterdir(): path.chmod(0o600)
        cfg['data']['val_files'] = [str(validation / 'samples.jsonl')]
        self.body = {'mode': 'sync', 'run': {'purpose': 'training', 'model': {'model_id': cfg['actor_rollout_ref']['model']['path']}}, 'trainer': cfg}
        self.identifier, self.fingerprint = 'training-test-1', 'fingerprint-one'
        self.info = SimpleNamespace(submission_id=self.identifier, metadata={'uenv_fingerprint': self.fingerprint}, status='RUNNING', start_time=12, end_time=None)
        self.client = Mock()
        self.client.get_job_info.side_effect = lambda value: self.info
        self.factory = Mock(return_value=self.client)
        self.prepare = Mock(side_effect=self.prepare_files)

    def test_sync_partial_batch_setting_preserves_boolean_contract(self):
        self.assertIs(self.body['trainer']['data']['drop_last'], True)
        for value in (True, False):
            body = deepcopy(self.body)
            body['trainer']['data']['drop_last'] = value
            self.assertIs(jobs.validate_config(self.settings, body)['data']['drop_last'], value)
        for value in (0, 1, 'false', None, {}, []):
            body = deepcopy(self.body)
            body['trainer']['data']['drop_last'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'INVALID_TRAINING_SETTING_TYPE'):
                jobs.validate_config(self.settings, body)
        self.client.submit_job.assert_not_called()

    def prepare_files(self, run, destination, *, config):
        self.assertEqual(yaml.safe_load(Path(run).read_text())['purpose'], 'training')
        self.assertEqual(yaml.safe_load(Path(config).read_text()), {'server': 'http://server', 'hub': 'http://hub'})
        destination.mkdir()
        (destination / 'samples.jsonl').write_text(json.dumps({'task': {'dataset': {'id': 'dataset', 'split': 'train'}, 'sample_id': 'training'}}) + '\n')
        (destination / 'train.yaml').write_text('purpose: training\n')

    def create(self):
        return jobs.create(self.settings, self.identifier, self.fingerprint, self.body, client_factory=self.factory, prepare=self.prepare)

    def hub_validation_body(self):
        body = deepcopy(self.body)
        body['run']['dataset'] = {'id': 'dataset', 'revision': 'fixed', 'split': 'train', 'subset': ''}
        body['validation_run'] = deepcopy(body['run'])
        body['validation_run']['dataset']['split'] = 'test'
        body['trainer']['data']['val_files'] = ['./validation-input/samples.jsonl']
        return body

    def test_shipped_trainer_files_are_accepted_without_export(self):
        for mode in ('sync', 'async'):
            body = self.hub_validation_body()
            body['mode'] = mode
            body['trainer'] = yaml.safe_load((ROOT / 'training-config' / f'verl_{mode}.yaml').read_text())
            body['trainer']['actor_rollout_ref']['model']['path'] = body['run']['model']['model_id']
            result = jobs.validate_config(self.settings, body)
            self.assertTrue(Path(result['actor_rollout_ref']['rollout']['agent']['agent_loop_config_path']).is_file())
        self.client.submit_job.assert_not_called()

    def test_two_yaml_validation_uses_existing_held_out_preparation(self):
        self.body = self.hub_validation_body()
        validation = self.body.pop("validation_run")
        self.body["trainer"]["uenv"]["validation_run"] = validation
        before = deepcopy(self.body)
        cfg = jobs.validate_config(self.settings, self.body)
        self.assertNotIn("validation_run", cfg["uenv"])
        self.assertEqual(self.body, before)
        def prepare(run, destination, *, config):
            doc = yaml.safe_load(Path(run).read_text())
            destination.mkdir()
            (destination / "samples.jsonl").write_text(json.dumps({
                "task": {"dataset": doc["dataset"], "sample_id": doc["dataset"]["split"]}}) + "\n")
            (destination / "train.yaml").write_text(yaml.safe_dump(doc))
        self.prepare.side_effect = prepare
        self.create()
        self.assertEqual(self.prepare.call_count, 2)
        self.client.submit_job.assert_called_once()
        request = launch_request(self.body["run"], self.body["trainer"])
        self.assertEqual(request["validation_run"], validation)
        self.assertNotIn("validation_run", request["trainer"]["uenv"])

    def test_two_yaml_validation_conflicts_and_overlap_are_rejected(self):
        body = self.hub_validation_body()
        body["trainer"]["uenv"]["validation_run"] = deepcopy(body["run"])
        with self.assertRaisesRegex(ValueError, "VALIDATION_RUN_CONFLICT"):
            jobs.validate_config(self.settings, body)
        del body["validation_run"]
        with self.assertRaisesRegex(ValueError, "TRAIN_VALIDATION_OVERLAP"):
            jobs.validate_config(self.settings, body)
        self.client.submit_job.assert_not_called()

    def test_exported_recipes_use_operator_package_for_both_modes(self):
        out = export_templates(self.root / 'export')
        for mode in ('sync', 'async'):
            body = self.hub_validation_body()
            body['mode'] = mode
            body['trainer'] = yaml.safe_load((out / f'verl_{mode}.yaml').read_text())
            body['trainer']['actor_rollout_ref']['model']['path'] = body['run']['model']['model_id']
            agent = body['trainer']['actor_rollout_ref']['rollout']['agent']
            expected = jobs.template(self.settings, mode)['actor_rollout_ref']['rollout']['agent']['agent_loop_config_path']
            for submitted in (agent['agent_loop_config_path'], '/other/python/agent-loop.yaml',
                              './agent-loop.yaml', None, '${oc.env:UNTRUSTED}'):
                agent['agent_loop_config_path'] = submitted
                cfg = jobs.validate_config(self.settings, body)
                self.assertEqual(cfg['actor_rollout_ref']['rollout']['agent']['agent_loop_config_path'], expected)
                self.assertEqual(agent['agent_loop_config_path'], submitted)
        self.client.submit_job.assert_not_called()

    def test_integral_json_numbers_preserve_floating_recipe_semantics(self):
        body = self.hub_validation_body()
        numbers = json.loads('{"temperature":1,"top_p":1,"entropy_coeff":0}')
        body['trainer']['actor_rollout_ref']['rollout'].update(
            temperature=numbers['temperature'], top_p=numbers['top_p'])
        body['trainer']['actor_rollout_ref']['actor']['entropy_coeff'] = numbers['entropy_coeff']
        cfg = jobs.validate_config(self.settings, body)
        for key in ('temperature', 'top_p'):
            self.assertIs(type(cfg['actor_rollout_ref']['rollout'][key]), float)
            self.assertEqual(cfg['actor_rollout_ref']['rollout'][key], 1.0)
        self.assertIs(type(cfg['actor_rollout_ref']['actor']['entropy_coeff']), float)
        body['trainer']['actor_rollout_ref']['rollout']['temperature'] = 0.7
        self.assertEqual(jobs.validate_config(self.settings, body)['actor_rollout_ref']['rollout']['temperature'], 0.7)
        self.client.submit_job.assert_not_called()

    def test_floating_recipe_values_reject_non_numbers_nonfinite_and_overflow(self):
        for value in (True, False, '1', None, {}, [], float('nan'), float('inf'), -float('inf'), 10 ** 400):
            body = self.hub_validation_body()
            body['trainer']['actor_rollout_ref']['rollout']['temperature'] = value
            with self.subTest(value_type=type(value).__name__), self.assertRaisesRegex(ValueError, 'INVALID_TRAINING_SETTING_TYPE'):
                jobs.validate_config(self.settings, body)
        self.client.submit_job.assert_not_called()

    def test_integer_and_boolean_recipe_values_remain_strict(self):
        for field, value in [('nnodes', True), ('nnodes', 1.5), ('nnodes', '1'), ('use_v1', 0), ('use_v1', 'false')]:
            body = self.hub_validation_body()
            body['trainer']['trainer'][field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'INVALID_TRAINING_SETTING_TYPE'):
                jobs.validate_config(self.settings, body)
        self.client.submit_job.assert_not_called()

    def test_async_json_recipe_does_not_require_an_optional_fsdp_block(self):
        body = self.hub_validation_body()
        body['mode'] = 'async'
        body['trainer'] = jobs.template(self.settings, 'async')
        body['trainer']['actor_rollout_ref']['model']['path'] = body['run']['model']['model_id']
        body['trainer']['actor_rollout_ref']['rollout'].update(temperature=1, top_p=1)
        self.assertNotIn('fsdp_config', body['trainer']['actor_rollout_ref']['actor'])
        cfg = jobs.validate_config(self.settings, body)
        self.assertEqual(cfg['actor_rollout_ref']['rollout']['temperature'], 1.0)
        self.assertNotIn('fsdp_config', cfg['actor_rollout_ref']['actor'])
        self.client.submit_job.assert_not_called()

    def test_hub_validation_uses_existing_preparer_and_fixed_identity(self):
        self.body = self.hub_validation_body()
        def prepare(run, destination, *, config):
            document = yaml.safe_load(Path(run).read_text())
            destination.mkdir()
            row = {'task': {'dataset': document['dataset'], 'sample_id': document['dataset']['split']}}
            (destination / 'samples.jsonl').write_text(json.dumps(row) + '\n')
            (destination / 'train.yaml').write_text(yaml.safe_dump(document))
        self.prepare.side_effect = prepare
        self.create()
        self.create()
        self.assertEqual(self.prepare.call_count, 2)
        self.client.submit_job.assert_called_once()
        root = Path(self.settings['shared_directory']) / self.identifier
        audit = json.loads((root / 'validation/partition-audit.json').read_text())
        self.assertEqual(audit['dataset'], self.body['validation_run']['dataset'])
        self.assertEqual(audit['overlap'], 0)
        self.assertEqual(yaml.safe_load((root / 'validation/train.yaml').read_text())['model'], self.body['run']['model'])

    def test_hub_validation_rejects_same_partition_and_changed_execution(self):
        body = self.hub_validation_body()
        for field, value, code in [('dataset', body['run']['dataset'], 'TRAIN_VALIDATION_OVERLAP'),
                                    ('model', {'model_id': 'other'}, 'VALIDATION_RUN_MISMATCH'),
                                    ('purpose', 'evaluation', 'VALIDATION_RUN_MISMATCH')]:
            changed = deepcopy(body)
            changed['validation_run'][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, code):
                jobs.validate_config(self.settings, changed)
        self.client.submit_job.assert_not_called()

    def test_hub_validation_actual_sample_overlap_never_submits_ray(self):
        self.body = self.hub_validation_body()
        # Both prepared documents deliberately have identical actual identities.
        with self.assertRaisesRegex(ValueError, 'TRAIN_VALIDATION_OVERLAP'):
            self.create()
        self.client.submit_job.assert_not_called()
        root = Path(self.settings['shared_directory']) / self.identifier
        self.assertFalse((root / 'submission-intent.json').exists())

    def test_submission_reuses_preparation_and_fixed_ray_identity(self):
        self.assertEqual(self.create()['state'], 'RUNNING')
        self.assertEqual(self.create()['state'], 'RUNNING')
        self.prepare.assert_called_once()
        self.client.submit_job.assert_called_once()
        kwargs = self.client.submit_job.call_args.kwargs
        root = Path(self.settings['shared_directory']) / self.identifier
        self.assertEqual(kwargs['submission_id'], self.identifier)
        self.assertEqual(shlex.split(kwargs['entrypoint']), [sys.executable, '-m', 'uenv.bridge.training_jobs', 'driver', '--directory', str(root), '--mode', 'sync', '--framework', 'verl'])
        cfg = yaml.safe_load((root / 'train.yaml').read_text())
        self.assertEqual(cfg['data']['train_files'], [str(root / 'input/samples.jsonl')])
        self.assertEqual(cfg['data']['val_files'], [str(root / 'validation/samples.jsonl')])
        self.assertEqual(json.loads((root / 'validation/partition-audit.json').read_text())['overlap'], 0)
        self.assertEqual(cfg['trainer']['logger'], ['console', 'file'])
        loop = Path(cfg['actor_rollout_ref']['rollout']['agent']['agent_loop_config_path'])
        self.assertTrue(loop.is_file())
        self.assertFalse((root / 'agent-loop.yaml').exists())
        self.assertEqual(cfg['uenv']['output_dir'], str(root / 'runs'))
        self.assertEqual(kwargs['runtime_env']['env_vars']['VERL_FILE_LOGGER_PATH'], str(root / 'metrics.jsonl'))
        self.assertEqual(shlex.split(kwargs['runtime_env']['py_executable']), [self.settings['python']])
        self.assertEqual(set(kwargs['runtime_env']), {'py_executable', 'env_vars'})

    def test_training_transport_paths_reach_ray_without_unrelated_secrets(self):
        with patch.dict(os.environ, {'UENV_SERVICE_AUTH_FILE': '/private/services.json',
                                     'UENV_CA_CERT': '/private/ca.crt', 'MODEL_API_KEY': 'private'}):
            self.create()
        env = self.client.submit_job.call_args.kwargs['runtime_env']['env_vars']
        self.assertEqual(env['UENV_SERVICE_AUTH_FILE'], '/private/services.json')
        self.assertEqual(env['UENV_CA_CERT'], '/private/ca.crt')
        self.assertNotIn('MODEL_API_KEY', env)

    def test_ray_worker_does_not_inherit_node_pythonpath(self):
        shadow = self.root / 'old-node-packages'
        shadow.mkdir()
        (shadow / 'json.py').write_text("raise RuntimeError('stale node package')\n")
        inherited = dict(os.environ, PYTHONPATH=str(shadow))
        with patch.dict(os.environ, inherited, clear=True):
            self.create()
        kwargs = self.client.submit_job.call_args.kwargs
        command = [self.settings['python'], '-c', 'import json; print(json.dumps(True))']
        stale = subprocess.run(command, env=inherited, cwd=self.root, capture_output=True, text=True)
        self.assertNotEqual(stale.returncode, 0)
        actual = subprocess.run(command, env={**inherited, **kwargs['runtime_env']['env_vars']},
                                cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(actual.stdout.strip(), 'true')

    def test_ray_worker_uses_operator_python_with_spaces_and_shell_characters(self):
        interpreter = self.root / "operator python's environment" / 'python'
        interpreter.parent.mkdir()
        interpreter.symlink_to(sys.executable)
        self.settings['python'] = str(interpreter)
        self.create()
        kwargs = self.client.submit_job.call_args.kwargs
        self.assertEqual(shlex.split(kwargs['entrypoint'])[0], str(interpreter))
        # Ray's POSIX RuntimeEnvContext executes py_executable through bash -c.
        command = 'exec ' + kwargs['runtime_env']['py_executable'] + ' -c ' + shlex.quote('import sys; print(sys.executable)')
        result = subprocess.run(['bash', '-c', command], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), str(interpreter))
        self.assertEqual(kwargs['runtime_env']['env_vars']['VERL_FILE_LOGGER_PATH'],
                         str(Path(self.settings['shared_directory']) / self.identifier / 'metrics.jsonl'))

    def test_recipe_exposes_bounded_fsdp2_optimizer_offload_without_import_overrides(self):
        actor = self.body['trainer']['actor_rollout_ref']['actor']
        actor['strategy'] = 'fsdp2'
        actor['fsdp_config'].update(optimizer_offload=True, offload_policy=True)
        model = self.body['trainer']['actor_rollout_ref']['model']
        model.update(lora_rank=8, lora_alpha=16, target_modules=['q_proj', 'v_proj'])
        actor['checkpoint']['save_lora_only'] = True
        self.body['trainer']['actor_rollout_ref']['rollout']['max_num_seqs'] = 2
        cfg = jobs.validate_config(self.settings, self.body)
        self.assertEqual(cfg['actor_rollout_ref']['actor']['strategy'], 'fsdp2')
        self.assertTrue(cfg['actor_rollout_ref']['actor']['fsdp_config']['optimizer_offload'])
        self.assertTrue(cfg['actor_rollout_ref']['actor']['fsdp_config']['offload_policy'])
        self.assertEqual(cfg['actor_rollout_ref']['model']['lora_rank'], 8)
        self.assertEqual(cfg['actor_rollout_ref']['model']['target_modules'], ['q_proj', 'v_proj'])
        self.assertTrue(cfg['actor_rollout_ref']['actor']['checkpoint']['save_lora_only'])
        self.assertEqual(cfg['actor_rollout_ref']['rollout']['max_num_seqs'], 2)
        actor['fsdp_config']['arbitrary_import_path'] = '/operator/code.py'
        with self.assertRaisesRegex(ValueError, 'UNKNOWN_TRAINING_SETTING'):
            jobs.validate_config(self.settings, self.body)

    def test_native_09_recipe_fields_preserve_defaults_and_reject_unknown_values(self):
        cfg = jobs.validate_config(self.settings, self.body)
        self.assertEqual(cfg['actor_rollout_ref']['actor']['fsdp_config']['model_dtype'], 'bfloat16')
        self.assertEqual(cfg['actor_rollout_ref']['rollout']['load_format'], 'safetensors')
        self.assertTrue(cfg['actor_rollout_ref']['rollout']['layered_summon'])
        self.assertFalse(cfg['trainer']['use_v1'])
        self.assertFalse(cfg['trainer']['del_local_ckpt_after_load'])
        for field, value, code in [
            (('actor_rollout_ref', 'actor', 'fsdp_config', 'model_dtype'), 'invalid-dtype', 'INVALID_TRAINING_MODEL_DTYPE'),
            (('actor_rollout_ref', 'rollout', 'load_format'), 'arbitrary-import-loader', 'INVALID_TRAINING_LOAD_FORMAT'),
            (('actor_rollout_ref', 'actor', 'fsdp_config', 'model_dtype'), None, 'INVALID_TRAINING_MODEL_DTYPE'),
            (('actor_rollout_ref', 'rollout', 'load_format'), None, 'INVALID_TRAINING_LOAD_FORMAT'),
            (('actor_rollout_ref', 'rollout', 'layered_summon'), 'true', 'INVALID_TRAINING_SETTING_TYPE'),
            (('trainer', 'use_v1'), 0, 'INVALID_TRAINING_SETTING_TYPE'),
            (('trainer', 'del_local_ckpt_after_load'), 'false', 'INVALID_TRAINING_SETTING_TYPE'),
        ]:
            with self.subTest(field=field):
                value_body = deepcopy(self.body)
                target = value_body['trainer']
                for key in field[:-1]: target = target[key]
                target[field[-1]] = value
                with self.assertRaisesRegex(ValueError, code): jobs.validate_config(self.settings, value_body)
        self.body['trainer']['actor_rollout_ref']['rollout']['arbitrary_import_path'] = '/operator/code.py'
        with self.assertRaisesRegex(ValueError, 'UNKNOWN_TRAINING_SETTING'):
            jobs.validate_config(self.settings, self.body)

    def test_lost_submit_reply_never_creates_a_second_job(self):
        self.client.submit_job.side_effect = RuntimeError('response lost')
        with self.assertRaises(RuntimeError): self.create()
        self.client.submit_job.side_effect = None
        self.assertEqual(self.create()['submission_id'], self.identifier)
        self.client.submit_job.assert_called_once()
        self.prepare.assert_called_once()
        self.client.get_job_info.side_effect = RuntimeError('cluster restarted; old job missing')
        with self.assertRaises(RuntimeError): self.create()
        self.client.submit_job.assert_called_once()

    def test_native_template_options_are_supported_without_opening_other_recipe_keys(self):
        self.body['trainer']['data']['apply_chat_template_kwargs'] = {'enable_thinking': False}
        cfg = jobs.validate_config(self.settings, self.body)
        self.assertEqual(cfg['data']['apply_chat_template_kwargs'], {'enable_thinking': False})
        for options in ({'return_dict': True}, {'chat_template': 'replacement'}, {'conversation': 'override'},
                        {'tools': 'override'}, {'enable_thinking': '${oc.env:SECRET}'},
                        {'options': {'executable': 'pkg://evil'}}, {'temperature': float('nan')}):
            value = deepcopy(self.body)
            value['trainer']['data']['apply_chat_template_kwargs'] = options
            with self.subTest(options=options), self.assertRaises(ValueError):
                jobs.validate_config(self.settings, value)
        value = deepcopy(self.body)
        value['trainer']['data']['arbitrary_import'] = 'pkg://evil'
        with self.assertRaisesRegex(ValueError, 'UNKNOWN_TRAINING_SETTING'):
            jobs.validate_config(self.settings, value)

    def test_foreign_job_and_changed_request_cannot_reuse_identity(self):
        self.create()
        self.info.metadata = {'uenv_fingerprint': 'foreign'}
        with self.assertRaisesRegex(ValueError, 'IDENTITY_MISMATCH'): self.create()
        with self.assertRaisesRegex(ValueError, 'REQUEST_CONFLICT'):
            jobs.create(self.settings, self.identifier, 'changed', self.body, client_factory=self.factory, prepare=self.prepare)
        self.client.submit_job.assert_called_once()

    def test_disallowed_execution_hooks_and_wrong_models_rejected_before_ray(self):
        changes = [lambda b: b['trainer'].update(defaults=['malicious', '_self_']),
                   lambda b: b['trainer']['data']['custom_cls'].update(path='pkg://evil'),
                   lambda b: b['trainer']['actor_rollout_ref']['rollout']['agent'].update(default_agent_loop='evil'),
                   lambda b: b['trainer'].update(runtime_env={'pip': ['evil']}),
                   lambda b: b['trainer']['trainer'].update(nnodes=True),
                   lambda b: b['trainer']['trainer'].update(val_before_train=True),
                   lambda b: b['run']['model'].update(model_id='different'),
                   lambda b: b['trainer']['trainer'].update(project_name='${oc.env:SECRET}')]
        for change in changes:
            value = deepcopy(self.body); change(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                jobs.create(self.settings, self.identifier, self.fingerprint, value, client_factory=self.factory, prepare=self.prepare)
        self.factory.assert_not_called()
        self.prepare.assert_not_called()

    def test_documented_gateway_tls_is_not_mistaken_for_a_code_hook(self):
        self.body['trainer']['uenv'].update(listen_host='0.0.0.0', advertise_host='trainer.example', tls={'cert': '/shared/tls/server.crt', 'key': '/shared/tls/server.key'})
        cfg = jobs.validate_config(self.settings, self.body)
        self.assertEqual(cfg['uenv']['tls']['cert'], '/shared/tls/server.crt')
        for tls in ({'cert': '/x', 'key': '/y', '_target_': 'evil'}, {'cert': '${secret}', 'key': '/y'}):
            self.body['trainer']['uenv']['tls'] = tls
            with self.assertRaises(ValueError): jobs.validate_config(self.settings, self.body)

    def test_stop_does_not_claim_terminal_state_and_retry_only_targets_original_job(self):
        self.create()
        result = jobs.stop(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
        self.assertEqual(result['state'], 'RUNNING')
        self.assertTrue(result['stop_requested'])
        self.client.stop_job.assert_called_once_with(self.identifier)
        self.info.status, self.info.end_time = 'STOPPED', 22
        result = jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
        self.assertEqual(result['state'], 'STOPPED')
        self.client.stop_job.assert_called_once()
        self.assertTrue((Path(self.settings['shared_directory']) / self.identifier / 'stop-settled.json').exists())

    def test_lost_stop_reply_is_reconciled_and_sampling_cancel_waits_for_termination(self):
        self.create()
        self.client.stop_job.side_effect = RuntimeError('lost stop response')
        with self.assertRaises(RuntimeError): jobs.stop(self.settings, self.identifier, self.fingerprint, cancel_sampling=True, client_factory=self.factory)
        self.client.stop_job.side_effect = None
        jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
        self.assertEqual(self.client.stop_job.call_count, 2)
        root = Path(self.settings['shared_directory']) / self.identifier
        (root / 'runs').mkdir()
        (root / 'runs/run-run-a.json').write_text(json.dumps({'run_id': 'run-a'}))
        self.info.status = 'STOPPED'
        client = Mock(); client.__enter__ = Mock(return_value=client)
        client.management.catalog.return_value = {'items':[{'record':{'target':{'kind':'run','id':'run-a'}}}]}; client.__exit__ = Mock(return_value=False)
        with patch('uenv.bridge.client.UEnvClient', return_value=client):
            result = jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
            self.assertTrue(result['sampling_cancelled'])
            jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
        client.management.stop.assert_called_once_with('run', 'run-a')

    def test_incremental_metrics_do_not_consume_incomplete_lines_and_reset_after_truncate(self):
        path = self.root / 'metrics.jsonl'
        first = json.dumps({'step': 3, 'data': {'loss': 1.5}}).encode() + b'\n'
        second = json.dumps({'step': 4, 'data': {'loss': 0.5}}).encode()
        path.write_bytes(first + second[:10])
        value = jobs.read_output(self.root, 'metrics.jsonl')
        self.assertEqual(value['records'], [{'step': 3, 'data': {'loss': 1.5}}])
        self.assertEqual(value['next_offset'], len(first))
        self.assertFalse(value['has_more'], 'partial rows wait for a later poll')
        self.assertTrue(value['incomplete'], 'terminal collection must not seal a partial row')
        with path.open('ab') as stream: stream.write(second[10:] + b'\n')
        value = jobs.read_output(self.root, 'metrics.jsonl', offset=value['next_offset'])
        self.assertEqual(value['records'][0]['step'], 4)
        path.write_bytes(first)
        value = jobs.read_output(self.root, 'metrics.jsonl', offset=value['next_offset'])
        self.assertTrue(value['reset'])
        self.assertEqual(value['records'][0]['step'], 3)

    def test_short_byte_limited_pages_are_not_end_of_history(self):
        path = self.root / 'metrics.jsonl'
        rows = [{'step': i, 'data': {'payload': 'x' * 60000}} for i in range(40)]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        first = jobs.read_output(self.root, 'metrics.jsonl')
        self.assertLess(len(first['records']), 100)
        self.assertTrue(first['has_more'])
        found = list(first['records'])
        page = first
        while page['has_more']:
            page = jobs.read_output(self.root, 'metrics.jsonl', offset=page['next_offset'])
            found.extend(page['records'])
        self.assertEqual([r['step'] for r in found], list(range(40)))
        self.assertEqual(page['next_offset'], path.stat().st_size)

    def test_execution_configuration_is_saved_recipe_not_current_template(self):
        self.create()
        root = Path(self.settings['shared_directory']) / self.identifier
        saved = yaml.safe_load((root / 'train.yaml').read_text())
        with patch.object(jobs, 'template', side_effect=AssertionError('must not reconstruct history')):
            cfg = jobs.configuration(root)
        self.assertEqual(cfg['execution_config']['source'], 'saved_launch_recipe')
        self.assertEqual(cfg['execution_config']['trainer'], saved)
        self.assertEqual(saved['algorithm']['adv_estimator'], 'grpo')
        self.assertEqual(jobs.configuration(self.root), {'execution_config': None})

    def test_output_bounds_indices_and_completed_checkpoint_marker(self):
        (self.root / 'driver.log').write_bytes(b'x' * (65536 + 1) + b'\n')
        with self.assertRaisesRegex(ValueError, 'TOO_LARGE'): jobs.read_output(self.root, 'driver.log')
        (self.root / 'metrics.jsonl').symlink_to(self.root / 'driver.log')
        with self.assertRaises(ValueError): jobs.read_output(self.root, 'metrics.jsonl')
        runs = self.root / 'runs'; runs.mkdir()
        for index in range(3): (runs / f'run-r{index}.json').write_text(json.dumps({'run_id': f'r{index}'}))
        self.assertEqual(jobs.run_indices(self.root, limit=2), {'run_ids': ['r0','r1'], 'next_offset': 2})
        self.assertEqual(list(training_run_ids(runs)), ['r0','r1','r2'])
        (runs / 'run-r1.json').write_text(json.dumps({'run_id': 'r0'}))
        with self.assertRaises(ValueError): jobs.run_indices(self.root)
        checkpoints = self.root / 'checkpoints'; checkpoints.mkdir()
        (checkpoints / 'global_step_10').mkdir(); (checkpoints / 'global_step_20').mkdir()
        self.assertEqual(jobs.checkpoints(self.root), {'checkpoints': []})
        (checkpoints / 'latest_checkpointed_iteration.txt').write_text('10')
        self.assertEqual(jobs.checkpoints(self.root)['checkpoints'], [{'step': 10, 'path': str(checkpoints / 'global_step_10')}])

    def test_training_export_reuses_existing_run_result_reader(self):
        runs = self.root / 'runs'; runs.mkdir()
        (runs / 'run-r1.json').write_text('{"run_id":"r1"}')
        (runs / 'run-r2.json').write_text('{"run_id":"r2"}')
        with patch('uenv.bridge.result_export.iter_run_results', side_effect=lambda client, run: iter([{'run_id': run}])) as reader:
            self.assertEqual(list(training_results(object(), runs)), [{'run_id': 'r1'}, {'run_id': 'r2'}])
            self.assertEqual(reader.call_count, 2)

    def test_identity_and_shared_directory_safety(self):
        for identifier in ('../escape', '/', 'short'):
            with self.assertRaises(ValueError): jobs._root(self.settings, identifier)
        parent = Path(self.settings['shared_directory'])
        parent.chmod(0o755)  # The security fixture must not depend on the runner's umask.
        with self.assertRaises(ValueError): jobs._root(self.settings, self.identifier)
        self.assertFalse((self.root / 'escape').exists())

    def test_validation_must_be_private_prepared_and_nonempty(self):
        source = Path(self.body['trainer']['data']['val_files'][0])
        for files in ([], ['relative/samples.jsonl'], [str(self.root / 'samples.jsonl')]):
            body = deepcopy(self.body); body['trainer']['data']['val_files'] = files
            with self.assertRaises(ValueError):
                jobs.create(self.settings, self.identifier, self.fingerprint, body, client_factory=self.factory, prepare=self.prepare)
        source.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'PRIVATE'): self.create()
        source.chmod(0o600)
        source.write_text('')
        with self.assertRaisesRegex(ValueError, 'EMPTY'): self.create()
        self.client.submit_job.assert_not_called()

    def test_overlapping_or_duplicate_validation_never_launches_ray(self):
        source = Path(self.body['trainer']['data']['val_files'][0])
        record = {'task': {'dataset': {'id': 'dataset', 'split': 'train'}, 'sample_id': 'training'}}
        source.write_text(json.dumps(record) + '\n')
        with self.assertRaisesRegex(ValueError, 'OVERLAP'): self.create()
        source.write_text((json.dumps(record) + '\n') * 2)
        with self.assertRaisesRegex(ValueError, 'DUPLICATE'): self.create()
        self.client.submit_job.assert_not_called()

    def test_validation_symlink_or_other_model_is_rejected(self):
        source = Path(self.body['trainer']['data']['val_files'][0])
        alias = source.parent / 'alias'; alias.symlink_to(source.parent, target_is_directory=True)
        self.body['trainer']['data']['val_files'] = [str(alias / 'samples.jsonl')]
        with self.assertRaisesRegex(ValueError, 'INVALID_VALIDATION'): self.create()
        self.body['trainer']['data']['val_files'] = [str(source)]
        (source.parent / 'train.yaml').write_text(yaml.safe_dump({'purpose': 'training', 'model': {'model_id': 'other'}}))
        with self.assertRaisesRegex(ValueError, 'RUN_MISMATCH'): self.create()
        self.prepare.assert_not_called()
        self.client.submit_job.assert_not_called()
