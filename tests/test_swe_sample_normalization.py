"""SWE source normalization remains in dataset packages, never in Worker."""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_verified")


from copy import deepcopy
from pathlib import Path
import unittest
import importlib
import os
import subprocess
import tempfile
import sys
from uenv.sdk.package_loader import load_package
from swe_verified.dataset_adapter import normalize_test_ids, sample_runtime

ROOT = Path(__file__).resolve().parents[1]


class SweSampleNormalization(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "requires Bash")
    def test_django_runner_imports_patched_workspace_not_image_copy(self):
        with tempfile.TemporaryDirectory(prefix="swe import ") as tmp:
            root = Path(tmp)
            repo = root / "patched repo"
            installed = root / "image copy"
            for path, value in ((repo, "patched"), (installed, "stale")):
                (path / "django").mkdir(parents=True)
                (path / "django/__init__.py").write_text(f"origin = {value!r}\n")
            (installed / "extra.py").write_text("value = 'preserved'\n")
            (repo / "tests").mkdir()
            (repo / "tests/runtests.py").write_text(
                "import django, extra; print(django.origin, extra.value)\n"
            )
            env = dict(os.environ, PYTHONPATH=str(installed))
            # Reproduce the image's stale editable import before the fix.
            baseline = subprocess.check_output(
                [sys.executable, "tests/runtests.py"], cwd=repo, env=env, text=True
            )
            self.assertEqual(baseline.strip(), "stale preserved")
            for variant in ("verified", "lite", "smith"):
                with self.subTest(variant=variant):
                    load_package(ROOT / "packages/datasets" / ("swe_" + variant))
                    module = importlib.import_module(f"swe_{variant}.dataset_adapter")
                    row = dict(repo="django/django", workspace_path=str(repo),
                               FAIL_TO_PASS=["test_" + str(i) + "x" * 90 for i in range(1870)],
                               PASS_TO_PASS=[])
                    row["test_patch"] = "".join(f"diff --git a/tests/{name}.py b/tests/{name}.py\n" for name in row["FAIL_TO_PASS"])
                    plan = module.evaluation_plan(row)
                    # The image supplies Conda; this fixture supplies its Python.
                    argv = list(plan["test_argv"])
                    argv[1] = "-c"
                    argv[2] = argv[2].split("; ", 1)[1]
                    argv[4] = sys.executable
                    self.assertGreater(sum(len(x) for x in row["FAIL_TO_PASS"]), 131072)
                    result = subprocess.check_output(argv, cwd=repo, env=env, text=True)
                    self.assertEqual(result.strip(), "patched preserved")
                    row["test_cmd"] = "custom test runner"
                    self.assertTrue(module.evaluation_plan(row)["test_argv"][-1].endswith(
                        "; custom test runner"))
                    row.pop("test_cmd")
                    row["repo"] = "astropy/astropy"
                    self.assertNotIn("PYTHONPATH", module.evaluation_plan(row)["test_argv"][-1])

    def test_django_selectors_are_patch_modules_not_grading_labels(self):
        for variant in ("verified", "lite"):
            load_package(ROOT / "packages/datasets" / ("swe_" + variant))
            module = importlib.import_module(f"swe_{variant}.dataset_adapter")
            patch = "diff --git a/tests/auth_tests/tests.py b/tests/auth_tests/tests.py\n" * 2
            patch += "diff --git a/tests/auth_tests/data.json b/tests/auth_tests/data.json\n"
            row = dict(repo="django/django", workspace_path="/workspace/repo", test_patch=patch,
                       FAIL_TO_PASS=["A description containing spaces."], PASS_TO_PASS=[])
            before = deepcopy(row)
            argv = module.evaluation_plan(row)["test_argv"]
            self.assertEqual(argv[-1], "auth_tests")
            self.assertEqual(row, before)
            row["test_patch"] = "diff --git a/tests/validators/urls.txt b/tests/validators/urls.txt\n"
            self.assertEqual(module.evaluation_plan(row)["test_argv"][-1], "validators")
            self.assertNotIn(row["FAIL_TO_PASS"][0], argv)
            row["PASS_TO_PASS"] = ["other_app.tests.Case.test_regression"]
            self.assertEqual(module.evaluation_plan(row)["test_argv"][-2:], ["validators", "other_app"])
            row["PASS_TO_PASS"] = []
            row["test_patch"] = ""
            with self.assertRaisesRegex(ValueError, "TEST_MODULES_REQUIRED"):
                module.evaluation_plan(row)
            row["test_cmd"] = "custom runner"
            self.assertTrue(module.evaluation_plan(row)["test_argv"][-1].endswith("custom runner"))

    def test_django_reports_preserve_descriptions_and_failure_outcomes(self):
        for variant in ("verified", "lite", "smith", "pro"):
            load_package(ROOT / "packages/datasets" / ("swe_" + variant))
            module = importlib.import_module(f"swe_{variant}.scorer")
            output = ("test_a (suite.Case) ... ok\n"
                      "A natural-language description. ... ok\n"
                      "A multiline description. ...\nnoisy diagnostic\nok\n"
                      "Skipped test. ... skipped 'unsupported'\n"
                      "Broken test. ... ERROR\n")
            parsed = module.parse_django_report(output)
            self.assertEqual(parsed, {"suite.Case.test_a": True, "A natural-language description.": True,
                "A multiline description.": True, "Skipped test.": False, "Broken test.": False})
            expected = ["suite.Case.test_a", "A natural-language description.", "A multiline description."]
            self.assertTrue(module.grade_report(output, expected, [], parser="django")["success"])
            self.assertFalse(module.grade_report(output, expected + ["Missing test."], [], parser="django")["success"])
            self.assertFalse(module.grade_report(output + "FAIL: test_a (suite.Case)\n", expected, [], parser="django")["success"])

    def test_test_arrays_support_native_and_source_json_strings(self):
        self.assertEqual(
            normalize_test_ids('["test_a", "test_b"]'), ["test_a", "test_b"]
        )
        self.assertEqual(normalize_test_ids([]), [])
        for value in ({"test": True}, [1], [""], "null"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_test_ids(value)

    def test_required_results_must_be_present_and_pass_even_when_other_tests_pass(self):
        for variant in ("verified", "lite", "smith", "pro"):
            load_package(ROOT / "packages/datasets" / ("swe_" + variant))
            module = importlib.import_module(f"swe_{variant}.scorer")
            for outcome in ("", "SKIPPED", "FAILED", "ERROR"):
                with self.subTest(variant=variant, outcome=outcome):
                    output = "tests.py::unchanged PASSED\n"
                    if outcome:
                        output += "tests.py::regression " + outcome + "\n"
                    result = module.grade_report(output, ["tests.py::regression"],
                                                 ["tests.py::unchanged"])
                    self.assertFalse(result["success"])
            # Unrelated failures are not added to the official target set.
            output = ("tests.py::regression PASSED\n"
                      "tests.py::unchanged PASSED\n"
                      "tests.py::unrelated FAILED\n")
            self.assertTrue(module.grade_report(output, ["tests.py::regression"],
                                                ["tests.py::unchanged"])["success"])

    def test_sample_image_becomes_one_candidate_and_conflicts_fail(self):
        self.assertEqual(
            sample_runtime({"image_name": "repo@sha256:abc"}),
            {"image": "repo@sha256:abc"},
        )
        self.assertIsNone(sample_runtime({}))
        with self.assertRaisesRegex(ValueError, "CONFLICTING"):
            sample_runtime({"runtime": {"image": "first"}, "image_name": "second"})
        with self.assertRaisesRegex(ValueError, "INVALID"):
            sample_runtime({"runtime": {"image": "first", "backend": "docker"}})

    def test_each_adapter_owns_variant_and_normalizes_tests_and_image(self):
        for variant in ("verified", "lite", "pro", "smith"):
            package = load_package(ROOT / "packages/datasets" / ("swe_" + variant))
            adapter = package["adapter"]()
            row = dict(
                instance_id="repo-1",
                problem_statement="repair",
                repo="owner/repo",
                base_commit="a" * 40,
                workspace_path="/workspace/repo",
                runtime_assets=[],
                test_patch={},
                FAIL_TO_PASS='["test_a"]',
                PASS_TO_PASS=[],
                evaluation_plan={},
                image_name="repo@sha256:" + "a" * 64,
            )
            result = adapter.normalize(row)
            self.assertEqual(result.private_data.fail_to_pass, ["test_a"])
            self.assertEqual(result.runtime, {"image": row["image_name"]})
            self.assertNotIn("benchmark_variant", result.input.__dict__)
            other = deepcopy(row)
            other["benchmark_variant"] = "incorrect"
            with self.assertRaisesRegex(ValueError, "another benchmark"):
                adapter.normalize(other)


if __name__ == "__main__":
    unittest.main()
