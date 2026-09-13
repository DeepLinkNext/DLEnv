"""Browser operations use the ordinary SDK and its caller identity."""

import unittest
from unittest.mock import Mock

try:
    from aiohttp.test_utils import TestClient, TestServer
    from uenv.bridge.web import create_app
except ImportError:
    create_app = None


@unittest.skipIf(create_app is None, "Install uenv-bridge[web]")
class WebBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Mock()
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.client.submit.return_value = {"run_id": "run-a", "episode_ids": ["e1"]}
        self.client.list_runs.return_value = {"runs": []}
        self.client.run_status.return_value = {"run_id": "run-a", "counts": []}
        self.client.results.return_value = [
            {"sequence": 1, "result": {"episode_id": "e1"}}
        ]
        self.client.cancel_run.return_value = {"accepted": True}
        self.client.load_trajectory.return_value = (
            {"episode_id": "e1"},
            [{"sequence": 1}],
        )
        self.factory = Mock(return_value=self.client)
        self.http = TestClient(
            TestServer(create_app("http://server:5000", client_factory=self.factory))
        )
        await self.http.start_server()
        self.auth = {"Authorization": "Bearer caller-token"}

    async def asyncTearDown(self):
        await self.http.close()

    async def test_public_assets_and_unauthenticated_requests(self):
        for asset in ["/", "/assets/app.js", "/assets/style.css"]:
            response = await self.http.get(asset)
            self.assertEqual(response.status, 200)
            self.assertTrue(await response.text())
        self.assertEqual((await self.http.get("/assets/secrets")).status, 404)
        self.assertEqual((await self.http.get("/api/runs")).status, 401)
        self.factory.assert_not_called()

    async def test_submit_forwards_same_run_and_samples_to_sdk(self):
        samples = [{"task": {"input": {"question": "2+3?"}}}]
        response = await self.http.post(
            "/api/runs",
            headers=self.auth,
            json={
                "run": "purpose: evaluation\nlimits:\n  max_generations: 1\n",
                "samples": samples,
            },
        )
        self.assertEqual(response.status, 200)
        self.client.submit.assert_called_once_with(
            {"purpose": "evaluation", "limits": {"max_generations": 1}}, samples
        )
        self.factory.assert_called_once_with(
            "http://server:5000", token="caller-token", index=None
        )
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_query_cancel_and_trace_use_same_client(self):
        response = await self.http.get("/api/runs?limit=2&offset=3", headers=self.auth)
        self.assertEqual(await response.json(), {"runs": []})
        self.client.list_runs.assert_called_once_with(limit=2, offset=3)
        await self.http.get("/api/runs/run-a", headers=self.auth)
        self.client.run_status.assert_called_once_with("run-a")
        await self.http.get(
            "/api/runs/run-a/results?after_sequence=8&limit=2", headers=self.auth
        )
        self.client.results.assert_called_once_with("run-a", after_sequence=8, limit=2)
        await self.http.post("/api/runs/run-a/cancel", headers=self.auth, json={})
        self.client.cancel_run.assert_called_once_with("run-a")
        result = {"episode_id": "e1"}
        response = await self.http.post(
            "/api/trajectory", headers=self.auth, json={"result": result}
        )
        self.client.registry.validate.assert_called_once_with("EpisodeResult", result)
        self.client.load_trajectory.assert_called_once_with(result)
        self.assertEqual((await response.json())["events"], [{"sequence": 1}])

    async def test_invalid_or_cross_origin_submission_cannot_reach_sdk(self):
        response = await self.http.post(
            "/api/runs",
            headers=self.auth,
            json={"run": {}, "samples": [], "shell": "not-allowed"},
        )
        self.assertEqual(response.status, 400)
        response = await self.http.post(
            "/api/runs",
            headers={**self.auth, "Origin": "https://another-site.invalid"},
            json={"run": {}, "samples": []},
        )
        self.assertEqual(response.status, 403)
        self.factory.assert_not_called()
