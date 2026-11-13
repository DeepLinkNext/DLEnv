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
        schema_ids = set()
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
                schema_ids.add(json.loads(content)["$id"])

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
                matches = [dataset for dataset in versions
                           if value.startswith(f"uenv://packages/{dataset}/")]
                self.assertEqual(len(matches), 1, value)
                dataset = matches[0]
                version, schema_path = value.removeprefix(
                    f"uenv://packages/{dataset}/"
                ).split("/", 1)
                self.assertEqual(version, versions[dataset])
                self.assertTrue(schema_path, value)
                self.assertIn(value, schema_ids)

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


class ScoringNetworkContract(unittest.TestCase):
    def test_declaration_is_typed_and_owned_only_by_dataset(self):
        from copy import deepcopy
        baseline = load_package(ROOT / "packages/datasets/gsm8k")["declaration"]
        for value in (True, False):
            declaration = deepcopy(baseline)
            declaration["scoring_internet_access"] = value
            validate_declaration(declaration)
        for value in (1, "true", None, []):
            declaration = deepcopy(baseline)
            declaration["scoring_internet_access"] = value
            with self.assertRaisesRegex(ValueError, "scoring_internet_access must be a boolean"):
                validate_declaration(declaration)
        declarations = [
            deepcopy(load_package(ROOT / "packages/agents/plain_agent")["declaration"]),
            {"id": "tools/example", "version": "1.0.0", "entrypoints": {"tools": "example.tools"}},
        ]
        for declaration in declarations:
            validate_declaration(declaration)
            declaration["scoring_internet_access"] = True
            with self.assertRaisesRegex(ValueError, "belong to the dataset environment"):
                validate_declaration(declaration)
            declaration.pop("scoring_internet_access")
            declaration["resource_prior"] = {
                "cpu_cores": 1, "memory_bytes": 1024,
                "disk_bytes": 2048, "process_limit": 4,
            }
            with self.assertRaisesRegex(ValueError, "resource prior belong to the dataset environment"):
                validate_declaration(declaration)

    def test_manifest_catalog_keeps_network_policies_independent(self):
        from copy import deepcopy
        from uenv.sdk.package_release import manifest_catalog
        manifest = json.loads((ROOT / "tests/fixtures/contracts/packages/gsm8k/manifest.json").read_bytes())
        original = deepcopy(manifest)
        encoded = json.dumps(manifest, sort_keys=True)
        registry = SchemaRegistry.bundled()
        registry.validate("PackageManifest", manifest)
        self.assertEqual(json.dumps(manifest, sort_keys=True), encoded)
        self.assertNotIn("scoring_internet_access", manifest)
        component = {"id": manifest["id"], "version": manifest["version"], "digest": "sha256:" + "0" * 64}
        for task in (True, False):
            for scoring in (True, False):
                candidate = deepcopy(manifest)
                candidate.update(internet_access=task, scoring_internet_access=scoring)
                registry.validate("PackageManifest", candidate)
                metadata = manifest_catalog(candidate, component, [])["components"][0]
                self.assertEqual(metadata["requires_internet_access"], task)
                self.assertEqual(metadata["requires_scoring_internet_access"], scoring)
        metadata = manifest_catalog(manifest, component, [])["components"][0]
        self.assertNotIn("requires_scoring_internet_access", metadata)
        self.assertFalse(metadata.get("requires_scoring_internet_access", False))
        candidate = deepcopy(manifest)
        candidate["resource_prior"] = {
            "cpu_cores": 1, "memory_bytes": 1024,
            "disk_bytes": 2048, "process_limit": 4,
        }
        registry.validate("PackageManifest", candidate)
        prior_metadata = manifest_catalog(candidate, component, [])["components"][0]
        self.assertEqual(prior_metadata["resource_prior"], candidate["resource_prior"])
        agent = json.loads((ROOT / "tests/fixtures/contracts/packages/plain_agent/manifest.json").read_bytes())
        agent["resource_prior"] = candidate["resource_prior"]
        with self.assertRaises(Exception):
            registry.validate("PackageManifest", agent)
        self.assertEqual(manifest, original)
        for value in ("true", 1, None):
            candidate = deepcopy(manifest)
            candidate["scoring_internet_access"] = value
            with self.assertRaises(Exception):
                registry.validate("PackageManifest", candidate)

    def test_manifest_builder_preserves_absent_policy_for_old_packages(self):
        from copy import deepcopy
        from tempfile import TemporaryDirectory
        from uenv.sdk.package_loader import build_manifest
        package = load_package(ROOT / "packages/datasets/gsm8k")
        with TemporaryDirectory() as directory:
            baseline = build_manifest(package, Path(directory))
            self.assertNotIn("scoring_internet_access", baseline)
            for value in (True, False):
                candidate = dict(package, declaration=deepcopy(package["declaration"]))
                candidate["declaration"]["scoring_internet_access"] = value
                manifest = build_manifest(candidate, Path(directory))
                self.assertEqual(manifest.pop("scoring_internet_access"), value)
                self.assertEqual(manifest, baseline)
            candidate = dict(package, declaration=deepcopy(package["declaration"]))
            candidate["declaration"]["resource_prior"] = {
                "cpu_cores": 1, "memory_bytes": 1024,
                "disk_bytes": 2048, "process_limit": 4,
            }
            manifest = build_manifest(candidate, Path(directory))
            self.assertEqual(manifest["resource_prior"], candidate["declaration"]["resource_prior"])
