"""Shared scoring deadline and the full-dataset example budget."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml
from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/dscodebench")
from dscodebench.dataset_adapter import DscodebenchAdapter
from dscodebench.scorer import DscodebenchScorer


class DscodebenchBudgetTests(unittest.TestCase):
    def row(self, **extra):
        artifact = {"uri": "uenv-hub-file://sha256:" + "a" * 64,
                    "digest": "sha256:" + "a" * 64, "size_bytes": 1,
                    "media_type": "text/x-python"}
        return dict(problem_id="any_problem", library="numpy", code_problem="solve x",
                    test_script=artifact, ground_truth_code=artifact, **extra)

    def test_default_covers_full_evaluation_and_keeps_explicit_override(self):
        adapter = DscodebenchAdapter()
        sample = adapter.normalize(self.row())
        self.assertEqual(sample.private_data.evaluation_plan["timeout_ms"], 1800000)
        self.assertEqual((sample.private_data.num_tests, sample.private_data.test_seed), (200, 42))
        explicit = {"setup_argv": [], "test_argv": [], "cwd": "/workspace", "timeout_ms": 120000}
        original = dict(explicit)
        bounded = adapter.normalize(self.row(evaluation_plan=explicit))
        self.assertEqual(bounded.private_data.evaluation_plan, original)
        self.assertEqual(explicit, original)

    def test_full_evaluation_reserves_scoring_and_model_time(self):
        config = yaml.safe_load((ROOT / "examples/datasets/dscodebench/evaluation.yaml").read_text(encoding="utf-8"))
        timeout = DscodebenchAdapter().normalize(self.row()).private_data.evaluation_plan["timeout_ms"]
        limits = config["limits"]
        self.assertGreaterEqual(limits["finalize_reserve_ms"], timeout + 60000)
        self.assertGreater(limits["total_timeout_ms"], limits["finalize_reserve_ms"])
        self.assertNotIn("sample_ids", config["dataset"])

    def test_all_stages_share_deadline_and_expired_output_is_not_success(self):
        for expire in (False, True):
            with self.subTest(expire=expire):
                clock = [100.0]
                owner = Mock()
                scorer = DscodebenchScorer(workspace=owner, workspace_factory=Mock(),
                    read_artifact=lambda ref: b"def solve(x): return x", read_trajectory=Mock())
                private = SimpleNamespace(reference_solution={"uri":"reference"}, tests={"uri":"tests"},
                    num_tests=200, test_seed=42, scoring_assets=[], evaluation_plan={"timeout_ms":120000,"test_argv":[]})
                request = SimpleNamespace(private_data=private, final_answer=[{"kind":"text","text":"def solve(x): return x"}])
                budgets = []
                def evaluate(**kwargs):
                    for duration in (20, 30, 40):
                        budgets.append(scorer._remaining())
                        clock[0] += duration
                    if expire:
                        clock[0] += 31  # output transfer exceeds the same deadline
                    return {"passed":True,"tests_run":200,"tests_passed":200,"error_category":None}
                with patch("dscodebench.scorer.time.monotonic", side_effect=lambda:clock[0]), \
                        patch("dscodebench.scorer.evaluate_problem", side_effect=evaluate):
                    if expire:
                        with self.assertRaisesRegex(TimeoutError, "SCORER_TIMEOUT"):
                            scorer.score(request)
                        owner.write_file.assert_not_called()
                    else:
                        self.assertTrue(scorer.score(request).success)
                self.assertEqual(budgets, [120000,100000,70000])

    def test_expired_stage_does_not_open_a_workspace(self):
        scorer = DscodebenchScorer(workspace=Mock(), workspace_factory=Mock(),
                                   read_artifact=Mock(), read_trajectory=Mock())
        scorer._deadline = 10
        with patch("dscodebench.scorer.time.monotonic", return_value=11), \
                patch.object(scorer, "create_workspace") as create:
            with self.assertRaisesRegex(TimeoutError, "SCORER_TIMEOUT"):
                scorer._run_program(argv=[], files={})
            create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
