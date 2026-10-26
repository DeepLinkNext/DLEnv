"""Workspace isolation at actual HTTP routes and durable admission boundaries."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.run_management import RunController
from tests import test_platform_identity as identity_fixtures
from tests import test_training_consumer as fixtures


class WorkspaceJournalTests(unittest.TestCase):
    def test_scoped_keys_and_preparation_intent_survive_restart(self):
        with tempfile.TemporaryDirectory() as root:
            journal = SubmissionJournal(root, "http://server")
            owner = {"workspace_id":"team-a", "submitted_by":"user-a"}
            key = journal.scoped_identifier("same-request", "run", owner)
            other = journal.scoped_identifier("same-request", "run", {**owner,"workspace_id":"team-b"})
            self.assertNotEqual(key, other)
            self.assertNotEqual(key, journal.scoped_identifier("same-request", "prepared_run", owner))
            journal.begin("legacy-request", "old", "old", ownership=owner)
            self.assertEqual(journal.scoped_identifier("legacy-request", "run", owner), "legacy-request")
            self.assertNotEqual(journal.scoped_identifier("legacy-request", "run", {**owner,"workspace_id":"team-b"}), "legacy-request")
            intent = {"run":{"purpose":"evaluation"},"batch_size":7}
            record, created = journal.begin(key, "fingerprint", "test", ownership=owner, intent=intent)
            self.assertTrue(created)
            self.assertNotIn("run_id", intent["run"])
            run_id = record["run_id"]
            self.assertNotIn("intent", record)
            with self.assertRaises(FileExistsError):
                journal.begin(key, "different", "test", ownership=owner, intent=intent)
            with self.assertRaises(FileExistsError):
                journal.begin(key, "fingerprint", "test", ownership={**owner,"submitted_by":"other"}, intent=intent)
            journal.close()
            journal = SubmissionJournal(root, "http://server")
            try:
                record, work = journal.retry(key)
                self.assertEqual(record["run_id"], run_id)
                self.assertEqual(work, {**intent,"run":{**intent["run"],"run_id":run_id}})
                self.assertIsNone(journal.retry(key)[1])
                with self.assertRaisesRegex(ValueError,"SUBMISSION_RUN_ID_CONFLICT"):
                    journal.save_prepared(key, {"run_spec":{"run_id":"another"}})
                prepared = {"run_spec":{"run_id":run_id},"episodes":[{"private_data":"private"}]}
                journal.save_prepared(key, prepared)
                journal.failed(key, "LOST_REPLY")
                _, work = journal.retry(key)
                self.assertEqual(work, {"prepared":prepared,"batch_size":7})
            finally:
                journal.close()

    def test_scope_is_committed_before_registration_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as root:
            journal = SubmissionJournal(root, "http://server")
            owner = {"workspace_id": "workspace-a", "submitted_by": "user-a"}
            journal.begin("request-a", "fingerprint", "A", ownership=owner)
            journal.begin("request-b", "fingerprint", "B", ownership={"workspace_id":"workspace-b", "submitted_by":"user-b"})
            journal.begin("legacy-01", "fingerprint", "internal")
            for replacement in (None, {"workspace_id":"workspace-b", "submitted_by":"user-b"}):
                with self.assertRaises(FileExistsError):
                    journal.begin("request-a", "fingerprint", "A", ownership=replacement)
            journal.close()
            journal = SubmissionJournal(root, "http://server")
            try:
                self.assertEqual(journal.ownership("request-a"), owner)
                self.assertEqual(journal.list(1, 0, workspace_id="workspace-a")["submissions"][0]["id"], "request-a")
                self.assertNotIn("next_offset", journal.list(1, 0, workspace_id="workspace-a"))
                self.assertEqual(journal.list(1, 1, workspace_id="workspace-a"), {"submissions":[]})
                fixture = fixtures.TrainingConsumerTests(); fixture.setUp()
                client = Mock(registry=fixture.registry)
                RunController(journal).accept(client, "request-a", fixture.batch)
                self.assertEqual(client.management.register_run.call_args.args[0]["workspace_id"], "workspace-a")
                client.submit_prepared.assert_not_called()
            finally:
                journal.close()


class WorkspaceHTTPTests(unittest.IsolatedAsyncioTestCase):
    open = identity_fixtures.PlatformHTTPTests.open
    close_http = identity_fixtures.PlatformHTTPTests.close_http

    async def asyncSetUp(self):
        await identity_fixtures.PlatformHTTPTests.asyncSetUp(self)
        self.fixture = fixtures.TrainingConsumerTests(); self.fixture.setUp()
        self.sdk = Mock(registry=self.fixture.registry, index={})
        self.sdk.__enter__ = Mock(return_value=self.sdk)
        self.sdk.__exit__ = Mock(return_value=False)
        self.factory.side_effect = None
        self.factory.return_value = self.sdk
        self.records = {}
        def register(value):
            record = {"target":{"kind":"run","id":value["run_id"]},"run":value,"stop_requested":False}
            self.records[value["run_id"]] = record
            return record
        self.sdk.management.register_run.side_effect = register
        self.sdk.management.get.side_effect = lambda kind, identifier: self.records.get(identifier, {"target":{"kind":"run","id":identifier}, "run":{}})
        self.sdk.run_status.return_value = {"run_id":self.fixture.identity["run_id"],"counts":[],"cancellation_requested":False}
        self.sdk.run_spec.return_value = self.fixture.run
        self.sdk.results.return_value = [{"sequence":1,"result":self.fixture.result}]
        self.sdk.load_trajectory.return_value = (self.fixture.manifest, self.fixture.events)
        self.sdk.read_result_file.return_value = b"verified"
        self.sdk.management.catalog.return_value = {"items":[],"total":0,"workspace_id":self.alice["workspace_id"]}

    async def admit(self, key="submission-01", owner=None):
        response = await self.http.post("/api/managed-runs", headers={**self.operator,"Idempotency-Key":key},
            json={"prepared":self.fixture.batch,"name":"Assigned run", "owner":owner or {
                "workspace_id":self.alice["workspace_id"], "submitted_by":self.alice["user_id"]}})
        self.assertEqual(response.status, 202, await response.text())
        return await response.json()

    async def test_operator_assignment_personal_read_and_restart(self):
        receipt = await self.admit()
        run_id = self.fixture.identity["run_id"]
        self.assertEqual(self.records[run_id]["run"]["workspace_id"], self.alice["workspace_id"])
        for path in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/config", f"/api/runs/{run_id}/results", f"/api/management/run/{run_id}"):
            response = await self.http.get(path, headers=self.headers)
            self.assertEqual(response.status, 200, (path, await response.text()))
        response = await self.http.get("/api/submissions?limit=1", headers=self.headers)
        self.assertEqual((await response.json())["submissions"][0]["id"], receipt["id"])
        await self.http.close(); self.http = await self.open()
        response = await self.http.get("/api/submissions/" + receipt["id"], headers=self.headers)
        self.assertEqual(response.status, 200)
        response = await self.http.get("/api/run-catalog?limit=1&offset=2&state=completed", headers=self.headers)
        self.assertEqual(response.status, 200)
        self.sdk.management.catalog.assert_called_once_with(limit=1,offset=2,sort="newest",state="completed",workspace_id=self.alice["workspace_id"])
        response = await self.http.get("/api/run-catalog?workspace_id=other", headers=self.headers)
        self.assertEqual(response.status, 400)

    async def test_cross_workspace_detail_result_cancel_and_submission_denied(self):
        response = await self.http.post("/api/platform/users", headers=self.operator, json={"name":"bob"})
        bob = await response.json()
        receipt = await self.admit(owner={"workspace_id":bob["workspace_id"], "submitted_by":bob["user_id"]})
        run_id = self.fixture.identity["run_id"]
        for path in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/config", f"/api/runs/{run_id}/results", f"/api/runs/{run_id}/export", f"/api/runs/{run_id}/observation-plan", f"/api/management/run/{run_id}", "/api/submissions/"+receipt["id"]):
            response = await self.http.get(path, headers=self.headers)
            self.assertEqual(response.status, 404, (path, await response.text()))
        response = await self.http.post(f"/api/runs/{run_id}/cancel", headers=self.headers, json={})
        self.assertEqual(response.status, 404)
        response = await self.http.post("/api/trajectory", headers=self.headers, json={"result":self.fixture.result})
        self.assertEqual(response.status, 404)
        self.sdk.run_status.assert_not_called(); self.sdk.results.assert_not_called()
        self.sdk.management.stop.assert_not_called(); self.sdk.load_trajectory.assert_not_called()
        response = await self.http.get("/api/submissions", headers=self.headers)
        self.assertEqual(await response.json(), {"submissions":[]})
        response = await self.http.post("/api/managed-runs", headers={**self.headers,"Idempotency-Key":"attacker-01"}, json={"prepared":self.fixture.batch})
        self.assertEqual(response.status, 403)

    async def test_forged_run_on_another_episode_cannot_read_artifacts(self):
        await self.admit()
        candidate = deepcopy(self.fixture.result); candidate["episode_id"] = "foreign-episode"
        for path, body in (("/api/trajectory", {"result":candidate}),
                           ("/api/result-files", {"result":candidate,"reference":self.fixture.reference})):
            response = await self.http.post(path, headers=self.headers, json=body)
            self.assertEqual(response.status, 404, await response.text())
        self.sdk.load_trajectory.assert_not_called(); self.sdk.read_result_file.assert_not_called()
        candidate = deepcopy(self.fixture.result); candidate["trajectory_ref"]["digest"] = "sha256:" + "a"*64
        response = await self.http.post("/api/trajectory", headers=self.headers, json={"result":candidate})
        self.assertEqual(response.status, 200, await response.text())
        self.sdk.load_trajectory.assert_called_once_with(self.fixture.result)

    async def test_membership_downgrade_immediately_prevents_cancellation(self):
        response = await self.http.post("/api/platform/workspaces", headers=self.operator, json={"name":"team"})
        workspace = (await response.json())["workspace_id"]
        member = {"user_id":self.alice["user_id"], "workspace_id":workspace}
        await self.http.post("/api/platform/members", headers=self.operator, json={**member,"role":"member"})
        response = await self.http.post("/api/platform/tokens", headers=self.operator,json=member)
        headers = {"Authorization":"Bearer " + (await response.json())["token"]}
        await self.admit(owner={"workspace_id":workspace,"submitted_by":member["user_id"]})
        run_id = self.fixture.identity["run_id"]
        await self.http.post("/api/platform/members", headers=self.operator,json={**member,"role":"reader"})
        response = await self.http.get(f"/api/runs/{run_id}", headers=headers)
        self.assertEqual(response.status, 200)
        response = await self.http.post(f"/api/runs/{run_id}/cancel", headers=headers,json={})
        self.assertEqual(response.status, 403)
        self.sdk.management.stop.assert_not_called()
        await self.http.post("/api/platform/members", headers=self.operator,json={**member,"role":"member"})
        response = await self.http.post(f"/api/runs/{run_id}/cancel", headers=headers,json={})
        self.assertEqual(response.status, 200)
        self.sdk.management.stop.assert_called_once_with("run", run_id)

    async def test_old_server_without_scope_acknowledgement_is_not_exposed(self):
        self.sdk.management.catalog.return_value = {"items":[],"total":123}
        response = await self.http.get("/api/run-catalog", headers=self.headers)
        self.assertEqual(response.status, 502)
        self.assertEqual(await response.json(), {"error":"WORKSPACE_QUERY_NOT_SUPPORTED"})

    async def test_member_can_read_but_only_admin_can_cancel_other_submitters_run(self):
        workspace = (await (await self.http.post("/api/platform/workspaces",headers=self.operator,json={"name":"team"})).json())["workspace_id"]
        bob = await (await self.http.post("/api/platform/users",headers=self.operator,json={"name":"bob"})).json()
        for user in (self.alice,bob):
            await self.http.post("/api/platform/members",headers=self.operator,json={"user_id":user["user_id"],"workspace_id":workspace,"role":"member"})
        member = {"user_id":self.alice["user_id"],"workspace_id":workspace}
        token = await (await self.http.post("/api/platform/tokens",headers=self.operator,json=member)).json()
        headers = {"Authorization":"Bearer "+token["token"]}
        await self.admit(owner={"workspace_id":workspace,"submitted_by":bob["user_id"]})
        run_id = self.fixture.identity["run_id"]
        config = await (await self.http.get(f"/api/runs/{run_id}/config",headers=headers)).json()
        self.assertFalse(config["can_cancel"])
        response = await self.http.post(f"/api/runs/{run_id}/cancel",headers=headers,json={})
        self.assertEqual(response.status,403)
        self.sdk.management.stop.assert_not_called()
        await self.http.post("/api/platform/members",headers=self.operator,json={**member,"role":"admin"})
        response = await self.http.post(f"/api/runs/{run_id}/cancel",headers=headers,json={})
        self.assertEqual(response.status,200)
        self.sdk.management.stop.assert_called_once_with("run",run_id)

    async def test_observation_plan_contains_only_fixed_result_identities(self):
        from uenv.bridge.management_client import validate_observation_plan
        await self.admit()
        run_id = self.fixture.identity["run_id"]
        response = await self.http.get(f"/api/runs/{run_id}/observation-plan",headers=self.headers)
        self.assertEqual(response.status,200,await response.text())
        plan = await response.json()
        validate_observation_plan(self.fixture.registry,plan)
        self.assertEqual(plan["registration"]["workspace_id"],self.alice["workspace_id"])
        self.assertEqual(set(plan["episodes"][0]),{"episode_id","sample_id","dataset"})
        for key in ("private_data", "task", "input", "resolved_dataset", "credential_ref", "request_id"):
            self.assertNotIn('"'+key+'"',json.dumps(plan))

    async def test_formal_cli_authored_submission_and_wait_use_only_web(self):
        from contextlib import redirect_stdout, redirect_stderr
        import io
        from unittest.mock import patch
        from uenv.bridge.commands import main
        from aiohttp.test_utils import TestClient, TestServer
        from uenv.bridge.web import create_app
        await self.http.close()
        hub = Mock();hub.origin.geturl.return_value="https://hub.example"
        self.http = TestClient(TestServer(create_app("http://server",hub=hub,state_dir=self.root/"authored-state",
            console_settings=self.settings,client_factory=self.factory)))
        await self.http.start_server()
        profile = self.root/"internal-client.yaml"
        profile.write_text(json.dumps({"server":"http://must-not-contact", "hub":"http://must-not-contact",
            "management":str(self.http.make_url("/")).rstrip("/"), "management_token_file":str(self.root/"operator-client.token")}))
        token = self.root/"operator-client.token"
        token.write_text(self.operator["Authorization"].removeprefix("Bearer "));token.chmod(0o600)
        task = self.root/"task.yaml"
        run = {"run_id":self.fixture.identity["run_id"],"dataset":self.fixture.result["dataset"],"purpose":"evaluation"}
        task.write_text(json.dumps(run))
        self.sdk.prepare_hub.return_value=self.fixture.batch
        self.sdk.results.side_effect=lambda rid,**q: [{"sequence":1,"result":self.fixture.result}] if q.get("after_sequence",0)==0 else []
        stdout, stderr=io.StringIO(),io.StringIO()
        with patch("uenv.bridge.cli.UEnvClient",side_effect=AssertionError("direct preparation forbidden")), \
             patch("uenv.sdk.hub.HubClient._open",side_effect=AssertionError("client Hub bytes forbidden")), redirect_stdout(stdout),redirect_stderr(stderr):
            code=await asyncio.to_thread(main,["--config",str(profile),"run","--run",str(task),"--id","authored-01","--wait"])
        self.assertEqual(code,0,stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue()),self.fixture.result)
        self.sdk.prepare_hub.assert_called_once()
        self.assertEqual(self.sdk.prepare_hub.call_args.args[0],run)

    async def test_formal_cli_platform_status_cancel_and_export_never_use_direct_transport(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import patch
        from uenv.bridge.commands import main
        await self.admit()
        profile = self.root / "client.yaml"
        token_file = self.root / "personal.token"; token_file.write_text(self.token); token_file.chmod(0o600)
        profile.write_text(json.dumps({"platform":str(self.http.make_url("/")).rstrip("/"),"token_file":str(token_file)}))
        run_id = self.fixture.identity["run_id"]
        self.sdk.results.side_effect = lambda rid, **q: [{"sequence":1,"result":self.fixture.result}] if q.get("after_sequence",0)==0 else []
        with patch("uenv.bridge.cli.UEnvClient", side_effect=AssertionError("direct Server forbidden")), \
             patch("uenv.bridge.client.UEnvClient", side_effect=AssertionError("direct Server forbidden")), redirect_stdout(io.StringIO()):
            await asyncio.to_thread(main, ["--config",str(profile),"run","--status",run_id])
            await asyncio.to_thread(main, ["--config",str(profile),"run","--cancel-run",run_id])
            code = await asyncio.to_thread(main, ["--config",str(profile),"export","--run-id",run_id,"--output",str(self.root/"export")])
        self.assertEqual(code, 0)
        self.assertTrue((self.root/"export"/"episode-000000"/"events.jsonl").exists())
