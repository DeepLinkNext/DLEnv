"""Dataset additions need no second system registration or preparation path."""

import ast
import unittest
from pathlib import Path

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_package, validate_declaration

ROOT = Path(__file__).resolve().parents[1]


class DatasetPackageOwnership(unittest.TestCase):
    def test_all_packages_are_self_contained_and_use_the_author_template(self):
        packages = ROOT / "packages/datasets"
        names = {p.name for p in packages.iterdir() if (p / "dataset.yaml").is_file()}
        self.assertEqual(len(names), 9)
        for name in sorted(names):
            with self.subTest(dataset=name):
                package = load_package(packages / name)
                source = packages / name / "src" / name
                for required in ("dataset_adapter.py", "environment.py", "scorer.py"):
                    self.assertTrue((source / required).is_file())
                self.assertNotIn("prepare_rows", package["adapter"].__dict__)
                for path in source.glob("*.py"):
                    for node in ast.walk(ast.parse(path.read_text())):
                        if isinstance(node, ast.ImportFrom) and not node.level:
                            module = node.module.split(".")[0]
                            self.assertNotEqual(module, "uenv_dataset_rules")
                            self.assertNotIn(module, names - {name})
                if name.startswith("swe_") or name == "dscodebench":
                    self.assertEqual(
                        package["declaration"]["entrypoints"]["evaluation"],
                        name + ".evaluation:evaluate",
                    )
                    self.assertEqual(
                        package["evaluation"].__module__, name + ".evaluation"
                    )
                else:
                    self.assertNotIn("evaluation", package)

    def test_evaluation_requires_scorer_and_cannot_be_selected_in_sample_data(self):
        declaration = load_package(ROOT / "packages/datasets/swe_verified")[
            "declaration"
        ].copy()
        declaration["entrypoints"] = dict(declaration["entrypoints"])
        del declaration["entrypoints"]["scorer"]
        with self.assertRaisesRegex(ValueError, "requires a scorer"):
            validate_declaration(declaration)
        plan = {
            "setup_argv": [],
            "test_argv": ["tests"],
            "cwd": "/workspace",
            "timeout_ms": 1000,
        }
        schema = SchemaRegistry.bundled()
        schema.validate("uenv://schemas/vnext/EvaluationPlan", plan)
        with self.assertRaises(Exception):
            schema.validate(
                "uenv://schemas/vnext/EvaluationPlan",
                {**plan, "harness": {"id": "other"}},
            )

    def test_each_swe_package_uses_its_own_test_report_rules(self):
        from importlib import import_module

        for name in ("swe_verified", "swe_lite", "swe_smith", "swe_pro"):
            load_package(ROOT / "packages/datasets" / name)
            evaluator = import_module(name + ".evaluation")
            with self.subTest(dataset=name):
                test_id = "tests/test_api.py::test_create"
                parser = "multi_runner" if name == "swe_pro" else "pytest"
                self.assertTrue(
                    evaluator.grade_report(
                        test_id + " PASSED", [test_id], [], parser=parser
                    )["success"]
                )
                self.assertFalse(
                    evaluator.grade_report(
                        test_id + "_extra PASSED", [test_id], [], parser=parser
                    )["success"]
                )
