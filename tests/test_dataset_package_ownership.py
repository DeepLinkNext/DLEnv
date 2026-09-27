"""Dataset additions need no second system registration or preparation path."""

import ast
import hashlib
import json
import unittest
from pathlib import Path

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_package, validate_declaration

ROOT = Path(__file__).resolve().parents[1]


class DatasetPackageOwnership(unittest.TestCase):
    def test_swe_pytest_colors_do_not_change_grades(self):
        from importlib import import_module

        for name in ("swe_verified", "swe_lite", "swe_smith", "swe_pro"):
            load_package(ROOT / "packages/datasets" / name)
            evaluator = import_module(name + ".scorer")
            with self.subTest(dataset=name):
                output = (
                    "tests/test_api.py::test_create \x1b[32mPASSED\x1b[0m [50%]\n"
                    "\x1b[32mPASSED\x1b[0m tests/test_api.py::\x1b[1mtest_create\x1b[0m\n"
                    "\x1b[31mFAILED\x1b[0m tests/test_api.py::\x1b[1mtest_reject\x1b[0m\n"
                )
                report = evaluator.grade_report(
                    output, ["tests/test_api.py::test_create"],
                    ["tests/test_api.py::test_reject", "tests/test_api.py::test_missing"],
                )
                self.assertEqual(report["per_test"], {
                    "tests/test_api.py::test_create": True,
                    "tests/test_api.py::test_reject": False,
                    "tests/test_api.py::test_missing": False,
                })
                self.assertFalse(report["success"])
                self.assertEqual(report["tests_passed"], 1)

    def test_removed_environment_config_declaration_and_manifest_are_rejected(self):
        from copy import deepcopy
        declaration = deepcopy(load_package(ROOT / "packages/datasets/gsm8k")["declaration"])
        declaration["models"]["environment_config"] = "uenv://schemas/vnext/EmptyConfig"
        with self.assertRaises(ValueError):
            validate_declaration(declaration)
        manifest = json.loads((ROOT / "tests/fixtures/contracts/packages/gsm8k/manifest.json").read_text())
        registry = SchemaRegistry.bundled()
        registry.validate("PackageManifest", manifest)
        manifest["config_schemas"]["environment"] = "uenv://schemas/vnext/EmptyConfig"
        with self.assertRaises(Exception):
            registry.validate("PackageManifest", manifest)

    def test_removed_scorer_configuration_is_rejected(self):
        from copy import deepcopy
        declaration = deepcopy(load_package(ROOT / "packages/datasets/gsm8k")["declaration"])
        declaration["models"]["scorer_config"] = "uenv://schemas/vnext/EmptyConfig"
        with self.assertRaises(ValueError):
            validate_declaration(declaration)
        manifest = json.loads((ROOT / "tests/fixtures/contracts/packages/gsm8k/manifest.json").read_text())
        manifest["config_schemas"]["scorer"] = "uenv://schemas/vnext/EmptyConfig"
        with self.assertRaises(Exception):
            SchemaRegistry.bundled().validate("PackageManifest", manifest)

    def test_contract_fixtures_match_package_versions_and_content(self):
        """An author-package release must not leave runnable fixtures stale."""
        fixtures = ROOT / "tests/fixtures/contracts"
        versions = {
            load_package(p.parent)["declaration"]["id"]:
            load_package(p.parent)["declaration"]["version"]
            for p in (ROOT / "packages/datasets").glob("*/package.yaml")
        }

        def digest(value):
            content = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            return "sha256:" + hashlib.sha256(content).hexdigest()

        manifests = {}
        for path in (fixtures / "packages").glob("*/manifest.json"):
            manifest = json.loads(path.read_text())
            if manifest["id"] not in versions:
                continue
            self.assertEqual(manifest["version"], versions[manifest["id"]], str(path))
            manifests[manifest["id"]] = digest(manifest)
            for reference in manifest["schemas"]:
                content = (path.parent / reference["uri"]).read_bytes()
                self.assertEqual(reference["size_bytes"], len(content), str(path))
                self.assertEqual(reference["digest"], "sha256:" + hashlib.sha256(content).hexdigest(), str(path))

        def check(value):
            if isinstance(value, list):
                for item in value:
                    check(item)
            elif isinstance(value, dict):
                if value.get("id") in versions and "version" in value:
                    self.assertEqual(value["version"], versions[value["id"]])
                    if "digest" in value:
                        self.assertEqual(value["digest"], manifests[value["id"]])
                if "input_digest" in value and "input" in value:
                    self.assertEqual(value["input_digest"], digest(value["input"]))
                if "plan_digest" in value:
                    self.assertEqual(value["plan_digest"], digest({k: v for k, v in value.items() if k != "plan_digest"}))
                for item in value.values():
                    check(item)
            elif isinstance(value, str) and value.startswith("uenv://packages/datasets/"):
                dataset, version, _ = value.removeprefix("uenv://packages/").rsplit("/", 2)
                self.assertEqual(version, versions[dataset])

        for path in fixtures.rglob("*.json"):
            with self.subTest(fixture=path.relative_to(fixtures)):
                check(json.loads(path.read_text()))

    def test_all_packages_are_self_contained_and_use_the_author_template(self):
        packages = ROOT / "packages/datasets"
        names = {p.name for p in packages.iterdir() if (p / "package.yaml").is_file()}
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
                self.assertNotIn("evaluation", package["declaration"]["entrypoints"])

    def test_retired_evaluation_entrypoint_is_rejected(self):
        declaration = load_package(ROOT / "packages/datasets/swe_verified")["declaration"].copy()
        declaration["entrypoints"] = dict(declaration["entrypoints"], evaluation="swe_verified.scorer:evaluate")
        with self.assertRaises(ValueError):
            validate_declaration(declaration)

    def test_each_swe_package_uses_its_own_test_report_rules(self):
        from importlib import import_module

        for name in ("swe_verified", "swe_lite", "swe_smith", "swe_pro"):
            load_package(ROOT / "packages/datasets" / name)
            evaluator = import_module(name + ".scorer")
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
