"""Dataset-owned GSM8K tools."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest

from jsonschema import Draft202012Validator, ValidationError

from uenv.sdk import Observation, text_part
from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]


class Gsm8kToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = load_package(ROOT / "packages/datasets/gsm8k")["tools"]

    def execute(self, name, left, right, scale=1):
        return asyncio.run(self.tools[name].execute(
            {"left": left, "right": right}, SimpleNamespace(config={"scale": scale})))

    def test_four_operations_and_exact_division(self):
        for name, left, right, expected in [
            ("add", 12, 8, "20"), ("subtract", 2, 5, "-3"),
            ("multiply", 6, 7, "42"), ("divide", 30, 5, "6"),
            ("divide", 30, 4, "15/2"), ("divide", 1, -3, "-1/3"),
            ("divide", 0, 5, "0"),
        ]:
            with self.subTest(name=name, left=left, right=right):
                self.assertEqual(self.execute(name, left, right), Observation([text_part(expected)]))

    def test_zero_divisor_is_recoverable(self):
        result = self.execute("divide", 1, 0)
        self.assertIn("Cannot divide by zero", result.content[0]["text"])
        self.assertFalse(result.terminated or result.episode_truncated)
        self.assertEqual(self.execute("divide", 6, 3), Observation([text_part("2")]))

    def test_argument_schema_rejects_nonintegers_and_unknown_fields(self):
        for name in self.tools:
            for args in ({"left": "2", "right": 3}, {"left": True, "right": 3},
                         {"left": 2.5, "right": 3}, {"left": 2},
                         {"left": 2, "right": 3, "answer": 5}):
                with self.subTest(name=name, args=args), self.assertRaises(ValidationError):
                    Draft202012Validator(self.tools[name].input_schema).validate(args)


if __name__ == "__main__":
    unittest.main()
