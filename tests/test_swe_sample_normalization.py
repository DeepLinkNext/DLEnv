"""SWE source normalization remains in dataset packages, never in Worker."""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_verified")


from copy import deepcopy
from pathlib import Path
import unittest
from uenv.sdk.package_loader import load_package
from swe_verified.dataset_adapter import normalize_test_ids, sample_runtime

ROOT = Path(__file__).resolve().parents[1]


class SweSampleNormalization(unittest.TestCase):
    def test_test_arrays_support_native_and_source_json_strings(self):
        self.assertEqual(
            normalize_test_ids('["test_a", "test_b"]'), ["test_a", "test_b"]
        )
        self.assertEqual(normalize_test_ids([]), [])
        for value in ({"test": True}, [1], [""], "null"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_test_ids(value)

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
