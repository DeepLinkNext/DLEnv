import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.web import create_app, load_console_settings, management_identity
from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.web_training_routing import gateway_settings


class TrainingRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.token = self.root / 'token'
        self.token.write_text('x' * 40)
        self.token.chmod(0o600)
        self.headers = {'Authorization': 'Bearer ' + 'x' * 40}
        self.calls = []
        self.ids = {'new-training-123'}
        self.probe_status = 200
        self.kind = 'training'
        app = web.Application()

        async def probe(request):
            self.assertEqual(request.headers.get('Authorization'), self.headers['Authorization'])
            self.assertEqual(request.headers.get('X-UEnv-Owner-Local'), '1')
            self.calls.append(('probe', request.match_info['id']))
            if self.probe_status != 200:
                return web.Response(status=self.probe_status)
            if request.match_info['id'] not in self.ids:
                return web.Response(status=404)
            return web.json_response({'id': request.match_info['id'], 'kind': self.kind})

        async def training(request):
            body = await request.read()
            self.calls.append((request.method, str(request.rel_url), body))
            if request.match_info['tail'].endswith('/export'):
                return web.Response(body=b'zip-output', content_type='application/zip',
                    headers={'Content-Disposition': 'attachment; filename="results.zip"'})
            return web.json_response({'id': request.match_info['tail'].split('/')[0],
                                      'state': 'RUNNING', 'query': dict(request.query)}, status=202 if request.method == 'POST' else 200)

        app.router.add_get('/api/operations/{id}', probe)
        app.router.add_route('*', '/api/trainings/{tail:.*}', training)
        self.peer = TestServer(app)
        await self.peer.start_server()
        self.addAsyncCleanup(self.peer.close)
        self.settings = {'token_file': str(self.token), 'release_directory': str(self.root),
            'training': {'python': '/unused/python', 'ray_endpoint': 'http://127.0.0.1:8265', 'shared_directory': str(self.root / 'jobs')},
            'training_gateways': [{'url': str(self.peer.make_url('')).rstrip('/'), 'token_file': str(self.token)}]}
        self.hub = Mock(origin=urlsplit('http://hub'))
        self.client = Mock()
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.client.management.catalog.return_value = {'items': [{'id': 'new-training-123'}], 'total': 1}
        self.http = await self.open_http()
        self.addAsyncCleanup(self.close_http)

    async def open_http(self):
        http = TestClient(TestServer(create_app('http://server', hub=self.hub,
            state_dir=self.root / 'state', console_settings=self.settings,
            client_factory=Mock(return_value=self.client))))
        await http.start_server()
        return http

    async def close_http(self):
        await self.http.close()

    async def test_new_ids_and_all_outputs_resolve_without_route_edits(self):
        for identifier in ['new-training-123', 'later-training-456']:
            self.ids.add(identifier)
            for suffix in ['', '/logs?offset=7&limit=3', '/metrics', '/checkpoints', '/runs']:
                response = await self.http.get('/api/trainings/' + identifier + suffix, headers=self.headers)
                self.assertEqual(response.status, 200, await response.text())
                self.assertEqual((await response.json())['id'], identifier)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = await self.http.get('/api/trainings/new-training-123/export', headers=self.headers)
        self.assertEqual(await response.read(), b'zip-output')
        self.assertIn('results.zip', response.headers['Content-Disposition'])
        response = await self.http.get('/api/operations/new-training-123', headers=self.headers)
        self.assertEqual((await response.json())['kind'], 'training')

    async def test_catalog_stays_on_server_and_stop_is_forwarded_once(self):
        response = await self.http.get('/api/trainings?limit=3', headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls, [])
        self.client.management.catalog.assert_called_once_with(purpose='training', limit=3, offset=0)
        response = await self.http.post('/api/trainings/new-training-123/stop',
            json={'cancel_sampling': False}, headers=self.headers)
        self.assertEqual(response.status, 202)
        forwarded = [c for c in self.calls if c[0] == 'POST']
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(json.loads(forwarded[0][2]), {'cancel_sampling': False})

    async def test_auth_origin_and_local_probe_prevent_unauthorized_or_recursive_lookup(self):
        path = '/api/trainings/new-training-123'
        self.assertEqual((await self.http.get(path)).status, 403)
        self.assertEqual((await self.http.get(path, headers={**self.headers, 'Origin': 'https://other.invalid'})).status, 403)
        self.assertEqual((await self.http.get(path, headers={**self.headers, 'X-UEnv-Owner-Local': '1'})).status, 404)
        self.assertEqual(self.calls, [])

    async def test_missing_task_nontraining_and_peer_failure_keep_distinct_errors(self):
        self.assertEqual((await self.http.get('/api/trainings/missing-training', headers=self.headers)).status, 404)
        self.kind = 'package_publish'
        self.assertEqual((await self.http.get('/api/operations/new-training-123', headers=self.headers)).status, 404)
        self.probe_status = 503
        response = await self.http.get('/api/trainings/new-training-123', headers=self.headers)
        self.assertEqual(response.status, 502)
        self.assertEqual(await response.text(), 'TRAINING_OWNER_UNAVAILABLE')
        self.probe_status = 302
        self.assertEqual((await self.http.get('/api/trainings/new-training-123', headers=self.headers)).status, 502)

    async def test_local_operations_do_not_probe_peers(self):
        await self.http.close()
        journal = SubmissionJournal(self.root / 'state', 'http://server')
        journal.begin_operation('local-operation-1', 'training', 'fingerprint', {})
        journal.close()
        self.http = await self.open_http()
        response = await self.http.get('/api/operations/local-operation-1', headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls, [])

    async def test_two_owners_refuse_forwarding(self):
        # Two separately configured endpoints claim the same training identity.
        second = TestServer(self.peer.app)
        await second.start_server()
        self.addAsyncCleanup(second.close)
        await self.http.close()
        self.settings['training_gateways'].append({'url': str(second.make_url('')).rstrip('/'), 'token_file': str(self.token)})
        self.http = await self.open_http()
        response = await self.http.get('/api/trainings/new-training-123', headers=self.headers)
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.text(), 'TRAINING_OWNER_AMBIGUOUS')
        self.assertTrue(all(c[0] == 'probe' for c in self.calls))


class TrainingGatewaySettingsTests(unittest.TestCase):
    def test_settings_resolve_private_token_and_preserve_journal_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'console.yaml'
            config.write_text('training_gateways:\n  - url: http://127.0.0.1:18380\n    token_file: ./owner.token\n')
            settings = load_console_settings(config)
            self.assertEqual(settings['training_gateways'][0]['token_file'], str(Path(directory) / 'owner.token'))
            self.assertEqual(management_identity(settings, 'http://hub'), management_identity({}, 'http://hub'))

    def test_reject_untrusted_origin_redirect_credentials_and_duplicate(self):
        for url in ['http://external.example', 'http://127.0.0.1:80/path', 'https://user:secret@example.com',
                    'https://example.com?next=1', 'file:///tmp/data']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                gateway_settings([{'url': url, 'token_file': '/tmp/token'}], '.')
        peer = {'url': 'http://127.0.0.1:18380', 'token_file': '/tmp/token'}
        with self.assertRaises(ValueError):
            gateway_settings([peer, peer], '.')
