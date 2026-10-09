"""Scoring infrastructure errors retain their stable code, never private logs."""
import contextlib
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from swe_verified.scorer import SweVerifiedScorer, _run_swe
from uenv.sdk.errors import RpcError
from uenv.worker.rpc import RpcPeer


class ScorerErrorTransportTests(unittest.TestCase):
    def invoke(self, report):
        workspace = MagicMock()
        workspace.export_file.return_value = {"id": "report", "media_type": "application/json"}
        scorer = SweVerifiedScorer(
            workspace=workspace, workspace_factory=MagicMock(),
            read_artifact=MagicMock(), read_trajectory=MagicMock(), copy_artifact=MagicMock(),
        )
        request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(repo="matplotlib/matplotlib")))
        with patch("swe_verified.scorer.prepare_repository"), patch("swe_verified.scorer._run_swe", return_value=report):
            return scorer.score(request), workspace

    def test_failed_infrastructure_keeps_category_through_worker_rpc(self):
        for code in ("TEST_EXECUTION_SETUP_FAILED", "TEST_EXECUTION_TEST_PATCH_REJECTED", "TEST_EXECUTION_PRE_TEST_FAILED", "TEST_EXECUTION_NO_TESTS"):
            with self.subTest(code=code):
                report = {"status": "error", "error": {"code": code}, "report": {"private": "private-test-output"}}
                writer = io.BytesIO()
                peer = RpcPeer(io.BytesIO(), writer, {"score": lambda _: self.invoke(report)}, start=False)
                diagnostics = io.StringIO()
                with contextlib.redirect_stderr(diagnostics):
                    self.assertFalse(peer._dispatch({"jsonrpc": "2.0", "id": "score1", "method": "score", "params": {}}))
                wire = json.loads(writer.getvalue())
                self.assertEqual(wire["error"]["data"]["code"], code)
                self.assertNotIn("private-test-output", writer.getvalue().decode() + diagnostics.getvalue())
                self.assertNotIn(code, diagnostics.getvalue())

    def test_normal_rewards_and_evidence_are_unchanged(self):
        for passed in (False, True):
            with self.subTest(passed=passed):
                result, workspace = self.invoke({"status": "ok", "success": passed, "report": {"per_test": {"test": passed}}})
                self.assertEqual(result.reward, float(passed))
                self.assertEqual(result.success, passed)
                self.assertEqual(len(result.evidence), 1)
                workspace.export_file.assert_called_once_with("score-report.json", media_type="application/json")

    def test_empty_test_execution_is_not_a_zero_reward(self):
        for exit_code in (0, 3, 4, 5):
            with self.subTest(exit_code=exit_code):
                report = self.run_scoring(exit_code, b"ERROR: not found: tests/test_a.py::test_auth[Basic")
                self.assertEqual(report["status"], "error")
                self.assertEqual(report["error"]["code"], "TEST_EXECUTION_NO_TESTS")

    def test_candidate_conftest_import_failure_is_a_normal_unsolved_result(self):
        output = b"ImportError while loading conftest '/workspace/repo/tests/conftest.py'.\nE   ModuleNotFoundError: No module named 'requests.models'"
        report = self.run_scoring(4, output)
        self.assertEqual(report["status"], "ok")
        self.assertFalse(report["success"])
        self.assertEqual(report["tests_run"], 0)

    def test_real_test_passes_and_failures_keep_normal_grading(self):
        for code, output, success in [(0, b"tests/test_a.py::test_auth PASSED", True),
                                      (1, b"tests/test_a.py::test_auth FAILED", False)]:
            report = self.run_scoring(code, output)
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["success"], success)
            self.assertEqual(report["tests_run"], 1)

    def run_scoring(self, exit_code, output):
        private = dict(evaluation_plan=dict(cwd="/workspace/repo", timeout_ms=600000,
                       setup_argv=[], test_argv=["python", "-m", "pytest", "tests/test_a.py"]),
                       test_patch={}, fail_to_pass=["tests/test_a.py::test_auth"], pass_to_pass=[])
        request = SimpleNamespace(final_answer=[], private_data=SimpleNamespace(model_dump=lambda: private),
                    task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda: {"base_commit": "a"*40})))
        sandbox = MagicMock()
        sandbox.read_file.side_effect = [output.encode() if isinstance(output, str) else output, b""]
        sandbox.run.side_effect = [dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"", stderr=b""),
                                   dict(exit_code=0, stdout=b"", stderr=b""),
                                   dict(exit_code=exit_code, stdout=output, stderr=b"")]
        scorer = MagicMock()
        scorer.read_artifact.return_value = b"hidden patch"
        return _run_swe(request, scorer, sandbox, "pytest")

    def test_untyped_exception_does_not_expose_its_message(self):
        def fails(_):
            raise RuntimeError("PRIVATE_SCORER_TEXT")
        writer = io.BytesIO()
        peer = RpcPeer(io.BytesIO(), writer, {"score": fails}, start=False)
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            peer._dispatch({"jsonrpc": "2.0", "id": "score2", "method": "score", "params": {}})
        self.assertEqual(json.loads(writer.getvalue())["error"]["data"]["code"], "COMPONENT_CALL_FAILED")
        self.assertNotIn("PRIVATE_SCORER_TEXT", writer.getvalue().decode() + diagnostics.getvalue())


if __name__ == "__main__":
    unittest.main()
