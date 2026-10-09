"""Astropy's legacy pytest command must produce the upstream parser's format."""
import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

from swe_verified.dataset_adapter import evaluation_plan
from swe_verified.scorer import _run_swe, grade_report


class AstropyRunnerContract(unittest.TestCase):
    def row(self, **changes):
        row = dict(repo="astropy/astropy", version="1.3", workspace_path="/workspace/repo",
                   FAIL_TO_PASS=["tests/test_misc.py::test_repair"],
                   PASS_TO_PASS=["tests/test_misc.py::test_existing"],
                   test_patch="diff --git a/tests/test_misc.py b/tests/test_misc.py\n")
        row.update(changes)
        return row

    def test_legacy_output_is_explicit_without_changing_test_selection(self):
        row = self.row()
        expected = list(row["FAIL_TO_PASS"]), list(row["PASS_TO_PASS"])
        plan = evaluation_plan(row)
        argv = shlex.split(plan["test_argv"][2].split("; ", 1)[1])
        self.assertEqual(argv[argv.index("-o") - 1], "tests/test_misc.py")
        self.assertEqual(argv[argv.index("-o") + 1], "console_output_style=classic")
        self.assertEqual((row["FAIL_TO_PASS"], row["PASS_TO_PASS"]), expected)
        self.assertEqual(plan["timeout_ms"], 600000)
        self.assertEqual(plan["setup_argv"], [])

    def test_explicit_author_commands_and_plans_keep_their_contract(self):
        command = evaluation_plan(self.row(test_cmd="pytest custom-tests"))["test_argv"][2]
        self.assertTrue(command.endswith("pytest custom-tests"))
        self.assertNotIn("console_output_style", command)
        supplied = dict(cwd="/workspace/repo", timeout_ms=1234, setup_argv=[],
                        test_argv=["original", "arguments"])
        plan = evaluation_plan(self.row(evaluation_plan=supplied))
        self.assertEqual(plan, supplied)
        supplied["test_argv"].append("caller-mutation")
        self.assertEqual(plan["test_argv"], ["original", "arguments"])

    def test_other_repository_default_is_unchanged(self):
        command = evaluation_plan(self.row(repo="psf/requests"))["test_argv"][2]
        self.assertNotIn("console_output_style", command)
        self.assertTrue(command.endswith("tests/test_misc.py"))

    def score_execution(self, output):
        private = dict(evaluation_plan=dict(cwd="/workspace/repo", timeout_ms=600000,
                       setup_argv=[], test_argv=["pytest"]), test_patch={},
                       fail_to_pass=["tests/test_misc.py::test_repair"],
                       pass_to_pass=["tests/test_misc.py::test_existing"])
        request = SimpleNamespace(final_answer=[], private_data=SimpleNamespace(model_dump=lambda: private),
                  task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda: {
                      "base_commit": "a" * 40, "repo": "astropy/astropy"})))
        sandbox = MagicMock()
        sandbox.read_file.side_effect = [output.encode() if isinstance(output, str) else output, b""]
        sandbox.run.side_effect = [dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=b"", stderr=b""),
                                  dict(exit_code=0, stdout=output.encode(), stderr=b"")]
        reader = MagicMock(); reader.read_artifact.return_value = b""
        return _run_swe(request, reader, sandbox, "pytest")

    def test_pytest33_output_and_unchanged_scorer_boundary(self):
        progress = ("tests/test_misc.py::test_repair PASSED [ 50%]\n"
                    "tests/test_misc.py::test_existing PASSED [100%]\n")
        self.assertEqual(self.score_execution(progress)["error"]["code"], "TEST_EXECUTION_NO_TESTS")
        classic = ("tests/test_misc.py::test_repair PASSED\n"
                   "tests/test_misc.py::test_existing PASSED\n")
        result = self.score_execution(classic)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["success"])
        self.assertEqual(result["tests_run"], 2)
        self.assertFalse(grade_report(classic.replace("test_repair PASSED", "test_repair FAILED"),
                         ["tests/test_misc.py::test_repair"], ["tests/test_misc.py::test_existing"],
                         repo="astropy/astropy", exit_code=1)["success"])

    def test_legacy_override_ini_never_consumes_selected_test_paths(self):
        import argparse
        command = evaluation_plan(self.row())["test_argv"][2].split("; ", 1)[1]
        argv = shlex.split(command)[3:]
        # Pytest 3.3.1 Config._get_override_ini_value consumes lists of lists:
        # every item after -o is another key=value until the next option.
        parser = argparse.ArgumentParser()
        parser.add_argument("-rA", action="store_true")
        parser.add_argument("-v", action="store_true")
        parser.add_argument("-p")
        parser.add_argument("-o", action="append", nargs="+")
        parser.add_argument("tests", nargs="*")
        parsed = parser.parse_args(argv)
        self.assertEqual(parsed.tests, ["tests/test_misc.py"])
        self.assertEqual(parsed.o, [["console_output_style=classic"]])


if __name__ == "__main__":
    unittest.main()
