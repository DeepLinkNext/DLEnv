"""Formatting normalization must preserve mathematical structure."""

import unittest
from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/olymmath")
from olymmath.scorer import score_olymmath


class OlymmathScoringTests(unittest.TestCase):
    def test_distinct_expressions_do_not_collapse(self):
        pairs = [
            (r"\frac{ab}{c}", r"\frac{a}{bc}"),
            (r"\frac{1}{2}3", "1/23"),
            ("A", "a"),
            ("1,2", "12"),
            (r"\sqrt{33}", "33"),
        ]
        for answer, reference in pairs:
            with self.subTest(answer=answer):
                self.assertEqual(
                    score_olymmath(
                        r"\boxed{" + answer + "}", {"answer": reference}
                    ).reward,
                    0,
                )

    def test_numeric_and_presentation_equivalence_is_retained(self):
        pairs = [
            (r"\frac{1}{2}", "0.5"),
            (r"\frac{1}{\frac{2}{3}}", "1.5"),
            (r"\dfrac{ab}{c}", r"\frac{ab}{c}"),
            ("1,234", "1234"),
            (r"\left( a+b \right)", "(a+b)"),
        ]
        for answer, reference in pairs:
            with self.subTest(answer=answer):
                self.assertEqual(
                    score_olymmath(
                        r"\boxed{" + answer + "}", {"answer": reference}
                    ).reward,
                    1,
                )
