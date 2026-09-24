"""Official SWE-Pro publication keeps script material and exact test identities."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_pro")
from swe_pro.dataset_adapter import evaluation_plan
from swe_pro.scorer import grade_official_report, relocate_official_paths


class SweProPublicationTests(unittest.TestCase):
    def test_restore_tests_does_not_reset_candidate_commit(self):
        plan = evaluation_plan(
            {
                "test_script": "echo test",
                "test_parser": "pass",
                "workspace_path": "/workspace/repo",
                "selected_test_files_to_run": '["test/a.js", "test/b.js"]',
                "before_repo_set_cmd": "git reset --hard base\ngit checkout gold -- test/a.js",
            }
        )
        self.assertEqual(
            plan["pre_test_argv"], [["bash", "-lc", "git checkout gold -- test/a.js"]]
        )
        self.assertEqual(
            plan["test_argv"], ["bash", "/workspace/.uenv-pro-run.sh", "test/a.js,test/b.js"]
        )

    def test_conflicting_command_sources_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "CONFLICTING"):
            evaluation_plan(
                {"test_script": "x", "test_parser": "y", "test_cmd": "other"}
            )

    def test_exact_names_missing_tests_and_conflicting_duplicates(self):
        report = {"tests": [{"name": "file | test", "status": "PASSED"}]}
        self.assertTrue(grade_official_report(report, ["file | test"], [])["success"])
        self.assertFalse(grade_official_report(report, ["test"], [])["success"])
        self.assertFalse(grade_official_report(report, ["missing"], [])["success"])
        report["tests"].append({"name": "file | test", "status": "FAILED"})
        self.assertFalse(grade_official_report(report, ["file | test"], [])["success"])

    def test_official_absolute_paths_use_candidate_workspace(self):
        with tempfile.TemporaryDirectory(prefix="uenv-pro-") as cwd:
            script = relocate_official_paths("cd /app\nprintf '%s' \"$PWD\"", cwd)
            result = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, check=True
            )
            self.assertEqual(result.stdout, cwd)
        self.assertEqual(
            relocate_official_paths("/application /app/file", "/workspace/repo"),
            "/application /workspace/repo/file",
        )
        with self.assertRaises(ValueError):
            relocate_official_paths("cd /app", "/workspace/unsafe space")


if __name__ == "__main__":
    unittest.main()
