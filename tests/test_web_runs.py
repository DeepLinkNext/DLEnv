"""HTTP run lifecycle: reuse SDK, persist request identity, never simulate success."""

import asyncio
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import zipfile

import grpc
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge import UEnvClient
from uenv.bridge.wire import encode, decode
from uenv.sdk import SchemaRegistry
from uenv.v1 import run_pb2, services_pb2_grpc
from uenv.bridge.web import create_app
from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.result_export import export_results
from tests import test_training_consumer as training_fixtures


class LostReply(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.DEADLINE_EXCEEDED

    def details(self):
        return "secret transport text"


class WebRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = training_fixtures.TrainingConsumerTests()
        fixture.setUp()
        self.fixture = fixture
        self.batch = deepcopy(fixture.batch)
        for schema_path in (Path(__file__).resolve().parents[1] / 'tests/fixtures/contracts/packages/gsm8k/schemas').glob('*.json'):
            fixture.registry.register(json.loads(schema_path.read_text()))
        self.run_id = self.batch['run_spec']['run_id']
        self.receipt = {'batch_id': self.batch['batch_id'], 'episode_ids': [row['episode_id'] for row in self.batch['episodes']]}
        self.client = Mock(registry=fixture.registry, index={})
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.client.prepare.return_value = self.batch
        self.client.prepare_hub.return_value = self.batch
        from uenv.bridge.evaluation import window_batch
        self.first_batch = window_batch(self.batch, 100, 0, len(self.batch['episodes']))
        self.receipt = {'batch_id': self.first_batch['batch_id'], 'episode_ids': [e['episode_id'] for e in self.first_batch['episodes']]}
        self.client.submit_prepared.return_value = self.receipt
        self.client.results.return_value = []
        self.client.management.register_run.return_value = {'stop_requested':False}
        resolver = patch('uenv.bridge.web.resolve_hub_run', return_value=(self.batch['run_spec'], {}))
        resolver.start()
        self.addCleanup(resolver.stop)
        self.client.run_spec.return_value = self.batch['run_spec']
        self.client.run_status.return_value = {'run_id': self.run_id, 'cancellation_requested': False, 'counts': []}
        self.factory = Mock(return_value=self.client)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = Mock()
        self.http = await self.open_http()
        async def close_http():
            await self.http.close()
        self.addAsyncCleanup(close_http)
        self.key = 'request-id-0001'
        self.input = {'name': 'A real request', 'run': {'run_id': self.run_id, 'purpose': 'evaluation', 'dataset': self.batch['episodes'][0]['task']['dataset']}}

    async def open_http(self):
        http = TestClient(TestServer(create_app('http://server:19100', hub=self.hub, state_dir=self.temp.name, client_factory=self.factory)))
        await http.start_server()
        return http

    async def post(self, body=None, key=None):
        return await self.http.post('/api/runs', json=self.input if body is None else body,
                                    headers={'Idempotency-Key': key or self.key})

    async def terminal(self, expected):
        async def wait():
            while True:
                response = await self.http.get('/api/submissions/' + self.key)
                self.assertEqual(response.status, 200)
                item = await response.json()
                if item['state'] not in {'preparing', 'submitting'}:
                    self.assertEqual(item['state'], expected, item)
                    return item
                await asyncio.sleep(0.005)
        return await asyncio.wait_for(wait(), 5)

    async def test_hub_preparation_returns_real_receipt_and_removes_private_payload(self):
        response = await self.post()
        self.assertEqual(response.status, 202)
        item = await self.terminal('accepted')
        self.client.prepare_hub.assert_called_once_with(self.input['run'], hub=self.hub, seed=0)
        await self.wait_batches(1)
        self.client.submit_prepared.assert_called_once_with(self.first_batch)
        self.client.submit.assert_not_called()
        self.assertEqual(item['run_id'], self.run_id)  # BatchReceipt contains no run_id.
        self.assertNotIn('receipt', item)  # Management accepted; Server receipt belongs to a later window.
        self.assertNotIn('private_data', json.dumps(item))
        with closing(sqlite3.connect(Path(self.temp.name) / 'submissions.sqlite3')) as db:
            self.assertIsNone(db.execute('SELECT prepared FROM submissions').fetchone()[0])
        self.assertEqual((Path(self.temp.name) / 'submissions.sqlite3').stat().st_mode & 0o777, 0o600)
        page = await (await self.http.get('/api/submissions')).json()
        self.assertEqual(page['submissions'], [item])

    async def test_same_key_after_acceptance_returns_receipt_without_preparation(self):
        await self.post()
        original = await self.terminal('accepted')
        response = await self.post()
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), original)
        self.assertEqual(self.client.prepare_hub.call_count, 1)
        await self.wait_batches(1)
        self.assertEqual(self.client.submit_prepared.call_count, 1)

    async def test_seed_is_part_of_identity_and_defaults_to_zero(self):
        await self.post()
        await self.terminal('accepted')
        self.assertEqual((await self.post({**self.input, 'seed': 0})).status, 200)
        self.assertEqual((await self.post({**self.input, 'seed': 17})).status, 409)
        self.assertEqual(self.client.prepare_hub.call_count, 1)

    async def test_invalid_seed_is_rejected_before_preparation(self):
        for seed in [-1, True, 1.5, '17', None]:
            with self.subTest(seed=seed):
                self.assertEqual((await self.post({**self.input, 'seed': seed})).status, 400)
        self.client.prepare_hub.assert_not_called()

    async def test_same_key_different_input_conflicts_before_sdk(self):
        await self.post()
        await self.terminal('accepted')
        response = await self.post({**self.input, 'name': 'different'})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.client.prepare_hub.call_count, 1)

    async def test_default_seed_preserves_identity_and_changed_seed_conflicts(self):
        await self.post()
        original = await self.terminal('accepted')
        response = await self.post({**self.input, 'seed': 0})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), original)
        response = await self.post({**self.input, 'seed': 73})
        self.assertEqual(response.status, 409)
        self.client.prepare_hub.assert_called_once()

    async def test_seed_reaches_validated_batch_and_invalid_seeds_never_submit(self):
        from tests.dataset_fixtures import install_samples
        from uenv.sdk.data_preparation import _digest
        samples = [{key: deepcopy(self.batch['episodes'][0][key])
                    for key in ('task', 'private_data')}]
        samples[0]['task']['input_digest'] = _digest(samples[0]['task']['input'])
        run = deepcopy(self.batch['run_spec'])
        with UEnvClient('http://127.0.0.1:1', registry=self.fixture.registry) as client:
            install_samples(client, run['dataset_package'], samples)
            self.client.prepare.side_effect = client.prepare
            self.client.submit_prepared.side_effect = lambda batch: {
                'batch_id': batch['batch_id'],
                'episode_ids': [e['episode_id'] for e in batch['episodes']],
            }
            await self.post({'run': run, 'samples': samples, 'seed': 73})
            await self.terminal('accepted')
            await self.wait_batches(1)
            submitted = self.client.submit_prepared.call_args.args[0]
            self.assertEqual(submitted['episodes'][0]['seed'], 73)
            for index, seed in enumerate((-1, False, None, '73', 1.5)):
                with self.subTest(seed=seed):
                    self.key = f'invalid-seed-{index:04d}'
                    self.assertEqual((await self.post({'run': run, 'samples': samples, 'seed': seed})).status, 400)
            self.assertEqual(self.client.submit_prepared.call_count, 1)
            self.client.prepare_hub.assert_not_called()

    async def test_simultaneous_duplicate_requests_admit_only_one_preparation(self):
        entered, release = threading.Event(), threading.Event()
        def prepare(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return self.batch
        self.client.prepare_hub.side_effect = prepare
        self.addCleanup(release.set)
        try:
            self.assertEqual((await self.post()).status, 202)
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            second = await self.post()
            self.assertEqual(second.status, 202)
            self.assertEqual((await second.json())['state'], 'preparing')
            self.client.prepare_hub.assert_called_once()
        finally:
            release.set()
        await self.terminal('accepted')

    async def wait_batches(self, count):
        async def wait():
            while self.client.submit_prepared.call_count < count:
                await asyncio.sleep(0.02)
        await asyncio.wait_for(wait(), 5)

    async def test_lost_reply_and_restart_replay_the_exact_saved_batch(self):
        self.client.submit_prepared.side_effect = LostReply()
        self.batch['episodes'][0]['seed'] = 73
        self.first_batch['episodes'][0]['seed'] = 73
        await self.post({**self.input, 'seed': 73})
        await self.terminal('accepted')
        await self.wait_batches(1)
        await self.http.close()
        self.client.submit_prepared.side_effect = None
        self.http = await self.open_http()
        await self.wait_batches(2)
        self.client.prepare_hub.assert_called_once()
        self.assertEqual(self.client.prepare_hub.call_args.kwargs['seed'], 73)
        calls = self.client.submit_prepared.call_args_list
        self.assertEqual(calls[0].args[0], calls[1].args[0])
        self.assertEqual(calls[1].args[0]['episodes'][0]['request_id'], self.batch['episodes'][0]['request_id'])
        self.assertEqual(calls[1].args[0]['episodes'][0]['seed'], 73)

    async def test_prepare_failure_is_not_an_unknown_remote_commit(self):
        self.client.prepare_hub.side_effect = ValueError('password=secret')
        await self.post()
        item = await self.terminal('failed')
        self.client.submit_prepared.assert_not_called()
        self.assertNotIn('secret', json.dumps(item))
        self.assertEqual(item['run_id'], self.run_id)
        await self.http.post('/api/submissions/' + self.key + '/retry', json={})
        await self.terminal('failed')
        self.assertEqual(self.client.prepare_hub.call_count, 2)
        self.client.submit_prepared.assert_not_called()

    async def test_receipt_identity_mismatch_is_not_reported_as_accepted(self):
        self.client.submit_prepared.return_value = {**self.receipt, 'batch_id': 'other'}
        await self.post()
        await self.terminal('accepted')
        await self.wait_batches(1)
        with closing(sqlite3.connect(Path(self.temp.name) / 'submissions.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT next_index FROM run_windows').fetchone()[0], 0)

    async def test_generated_run_identity_and_window_survive_failed_preparation_and_restart(self):
        body = deepcopy(self.input)
        del body["run"]["run_id"]
        body["batch_size"] = 3
        body["seed"] = 2147483647
        self.client.prepare_hub.side_effect = ValueError("temporarily unavailable")
        response = await self.post(body)
        first = await response.json()
        self.assertIn("run_id",first)
        failed = await self.terminal("failed")
        self.assertEqual(failed["run_id"],first["run_id"])
        await self.http.close()
        self.http = await self.open_http()
        def prepare(run, **kwargs):
            value = deepcopy(self.batch)
            value["run_spec"]["run_id"] = run["run_id"]
            return value
        self.client.prepare_hub.side_effect = prepare
        response = await self.http.post("/api/submissions/"+self.key+"/retry",json={})
        self.assertEqual(response.status,202)
        accepted = await self.terminal("accepted")
        self.assertEqual(accepted["run_id"],first["run_id"])
        calls = self.client.prepare_hub.call_args_list
        self.assertEqual(calls[0],calls[1])
        self.assertEqual(calls[1].kwargs['seed'],2147483647)
        with closing(sqlite3.connect(Path(self.temp.name)/"submissions.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT batch_size FROM run_windows").fetchone()[0],3)
            self.assertIsNone(db.execute("SELECT intent FROM submissions").fetchone()[0])

    async def test_standardized_samples_reuse_prepare_not_hub_preparation(self):
        samples = [{'task': {'input': {'question': '2+3?'}}}]
        await self.post({'run': {'run_id':self.run_id, 'purpose': 'evaluation'}, 'samples': samples, 'seed': 91})
        await self.terminal('accepted')
        self.client.prepare.assert_called_once_with({'run_id':self.run_id, 'purpose': 'evaluation'}, samples, seed=91)
        self.client.prepare_hub.assert_not_called()

    async def test_configuration_query_reads_server_and_optional_web_name(self):
        await self.post()
        await self.terminal('accepted')
        response = await self.http.get('/api/runs/' + self.run_id + '/config')
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertEqual(result['run_spec'], self.batch['run_spec'])
        self.assertEqual(result['name'], self.input['name'])
        self.client.run_spec.assert_called_once_with(self.run_id)
        self.assertNotIn('private_data', json.dumps(result))

    async def test_invalid_or_private_config_does_not_enter_journal(self):
        for body in (
            {**self.input, 'shell': 'bad'}, {**self.input, 'samples': None},
            {**self.input, 'name': {}}, {**self.input, 'run': []},
            {'run': {'model': {'api_key': 'secret'}}},
            {'run': {'model': {'endpoint': 'https://user:secret@example.invalid'}}},
            {'run': {'model': {'headers': {'Authorization': 'secret'}}}},
        ):
            with self.subTest(body=body):
                self.assertEqual((await self.post(body)).status, 400)
        self.factory.assert_not_called()
        self.assertEqual((await (await self.http.get('/api/submissions')).json())['submissions'], [])

    async def test_cross_origin_and_unknown_retry_cannot_trigger_sdk(self):
        response = await self.http.post('/api/runs', json=self.input, headers={'Idempotency-Key': self.key, 'Origin': 'https://other.invalid'})
        self.assertEqual(response.status, 403)
        self.assertEqual((await self.http.get('/api/submissions/request-missing')).status, 404)
        self.assertEqual((await self.http.post('/api/submissions/request-missing/retry', json={})).status, 404)
        self.assertEqual((await self.http.post('/api/submissions/request-missing/retry', json={'run': {}})).status, 400)
        self.factory.assert_not_called()

    async def test_result_episode_filter_uses_existing_cursor(self):
        self.client.results.return_value = []
        response = await self.http.get('/api/runs/run-a/results?episode_id=episode-a&after_sequence=7&limit=2')
        self.assertEqual(response.status, 200)
        self.client.results.assert_called_once_with('run-a', episode_id='episode-a', after_sequence=7, limit=2)

    async def test_invalid_pagination_and_cancel_body_do_not_reach_sdk(self):
        for path in ('/api/runs?limit=0', '/api/runs?limit=101', '/api/runs?limit=2&limit=3',
                     '/api/runs/run-a/results?after_sequence=-1', '/api/runs/run-a/results?limit=0',
                     '/api/submissions?limit=101', '/api/runs/run-a/results?private=true'):
            self.assertEqual((await self.http.get(path)).status, 400, path)
        self.assertEqual((await self.http.post('/api/runs/run-a/cancel', json={'shell': 'x'})).status, 400)
        self.factory.assert_not_called()

    async def test_validation_uses_existing_resolver_without_preparing_samples(self):
        with patch('uenv.bridge.web.resolve_hub_run', return_value=(self.batch['run_spec'], {})) as resolve:
            response = await self.http.post('/api/runs/validate', json={'run': self.input['run']})
            self.assertEqual(response.status, 200)
            resolve.assert_called_once_with(self.input['run'], self.hub, self.fixture.registry)
        self.client.prepare_hub.assert_not_called()
        self.client.submit_prepared.assert_not_called()

    async def test_export_reuses_authorized_reader_and_reports_partial_archive(self):
        f = self.fixture
        self.client.results.side_effect = [[{'sequence': 1, 'result': f.result}], []]
        self.client.load_trajectory.return_value = (dict(f.manifest, trajectory_status='final_partial'), f.events)
        self.client.read_result_file.side_effect = PermissionError('secret transport text')
        response = await self.http.get('/api/runs/' + f.result['run_id'] + '/export?attachments=true')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['X-UEnv-Export-Partial'], 'true')
        self.assertEqual(response.headers['X-UEnv-Export-Snapshot'], 'true')
        with zipfile.ZipFile(io.BytesIO(await response.read())) as archive:
            index = json.loads(archive.read('index.json'))
            self.assertEqual(index['exit_code'], 1)
            self.assertNotIn('secret', json.dumps(index))
            self.assertEqual(json.loads(archive.read('episode-000000/result.json')), f.result)
        self.client.read_result_file.assert_called()

    async def test_export_budget_failure_is_not_a_successful_empty_download(self):
        with patch('uenv.bridge.result_export.export_results', side_effect=OverflowError('limit')):
            response = await self.http.get('/api/runs/run-a/export')
            self.assertEqual(response.status, 507)
        self.assertEqual((await self.http.get('/api/runs/run-a/export?attachments=maybe')).status, 400)

    async def test_missing_state_configuration_preserves_legacy_service(self):
        other = TestClient(TestServer(create_app('http://server:19100', hub=self.hub, client_factory=self.factory)))
        await other.start_server()
        try:
            response = await other.post('/api/runs', json=self.input, headers={'Idempotency-Key': self.key})
            self.assertEqual(response.status, 503)
        finally:
            await other.close()


class SubmissionJournalTests(unittest.TestCase):
    def test_crash_transitions_locking_and_endpoint_binding(self):
        with tempfile.TemporaryDirectory() as root:
            state = SubmissionJournal(root, 'http://server:1')
            state.begin('preparation-id', 'a', 'first')
            state.begin('submission-id', 'b', 'second')
            batch = {'run_spec': {'run_id': 'r'}, 'episodes': [{'private_data': {'answer': 'secret'}}]}
            state.save_prepared('submission-id', batch)
            with self.assertRaises(BlockingIOError):
                SubmissionJournal(root, 'http://server:1')
            state.close()
            state = SubmissionJournal(root, 'http://server:1')
            self.assertEqual(state.get('preparation-id')['state'], 'failed')
            self.assertEqual(state.get('submission-id')['state'], 'unknown')
            public, prepared = state.retry('submission-id')
            self.assertEqual(public['state'], 'submitting')
            self.assertEqual(prepared, {"prepared":batch, "batch_size":100})
            self.assertNotIn('private_data', json.dumps(public))
            self.assertIsNone(state.retry('submission-id')[1])
            state.close()
            with self.assertRaisesRegex(ValueError, 'different Server'):
                SubmissionJournal(root, 'http://other:1')

    def test_public_queries_do_not_load_prepared_private_samples(self):
        with tempfile.TemporaryDirectory() as root:
            state = SubmissionJournal(root, "http://server:1")
            self.addCleanup(state.close)
            state.begin("submission-id", "fingerprint", "name")
            state.save_prepared("submission-id", {
                "run_spec": {"run_id": "r"}, "episodes": [{"private_data": "private"}],
            })
            statements = []
            state._db.set_trace_callback(statements.append)
            state.get("submission-id")
            state.list()
            state.begin("submission-id", "fingerprint", "name")
            selects = [q for q in statements if q.startswith("SELECT")]
            self.assertEqual(len(selects), 3)
            for query in selects:
                self.assertNotIn("*", query)
                self.assertNotIn("prepared", query)

    def test_export_enforces_output_budget_before_large_attachment_fetch(self):
        f = training_fixtures.TrainingConsumerTests()
        f.setUp()
        result = deepcopy(f.result)
        result['trajectory_ref']['size_bytes'] = 10_000_000
        client = Mock(registry=f.registry)
        client.load_trajectory.return_value = (f.manifest, f.events)
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(OverflowError):
                export_results(client, [result], Path(root) / 'results', attachments=True, max_bytes=100_000)
            client.read_result_file.assert_not_called()


class RunConfigurationTransportTests(unittest.TestCase):
    """Exercise the generated RPC and the ordinary client over real local gRPC."""

    def setUp(self):
        fixture = training_fixtures.TrainingConsumerTests()
        fixture.setUp()
        self.registry = fixture.registry
        self.run = deepcopy(fixture.run)
        self.extension = {
            "$id": "uenv://schemas/test/ConsoleAgentConfig",
            "type": "object", "properties": {"label": {"type": "string"}},
            "required": ["label"], "additionalProperties": False,
        }
        self.registry.register(self.extension)
        self.run["agent"]["config"] = {
            "schema_ref": self.extension["$id"], "data": {"label": "saved config"},
        }
        self.requests = []
        run, registry, requests = self.run, self.registry, self.requests

        class Service(services_pb2_grpc.EpisodeServiceServicer):
            def GetRunSpec(self, request, context):
                value = decode(request, registry)
                requests.append(value)
                if value["run_id"] == "missing":
                    context.abort(grpc.StatusCode.NOT_FOUND, "RUN_NOT_FOUND")
                return encode(run, run_pb2.RunSpec, registry)

        self.executor = ThreadPoolExecutor(max_workers=2)
        self.server = grpc.server(self.executor)
        services_pb2_grpc.add_EpisodeServiceServicer_to_server(Service(), self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()
        self.endpoint = f"http://127.0.0.1:{port}"

    def tearDown(self):
        self.server.stop(0).wait(5)
        self.executor.shutdown(wait=True)

    def test_configuration_round_trip_and_not_found_preserve_rpc_semantics(self):
        with UEnvClient(self.endpoint, registry=self.registry) as client:
            self.assertEqual(client.run_spec(self.run["run_id"]), self.run)
            with self.assertRaises(grpc.RpcError) as caught:
                client.run_spec("missing")
            self.assertEqual(caught.exception.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(self.requests[0], {"run_id": self.run["run_id"]})

    def test_fresh_client_restores_only_package_schemas_before_typed_decode(self):
        fresh = SchemaRegistry.bundled()
        self.assertNotIn(self.extension["$id"], fresh.extensions)
        with UEnvClient(self.endpoint, registry=fresh, hub=Mock()) as client:
            def metadata(selection, datasets):
                self.assertEqual(datasets, [])
                self.assertEqual(selection["dataset_package"], self.run["dataset_package"])
                self.assertEqual(selection["agent"], {"implementation": self.run["agent"]["implementation"]})
                self.assertNotIn("config", selection["agent"])
                self.assertNotIn("dataset", selection)
                fresh.register(self.extension)
            with patch.object(client, "_load_metadata", side_effect=metadata) as resolver:
                self.assertEqual(client.run_spec(self.run["run_id"]), self.run)
                resolver.assert_called_once()
            client.hub.samples.assert_not_called()

    def test_configuration_for_another_run_is_rejected(self):
        with UEnvClient(self.endpoint, registry=self.registry) as client:
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                client.run_spec("another-run")
