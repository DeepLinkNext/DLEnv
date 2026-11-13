"""Real HTTP/journal tests with external Hub, deployment and Ray boundaries stubbed."""
import asyncio
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import zipfile

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.web import create_app, _extract_upload, load_console_settings
from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.integrations.verl.jobs import template
from uenv.sdk import SchemaRegistry
from uenv.sdk.package_release import build_release
from tests.test_web_catalog import worker_status

ROOT = Path(__file__).resolve().parents[1]
TOKEN = 'console-management-' + 'x' * 40


def zip_bytes(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, content in files:
            archive.writestr(name, content)
    return stream.getvalue()


class ManagementHTTPTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.package_temp = tempfile.TemporaryDirectory()
        cls.release = Path(cls.package_temp.name) / 'release'
        cls.component = build_release(ROOT / 'packages/agents/plain_agent', cls.release)
        cls.manifest = json.loads((cls.release / 'manifest.json').read_bytes())

    @classmethod
    def tearDownClass(cls):
        cls.package_temp.cleanup()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.token = self.root / 'token'
        self.token.write_text(TOKEN)
        self.token.chmod(0o600)
        self.settings = {'token_file': str(self.token), 'publication_enabled': True,
            'release_directory': str(ROOT), 'cluster_config': str(self.root / 'cluster.yaml'),
            'deployment_python': '/trusted/deployment/python',
            'training': {'python': '/trusted/training/python', 'ray_endpoint': 'http://ray:8265', 'shared_directory': str(self.root / 'training')}}
        self.hub = Mock()
        self.hub.origin = urlsplit('http://hub')
        self.hub.package.return_value = (deepcopy(self.manifest), deepcopy(self.component))
        self.hub.publish_package.return_value = deepcopy(self.component)
        self.hub.list_packages.return_value = {'releases': [self.manifest]}
        self.client = Mock(registry=SchemaRegistry.bundled())
        self.client.management.get.return_value = {"target":{"id":"training-test-1","kind":"training"},
            "stop_requested":False,"observation":{"state":"running"}}
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.factory = Mock(return_value=self.client)
        registration = patch('uenv.bridge.training_management.register_training')
        registration.start()
        self.addCleanup(registration.stop)
        self.headers = {'Authorization': 'Bearer ' + TOKEN}
        self.sources = {'role': 'agent', 'files': {'pyproject.toml': '[project]\nname="a"\nversion="1"', 'agent.py': 'source-before'}}
        self.targets = {'server': 'http://server', 'hub': 'http://hub', 'workers': [{'name': 'node-1', 'worker_id': 'worker-1', 'process_profiles': []}]}
        self.workers = [worker_status()]
        self.metrics_failure = None
        metrics_app = web.Application()
        async def workers(request):
            if self.metrics_failure is not None:
                status, body = self.metrics_failure
                return web.Response(status=status, text=body)
            return web.json_response(self.workers)
        metrics_app.router.add_get('/workers', workers)
        self.worker_page_queries=[]
        async def workers_page(request):
            self.worker_page_queries.append(dict(request.query))
            return web.json_response({'workers':self.workers,'matched_count':1,'total_workers':50,
                'ready_workers':2,'missing_heartbeat':3,'capacity':100,
                'online_workers':7,'offline_workers':40,'ready_capacity':4})
        metrics_app.router.add_get('/workers/page',workers_page)
        self.metrics = TestServer(metrics_app)
        await self.metrics.start_server()
        self.addAsyncCleanup(self.metrics.close)
        self.process = Mock(side_effect=self.process_response)
        self.process_patch = patch('uenv.bridge.web._python_operation', self.process)
        self.process_patch.start()
        self.addCleanup(self.process_patch.stop)
        self.build = Mock(side_effect=self.copy_release)
        self.build_patch = patch('uenv.sdk.package_release.build_source_release', self.build)
        self.build_patch.start()
        self.addCleanup(self.build_patch.stop)
        self.http = await self.open_http()
        self.addAsyncCleanup(self.close_http)

    async def close_http(self):
        await self.http.close()

    async def open_http(self):
        http = TestClient(TestServer(create_app('http://server', hub=self.hub, client_factory=self.factory,
            metrics_endpoint=str(self.metrics.make_url('')).rstrip('/'), state_dir=self.root / 'state', console_settings=self.settings)))
        await http.start_server()
        return http

    def copy_release(self, source, destination, *, environment):
        self.assertEqual((source / 'agent.py').read_text(), 'source-before')
        self.assertNotIn('PRIVATE_TEST_SECRET', environment)
        shutil.copytree(self.release, destination)
        return deepcopy(self.component)

    def process_response(self, command, payload, **kwargs):
        action = command[-1]
        if action == 'targets':
            return deepcopy(self.targets)
        if action == 'credentials':
            return {'credential_ref': payload['reference'], 'workers': [{'worker_id': 'worker-1', 'state': 'succeeded'}]}
        if action in {'create', 'status', 'stop'}:
            return {'submission_id': payload['id'], 'state': 'RUNNING', 'start_time_ms': 10, 'end_time_ms': None}
        if action == 'configuration':
            return {'execution_config': {'source': 'saved_launch_recipe', 'trainer': {'algorithm': {'adv_estimator': 'grpo'}}}}
        if action in {'metrics', 'logs'}:
            return {'records': [], 'next_offset': 0, 'reset': False, 'has_more': False}
        raise AssertionError(command)

    async def post(self, path, body, key='operation-test-1'):
        return await self.http.post(path, json=body, headers={**self.headers, 'Idempotency-Key': key})

    async def finished(self, key='operation-test-1'):
        for _ in range(200):
            response = await self.http.get('/api/operations/' + key, headers=self.headers)
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
            if result['state'] != 'running':
                return result
            await asyncio.sleep(0.01)
        self.fail('Operation did not finish')

    async def test_loopback_management_needs_no_token_and_rejects_external_host(self):
        await self.http.close()
        self.settings['authentication'] = 'loopback'
        self.http = await self.open_http()
        response = await self.http.get('/api/capabilities')
        self.assertFalse((await response.json())['authorization_required'])
        response = await self.http.get('/api/operations')
        self.assertEqual(response.status, 200, await response.text())
        response = await self.http.get('/api/operations', headers={'Host': 'outside.example'})
        self.assertEqual(response.status, 403)
        response = await self.http.post('/api/uploads', headers={'Origin': 'http://outside.example'})
        self.assertEqual(response.status, 403)

    async def test_slime_capability_and_template_follow_configured_frameworks(self):
        await self.http.close()
        target = self.settings['training']
        self.settings['training'] = {'control_python': '/trusted/control/python',
            'environments': {'slime': target}}
        self.http = await self.open_http()
        response = await self.http.get('/api/capabilities', headers=self.headers)
        self.assertEqual((await response.json())['training_frameworks'], {'slime': ['sync']})
        response = await self.http.get('/api/trainings/templates?framework=slime&mode=sync', headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['trainer']['model_recipe'], 'qwen2.5-0.5B')
        response = await self.http.get('/api/trainings/templates?framework=slime&mode=async', headers=self.headers)
        self.assertEqual(response.status, 400, await response.text())
        self.assertFalse(any(call.args[0][-1] == 'create' for call in self.process.call_args_list))

    async def test_worker_page_forwards_bounded_query_and_preserves_global_totals(self):
        response=await self.http.get('/api/workers/page?search=worker&state=unready&offset=0&limit=1')
        self.assertEqual(response.status,200,await response.text())
        value=await response.json()
        self.assertEqual(value['total_workers'],50)
        self.assertEqual(value['ready_capacity'],4)
        self.assertEqual(value['offline_workers'],40)
        self.assertEqual(len(value['workers']),1)
        self.assertEqual(self.worker_page_queries,[{'search':'worker','state':'unready','offset':'0','limit':'1'}])
        for query in ('limit=101','offset=-1','state=imaginary','limit=1&limit=2','host=outside'):
            self.assertEqual((await self.http.get('/api/workers/page?'+query)).status,400)
        self.assertEqual(len(self.worker_page_queries),1)

    async def test_worker_schema_mismatch_is_json_and_blocks_submission_before_effects(self):
        await self.post('/api/credentials', {'secret': 'fixture-relay'})
        operation = await self.finished()
        reference = operation['result']['credential_ref']
        private = 'PRIVATE_WORKER_PAYLOAD'
        self.workers[0]['registration']['future_field'] = {'secret': private}
        with self.assertLogs('uenv.bridge.web', level='WARNING') as logs:
            for path in ('/api/workers', '/api/workers/page?limit=1'):
                response = await self.http.get(path)
                self.assertEqual(response.status, 502)
                self.assertEqual(await response.json(), {'error': 'WORKER_STATUS_UNAVAILABLE'})
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            response = await self.post('/api/runs', {
                'run': {'model': {'credential_ref': reference}},
                'samples': [{'task': {}}]}, key='schema-blocked-run')
            self.assertEqual(response.status, 502)
            self.assertEqual(await response.json(), {'error': 'WORKER_STATUS_UNAVAILABLE'})
        self.client.prepare.assert_not_called()
        self.client.submit.assert_not_called()
        self.assertIn('ValidationError', '\n'.join(logs.output))
        self.assertIn('additionalProperties', '\n'.join(logs.output))
        self.assertNotIn(private, '\n'.join(logs.output))

    async def test_worker_upstream_failure_is_json_without_private_response(self):
        for status in (503, 200):
            with self.subTest(upstream_status=status):
                self.metrics_failure = (status, 'PRIVATE_UPSTREAM_RESPONSE')
                with self.assertLogs('uenv.bridge.web', level='WARNING') as logs:
                    response = await self.http.get('/api/workers')
                self.assertEqual(response.status, 502)
                self.assertEqual(await response.json(), {'error': 'WORKER_STATUS_UNAVAILABLE'})
                self.assertNotIn('PRIVATE_UPSTREAM_RESPONSE', '\n'.join(logs.output))

    async def test_management_requires_auth_before_effects_and_keeps_read_queries(self):
        for path, body in [('/api/packages/publish', self.sources), ('/api/resources/enable', {}), ('/api/trainings', {}), ('/api/credentials', {'secret': 'secret'}), ('/api/runs', {'run': {}, 'samples': []})]:
            with self.subTest(path=path):
                response = await self.http.post(path, json=body)
                self.assertEqual(response.status, 403)
        self.process.assert_not_called()
        self.build.assert_not_called()
        self.factory.assert_not_called()
        response = await self.http.get('/api/packages?role=agent&search=plain')
        self.assertEqual(response.status, 200)
        self.hub.list_packages.assert_called_once_with(role='agent', search='plain', offset=0, limit=20)
        response = await self.http.get('/api/capabilities')
        content = await response.text()
        self.assertNotIn(TOKEN, content)
        self.assertNotIn('/trusted/', content)
        self.assertTrue(json.loads(content)['publication'])

    async def test_token_rotation_and_cross_origin_remain_enforced(self):
        response = await self.http.get('/api/operations', headers={**self.headers, 'Origin': 'https://other.invalid'})
        self.assertEqual(response.status, 403)
        self.token.write_text('z' * 40)
        self.assertEqual((await self.http.get('/api/operations', headers=self.headers)).status, 403)
        self.assertEqual((await self.http.get('/api/operations', headers={'Authorization': 'Bearer ' + 'z' * 40})).status, 200)

    async def test_publish_reuses_sdk_and_returns_verified_identity(self):
        response = await self.post('/api/packages/publish', self.sources)
        self.assertEqual(response.status, 202, await response.text())
        operation = await self.finished()
        self.assertEqual(operation['state'], 'succeeded', operation)
        self.assertEqual(operation['result'], {'component': self.component, 'role': 'agent', 'published': True})
        self.build.assert_called_once()
        self.hub.publish_package.assert_called_once()
        self.assertFalse((self.root / 'state/operations/operation-test-1').exists())
        second = await self.post('/api/packages/publish', self.sources)
        self.assertEqual(second.status, 200)
        self.build.assert_called_once()
        self.hub.publish_package.assert_called_once()
        conflict = await self.post('/api/packages/publish', {**self.sources, 'files': {**self.sources['files'], 'agent.py': 'different'}})
        self.assertEqual(conflict.status, 409, await conflict.text())

    async def test_unknown_publish_restarts_with_exact_immutable_release(self):
        self.hub.publish_package.side_effect = OSError('private secret in exception')
        await self.post('/api/packages/publish', self.sources)
        unknown = await self.finished()
        self.assertEqual(unknown['state'], 'unknown')
        self.assertEqual(unknown['error'], 'OSError')
        self.assertNotIn('private secret', json.dumps(unknown))
        await self.http.close()
        self.http = await self.open_http()
        self.hub.publish_package.side_effect = None
        response = await self.post('/api/operations/operation-test-1/retry', {})
        self.assertEqual(response.status, 202)
        done = await self.finished()
        self.assertEqual(done['state'], 'succeeded', done)
        self.build.assert_called_once()
        self.assertEqual(self.hub.publish_package.call_args_list[0], self.hub.publish_package.call_args_list[1])

    async def test_validation_build_does_not_publish_and_wrong_role_fails(self):
        await self.post('/api/packages/validate', self.sources)
        operation = await self.finished()
        self.assertEqual(operation['state'], 'succeeded')
        self.assertFalse(operation['result']['published'])
        self.hub.publish_package.assert_not_called()
        await self.post('/api/packages/publish', {**self.sources, 'role': 'tools'}, key='wrong-role-test')
        self.assertEqual((await self.finished('wrong-role-test'))['error'], 'PACKAGE_ROLE_MISMATCH')
        self.hub.publish_package.assert_not_called()

    async def test_input_paths_and_selection_are_rejected_before_build(self):
        for name in ('../outside.py', '/absolute', 'a\\b', 'a//b', 'a/./b'):
            response = await self.post('/api/packages/publish', {'role': 'agent', 'files': {name: 'x'}})
            self.assertEqual(response.status, 400, await response.text())
        response = await self.post('/api/packages/publish', {**self.sources, 'command': 'echo surprise'})
        self.assertEqual(response.status, 400)
        self.build.assert_not_called()

    async def test_upload_stream_integrity_and_explicit_cleanup(self):
        content = zip_bytes([('pyproject.toml', 'abc'), ('agent.py', 'hello')])
        response = await self.http.post('/api/uploads', data=content, headers={**self.headers, 'Content-Type': 'application/zip', 'X-Filename': '%E6%B5%8B%E8%AF%95.zip'})
        self.assertEqual(response.status, 201, await response.text())
        upload = await response.json()
        self.assertEqual(upload['digest'], 'sha256:' + hashlib.sha256(content).hexdigest())
        self.assertEqual(upload['name'], '测试.zip')
        file = self.root / 'state/uploads' / upload['id'] / 'input.zip'
        self.assertEqual(file.read_bytes(), content)
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        response = await self.http.delete('/api/uploads/'+upload['id'], headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertFalse(file.exists())

    async def test_missing_source_is_distinct_from_transport_failure(self):
        self.hub.package_sources.side_effect = FileNotFoundError('private source absent')
        self.assertEqual((await self.http.post('/api/packages/source', json=self.component)).status, 404)
        self.hub.package_sources.side_effect = OSError('private network credential')
        response = await self.http.post('/api/packages/source', json=self.component)
        self.assertEqual(response.status, 502)
        self.assertNotIn('private', await response.text())

    async def test_enable_reuses_resource_preparation_and_reports_partial_failure(self):
        body = {'role': 'agent', 'component': self.component, 'worker_ids': ['worker-1']}
        with patch('uenv.bridge.resource_preparation.warm_resource', return_value={
                'workers': [{'worker_id': 'worker-1', 'state': 'failed', 'error': 'CONFIGURATION_CONFLICT'}]}) as warm:
            response = await self.post('/api/resources/enable', body)
            self.assertEqual(response.status, 202, await response.text())
            operation = await self.finished()
        self.assertEqual(operation['state'], 'partial_failed', operation)
        warm.assert_called_once()
        self.assertEqual(warm.call_args.args[:4], (self.client, self.hub, 'operation-test-1', body))
        self.assertFalse(any(c.args[0][-1] == 'enable' for c in self.process.call_args_list))

    async def test_enable_rejects_unmanaged_nodes_mismatch_and_empty_delivery(self):
        body = {'role': 'agent', 'component': self.component, 'worker_ids': ['unknown']}
        self.assertEqual((await self.post('/api/resources/enable', body)).status, 400)
        body['worker_ids'] = ['worker-1']
        with patch('uenv.bridge.resource_preparation.warm_resource', return_value={'workers': []}):
            await self.post('/api/resources/enable', body)
            self.assertEqual((await self.finished())['state'], 'unknown')
        self.assertEqual((await self.finished())['error'], 'INVALID_WORKER_DELIVERY_RESULT')

    async def test_credential_is_stdin_only_and_never_in_journal_or_response(self):
        secret = 'actual-secret-that-must-not-be-logged'
        await self.post('/api/credentials', {'secret': secret})
        operation = await self.finished()
        self.assertEqual(operation['state'], 'succeeded', operation)
        reference = operation['result']['credential_ref']
        self.assertEqual(reference, 'console_operation-test-1')
        self.assertNotIn(secret, json.dumps(operation))
        call = next(c for c in self.process.call_args_list if c.args[0][-1] == 'credentials')
        self.assertNotIn(secret, ' '.join(call.args[0]))
        self.assertEqual(call.args[1], {'reference': reference, 'secret': secret})
        for path in (self.root / 'state').rglob('*'):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes(), str(path))
        response = await self.post('/api/credentials', {'secret': 'changed'}, key='operation-test-1')
        self.assertEqual(response.status, 409)

    async def test_credential_requires_managed_coverage_and_confirmed_submission(self):
        self.workers[0]['registration']['worker_id'] = 'not-managed'
        self.assertEqual((await self.post('/api/credentials', {'secret': 'secret'})).status, 400)
        response = await self.post('/api/runs', {'run': {'model': {'credential_ref': 'console_unknown-one'}}, 'samples': [{'task': {}}]}, key='run-start-1')
        self.assertEqual(response.status, 409)
        self.client.prepare.assert_not_called()

    async def test_offline_history_does_not_require_credential_delivery_but_rejoin_does(self):
        retired = deepcopy(self.workers[0])
        retired['registration']['worker_id'] = 'retired-worker'
        if 'heartbeat' in retired:
            retired['heartbeat']['worker_id'] = 'retired-worker'
        retired.update(state='offline', ready=False)
        self.workers.append(retired)
        response = await self.post('/api/credentials', {'secret': 'relay-secret'})
        self.assertEqual(response.status, 202, await response.text())
        self.assertEqual((await self.finished())['state'], 'succeeded')
        for state in ('ready', 'unready', 'missing_heartbeat', 'draining'):
            retired.update(state=state, ready=state == 'ready')
            response = await self.post('/api/credentials', {'secret': 'relay-secret'}, key='another-key-01')
            self.assertEqual(response.status, 400, state)

    async def test_missing_training_is_404_without_submission_or_private_details(self):
        response = await self.http.get('/api/trainings/missing-training-1', headers=self.headers)
        self.assertEqual(response.status, 404, await response.text())
        self.assertNotIn('missing-training-1', await response.text())
        self.assertNotIn(TOKEN, await response.text())
        self.process.assert_not_called()
        self.client.management.get.assert_not_called()
        response = await self.http.get('/api/trainings/invalid.id', headers=self.headers)
        self.assertEqual(response.status, 400, await response.text())

    async def test_training_internal_key_error_is_not_reported_as_missing_identity(self):
        with patch.object(SubmissionJournal, 'get_operation', side_effect=KeyError('private-internal-field')):
            response = await self.http.get('/api/trainings/existing-training-1', headers=self.headers)
        self.assertEqual(response.status, 400, await response.text())
        self.assertNotIn('private-internal-field', await response.text())
        self.process.assert_not_called()

    async def test_browser_integral_json_training_numbers_reach_existing_admission(self):
        cfg = template({'release_directory': str(ROOT)}, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model'
        cfg['actor_rollout_ref']['rollout'].update(temperature=1, top_p=1)
        cfg['actor_rollout_ref']['actor']['entropy_coeff'] = 0
        run = {'purpose': 'training', 'model': {'model_id': '/shared/model'}, 'dataset': {'id': 'data', 'split': 'train'}}
        validation = {**run, 'dataset': {'id': 'data', 'split': 'test'}}
        body = {'run': run, 'validation_run': validation, 'trainer': cfg, 'mode': 'sync'}
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({}, {})) as resolve, patch('uenv.bridge.training_management.register_training'):
            response = await self.post('/api/trainings', body, key='training-json-number-1')
            self.assertEqual(response.status, 202, await response.text())
            operation = await self.finished('training-json-number-1')
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual(operation['state'], 'succeeded')
        call = next(c for c in self.process.call_args_list if c.args[0][-1] == 'create')
        self.assertEqual(call.args[1]['request'], body)

    async def test_training_hub_validation_resolves_both_before_admission(self):
        cfg = template({'release_directory': str(ROOT)}, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model'
        run = {'purpose': 'training', 'model': {'model_id': '/shared/model'}, 'dataset': {'id': 'data', 'split': 'train'}}
        validation = {**run, 'dataset': {'id': 'data', 'split': 'test'}}
        body = {'run': run, 'validation_run': validation, 'trainer': cfg, 'mode': 'sync'}
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({}, {})) as resolve, patch('uenv.bridge.training_management.register_training'):
            response = await self.post('/api/trainings', body, key='training-hub-val-1')
            self.assertEqual(response.status, 202, await response.text())
            operation = await self.finished('training-hub-val-1')
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual(operation['state'], 'succeeded')
        call = next(c for c in self.process.call_args_list if c.args[0][-1] == 'create')
        self.assertEqual(call.args[1]['request']['validation_run'], validation)
        # A changed default environment does not reinterpret an old VeRL receipt.
        await self.http.close()
        self.settings['training'] = {'control_python': '/new/control/python', 'environments': {
            'slime': {'python': '/new/slime/python', 'ray_endpoint': 'http://slime:8265',
                      'shared_directory': str(self.root/'slime')}}}
        self.http = await self.open_http()
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({}, {})):
            response = await self.post('/api/trainings', {**body, 'framework': 'verl'}, key='training-hub-val-1')
            self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(sum(c.args[0][-1] == 'create' for c in self.process.call_args_list), 1)

    async def test_configuration_validation_without_ray_does_not_submit(self):
        settings = {k:v for k,v in self.settings.items() if k != 'training'}
        http = TestClient(TestServer(create_app('http://server', hub=self.hub,
            client_factory=self.factory, state_dir=self.root/'assistant-state', console_settings=settings)))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        response = await http.get('/api/trainings/templates')
        self.assertEqual(response.status, 403)
        response = await http.get('/api/trainings/templates', headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        cfg = (await response.json())['trainer']
        cfg['actor_rollout_ref']['model']['path'] = '/user/model'
        run = {'purpose':'training', 'model':{'model_id':'/user/model'}, 'dataset':{'id':'data','split':'train'}}
        cfg['uenv']['validation_run'] = {**run, 'dataset':{'id':'data','split':'test'}}
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({},{})) as resolve:
            response = await http.post('/api/trainings/validate', json={'run':run,'trainer':cfg,'mode':'sync'}, headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(await response.json(), {'valid':True})
        self.assertEqual(resolve.call_count, 2)
        self.process.assert_not_called()
        self.client.management.register_training.assert_not_called()
        response = await http.get('/api/operations', headers=self.headers)
        self.assertEqual((await response.json())['operations'], [])
        cfg['uenv']['validation_run'] = run
        response = await http.post('/api/trainings/validate', json={'run':run,'trainer':cfg,'mode':'sync'}, headers=self.headers)
        self.assertEqual(response.status, 400)
        self.assertEqual(await response.json(), {'error':'TRAIN_VALIDATION_OVERLAP'})

    async def test_nested_validation_reaches_original_managed_training(self):
        cfg = template({}, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model'
        run = {'purpose':'training', 'model':{'model_id':'/shared/model'}, 'dataset':{'id':'data','split':'train'}}
        validation = {**run, 'dataset':{'id':'data','split':'test'}}
        cfg['uenv']['validation_run'] = validation
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({},{})):
            response = await self.post('/api/trainings', {'run':run,'trainer':cfg,'mode':'sync'}, key='training-two-yaml')
            self.assertEqual(response.status, 202, await response.text())
            await self.finished('training-two-yaml')
        call = next(c for c in self.process.call_args_list if c.args[0][-1] == 'create')
        self.assertEqual(call.args[1]['request']['validation_run'], validation)
        self.assertNotIn('validation_run', call.args[1]['request']['trainer']['uenv'])

    async def test_training_missing_validation_exposes_only_stable_code(self):
        cfg = template({'release_directory': str(ROOT)}, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model'
        body = {'run': {'purpose': 'training', 'model': {'model_id': '/shared/model'}}, 'trainer': cfg, 'mode': 'sync'}
        response = await self.post('/api/trainings', body, key='training-no-val-1')
        self.assertEqual(response.status, 400)
        self.assertEqual(await response.json(), {'error': 'INVALID_VALIDATION_INPUT'})
        self.process.assert_not_called()

    async def test_training_submit_uses_verl_environment_and_fixed_identity(self):
        cfg = template({'release_directory': str(ROOT)}, 'sync')
        cfg['actor_rollout_ref']['model']['path'] = '/shared/model'
        heldout = self.root / 'training/heldout/input'
        heldout.mkdir(parents=True, mode=0o700)
        for directory in (heldout.parent, heldout.parent.parent): directory.chmod(0o700)
        (heldout / 'samples.jsonl').write_text('{"task":{"sample_id":"validation","dataset":{"id":"data"}}}\n')
        (heldout / 'train.yaml').write_text('purpose: training\nmodel:\n  model_id: /shared/model\n')
        for path in heldout.iterdir(): path.chmod(0o600)
        cfg['data']['val_files'] = [str(heldout / 'samples.jsonl')]
        body = {'run': {'purpose': 'training', 'model': {'model_id': '/shared/model'}}, 'trainer': cfg, 'mode': 'sync', 'name': 'real training'}
        with patch('uenv.bridge.web.resolve_hub_run', return_value=({}, {})) as resolve, patch('uenv.bridge.training_management.register_training'):
            response = await self.post('/api/trainings', body, key='training-test-1')
        self.assertEqual(response.status, 202, await response.text())
        operation = await self.finished('training-test-1')
        self.assertEqual(operation['state'], 'succeeded', operation)
        self.assertEqual(operation['result']['state'], 'RUNNING')
        resolve.assert_called_once()
        call = next(c for c in self.process.call_args_list if c.args[0][-1] == 'create')
        self.assertEqual(call.args[0], ['/trusted/training/python', '-m', 'uenv.bridge.training_jobs', 'create'])
        self.assertEqual(call.args[1]['id'], 'training-test-1')
        response = await self.http.get('/api/trainings/training-test-1', headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        detail = await response.json()
        self.assertEqual(detail['job']['state'], 'RUNNING')
        self.assertEqual(detail['execution_config']['trainer']['algorithm']['adv_estimator'], 'grpo')
        self.assertEqual(detail['trainer'], body['trainer'])
        response = await self.post('/api/trainings/training-test-1/stop', {'cancel_sampling': True})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['state'], 'RUNNING')
        self.assertTrue(next(c for c in self.process.call_args_list if c.args[0][-1] == 'stop').args[1]['cancel_sampling'])


class ArchiveAndJournalTests(unittest.TestCase):
    def test_archive_traversal_duplicates_and_symlinks_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, names in enumerate([[('../escape', 'bad')], [('x', 'a'), ('x', 'b')], [('a\\b','bad')]]):
                path = root / f'{index}.zip'; path.write_bytes(zip_bytes(names))
                with self.assertRaises(ValueError):
                    _extract_upload(path, root / f'out{index}')
            path = root / 'link.zip'
            with zipfile.ZipFile(path, 'w') as archive:
                entry = zipfile.ZipInfo('link'); entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(entry, '../outside')
            with self.assertRaises(ValueError):
                _extract_upload(path, root / 'outlink')
            self.assertFalse((root / 'escape').exists())

    def test_operation_recovery_kind_conflicts_and_private_projection(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = SubmissionJournal(temporary, 'http://server')
            journal.begin_operation('operation-1', 'package_publish', 'hash1', {'files': {'secret-author.py': 'author-code'}})
            journal.update_operation('operation-1', stage='publishing')
            journal.close()
            journal = SubmissionJournal(temporary, 'http://server')
            try:
                value = journal.get_operation('operation-1')
                self.assertEqual(value['state'], 'unknown')
                self.assertNotIn('author-code', json.dumps(journal.list_operations()))
                with self.assertRaises(FileExistsError):
                    journal.begin_operation('operation-1', 'training', 'hash1', {})
                self.assertTrue(journal.retry_operation('operation-1'))
                self.assertFalse(journal.retry_operation('operation-1'))
                journal.register_upload('upload-1', 'data.zip', 5, 'sha256:'+'a'*64)
                journal.begin_operation('operation-2', 'dataset_publish', 'hash2', {'upload_id': 'upload-1'})
                with self.assertRaises(FileExistsError):
                    journal.delete_upload('upload-1')
                journal.update_operation('operation-2', state='succeeded')
                journal.delete_upload('upload-1')
                with self.assertRaises(KeyError): journal.upload('upload-1')
            finally:
                journal.close()
