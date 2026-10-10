"""Scorer errors retain their code and explicitly exported report."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uenv.sdk.package_loader import load_package
from uenv.sdk.errors import RpcError

class SweProFailureEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_pro")

    def test_verifier_failure_exports_diagnostics_before_raising_typed_error(self):
        from swe_pro.scorer import SweProScorer
        workspace = Mock()
        report = {"status":"error","error":{"code":"SWE_PRO_V2_VERIFIER_REPORT_MISSING_OR_INVALID"},
                  "report":[{"exit_code":1,"stderr":"bounded verifier failure"}]}
        scorer = object.__new__(SweProScorer)
        scorer.workspace = workspace
        scorer._copy_artifact = Mock()
        with patch("swe_pro.scorer.prepare_repository"), patch("swe_pro.scorer._run_swe",return_value=report):
            with self.assertRaises(RpcError) as failure:
                scorer.score(SimpleNamespace(task=object()))
        self.assertEqual(failure.exception.code, report["error"]["code"])
        name, content = workspace.write_file.call_args.args
        self.assertEqual(name, "score-report.json")
        self.assertEqual(json.loads(content), report)
        workspace.export_file.assert_called_once_with("score-report.json",media_type="application/json")
