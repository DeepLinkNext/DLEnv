"""Numeric normalization preserves operators and digit boundaries."""
import unittest
from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/gsm8k")
from gsm8k.scorer import score_gsm8k


class Gsm8kScoringTests(unittest.TestCase):
    def test_close_but_unequal_numbers_are_incorrect(self):
        for answer, target in [
            ("1000000001", "1000000000"),
            ("9007199254740993", "9007199254740992"),
            ("1e-10", "0"),
            ("1e-1000", "0"),
            ("1.000000000000000001", "1"),
            ("0.3333333333333333", "1/3"),
        ]:
            with self.subTest(answer=answer, target=target):
                self.assertEqual(score_gsm8k(answer, {"answer": target}).reward, 0)

    def test_extreme_exponents_and_zero_denominators_are_rejected(self):
        for answer in ("1e999999999", "1e-999999999", "1/0", r"\frac{1}{0}"):
            with self.subTest(answer=answer):
                self.assertEqual(score_gsm8k(answer, {"answer": "0"}).reward, 0)

    def test_invalid_expressions_cannot_be_turned_into_correct_numbers(self):
        for answer, target in [
            ("1+2", "12"), ("1*2", "12"), ("2^3", "23"),
            ("1 2", "12"), ("1,2", "12"), ("1$2", "12"),
            (r"\frac{1}{2}3", "1/23"), ("", "12"),
        ]:
            with self.subTest(answer=answer):
                self.assertEqual(score_gsm8k(answer, {"answer": target}).reward, 0)

    def test_supported_numeric_formats_remain_equivalent(self):
        for answer, target in [
            ("reasoning\n#### $1,200", "1200"), ("072", "72"),
            ("+8.0", "8"), ("-7", "-7"), ("1 / 2", "0.5"),
            (r"\frac{1}{2}", "0.5"), (r"\frac{1}{\frac{2}{3}}", "1.5"),
            ("$ 0.5 $", "0.5"),
            ("1/10", "0.1"), ("2/6", "1/3"),
            ("9.007199254740993e15", "9007199254740993"),
            ("1e-1000", "10e-1001"),
        ]:
            with self.subTest(answer=answer):
                self.assertEqual(score_gsm8k(answer, {"answer": target}).reward, 1)
