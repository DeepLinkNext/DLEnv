"""Regression tests for candidate/reference cardinality in DSCodeBench."""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[1] / "packages/datasets/dscodebench")


import unittest
from unittest.mock import patch

from dscodebench import test_runner as dscodebench


class DscodebenchScoringTests(unittest.TestCase):
    def test_missing_candidate_outputs_are_failures_not_dropped_tests(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2, 3], [1]), [1, 0, 0])
        with patch.object(
            dscodebench, "get_exec_output", return_value=([], [1, 2, 3], [1])
        ):
            score = dscodebench.evaluate_problem(
                ground_truth_code="def solve(x): return x",
                candidate_code="def solve(x): return x",
                test_script="def test_case_input_generator(n): return range(n)",
            )
        self.assertFalse(score["passed"])
        self.assertEqual(score["tests_run"], 3)
        self.assertEqual(score["tests_passed"], 1)

    def test_extra_candidate_outputs_do_not_pass_by_matching_a_prefix(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 2, 3]), [1, 1, 0])

    def test_equal_length_and_empty_reference_semantics(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 2]), [1, 1])
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 9]), [1, 0])
        self.assertEqual(dscodebench.evaluate_outputs([], [1]), [])
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], []), [0, 0])


if __name__ == "__main__":
    unittest.main()
