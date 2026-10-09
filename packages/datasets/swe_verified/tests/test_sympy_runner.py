"""Native SymPy selectors and grading must agree with actual runner output."""
import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from swe_verified.dataset_adapter import evaluation_plan
from swe_verified.scorer import SweVerifiedScorer, _run_swe, grade_report, parse_sympy_report


class SympyRunnerContract(unittest.TestCase):
    def row(self, **changes):
        row = dict(repo="sympy/sympy", version="1.1", workspace_path="/workspace/repo",
                   FAIL_TO_PASS=["test_repair"], PASS_TO_PASS=["test_existing"],
                   test_patch="diff --git a/sympy/stats/tests/test_rv.py b/sympy/stats/tests/test_rv.py\n")
        row.update(changes)
        return row

    def test_native_runner_selects_hidden_test_files_not_grading_names(self):
        row = self.row()
        plan = evaluation_plan(row)
        argv = shlex.split(plan["test_argv"][2].split("; ", 1)[1])
        self.assertEqual(argv, ["python", "bin/test", "--no-colors", "--verbose", "sympy/stats/tests/test_rv.py"])
        self.assertEqual(row["FAIL_TO_PASS"], ["test_repair"])
        self.assertEqual(row["PASS_TO_PASS"], ["test_existing"])
        self.assertEqual(plan["timeout_ms"], 600000)

    def test_explicit_command_and_modern_native_profiles(self):
        self.assertTrue(evaluation_plan(self.row(test_cmd="custom-tests"))["test_argv"][2].endswith("custom-tests"))
        for version in ("1.9", "1.10", "1.11", "1.12"):
            self.assertIn("python bin/test --no-colors --verbose", evaluation_plan(self.row(version=version))["test_argv"][2])
        self.assertEqual(parse_sympy_report("sympy/tests/test_a.py::test_a PASSED"), {"sympy/tests/test_a.py::test_a": True})

    def test_native_selector_uses_existing_path_validation(self):
        with self.assertRaises(ValueError):
            evaluation_plan(self.row(test_patch="diff --git a/a.py b/../test_escape.py\n"))

    def test_native_statuses_and_color_are_not_confused_with_summary(self):
        output = "test_a ok\ntest_b F\ntest_c E\ntest_d f\ntest_e s\n\x1b[32mtest_f ok\x1b[0m [FAIL]\n24 passed\n"
        self.assertEqual(parse_sympy_report(output), dict(test_a=True, test_b=False, test_c=False, test_d=False, test_e=False, test_f=True))

    def test_original_required_tests_determine_reward(self):
        for output, expected in [("test_repair ok\ntest_existing ok", True),
                                 ("test_repair E\ntest_existing ok", False),
                                 ("test_existing ok", False)]:
            self.assertEqual(grade_report(output, ["test_repair"], ["test_existing"], parser="sympy")["success"], expected)

    def test_native_zero_execution_is_error_not_reward_zero(self):
        private = dict(evaluation_plan=dict(cwd="/workspace/repo", timeout_ms=600000,
                       setup_argv=[], test_argv=["python", "bin/test", "missing"]),
                       test_patch={}, fail_to_pass=["test_repair"], pass_to_pass=[])
        request = SimpleNamespace(final_answer=[], private_data=SimpleNamespace(model_dump=lambda: private),
                  task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda: {"base_commit": "a"*40})))
        sandbox = MagicMock()
        sandbox.read_file.side_effect = [b"tests finished: 0 passed", b""]
        sandbox.run.side_effect = [dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"tests finished: 0 passed", stderr=b"")]
        scorer = MagicMock(); scorer.read_artifact.return_value = b"hidden patch"
        report = _run_swe(request, scorer, sandbox, "sympy")
        self.assertEqual(report["error"]["code"], "TEST_EXECUTION_NO_TESTS")

    def test_actual_scorer_dispatches_sympy_without_changing_evidence(self):
        workspace=MagicMock(); workspace.export_file.return_value={"uri":"file:///report","digest":"sha256:"+"1"*64,"size_bytes":1,"media_type":"application/json"}
        scorer=SweVerifiedScorer(workspace=workspace, workspace_factory=MagicMock(), read_artifact=MagicMock(), read_trajectory=MagicMock(), copy_artifact=MagicMock())
        request=SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(repo="sympy/sympy")))
        with patch("swe_verified.scorer.prepare_repository"), patch("swe_verified.scorer._run_swe",return_value={"status":"ok","success":False,"report":{}}) as run:
            self.assertEqual(scorer.score(request).reward,0)
            self.assertEqual(run.call_args.args[-1],"sympy")
        workspace.export_file.assert_called_once()


if __name__ == "__main__":
    unittest.main()
