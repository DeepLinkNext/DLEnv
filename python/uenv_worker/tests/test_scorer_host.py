"""Author-facing scoring stays simple while Worker owns capability checks."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import unittest
import threading
from unittest.mock import patch
from jsonschema.exceptions import ValidationError

from uenv.sdk import Scorer, SchemaRegistry, binary_score
from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.worker.scorer_host import ScorerHost

ROOT = Path(__file__).resolve().parents[3]


class ScorerHostTests(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.calls = []
        self.report = dict(status="ok", success=True, tests_run=1, tests_passed=1,
                           report_ref=self.put(b"PASSED"))

    def put(self, content):
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        self.files[digest] = content
        return dict(uri="uenv-file://" + digest, digest=digest, size_bytes=len(content), media_type="application/json")

    def make_host(self, name="gsm8k", scorer=None):
        package = load_package(ROOT / "packages/datasets" / name)
        if scorer is not None:
            package["scorer"] = scorer
        plan = json.loads((ROOT / "tests/fixtures/contracts/episodes" / name / "execution_plan.json").read_text())
        registry = SchemaRegistry.bundled()
        for path in (ROOT / "tests/fixtures/contracts/packages" / name / "schemas").glob("*.json"):
            registry.register(json.loads(path.read_text()))
        owner = self

        class Peer:
            def request(self, method, params, timeout=None):
                owner.calls.append((method, deepcopy(params), timeout))
                if method == "scoring.sandbox":
                    return {"session_id": 1} if params["operation"] == "open" else None
                if method == "scoring.read_artifact":
                    ref = params["artifact_ref"]
                    if ref["digest"] not in owner.files:
                        raise PermissionError("SCORING_ARTIFACT_ACCESS_DENIED")
                    return owner.files[ref["digest"]][params["offset"]:params["offset"] + 256 * 1024]
                raise AssertionError(method)

        host = ScorerHost(package, plan["dataset_package"], registry)
        host.bind(Peer())
        params = dict(dataset_package=plan["dataset_package"],
                      remaining_timeout_ms=1000, request=dict(task=plan["task"],
                      private_data=plan["private_data"], final_answer=[{"kind": "text", "text": "5"}],
                      trajectory_ref=self.put(b"unused")))
        return host, params

    def test_gsm8k_scores_without_context_or_external_calls(self):
        host, params = self.make_host()
        result = host.score(params)
        self.assertEqual(result["reward"], 1)
        self.assertTrue(result["success"])
        self.assertEqual(self.calls, [])
        self.assertIsNone(host._deadline)
        with self.assertRaisesRegex(Exception, "SCORER_CALL_STATE_INVALID"):
            host.score(params)

    def test_removed_environment_state_is_rejected_before_scoring(self):
        host, params = self.make_host()
        invalid = deepcopy(params)
        invalid["request"]["state"] = params["request"]["private_data"]
        with self.assertRaisesRegex(ValidationError, "state.*unexpected"):
            host.score(invalid)
        self.assertFalse(host.called)
        self.assertEqual(self.calls, [])
        self.assertEqual(host.score(params)["reward"], 1)

    def test_default_workspace_uses_existing_scoring_rpc_and_expires(self):
        sessions = []
        class SandboxScorer(Scorer):
            def score(self, request):
                sessions.append(self.workspace)
                self.workspace.write_file("candidate.py", b"print(5)")
                return binary_score(True)
        host, params = self.make_host(scorer=SandboxScorer)
        self.assertEqual(host.score(params)["reward"], 1)
        self.assertEqual([call[1]["operation"] for call in self.calls], ["open", "write", "close"])
        self.assertTrue(all(call[0] == "scoring.sandbox" for call in self.calls))
        self.assertTrue(all(0 < call[2] <= 1 for call in self.calls))
        with self.assertRaisesRegex(RuntimeError, "NOT_ACTIVE"):
            sessions[0].write_file("late", b"no")

    def test_unopened_default_workspace_expires_without_backend_allocation(self):
        saved = []
        class TextScorer(Scorer):
            def score(self, request):
                saved.append(self.workspace)
                return binary_score(True)
        host, params = self.make_host(scorer=TextScorer)
        host.score(params)
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(RuntimeError, "NOT_ACTIVE"):
            saved[0].write_file("late", b"no")
        self.assertEqual(self.calls, [])

    def test_default_workspace_cleanup_on_author_failure(self):
        class FailedScorer(Scorer):
            def score(self, request):
                self.workspace.write_file("candidate", b"data")
                raise ValueError("author failure")
        host, params = self.make_host(scorer=FailedScorer)
        with self.assertRaisesRegex(ValueError, "author failure"):
            host.score(params)
        self.assertEqual([call[1]["operation"] for call in self.calls], ["open", "write", "close"])
        self.assertIsNone(host._deadline)

    def test_extra_workspace_finishes_before_default_workspace(self):
        class IsolatedScorer(Scorer):
            def score(self, request):
                with self.create_workspace() as extra:
                    extra.write_file("reference", b"private")
                self.workspace.write_file("report", b"result")
                self.workspace.write_file("second", b"same default")
                return binary_score(True)
        host, params = self.make_host(scorer=IsolatedScorer)
        host.score(params)
        self.assertEqual([call[1]["operation"] for call in self.calls],
                         ["open", "write", "close", "open", "write", "write", "close"])

    def test_default_workspace_expires_after_cancellation(self):
        saved = []
        class CancelledScorer(Scorer):
            def score(self, request):
                saved.append(self.workspace)
                self.workspace.write_file("input", b"data")
                host.close()
                return binary_score(True)
        host, params = self.make_host(scorer=CancelledScorer)
        with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
            host.score(params)
        with self.assertRaisesRegex(RuntimeError, "NOT_ACTIVE"):
            saved[0].write_file("late", b"data")
        self.assertIsNone(host._deadline)

    def test_capabilities_are_injected_and_expire_after_scoring(self):
        instances = []

        class FileScorer(Scorer):
            def score(self, request):
                instances.append(self)
                return binary_score(self.read_artifact(request.trajectory_ref) == b"secret")

        host, params = self.make_host(scorer=FileScorer)
        params["request"]["trajectory_ref"] = self.put(b"secret")
        self.assertEqual(host.score(params)["reward"], 1)
        scorer = instances[0]
        for name in ("context", "session", "registry", "deadline", "cancelled"):
            self.assertFalse(hasattr(scorer, name))
        self.assertEqual(self.calls[0][0], "scoring.read_artifact")
        with self.assertRaisesRegex(RuntimeError, "SCORER_NOT_ACTIVE"):
            scorer.read_artifact(params["request"]["trajectory_ref"])
        host.close()
        with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
            scorer.read_artifact(params["request"]["trajectory_ref"])

    def test_process_scoring_reads_the_validated_checkpoint(self):
        class ProcessScorer(Scorer):
            def score(self, request):
                events = self.read_trajectory(request)
                return replace(binary_score(len(events) == 1), generation_rewards=[
                    {"generation_id": events[0]["payload"]["generation_id"], "reward": 0.5}
                ])

        host, params = self.make_host(scorer=ProcessScorer)
        identity = dict(run_id="run", episode_id="episode", attempt_id=1,
                        dataset=params["request"]["task"]["dataset"], sample_id=params["request"]["task"]["sample_id"])
        event = dict(identity, schema_version="vnext.3", event_id="event-0", sequence=0,
                     occurred_at_ms=1, kind="generation", payload=dict(generation_id="gen-1",
                     model_id="test", source="simulated", messages=[], response=[{"kind": "text", "text": "5"}],
                     output_token_count=1, finish_reason="stop", duration_ms=1))
        manifest = dict(identity, schema_version="vnext.3", event_count=1, created_at_ms=2,
                        trajectory_status="scoring_checkpoint", event_segments=[self.put(json.dumps(event).encode() + b"\n")])
        params["request"]["trajectory_ref"] = self.put(json.dumps(manifest).encode())
        result = host.score(params)
        self.assertEqual(result["generation_rewards"], [{"generation_id": "gen-1", "reward": 0.5}])
        for changes in ({"sample_id": "another-task"}, {"trajectory_status": "final_partial"}):
            host, params = self.make_host(scorer=ProcessScorer)
            params["request"]["trajectory_ref"] = self.put(json.dumps(dict(manifest, **changes)).encode())
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                host.score(params)

    def test_deadline_is_checked_even_if_author_performs_no_callbacks(self):
        clock = [100.0]

        class SlowScorer(Scorer):
            def score(self, request):
                clock[0] += 2
                return binary_score(True)

        host, params = self.make_host(scorer=SlowScorer)
        with patch("uenv.worker.scorer_host.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(TimeoutError, "SCORER_TIMEOUT"):
                host.score(params)
        self.assertIsNone(host._deadline)

    def test_legacy_author_api_rejected_at_package_validation(self):
        class LegacyScorer(Scorer):
            def score(self, request, context):
                return binary_score(True)

        host, _ = self.make_host(scorer=LegacyScorer)
        with self.assertRaises(TypeError):
            validate_author_package(host.package)

    def test_concurrent_requests_invoke_scorer_once(self):
        entries = []

        class CountingScorer(Scorer):
            def score(self, request):
                entries.append(request)
                return binary_score(True)

        host, params = self.make_host(scorer=CountingScorer)
        barrier = threading.Barrier(2)
        validate = host.registry.validate

        def overlapping_validation(name, value):
            validate(name, value)
            if name == "ScoreInput":
                barrier.wait(timeout=5)

        with patch.object(host.registry, "validate", side_effect=overlapping_validation):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(host.score, deepcopy(params)) for _ in range(2)]
                results, errors = [], []
                for future in futures:
                    try:
                        results.append(future.result(timeout=10))
                    except Exception as exc:
                        errors.append(exc)
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, "SCORER_CALL_STATE_INVALID")
        self.assertIsNone(host._deadline)

    def test_close_during_validation_prevents_scorer_construction(self):
        host, params = self.make_host()
        validate = host.registry.validate

        def close_during_validation(name, value):
            validate(name, value)
            if name == "ScoreInput":
                host.close()

        with patch.object(host.registry, "validate", side_effect=close_during_validation):
            with patch.dict(host.package, scorer=unittest.mock.Mock()) as package:
                with self.assertRaisesRegex(Exception, "SCORER_CALL_STATE_INVALID"):
                    host.score(params)
                package["scorer"].assert_not_called()
        self.assertIsNone(host._deadline)

    def test_close_is_not_blocked_by_active_author_code(self):
        entered, release = threading.Event(), threading.Event()

        class BlockingScorer(Scorer):
            def score(self, request):
                entered.set()
                if not release.wait(timeout=5):
                    raise AssertionError("scorer was not released")
                return binary_score(True)

        host, params = self.make_host(scorer=BlockingScorer)
        with ThreadPoolExecutor(max_workers=2) as executor:
            future = executor.submit(host.score, params)
            try:
                self.assertTrue(entered.wait(timeout=5))
                executor.submit(host.close).result(timeout=2)
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
                future.result(timeout=5)
        self.assertIsNone(host._deadline)

    def test_old_scorer_constructor_is_rejected_before_execution(self):
        class ConfiguredScorer(Scorer):
            def __init__(self, config, **kwargs):
                super().__init__(**kwargs)

            def score(self, request):
                return binary_score(True)

        host, _ = self.make_host(scorer=ConfiguredScorer)
        with self.assertRaises(TypeError):
            validate_author_package(host.package)

    def test_async_generator_scorer_rejected(self):
        class AsyncGeneratorScorer(Scorer):
            async def score(self, request):
                yield binary_score(True)

        host, _ = self.make_host(scorer=AsyncGeneratorScorer)
        with self.assertRaisesRegex(TypeError, "Scorer.score must be synchronous"):
            validate_author_package(host.package)



if __name__ == "__main__":
    unittest.main()
