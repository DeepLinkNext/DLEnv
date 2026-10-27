"""Managed callers read via real HTTP, reusing the ordinary result reader/exporter."""
import asyncio
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import grpc
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.web import create_app
from uenv.bridge.management_gateway import ManagementGatewayClient, GatewayError
from uenv.bridge.management_client import run_registration
from uenv.bridge.evaluation import observe_prepared
from uenv.bridge.result_export import export_results
from uenv.bridge.cli import main
from tests import test_training_consumer as fixtures


class MissingRun(grpc.RpcError):
    def code(self): return grpc.StatusCode.NOT_FOUND
    def details(self): return "RUN_NOT_FOUND"


class GatewayResultsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        fixture = fixtures.TrainingConsumerTests()
        fixture.setUp()
        self.fixture = fixture
        self.client = Mock(registry=fixture.registry, index={})
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.client.management.get.return_value = {"target":{"kind":"run","id":fixture.identity["run_id"]},
            "run":run_registration(fixture.batch), "stop_requested":False}
        self.client.run_status.return_value = {"run_id":fixture.identity["run_id"], "cancellation_requested":False, "counts":[]}
        self.client.run_spec.return_value = fixture.run
        self.client.results.return_value = [{"sequence":1,"result":fixture.result}]
        self.client.load_trajectory.return_value = (fixture.manifest, fixture.events)
        self.client.read_result_file.return_value = b"verified bytes"
        self.http = TestClient(TestServer(create_app("http://server", client_factory=Mock(return_value=self.client))))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.manager = ManagementGatewayClient(str(self.http.make_url("/")).rstrip("/"), registry=fixture.registry)

    async def test_wait_preserves_registration_race_and_does_not_submit(self):
        self.client.run_status.side_effect = [MissingRun(), self.client.run_status.return_value]
        with redirect_stdout(io.StringIO()):
            summary = await asyncio.to_thread(observe_prepared, self.manager, self.fixture.batch, timeout=5)
        self.assertEqual(summary["episodes"], 1)
        self.assertEqual(summary["exit_code"], 0)
        self.client.submit_prepared.assert_not_called()
        self.assertEqual(self.client.run_status.call_count, 2)

    async def test_expired_files_keep_metadata_and_surface_the_original_reason(self):
        self.client.results.return_value[0]['files_expires_at_ms']=1
        values=await asyncio.to_thread(self.manager.results,self.fixture.identity['run_id'])
        self.assertEqual(values[0]['files_expires_at_ms'],1)
        self.assertEqual(values[0]['result'],self.fixture.result)
        class Expired(MissingRun):
            def details(self): return 'RESULT_FILES_EXPIRED'
        self.client.read_result_file.side_effect=Expired()
        with self.assertRaises(GatewayError) as failure:
            await asyncio.to_thread(self.manager.read_result_file,self.fixture.result,self.fixture.reference)
        self.assertEqual(failure.exception.status,404)
        self.assertEqual(failure.exception.code,'RESULT_FILES_EXPIRED')
        self.assertIn('RESULT_FILES_EXPIRED',str(failure.exception))
        self.client.load_trajectory.side_effect=Expired()
        report=await asyncio.to_thread(export_results,self.manager,[self.fixture.result],self.root/'expired-export')
        self.assertNotEqual(report['exit_code'],0)

    async def test_run_configuration_transfers_selected_package_schemas_to_a_fresh_client(self):
        from uenv.sdk import SchemaRegistry
        spec = deepcopy(self.fixture.run)
        config = spec['agent']['config']
        schema = deepcopy(self.fixture.registry.extensions[config['schema_ref']])
        schema['$id'] = 'uenv://packages/agents/published/1.0.0/AgentConfig'
        config['schema_ref'] = schema['$id']
        self.client.index = {'schemas':[schema]}
        self.client.run_spec.return_value = spec
        client = ManagementGatewayClient(self.manager.origin, registry=SchemaRegistry.bundled())
        with self.assertRaises(Exception):
            client.registry.validate('RunSpec', spec)
        self.assertEqual(await asyncio.to_thread(client.run_spec, spec['run_id']), spec)
        client.registry.validate('RunSpec', spec)
        # The ordinary schema owner still rejects a conflicting definition.
        changed = deepcopy(schema); changed['description'] = 'changed content'
        self.client.index = {'schemas':[changed]}
        with self.assertRaisesRegex(ValueError, 'different content'):
            await asyncio.to_thread(client.run_spec, spec['run_id'])

    async def test_scoped_result_cursor_and_file_integrity(self):
        run_id, episode = self.fixture.identity["run_id"], self.fixture.identity["episode_id"]
        self.client.results.return_value[0]["sequence"] = 4
        values = await asyncio.to_thread(self.manager.results, run_id, after_sequence=3, episode_id=episode, limit=2)
        self.assertEqual(values[0]["result"], self.fixture.result)
        self.client.results.assert_called_once_with(run_id, after_sequence=3, episode_id=episode, limit=2)
        data = b"verified bytes"
        reference = {"uri":"uenv-file://sha256:"+hashlib.sha256(data).hexdigest(),
                     "digest":"sha256:"+hashlib.sha256(data).hexdigest(), "size_bytes":len(data),"media_type":"application/octet-stream"}
        self.assertEqual(await asyncio.to_thread(self.manager.read_result_file, self.fixture.result, reference), data)
        self.client.read_result_file.assert_called_once_with(self.fixture.result, reference)
        self.client.read_result_file.return_value = b"wrong"
        with self.assertRaisesRegex(ValueError, "integrity"):
            await asyncio.to_thread(self.manager.read_result_file, self.fixture.result, reference)

    async def test_export_reuses_verified_trajectory_boundary(self):
        report = await asyncio.to_thread(export_results, self.manager, [self.fixture.result], self.root / "export")
        self.assertEqual(report["exit_code"], 0)
        self.client.load_trajectory.assert_called_once_with(self.fixture.result)
        self.assertTrue((self.root / "export" / "episode-000000" / "events.jsonl").is_file())

    async def test_cli_status_and_stop_do_not_construct_direct_client(self):
        config = self.root / "client.yaml"
        config.write_text("server: http://server\nhub: http://hub\nmanagement: " + self.manager.origin + "\n")
        with patch("uenv.bridge.cli.UEnvClient", side_effect=AssertionError("must use Web")), redirect_stdout(io.StringIO()):
            await asyncio.to_thread(main, ["--config", str(config), "--status", self.fixture.identity["run_id"]])
            await asyncio.to_thread(main, ["--config", str(config), "--cancel-run", self.fixture.identity["run_id"]])
        self.client.management.stop.assert_called_once_with("run", self.fixture.identity["run_id"])

    async def test_unknown_http_route_is_not_treated_as_pending_run(self):
        with self.assertRaises(GatewayError) as failure:
            await asyncio.to_thread(self.manager.request, "/unknown")
        self.assertEqual(failure.exception.status, 404)
        self.assertIsNone(failure.exception.code)

    async def test_large_single_file_fails_before_server_download(self):
        reference = deepcopy(self.fixture.reference)
        reference["size_bytes"] = 16 * 1024 * 1024 + 1
        with self.assertRaises(GatewayError) as failure:
            await asyncio.to_thread(self.manager.read_result_file, self.fixture.result, reference)
        self.assertEqual(failure.exception.status, 413)
        self.client.read_result_file.assert_not_called()
