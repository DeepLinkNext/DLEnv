"""Scoring infrastructure errors retain their stable code, never private logs."""
import contextlib
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from swe_verified.scorer import SweVerifiedScorer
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
        for code in ("TEST_EXECUTION_SETUP_FAILED", "TEST_EXECUTION_TEST_PATCH_REJECTED", "TEST_EXECUTION_PRE_TEST_FAILED"):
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
