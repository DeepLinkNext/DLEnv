"""Compare migrated Python rules with retained Rust source, including fixes."""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[2] / "packages/datasets/swe_pro")


import json
import os
from pathlib import Path
import subprocess
import unittest
from swe_pro.evaluation import grade_report

ROOT = Path(__file__).resolve().parents[2]


class SweScoringParity(unittest.TestCase):
    def test_existing_rust_test_scenarios_keep_the_same_decisions(self):
        cases = [
            (
                "pytest",
                "a.py::test_f PASSED [50%]\na.py::test_p PASSED [100%]\n",
                ["a.py::test_f"],
                ["a.py::test_p"],
            ),
            (
                "pytest",
                "a.py::test_p PASSED [100%]\n",
                ["a.py::test_f"],
                ["a.py::test_p"],
            ),
            (
                "pytest",
                "FAILED a.py::test_x_extra\nPASSED a.py::test_x\n",
                ["a.py::test_x"],
                [],
            ),
            ("pytest", "SKIPPED a.py::test_x\n", ["a.py::test_x"], []),
            (
                "django",
                "test_a (auth_tests.test_x.MyTest) ... ok\ntest_b (auth_tests.test_x.MyTest) ... FAIL\n",
                ["auth_tests.test_x.MyTest.test_a"],
                [],
            ),
            (
                "django",
                "test_a (auth_tests.test_x.MyTest) ... ERROR\n",
                ["auth_tests.test_x.MyTest.test_a"],
                [],
            ),
            (
                "multi_runner",
                "--- PASS: TestResolveBug (0.01s)\n--- FAIL: TestOther (0.00s)\n",
                ["TestResolveBug"],
                [],
            ),
            (
                "multi_runner",
                "a.py::test_x PASSED [100%]\nok 1 - widget renders\n",
                ["a.py::test_x"],
                ["widget renders"],
            ),
            (
                "multi_runner",
                "✓ test/database.js | Suite::returns keys\n",
                ["test/database.js | Suite::returns keys"],
                [],
            ),
            (
                "multi_runner",
                "1) test/foo.js | Suite should fail\n 1 failing\n",
                ["test/foo.js | Suite should fail"],
                [],
            ),
        ]
        executable = os.environ.get("UENV_SWE_LEGACY_SCORER")
        if not executable:
            self.skipTest(
                "Build uenv-worker --example score_swe_corpus and set UENV_SWE_LEGACY_SCORER"
            )
        inputs = [
            {"parser": p, "output": o, "fail_to_pass": f, "pass_to_pass": s}
            for p, o, f, s in cases
        ]
        run = subprocess.run(
            [executable],
            input="".join(json.dumps(c) + "\n" for c in inputs),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        retained = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual(len(retained), len(inputs))
        for case, old in zip(inputs, retained):
            with self.subTest(case=case):
                current = grade_report(**case)
                self.assertEqual(current["success"], old["success"])
                self.assertEqual(current["per_test"], dict(old["per_test"]))

    def test_summary_counts_cannot_prove_the_required_tests_ran(self):
        self.assertFalse(
            grade_report(
                "300 passing (8s)\n", ["required-test"], [], parser="multi_runner"
            )["success"]
        )

    def test_conflicting_fuzzy_matches_cannot_depend_on_map_order(self):
        text = "✓ a.js | first::same title\n1) b.js | second::same title\n"
        self.assertFalse(
            grade_report(text, ["missing.js::same title"], [], parser="multi_runner")[
                "success"
            ]
        )

    def test_empty_expected_test_set_cannot_succeed(self):
        with self.assertRaisesRegex(ValueError, "EXPECTED_TESTS_REQUIRED"):
            grade_report("", [], [])
