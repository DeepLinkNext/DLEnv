"""Crash, observation and shared-entrypoint behavior; no model or GPU is started."""
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from contextlib import redirect_stdout

from uenv.sdk import SchemaRegistry
from uenv.v1.management_pb2 import ManagedRunRegistration
from uenv.bridge.management_client import run_registration
from uenv.bridge.run_management import RunController
from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.training_management import TrainingCollector
from uenv.bridge.wire import decode, encode

ROOT = Path(__file__).resolve().parents[1]


class RunManagementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = SubmissionJournal(self.temp.name, "http://server")
        self.addCleanup(lambda: self.journal.close())
        self.client = Mock()
        self.client.registry = SchemaRegistry.bundled()
        for p in (ROOT / "tests/fixtures/contracts/packages/gsm8k/schemas").glob("*.json"):
            self.client.registry.register(json.loads(p.read_text()))
        self.client.__enter__ = Mock(return_value=self.client)
        self.client.__exit__ = Mock(return_value=False)
        self.prepared = json.loads((ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json").read_text())
        original = self.prepared["episodes"][0]
        self.prepared["episodes"] = []
        for i in range(4):
            row = deepcopy(original)
            row.update(episode_id=f"episode-{i}", request_id=f"request-{i}", sample_index=i)
            row["task"]["sample_id"] = str(i)
            self.prepared["episodes"].append(row)
        self.client.management.register_run.return_value = {"stop_requested": False}
        self.client.results.return_value = []
        self.accepted = {}
        def submit(chunk):
            key = chunk["batch_id"]
            if key in self.accepted:
                self.assertEqual(self.accepted[key], chunk)
            self.accepted[key] = deepcopy(chunk)
            return {"batch_id":key,"episode_ids":[e["episode_id"] for e in chunk["episodes"]]}
        self.client.submit_prepared.side_effect = submit
        self.submit = submit
        self.identifier = "request-0001"
        self.journal.begin(self.identifier, "fingerprint", "name")
        self.manager = RunController(self.journal)

    def test_lost_ack_and_process_restart_reuse_ids_and_window(self):
        self.manager.accept(self.client, self.identifier, self.prepared, name="name", batch_size=2)
        def lost(chunk):
            self.submit(chunk)
            raise TimeoutError("lost reply")
        self.client.submit_prepared.side_effect = lost
        with self.assertRaises(TimeoutError):
            self.manager.advance(self.client, self.identifier)
        self.journal.close()
        self.journal = SubmissionJournal(self.temp.name, "http://server")
        self.manager = RunController(self.journal)
        self.client.submit_prepared.side_effect = self.submit
        self.manager.advance(self.client, self.identifier)
        self.assertEqual(len(self.accepted),1)
        self.assertEqual(self.journal.read_window(self.identifier)["next_index"],2)
        self.client.results.return_value = [{"sequence":1,"result":{"run_id":self.prepared["run_spec"]["run_id"],"episode_id":"episode-0"}}]
        self.manager.advance(self.client, self.identifier)
        self.assertEqual(self.journal.read_window(self.identifier)["next_index"],3)
        self.assertEqual(len(self.journal.read_window(self.identifier)["pending"]),2)

    def test_stop_before_first_batch_rejects_further_work(self):
        self.manager.accept(self.client,self.identifier,self.prepared)
        self.client.management.register_run.return_value = {"stop_requested":True}
        self.manager.advance(self.client,self.identifier)
        self.client.submit_prepared.assert_not_called()
        self.assertEqual(self.journal.window_page(),[])

    def test_model_credential_scope_persists_and_requires_server_confirmation(self):
        scope = ["credential-worker"]
        with self.assertRaisesRegex(RuntimeError, "SERVER_MODEL_CREDENTIAL_PLACEMENT_UNSUPPORTED"):
            self.manager.accept(self.client, self.identifier, self.prepared, model_credential_worker_ids=scope)
        self.journal.close()
        self.journal = SubmissionJournal(self.temp.name, "http://server")
        self.manager = RunController(self.journal)
        with self.assertRaisesRegex(RuntimeError, "SERVER_MODEL_CREDENTIAL_PLACEMENT_UNSUPPORTED"):
            self.manager.advance(self.client, self.identifier)
        self.client.submit_prepared.assert_not_called()
        self.assertEqual(self.client.management.register_run.call_args.args[0]["model_credential_worker_ids"], scope)

    def test_unscoped_run_registration_round_trips_without_empty_worker_scope(self):
        registry = self.client.registry
        registration = run_registration(self.prepared, name="Unscoped")
        for scope in ({}, {"model_credential_worker_ids": ["credential-worker"]}):
            with self.subTest(scope=scope):
                value = registration | scope
                wire = encode(value, ManagedRunRegistration, registry)
                self.assertEqual(decode(wire, registry), value)

    def test_reusing_identity_with_different_window_or_payload_conflicts(self):
        self.manager.accept(self.client,self.identifier,self.prepared,batch_size=2)
        with self.assertRaisesRegex(ValueError,"MANAGED_WINDOW_CONFLICT"):
            self.manager.accept(self.client,self.identifier,self.prepared,batch_size=3)

    def test_unconfirmed_receipt_cannot_advance_cursor(self):
        self.manager.accept(self.client,self.identifier,self.prepared)
        self.client.submit_prepared.side_effect = None
        self.client.submit_prepared.return_value = {"batch_id":"wrong","episode_ids":[]}
        with self.assertRaisesRegex(ValueError,"SUBMISSION_RECEIPT_MISMATCH"):
            self.manager.advance(self.client,self.identifier)
        self.assertEqual(self.journal.read_window(self.identifier)["next_index"],0)

    def test_metric_cursor_commits_after_server_acceptance_and_read_errors_keep_state(self):
        journal = Mock()
        self.client.management.claim.return_value = {"target":{"kind":"training","id":"train-1"},"epoch":1,"owner":"x","expires_at_ms":1000}
        self.client.management.get.return_value = {"observation":{"sequence":2,"state":"running","metrics":{"step":4}}}
        def read(action, _identifier, body=None):
            if action == "status": return {"state":"SUCCEEDED","end_time_ms":900}
            return {"records":[{"step":5,"data":{"critic/rewards/mean":0.25}}],"next_offset":88,"has_more":True}
        collector = TrainingCollector(journal,lambda:self.client,read)
        self.client.management.observe.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            collector.poll({"id":"train-1","cursor":0})
        journal.collection_checkpoint.assert_not_called()
        self.client.management.observe.side_effect = None
        collector.poll({"id":"train-1","cursor":0})
        value=self.client.management.observe.call_args.args[0]
        self.assertEqual(value["metrics"],{"step":5,"mean_reward":0.25})
        journal.collection_checkpoint.assert_called_with("train-1",88,complete=False)
        collector.training_call = Mock(side_effect=TimeoutError("private text"))
        collector.poll({"id":"train-1","cursor":88})
        value=self.client.management.observe.call_args.args[0]
        self.assertNotIn("state",value)
        self.assertEqual(value["error"],"TRAINING_OBSERVATION_UNAVAILABLE")
        self.assertNotIn("private",json.dumps(value))

    def test_slime_same_native_step_revision_updates_completed_step_summary(self):
        journal = Mock()
        self.client.management.claim.return_value = {"epoch": 1}
        self.client.management.get.return_value = {
            "training": {"framework": "slime"},
            "observation": {"sequence": 2, "metrics": {"step": 4, "mean_reward": 0.125}},
        }
        def read(action, _identifier, body=None):
            if action == "status": return {"state": "SUCCEEDED", "resources_released": True}
            return {"records": [{"step": 3, "data": {
                "rollout/raw_reward": 0.25, "rollout/rewards": 0.0,
                "train/grad_norm": 2.0, "train/pg_loss": -1e-8,
            }}], "next_offset": 88, "has_more": False}
        TrainingCollector(journal, lambda: self.client, read).poll({"id": "train-1", "cursor": 0})
        value = self.client.management.observe.call_args.args[0]
        self.assertEqual(value["metrics"], {"step": 4, "mean_reward": 0.25, "loss": -1e-8})

    def test_cli_uses_management_and_wait_never_submits(self):
        from uenv.bridge.cli import main
        config=Path(self.temp.name)/"client.yaml"
        config.write_text("server: http://server\nhub: http://hub\nmanagement: http://manager\n")
        run=Path(self.temp.name)/"run.yaml";run.write_text("dataset: {}\n")
        self.client.prepare_hub.return_value=self.prepared
        with patch("uenv.bridge.cli.UEnvClient",side_effect=AssertionError("CLI must not prepare Hub rows")), patch("uenv.bridge.management_gateway.ManagementGatewayClient") as gateway, patch("uenv.bridge.evaluation.observe_run",return_value={"exit_code":0}) as observe, redirect_stdout(io.StringIO()):
            gateway.return_value.submit_run.return_value={"id":"submission-01","run_id":"run-id","state":"accepted"}
            gateway.return_value.wait_submission.return_value="run-id"
            self.assertEqual(main(["--config",str(config),"--run",str(run),"--id","request-01","--wait"]),0)
            gateway.return_value.submit_run.assert_called_once_with({"dataset":{}},identifier="request-01",batch_size=100,name="")
            observe.assert_called_once_with(gateway.return_value, "run-id", output=None, stop_event=None)
            self.client.submit_prepared.assert_not_called()
            gateway.reset_mock()
            main(["--config",str(config),"--run",str(run),"--id","request-02","--name","my evaluation"])
            gateway.return_value.submit_run.assert_called_once_with({"dataset":{}},identifier="request-02",batch_size=100,name="my evaluation")

    def test_training_intent_survives_exit_before_background_submission_starts(self):
        self.journal.begin_operation("training-01", "training", "fingerprint", {})
        self.journal.close()
        self.journal = SubmissionJournal(self.temp.name, "http://server")
        self.assertEqual(self.journal.collection_page()[0]["id"], "training-01")
        operation = self.journal.get_operation("training-01")
        self.assertEqual((operation["state"], operation["error"]), ("unknown", "OPERATION_INTERRUPTED"))
        self.assertTrue(self.journal.retry_operation("training-01"))
        self.assertFalse(self.journal.retry_operation("training-01"))

    def test_stop_options_survive_restart_and_terminal_partial_metrics_remain_pending(self):
        self.journal.begin_operation("training-01", "training", "fingerprint", {})
        self.journal.request_training_stop("training-01", True)
        self.journal.close()
        self.journal = SubmissionJournal(self.temp.name, "http://server")
        item = self.journal.collection_page()[0]
        self.assertEqual(item["cancel_sampling"], 1)
        self.client.management.claim.return_value = {"epoch":1}
        self.client.management.get.return_value = {"stop_requested":False}
        calls = []
        def read(action, identifier, body=None):
            calls.append((action,body))
            if action == "stop": return {"state":"STOPPED","sampling_cancelled":True}
            return {"records":[],"next_offset":0,"has_more":False,"incomplete":True}
        TrainingCollector(self.journal,lambda:self.client,read).poll(item)
        self.client.management.stop.assert_called_with("training","training-01")
        self.assertEqual(calls[0],("stop",{"cancel_sampling":True}))
        self.assertEqual(len(self.journal.collection_page()),1)
        self.assertFalse(self.client.management.observe.call_args.args[0]["outputs_complete"])

    def test_observer_exits_when_cancelled_before_any_episode_was_submitted(self):
        from uenv.bridge.evaluation import observe_prepared
        self.client.management.get.return_value = {"stop_requested":True}
        with self.assertRaisesRegex(InterruptedError,"Managed run stopped"):
            observe_prepared(self.client,self.prepared)
        self.client.submit_prepared.assert_not_called()

    def test_terminal_training_keeps_polling_until_native_resources_are_released(self):
        self.journal.begin_operation("training-01", "training", "fingerprint", {})
        self.client.management.claim.return_value = {"epoch": 1}
        self.client.management.get.return_value = {"stop_requested": False}
        released = False
        def read(action, identifier, body=None):
            if action == "status":
                return {"state": "FAILED", "resources_released": released}
            return {"records": [], "next_offset": 0, "has_more": False}
        collector = TrainingCollector(self.journal, lambda: self.client, read)
        collector.poll(self.journal.collection_page()[0])
        observation = self.client.management.observe.call_args.args[0]
        self.assertFalse(observation["resources_released"])
        self.assertFalse(observation["outputs_complete"])
        self.assertEqual(len(self.journal.collection_page()), 1)
        released = True
        collector.poll(self.journal.collection_page()[0])
        self.assertTrue(self.client.management.observe.call_args.args[0]["resources_released"])
        self.assertEqual(self.journal.collection_page(), [])

    def test_completed_history_migration_is_previewable_and_keeps_original_time(self):
        from uenv.bridge.management_migration import migrate_training
        body={"run":{"dataset":{"id":"data","revision":"r1","split":"train","subset":""}},"trainer":{},"mode":"sync"}
        self.journal.begin_operation("training-01","training","fingerprint",body)
        original_time=self.journal.get_operation("training-01")["created_at_ms"]
        self.client.management.get.return_value={"run":{
            "run_id":"sample-01","purpose":"training","dataset_package":{"id":"datasets/a","version":"1"},
            "datasets":[body["run"]["dataset"]],"planned_episodes":1,"name":""}}
        def read(action, identifier, body=None):
            return {"state":"SUCCEEDED"} if action=="status" else {"run_ids":["sample-01"]}
        with patch("uenv.bridge.client.resolve_hub_run",return_value=({"dataset_package":{"id":"datasets/a","version":"1"}},{})), patch("uenv.bridge.training_management.resolve_hub_run",return_value=({"dataset_package":{"id":"datasets/a","version":"1"}},{})):
            preview=migrate_training(self.journal,self.client,Mock(),"training-01",read)
            self.assertFalse(preview["applied"])
            self.client.management.register_training.assert_not_called()
            self.client.management.register_run.assert_not_called()
            migrate_training(self.journal,self.client,Mock(),"training-01",read,apply=True)
        self.assertEqual(self.client.management.register_training.call_args.args[0]["submitted_at_ms"],original_time)
        self.assertEqual(self.client.management.register_run.call_args.args[0]["training_id"],"training-01")

    def test_migration_rejects_live_training_and_conflicting_ownership(self):
        from uenv.bridge.management_migration import migrate_training
        self.journal.begin_operation("training-01","training","fingerprint",{})
        with self.assertRaisesRegex(ValueError,"TERMINAL"):
            migrate_training(self.journal,self.client,Mock(),"training-01",lambda *args:{"state":"RUNNING"},apply=True)
        self.client.management.register_training.assert_not_called()


class GatewaySubmissionReadinessTests(unittest.TestCase):
    def setUp(self):
        from uenv.bridge.management_gateway import ManagementGatewayClient
        self.gateway = ManagementGatewayClient('http://127.0.0.1:1')
        self.operation = {'id': 'accepted-intent', 'run_id': 'frozen-run', 'state': 'accepted'}
        self.gateway.submission = Mock(return_value=self.operation)

    def test_accepted_intent_waits_for_first_batch_configuration(self):
        from uenv.bridge.management_gateway import GatewayError
        self.gateway.run_spec = Mock(side_effect=[GatewayError(404), {'run_id': 'frozen-run'}])
        with patch('time.sleep'):
            self.assertEqual(self.gateway.wait_submission(self.operation), 'frozen-run')
        self.assertEqual(self.gateway.run_spec.call_count, 2)
        self.gateway.submission.assert_called_once_with('accepted-intent')

    def test_configuration_authorization_error_is_not_retried(self):
        from uenv.bridge.management_gateway import GatewayError
        self.gateway.run_spec = Mock(side_effect=GatewayError(403))
        with self.assertRaises(GatewayError) as caught:
            self.gateway.wait_submission(self.operation)
        self.assertEqual(caught.exception.status, 403)
        self.gateway.submission.assert_not_called()

    def test_configuration_readiness_preserves_original_timeout(self):
        from uenv.bridge.management_gateway import GatewayError
        self.gateway.run_spec = Mock(side_effect=GatewayError(404))
        with patch('time.sleep'), patch('time.monotonic', side_effect=[0, 0, 2]):
            with self.assertRaisesRegex(TimeoutError, 'SUBMISSION_OUTCOME_UNKNOWN'):
                self.gateway.wait_submission(self.operation, timeout=1)

    def test_configuration_readiness_preserves_cancellation(self):
        import threading
        from uenv.bridge.management_gateway import GatewayError
        stopped = threading.Event()
        def not_ready(identifier):
            stopped.set()
            raise GatewayError(404)
        self.gateway.run_spec = Mock(side_effect=not_ready)
        with self.assertRaisesRegex(InterruptedError, 'SUBMISSION_WAIT_STOPPED'):
            self.gateway.wait_submission(self.operation, stop_event=stopped)
