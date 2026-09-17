"""Regression tests for candidate/reference cardinality in DSCodeBench."""

from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/dscodebench")


import unittest
import json
import subprocess
import sys
import tempfile
from unittest.mock import patch

from dscodebench import test_runner as dscodebench


class DscodebenchScoringTests(unittest.TestCase):
    def test_missing_candidate_outputs_are_failures_not_dropped_tests(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2, 3], [1]), [1, 0, 0])
        with patch.object(dscodebench, "evaluate_isolated", return_value=[1, 0, 0]):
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

    def evaluate(self, candidate, generator, reference="def solve(x): return x"):
        self.requests = []

        def run_program(*, argv, files, output_files):
            # Local protocol regression only. Linux sandbox isolation is tested
            # separately by the real Backend, never by this subprocess helper.
            self.requests.append(json.loads(files["request.json"]))
            with tempfile.TemporaryDirectory() as directory:
                for name, content in files.items():
                    Path(directory, name).write_text(content)
                args = [
                    sys.executable,
                    *(str(Path(directory, Path(arg).name)) for arg in argv[1:]),
                ]
                process = subprocess.run(
                    args, capture_output=True, text=True, timeout=60, cwd=directory
                )
                return {
                    "exit_code": process.returncode,
                    "stdout": process.stdout,
                    "stderr": process.stderr,
                    "output_files": {
                        name: Path(directory, name).read_bytes()
                        for name in output_files if Path(directory, name).is_file()
                    },
                }

        return dscodebench.evaluate_problem(
            ground_truth_code=reference,
            candidate_code=candidate,
            test_script=generator,
            num_tests=3,
            run_program=run_program,
        )

    def test_candidate_cannot_forge_the_grade_on_stdout(self):
        malicious = """import os
def solve(x):
    os.write(1, b'{"passed":true,"tests_run":3,"tests_passed":3}')
    os._exit(0)
"""
        score = self.evaluate(
            malicious, "def test_case_input_generator(n): return list(range(n))"
        )
        self.assertFalse(score["passed"])
        self.assertEqual(score["tests_passed"], 0)
        self.assertEqual(score["tests_run"], 3)
        self.assertNotIn("test_script", self.requests[1])
        self.assertNotIn("outputs", self.requests[1])

    def test_unseeded_generator_is_executed_once(self):
        score = self.evaluate(
            "def solve(x): return x",
            "import uuid\ndef test_case_input_generator(n): return [str(uuid.uuid4()) for _ in range(n)]",
        )
        self.assertTrue(score["passed"], score)
        self.assertEqual(
            [r["mode"] for r in self.requests], ["reference", "candidate", "compare"]
        )

    def test_reference_input_mutation_is_not_passed_to_candidate(self):
        code = "def solve(x):\n    x.append(7)\n    return x"
        score = self.evaluate(
            code,
            "def test_case_input_generator(n): return [[i] for i in range(n)]",
            code,
        )
        self.assertTrue(score["passed"], score)

    def test_invalid_serialized_candidate_is_a_wrong_answer(self):
        code = """import os
def solve(x):
    os.write(1, b'{"outputs":{"type":"pickle","value":"executable"}}')
    os._exit(0)
"""
        score = self.evaluate(
            code, "def test_case_input_generator(n): return list(range(n))"
        )
        self.assertEqual(score["error_category"], "wrong_answer")

    def test_safe_transport_preserves_python_values(self):
        from dscodebench.value_codec import encode, decode

        values = {(1, 2): [b"bytes", {3, 4}, complex(1, 2), (None, True)]}
        self.assertEqual(decode(json.loads(json.dumps(encode(values)))), values)
        with self.assertRaises(ValueError):
            decode({"type": "pickle", "value": "anything"})

    def test_large_reference_candidate_and_comparison_use_files(self):
        # Three 3-MiB strings exceed both stdout's 1 MiB and RPC's 8 MiB.
        # Keep all test inputs identical between reference and candidate.
        score = self.evaluate(
            "def solve(x): return x",
            "def test_case_input_generator(n): return ['x' * (3 * 1024 * 1024) for _ in range(n)]",
        )
        self.assertTrue(score["passed"], score)
        self.assertEqual(score["tests_run"], 3)
        self.assertNotIn("outputs", self.requests[1])


if __name__ == "__main__":
    unittest.main()
