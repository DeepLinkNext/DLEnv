"""Compare migrated Python rules with the retained Rust production entrypoint.

The Rust binary is an explicit test input. No legacy scorer runs in the new
Server/Worker path. The checked-in corpus is reused, not duplicated here.
"""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[2] / "packages/datasets/gsm8k")
load_package(Path(__file__).resolve().parents[2] / "packages/datasets/olymmath")
load_package(Path(__file__).resolve().parents[2] / "packages/datasets/pubmedqa")
load_package(Path(__file__).resolve().parents[2] / "packages/datasets/scitab")

import json
import os
from pathlib import Path
import subprocess
import unittest

from gsm8k.scorer import score_gsm8k
from olymmath.scorer import score_olymmath
from pubmedqa.scorer import score_pubmedqa
from scitab.scorer import score_scitab

ROOT = Path(__file__).resolve().parents[2]
SCORERS = {
    "gsm8k": score_gsm8k,
    "olymmath-easy": score_olymmath,
    "olymmath-hard": score_olymmath,
    "pubmedqa": score_pubmedqa,
    "scitab": score_scitab,
}


@unittest.skipUnless(os.environ.get("UENV_LEGACY_SCORER"), "Requires explicit retained Rust scorer binary")
class ScorerParityTests(unittest.TestCase):
    def rust_scores(self, rows):
        output = subprocess.run([os.environ["UENV_LEGACY_SCORER"]],
            input="".join(json.dumps(row)+"\n" for row in rows),
            text=True, capture_output=True, check=True, timeout=15)
        result = [json.loads(line) for line in output.stdout.splitlines()]
        self.assertEqual([r["case_id"] for r in result], [r["case_id"] for r in rows])
        return result

    def test_existing_alignment_corpus_only_has_the_documented_policy_correction(self):
        rows = [json.loads(line) for line in (ROOT/"tests/fixtures/scoring/qa_rubric_corpus.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 58, "Review changed baseline corpus and exception policy together")
        differences = {}
        for row in self.rust_scores(rows):
            with self.subTest(case_id=row["case_id"]):
                score = SCORERS[row["dataset"]](row["action"], {"answer": row["target"]})
                if score.reward != row["uenv_reward"]:
                    differences[row["case_id"]] = (row["action"], row["target"], row["uenv_reward"], score.reward)
        # Rust's fallback strips the incomplete \boxed command and awards 16.
        # The migrated rule keeps the existing design's conservative rejection.
        self.assertEqual(differences, {"olymmath-011": ("\\boxed{16", "16", 1.0, 0.0)})

    def test_unknown_semantic_commands_cannot_be_erased_to_manufacture_a_match(self):
        rows = [
            {"case_id": "sqrt-is-not-integer", "dataset": "olymmath-hard",
             "action": "\\boxed{\\sqrt{33}}", "target": "33"},
            {"case_id": "sin-is-not-angle", "dataset": "olymmath-hard",
             "action": "\\boxed{\\sin{30}}", "target": "30"},
        ]
        for row in self.rust_scores(rows):
            with self.subTest(case_id=row["case_id"]):
                self.assertEqual(row["uenv_reward"], 1.0)
                self.assertEqual(score_olymmath(row["action"], {"answer": row["target"]}).reward, 0.0)


if __name__ == "__main__":
    unittest.main()
