"""Resource selection delegates actual maintenance and keeps topology ownership."""
from contextlib import ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
import yaml

from deploy.installer import cluster, node, operations
from tests import test_configuration_update as configuration_fixture

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = {'id': 'tools/custom', 'version': '1.0.0', 'digest': 'sha256:'+'a'*64}


class ConsoleClusterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(Path, 'home', return_value=self.root))
        for role in ('worker','server','hub'):
            (self.root / (role+'.yaml')).write_text((ROOT/'deploy/config'/ (role+'.yaml')).read_text())
        self.path = self.root / 'cluster.yaml'
        self.raw = {'name': 'control', 'tls': {'mode': 'disabled'}, 'hosts': {
            'head': {'connection': 'local', 'address': '127.0.0.1', 'install_dir': '/opt/head', 'configs': {'hub':'hub.yaml', 'server':'server.yaml'}},
            'one': {'connection': 'ssh', 'address': '192.0.2.1', 'ssh': {'user':'test','auth':'password','password_env':'TEST_PASSWORD'}, 'install_dir': '/opt/one', 'configs': {'worker':'worker.yaml'}},
            'two': {'connection': 'ssh', 'address': '192.0.2.2', 'ssh': {'user':'test','auth':'password','password_env':'TEST_PASSWORD'}, 'install_dir': '/opt/two', 'configs': {'worker':'worker.yaml'}}}}
        self.path.write_text(yaml.safe_dump(self.raw))
        topology = cluster.load_cluster(self.path, ROOT)
        self.current = {n.name: cluster.effective_configs(topology, n) for n in topology.nodes}
        self.maintenance = []
        self.fail = set()
        @contextmanager
        def connection(n, cache, interactive=False):
            yield n
        def inspect(client, n):
            return {'step': 'complete', 'configs': deepcopy(self.current[n.name]), 'report': {'verified_worker': {'components': [COMPONENT]}}}
        def update(client, n, expected, desired, **kwargs):
            self.assertEqual(expected, self.current[n.name])
            self.maintenance.append((n.name, deepcopy(expected), deepcopy(desired), kwargs))
            if not kwargs.get('check_only'):
                if n.name in self.fail: raise RuntimeError('remote failure with sensitive details')
                self.current[n.name] = deepcopy(desired)
            return {'changed': [] if expected == desired else ['worker']}
        self.stack.enter_context(patch.object(cluster, 'connection', connection))
        self.stack.enter_context(patch.object(cluster, 'installed_node', inspect))
        self.stack.enter_context(patch.object(cluster, 'update_node_configuration', update))
        self.request = {'role':'tools', 'component':COMPONENT, 'worker_ids':['control-one']}

    def test_only_selected_config_source_changes_and_other_fields_survive(self):
        original_bytes = (self.root / 'worker.yaml').read_bytes()
        before_two = deepcopy(self.current['two'])
        result = cluster.enable_resources(self.path, self.request)
        self.assertEqual(result, {'workers':[{'worker_id':'control-one', 'state':'succeeded'}]})
        after = cluster.load_cluster(self.path, ROOT)
        selected = next(n for n in after.nodes if n.name == 'one')
        self.assertEqual(cluster.effective_configs(after, selected), self.current['one'])
        self.assertEqual(self.current['two'], before_two)
        self.assertEqual((self.root / 'worker.yaml').read_bytes(), original_bytes)
        authored = yaml.safe_load(self.path.read_text())
        self.assertTrue(authored['hosts']['one']['configs']['worker'].startswith('.console-config/'))
        self.assertEqual(authored['hosts']['two']['configs']['worker'], 'worker.yaml')
        self.assertEqual(self.current['one']['worker']['capacity'], before_two['worker']['capacity'])
        cluster.enable_resources(self.path, self.request)
        self.assertEqual(self.current['one']['worker']['components']['tools'].count(COMPONENT), 1)
        self.assertEqual(self.maintenance[-1][1], self.maintenance[-1][2], 'repeated enable delegates an unchanged native configuration')

    def test_partial_failure_reconciles_exact_source_and_keeps_successful_nodes(self):
        self.request['worker_ids'] = ['control-one', 'control-two']
        self.fail.add('two')
        first = cluster.enable_resources(self.path, self.request)
        self.assertEqual([w['state'] for w in first['workers']], ['succeeded','failed'])
        self.assertNotIn('sensitive', json.dumps(first))
        self.fail.clear()
        second = cluster.enable_resources(self.path, self.request)
        self.assertEqual([w['state'] for w in second['workers']], ['succeeded','succeeded'])
        self.assertEqual(self.current['one']['worker']['components']['tools'].count(COMPONENT), 1)
        self.assertEqual(self.current['two']['worker']['components']['tools'].count(COMPONENT), 1)

    def test_unrelated_drift_and_unknown_targets_cannot_be_overwritten(self):
        self.current['one']['worker']['capacity'] += 1
        before = self.path.read_bytes()
        result = cluster.enable_resources(self.path, self.request)
        self.assertEqual(result['workers'][0]['error'], 'NODE_CONFIGURATION_DRIFT')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.maintenance, [])
        self.request['worker_ids'] = ['other']
        with self.assertRaises(ValueError): cluster.enable_resources(self.path, self.request)

    def test_selected_digest_conflict_is_not_hidden_by_recovery(self):
        self.current['one']['worker']['components']['tools'].append({**COMPONENT, 'digest': 'sha256:'+'f'*64})
        result = cluster.enable_resources(self.path, self.request)
        self.assertEqual(result['workers'][0]['state'], 'failed')
        self.assertEqual(self.maintenance, [])

    def test_requested_runtime_profile_must_exist_before_any_remote_change(self):
        request = {'role': 'dataset', 'component': COMPONENT, 'dataset': {'id':'data','revision':'fixed','split':'test','subset':''}, 'worker_ids':['control-one'], 'process_profiles':['not-installed']}
        with self.assertRaisesRegex(ValueError, 'PROCESS_PROFILE_NOT_INSTALLED'):
            cluster.enable_resources(self.path, request)
        self.assertEqual(self.maintenance, [])

    def test_credentials_share_installer_store_and_retry_uses_it_without_a_secret(self):
        calls = []
        def credential(client, n, action, body):
            calls.append((n.name, action, deepcopy(body)))
            return {'credential_ref': body['reference'], 'present': True}
        with patch.object(cluster, 'node_operation', credential):
            result = cluster.register_cluster_credential(self.path, {'reference':'credential-1', 'secret':'sensitive-value'})
            self.assertEqual(len(result['workers']), 2)
            self.assertNotIn('sensitive-value', json.dumps(result))
            cluster.register_cluster_credential(self.path, {'reference':'credential-1'})
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[0][2], calls[2][2])
            with self.assertRaisesRegex(ValueError, 'CONFLICT'):
                cluster.register_cluster_credential(self.path, {'reference':'credential-1','secret':'different'})
        path = self.root / '.local/state/uenv/clusters/control/model-credentials.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class CredentialNodeTests(unittest.TestCase):
    def setUp(self):
        # Reuse the existing installed configuration fixture, not a second installer.
        self.fixture = configuration_fixture.ConfigurationUpdateTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.home, self.events = self.fixture.home, self.fixture.events
        self.path = self.home / self.fixture.before['worker']['runtime']['model_credentials_file']
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        node.write_json(self.path, {'existing-key': 'old-secret'})

    def test_credential_update_preserves_other_keys_mode_and_does_not_restart(self):
        identity = self.path.stat().st_uid, self.path.stat().st_gid
        expected = {'credential_ref':'credential-1','present':True}
        self.assertEqual(node.register_model_credential(self.home, 'credential-1','new-secret'), expected)
        self.assertEqual(node.register_model_credential(self.home, 'credential-1','new-secret'), expected)
        self.assertEqual(json.loads(self.path.read_text()), {'existing-key':'old-secret','credential-1':'new-secret'})
        self.assertEqual(self.events, [])
        self.assertEqual((self.path.stat().st_uid, self.path.stat().st_gid), identity)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, 'CONFLICT'):
            node.register_model_credential(self.home, 'credential-1', 'different')

    def test_credential_symlink_and_public_file_are_rejected(self):
        self.path.chmod(0o644)
        with self.assertRaises(ValueError): node.register_model_credential(self.home, 'credential-1','secret')
        self.path.unlink(); outside = self.home / 'outside'; outside.write_text('{}'); outside.chmod(0o600)
        self.path.symlink_to(outside)
        with self.assertRaises(ValueError): node.register_model_credential(self.home, 'credential-1','secret')
        self.assertEqual(outside.read_text(), '{}')

    def test_json_node_operation_does_not_put_secret_in_argv_or_output(self):
        body = {'reference':'credential-1','secret':'new-secret'}
        with patch.object(sys, 'stdin', io.StringIO(json.dumps(body))), redirect_stdout(io.StringIO()) as output:
            operations.main(['credentials','--prefix',str(self.home)])
        self.assertEqual(json.loads(output.getvalue()), {'credential_ref':'credential-1','present':True})
        self.assertNotIn('new-secret', output.getvalue())
