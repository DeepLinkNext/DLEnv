"""CPU-only contract tests for Ray submission identity and native VeRL outputs."""
from copy import deepcopy
import json
from pathlib import Path
import shlex
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml
from uenv.bridge.integrations.verl import jobs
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
        self.body = {'mode': 'sync', 'run': {'purpose': 'training', 'model': {'model_id': cfg['actor_rollout_ref']['model']['path']}}, 'trainer': cfg}
        self.identifier, self.fingerprint = 'training-test-1', 'fingerprint-one'
        self.info = SimpleNamespace(submission_id=self.identifier, metadata={'uenv_fingerprint': self.fingerprint}, status='RUNNING', start_time=12, end_time=None)
        self.client = Mock()
        self.client.get_job_info.side_effect = lambda value: self.info
        self.factory = Mock(return_value=self.client)
        self.prepare = Mock(side_effect=self.prepare_files)

    def prepare_files(self, run, destination, *, config):
        self.assertEqual(yaml.safe_load(Path(run).read_text())['purpose'], 'training')
        self.assertEqual(yaml.safe_load(Path(config).read_text()), {'server': 'http://server', 'hub': 'http://hub'})
        destination.mkdir()
        (destination / 'samples.jsonl').write_text('{}\n')
        (destination / 'train.yaml').write_text('purpose: training\n')

    def create(self):
        return jobs.create(self.settings, self.identifier, self.fingerprint, self.body, client_factory=self.factory, prepare=self.prepare)

    def test_submission_reuses_preparation_and_fixed_ray_identity(self):
        self.assertEqual(self.create()['state'], 'RUNNING')
        self.assertEqual(self.create()['state'], 'RUNNING')
        self.prepare.assert_called_once()
        self.client.submit_job.assert_called_once()
        kwargs = self.client.submit_job.call_args.kwargs
        root = Path(self.settings['shared_directory']) / self.identifier
        self.assertEqual(kwargs['submission_id'], self.identifier)
        self.assertEqual(shlex.split(kwargs['entrypoint']), [sys.executable, '-m', 'uenv.bridge.integrations.verl.jobs', 'driver', '--directory', str(root), '--mode', 'sync'])
        cfg = yaml.safe_load((root / 'train.yaml').read_text())
        self.assertEqual(cfg['data']['train_files'], [str(root / 'input/samples.jsonl')])
        self.assertEqual(cfg['data']['val_files'], [])
        self.assertEqual(cfg['trainer']['logger'], ['console', 'file'])
        self.assertEqual(cfg['uenv']['output_dir'], str(root / 'runs'))
        self.assertEqual(kwargs['runtime_env']['env_vars']['VERL_FILE_LOGGER_PATH'], str(root / 'metrics.jsonl'))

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
        client = Mock(); client.__enter__ = Mock(return_value=client); client.__exit__ = Mock(return_value=False)
        with patch('uenv.bridge.client.UEnvClient', return_value=client):
            result = jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
            self.assertTrue(result['sampling_cancelled'])
            jobs.status(self.settings, self.identifier, self.fingerprint, client_factory=self.factory)
        client.cancel_run.assert_called_once_with('run-a')

    def test_incremental_metrics_do_not_consume_incomplete_lines_and_reset_after_truncate(self):
        path = self.root / 'metrics.jsonl'
        first = json.dumps({'step': 3, 'data': {'loss': 1.5}}).encode() + b'\n'
        second = json.dumps({'step': 4, 'data': {'loss': 0.5}}).encode()
        path.write_bytes(first + second[:10])
        value = jobs.read_output(self.root, 'metrics.jsonl')
        self.assertEqual(value['records'], [{'step': 3, 'data': {'loss': 1.5}}])
        self.assertEqual(value['next_offset'], len(first))
        with path.open('ab') as stream: stream.write(second[10:] + b'\n')
        value = jobs.read_output(self.root, 'metrics.jsonl', offset=value['next_offset'])
        self.assertEqual(value['records'][0]['step'], 4)
        path.write_bytes(first)
        value = jobs.read_output(self.root, 'metrics.jsonl', offset=value['next_offset'])
        self.assertTrue(value['reset'])
        self.assertEqual(value['records'][0]['step'], 3)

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
        parent = Path(self.settings['shared_directory']); parent.mkdir(mode=0o755)
        with self.assertRaises(ValueError): jobs._root(self.settings, self.identifier)
        self.assertFalse((self.root / 'escape').exists())
