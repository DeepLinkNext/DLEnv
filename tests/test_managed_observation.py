"""Initial managed observation race; no Journal, model, task or GPU side effect."""
from pathlib import Path
import json
import unittest
import grpc
from unittest.mock import Mock, patch
from uenv.sdk import SchemaRegistry
ROOT=Path(__file__).resolve().parents[1]

class RpcFailure(grpc.RpcError):
    def __init__(self, code, details):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details


class ManagedObservationTests(unittest.TestCase):
    def test_projection_rejects_duplicates_incomplete_selection_and_extra_material(self):
        from copy import deepcopy
        from uenv.bridge.management_client import observation_plan, validate_observation_plan
        from uenv.bridge.evaluation import observe_run
        plan = observation_plan(self.prepared)
        validate_observation_plan(self.client.registry,plan)
        for mutation in ("duplicate", "count", "dataset", "private"):
            invalid = deepcopy(plan)
            if mutation == "duplicate":
                invalid["episodes"] *= 2
                invalid["registration"]["planned_episodes"] *= 2
            elif mutation == "count":
                invalid["registration"]["planned_episodes"] += 1
            elif mutation == "dataset":
                invalid["episodes"][0]["dataset"]["revision"] = "other"
            else:
                invalid["episodes"][0]["private_data"] = {"secret":"hidden"}
            self.client.observation_plan.return_value=invalid
            with self.assertRaises(Exception):
                observe_run(self.client,plan["registration"]["run_id"])
        self.client.results.assert_not_called()
        self.client.submit_prepared.assert_not_called()

    def setUp(self):
        self.client=Mock()
        self.client.registry=SchemaRegistry.bundled()
        for p in (ROOT/'tests/fixtures/contracts/packages/gsm8k/schemas').glob('*.json'):
            self.client.registry.register(json.loads(p.read_text()))
        self.prepared=json.loads((ROOT/'tests/fixtures/contracts/episodes/gsm8k/batch_request.json').read_text())

    def observer_registration(self):
        from uenv.bridge.management_client import run_registration
        return {"target": {"kind": "run", "id": self.prepared["run_spec"]["run_id"]},
                "run": run_registration(self.prepared), "stop_requested": False}

    def test_observer_waits_for_registered_run_first_submission_without_submitting(self):
        from uenv.bridge.evaluation import observe_prepared
        self.client.management.get.return_value = self.observer_registration()
        self.client.run_status.side_effect = [RpcFailure(grpc.StatusCode.NOT_FOUND, "RUN_NOT_FOUND"), {"counts": []}]
        clock = [0.0]
        with patch("uenv.bridge.evaluation.time.monotonic", side_effect=lambda: clock[0]), \
                patch("uenv.bridge.evaluation.time.sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)), \
                patch("uenv.bridge.evaluation.evaluate_prepared", return_value={"exit_code": 0}) as evaluate:
            self.assertEqual(observe_prepared(self.client, self.prepared, timeout=1), {"exit_code": 0})
        self.assertEqual(self.client.run_status.call_count, 2)
        self.assertAlmostEqual(evaluate.call_args.kwargs["timeout"], 0.8)
        self.assertTrue(evaluate.call_args.kwargs["_observe_only"])
        self.client.submit_prepared.assert_not_called()

    def test_observer_unknown_management_registration_is_not_retried(self):
        from uenv.bridge.evaluation import observe_prepared
        error = RpcFailure(grpc.StatusCode.NOT_FOUND, "MANAGED_RUN_NOT_FOUND")
        self.client.management.get.side_effect = error
        with self.assertRaises(grpc.RpcError) as caught:
            observe_prepared(self.client, self.prepared)
        self.assertIs(caught.exception, error)
        self.client.run_status.assert_not_called()

    def test_observer_registration_identity_and_selection_must_match(self):
        from uenv.bridge.evaluation import observe_prepared
        for field in ("target", "planned_episodes", "dataset_package"):
            with self.subTest(field=field):
                record = self.observer_registration()
                if field == "target":
                    record["target"]["id"] = "different-run"
                elif field == "planned_episodes":
                    record["run"][field] += 1
                else:
                    record["run"][field] = {"id": "datasets/different", "version": "1.0.0"}
                self.client.management.get.return_value = record
                with self.assertRaisesRegex(ValueError, "registration does not match"):
                    observe_prepared(self.client, self.prepared)
        self.client.run_status.assert_not_called()

    def test_observer_other_runtime_errors_are_not_hidden(self):
        from uenv.bridge.evaluation import observe_prepared
        self.client.management.get.return_value = self.observer_registration()
        for code, details in [(grpc.StatusCode.PERMISSION_DENIED, "denied"),
                              (grpc.StatusCode.NOT_FOUND, "OTHER_RESOURCE_NOT_FOUND")]:
            with self.subTest(code=code, details=details):
                error = RpcFailure(code, details)
                self.client.run_status.side_effect = error
                with self.assertRaises(grpc.RpcError) as caught:
                    observe_prepared(self.client, self.prepared)
                self.assertIs(caught.exception, error)

    def test_observer_stop_and_terminal_preparation_failure_exit_initial_wait(self):
        from uenv.bridge.evaluation import observe_prepared
        record = self.observer_registration()
        self.client.management.get.side_effect = [record, {**record, "stop_requested": True}]
        self.client.run_status.side_effect = RpcFailure(grpc.StatusCode.NOT_FOUND, "RUN_NOT_FOUND")
        with patch("uenv.bridge.evaluation.time.sleep"), self.assertRaisesRegex(InterruptedError, "Managed run stopped"):
            observe_prepared(self.client, self.prepared)
        self.client.management.get.side_effect = None
        self.client.management.get.return_value = {**record, "observation": {"state": "failed"}}
        with self.assertRaisesRegex(RuntimeError, "ended before initial episode submission"):
            observe_prepared(self.client, self.prepared)
        self.client.submit_prepared.assert_not_called()

    def test_observer_initial_wait_is_bounded_and_does_not_cancel_execution(self):
        from uenv.bridge.evaluation import observe_prepared
        self.client.management.get.return_value = self.observer_registration()
        self.client.run_status.side_effect = RpcFailure(grpc.StatusCode.NOT_FOUND, "RUN_NOT_FOUND")
        clock = [0.0]
        with patch("uenv.bridge.evaluation.time.monotonic", side_effect=lambda: clock[0]), \
                patch("uenv.bridge.evaluation.time.sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)), \
                self.assertRaisesRegex(TimeoutError, "initial submission wait timed out"):
            observe_prepared(self.client, self.prepared, timeout=0.05)
        self.assertAlmostEqual(clock[0], 0.05)
        self.client.management.stop.assert_not_called()
        self.client.submit_prepared.assert_not_called()
