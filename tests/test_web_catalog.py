"""Read-only console routes reuse HubClient and the Server management projection."""

import asyncio
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import unittest
import threading
from types import SimpleNamespace
from multidict import MultiDict
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from jsonschema import ValidationError
from uenv.bridge.web import create_app


DATASET = {"id": "example", "revision": "sha256:" + "a" * 64,
           "split": "test", "subset": ""}
COMPONENT = {"id": "agents/plain", "version": "1.0.0", "digest": "sha256:" + "b" * 64}


def worker_status():
    return {"registration": {"worker_id": "worker-1", "endpoint": "http://127.0.0.1:19110",
            "capacity": 2, "capabilities": [], "components": [COMPONENT], "datasets": [],
            "resource_capacity": {"cpu_cores": 1, "memory_bytes": 1024,
                                  "disk_bytes": 1024, "process_limit": 16}},
            "state": "missing_heartbeat", "seen_at_ms": 10, "draining": False, "reservations": [], "ready": False}


class WebCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = Mock()
        self.factory = Mock()
        self.http = TestClient(TestServer(create_app(
            "http://server:19100", hub=self.hub, client_factory=self.factory)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    async def test_directory_is_bounded_and_versions_use_exact_data_id(self):
        for query, result, expected in [
            ("search=needle&offset=20&limit=20", {"datasets":[]}, {"search":"needle","offset":20,"limit":20}),
            ("id=data%2Fx&offset=0&limit=20", {"versions":[]}, {"id":"data/x","search":"","offset":0,"limit":20})]:
            self.hub.dataset_directory.return_value = result
            response = await self.http.get("/api/datasets/catalog?" + query)
            self.assertEqual(response.status,200)
            self.assertEqual(await response.json(),result)
            self.hub.dataset_directory.assert_called_with(**expected)
        self.hub.list_datasets.assert_not_called()
        self.hub.data.assert_not_called()
        for query in ("limit=101", "offset=-1", "id=a&id=b", "unknown=1"):
            self.assertEqual((await self.http.get("/api/datasets/catalog?"+query)).status,400)

    async def test_dataset_query_preserves_selection_and_cursor(self):
        page = {"datasets": [{"dataset": DATASET, "sample_count": 3}], "next_offset": 3}
        self.hub.list_datasets.return_value = page
        response = await self.http.get("/api/datasets?id=example&search=literal%25&offset=2&limit=1")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), page)
        self.hub.list_datasets.assert_called_once_with(id="example", search="literal%", offset=2, limit=1)
        self.factory.assert_not_called()
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_release_query_preserves_kind_and_exact_identity(self):
        self.hub.list_releases.return_value = {"releases": []}
        response = await self.http.get("/api/releases?kind=package&id=agents%2Fplain&offset=3&limit=5")
        self.assertEqual(response.status, 200)
        self.hub.list_releases.assert_called_once_with(kind="package", id="agents/plain", offset=3, limit=5)

    async def test_resolve_reads_existing_manifests_without_executing_code(self):
        self.hub.data.return_value = {"dataset": DATASET}
        response = await self.http.post("/api/datasets/resolve", json=DATASET)
        self.assertEqual(response.status, 200)
        self.hub.data.assert_called_once_with(DATASET)
        manifest = {"id": "agents/plain", "version": "1.0.0"}
        self.hub.package.return_value = (manifest, COMPONENT)
        reference = {"id": "agents/plain", "version": "1.0.0"}
        response = await self.http.post("/api/packages/resolve", json=reference)
        self.assertEqual(await response.json(), {"manifest": manifest, "component": COMPONENT})
        self.hub.package.assert_called_once_with(reference)
        self.factory.assert_not_called()

    async def test_public_preview_never_returns_private_data_or_mutates_sdk_rows(self):
        row = {"task": {"sample_id": "sample-1", "input": {}}, "private_data": {"answer": "secret"}}
        self.hub.samples.return_value = [row]
        original = deepcopy(row)
        response = await self.http.post("/api/datasets/samples", json={"dataset": DATASET, "offset": 2, "limit": 3})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), [{"task": row["task"]}])
        self.assertEqual(row, original)
        self.hub.samples.assert_called_once_with(dataset=DATASET, offset=2, limit=3)

    async def test_unknown_duplicate_and_invalid_query_fields_do_not_reach_hub(self):
        for path in ("/api/datasets?limit=0", "/api/datasets?limit=101",
                     "/api/datasets?offset=-1", "/api/datasets?limit=1&limit=2",
                     "/api/datasets?endpoint=http://attacker", "/api/releases?kind=other&id=x",
                     "/api/releases?kind=package", "/api/datasets?offset=9223372036854775808"):
            with self.subTest(path=path):
                response = await self.http.get(path)
                self.assertEqual(response.status, 400)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.hub.mock_calls, [])

    async def test_invalid_sample_requests_and_private_flags_are_rejected_before_hub(self):
        for body in ({"dataset": DATASET, "limit": True}, {"dataset": DATASET, "limit": 101},
                     {"dataset": DATASET, "include_private": True}, {"dataset": {}},
                     {"dataset": DATASET, "offset": -1}, {"dataset": DATASET, "sample_ids": ["s1"]}):
            with self.subTest(body=body):
                response = await self.http.post("/api/datasets/samples", json=body)
                self.assertEqual(response.status, 400)
        self.hub.samples.assert_not_called()

    async def test_cross_origin_reads_and_writes_are_rejected(self):
        headers = {"Origin": "https://another.invalid"}
        self.assertEqual((await self.http.get("/api/datasets", headers=headers)).status, 403)
        self.assertEqual((await self.http.post("/api/datasets/resolve", headers=headers, json=DATASET)).status, 403)
        self.assertEqual(self.hub.mock_calls, [])

    async def test_hub_failures_keep_status_and_hide_sensitive_exception_details(self):
        for failure, expected in ((ValueError("HUB_HTTP_404: secret"), 404),
                                  (ValueError("HUB_HTTP_429: secret"), 429),
                                  (ValueError("HUB_HTTP_503: secret"), 502),
                                  (OSError("secret"), 502),
                                  (ValidationError("secret"), 502)):
            self.hub.list_datasets.side_effect = failure
            response = await self.http.get("/api/datasets")
            self.assertEqual(response.status, expected)
            self.assertNotIn("secret", await response.text())
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    async def test_missing_connections_report_unavailable_instead_of_empty_inventory(self):
        http = TestClient(TestServer(create_app("http://server:19100", client_factory=self.factory)))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        self.assertEqual((await http.get("/api/datasets")).status, 503)
        self.assertEqual((await http.get("/api/workers")).status, 503)
        self.factory.assert_not_called()

    async def management_client(self, handler):
        app = web.Application()
        app.router.add_get("/workers", handler)
        upstream = TestServer(app)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)
        http = TestClient(TestServer(create_app("http://server:19100", client_factory=self.factory,
                                               metrics_endpoint=str(upstream.make_url("/")))))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        return http

    async def test_workers_forward_full_validated_projection_without_fabricating_load(self):
        snapshot = [worker_status()]
        async def handler(request):
            return web.json_response(snapshot)
        http = await self.management_client(handler)
        response = await http.get("/api/workers")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), snapshot)
        self.assertNotIn("heartbeat", snapshot[0])
        self.factory.assert_not_called()
        self.assertEqual((await http.get("/api/workers?endpoint=http://attacker")).status, 400)

    async def test_invalid_or_duplicate_worker_responses_are_upstream_errors(self):
        snapshot = [{"registration": {}}]
        async def handler(request):
            return web.json_response(snapshot)
        http = await self.management_client(handler)
        self.assertEqual((await http.get("/api/workers")).status, 502)
        snapshot[:] = [worker_status(), worker_status()]
        self.assertEqual((await http.get("/api/workers")).status, 502)

    async def test_management_redirects_and_invalid_origins_are_rejected(self):
        async def handler(request):
            raise web.HTTPFound("http://127.0.0.1:1/private")
        http = await self.management_client(handler)
        self.assertEqual((await http.get("/api/workers")).status, 502)
        for origin in ("file:///etc/passwd", "http://user:pass@localhost", "http://localhost/path",
                       "http://localhost?query=x", "http://localhost:0", "http://localhost#fragment"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                create_app("http://server:19100", metrics_endpoint=origin)

    async def test_cancelled_handlers_keep_sdk_slots_until_threads_finish(self):
        # The default executor is CPU-sized; small CI runners may have fewer
        # than eight threads. This test needs all eight SDK slots occupied.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=8))
        release = threading.Event()
        lock = threading.Lock()
        calls = 0
        def slow_read(**query):
            nonlocal calls
            with lock:
                calls += 1
            if not release.wait(5):
                raise TimeoutError("test cleanup did not release the thread")
            return {"datasets": []}
        self.hub.list_datasets.side_effect = slow_read
        handler = next(route.handler for route in self.http.server.app.router.routes()
                       if route.method == "GET" and route.resource.canonical == "/api/datasets")
        from aiohttp.test_utils import make_mocked_request
        request = make_mocked_request('GET', '/api/datasets')
        pending = [asyncio.create_task(handler(request)) for _ in range(8)]
        ninth = None
        try:
            async def all_started():
                while calls < 8:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(all_started(), 3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            ninth = asyncio.create_task(handler(request))
            await asyncio.sleep(0.05)
            self.assertEqual(calls, 8, "cancellation must not free a still-running SDK slot")
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            if ninth is not None:
                await asyncio.wait_for(ninth, 3)
            await asyncio.sleep(0.01)

    async def test_sdk_validation_error_in_old_run_entry_is_a_client_error(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.submit.side_effect = ValidationError("private payload")
        self.factory.return_value = client
        response = await self.http.post("/api/runs", json={"run": {}, "samples": []})
        self.assertEqual(response.status, 400)
        self.assertNotIn("private payload", await response.text())


if __name__ == "__main__":
    unittest.main()
