"""SWE-Pro V2 executes pinned private originals and keeps official name semantics."""
from pathlib import Path
import unittest
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_pro")
from swe_pro.dataset_adapter import prepare_row
from swe_pro.scorer import grade_official_report
from swe_pro.v2_materials import SOURCE_COMMIT, DATASET_REVISION, MANIFEST_SHA256

class SweProPublicationTests(unittest.TestCase):
    def test_v1_command_rows_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "V2_PINNED_SOURCE_REQUIRED"):
            prepare_row({"test_script": "echo test", "test_parser": "pass", "test_cmd": "old"}, None)
    def test_pins_and_original_manifest_are_fixed(self):
        self.assertEqual(SOURCE_COMMIT, "66f92766bba642462d4bbe5479e83f91f9211862")
        self.assertEqual(DATASET_REVISION, "2d52cb3df914a3fcf80c7f66738b3a88ae37fc50")
        self.assertEqual(MANIFEST_SHA256, "9d84f8507c89241d42d8b3ef911600a1ec75dbbb32687ce9b45b93318502c0bd")
    def test_exact_names_missing_tests_and_official_passed_union(self):
        report = {"tests": [{"name": "file | test", "status": "PASSED"}]}
        self.assertTrue(grade_official_report(report, ["file | test"], [])["success"])
        self.assertFalse(grade_official_report(report, ["test"], [])["success"])
        self.assertFalse(grade_official_report(report, ["missing"], [])["success"])
        report["tests"].append({"name": "file | test", "status": "FAILED"})
        self.assertTrue(grade_official_report(report, ["file | test"], [])["success"])
    def test_no_path_text_rewrite_or_v1_runner_fallback_in_scoring(self):
        from swe_pro import scorer
        import inspect
        source = inspect.getsource(scorer._run_swe)
        self.assertIn("configure_bindings", source)
        self.assertIn('["bash", "/tests/test.sh"]', source)
        self.assertNotIn("relocate_official_paths", source)
        self.assertNotIn("before_repo_set_cmd", source)
