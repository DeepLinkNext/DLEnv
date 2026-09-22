"""Published resource versions and readiness have one cross-language contract."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from jsonschema import ValidationError

from uenv.sdk.package_loader import load_package, validate_declaration
from uenv.sdk.runtime_resources import validate_runtime, preparation_key, preparation_hint
from uenv.sdk import SchemaRegistry

ROOT = Path(__file__).resolve().parents[1]
PINNED = {"image": "example/task@sha256:" + "a" * 64}


class RuntimeResources(unittest.TestCase):
    def test_readiness_key_matches_rust_contract_vector(self):
        self.assertEqual(preparation_key("backends/docker", PINNED), "sha256:d6c4b66a48cee8975466e23697e29ca4e7aad530428b9f19e95009af6a5519f5")

    def test_publication_rejects_mutable_and_malformed_images(self):
        declaration = deepcopy(load_package(ROOT / "packages/datasets/gsm8k")["declaration"])
        for image in ("example/task:latest", "example/task:1.0", "-x@sha256:" + "a" * 64,
                      "example/task@sha256:abc", "example/task@sha256:" + "A" * 64):
            with self.subTest(image=image), self.assertRaisesRegex(ValueError, "fixed"):
                declaration["runtime"] = {"image": image}
                validate_declaration(declaration)
        declaration["runtime"] = PINNED
        validate_declaration(declaration)

    def test_same_fixed_rule_applies_to_manifest_task_and_run(self):
        registry = SchemaRegistry.bundled()
        for schema in (ROOT / "tests/fixtures/contracts/packages").glob("*/schemas/*.json"):
            registry.register(json.loads(schema.read_text()))
        folder = ROOT / "tests/fixtures/contracts/episodes/swe_verified"
        for name, path in (("TaskSpec", "task.json"), ("RunSpec", "run_spec.json")):
            value = json.loads((folder / path).read_text())
            value["runtime"] = PINNED
            registry.validate(name, value)
            value["runtime"] = {"image": "example/task:latest"}
            with self.assertRaises(ValidationError):
                registry.validate(name, value)

    def test_hints_are_offline_optional_and_do_not_change_execution_config(self):
        run = {"dataset_package": {"id": "datasets/a", "version": "1"},
               "backend": {"implementation": {"id": "backends/docker"}, "config": {"data": {}}}}
        task = {"runtime": PINNED}
        before = deepcopy((run, task))
        with patch("subprocess.run", side_effect=AssertionError("No engine at submission")):
            self.assertEqual(preparation_hint(run, task), preparation_key("backends/docker", PINNED))
            self.assertIsNone(preparation_hint(run, {}))
        self.assertEqual((run, task), before)
        run["backend"]["implementation"]["id"] = "backends/podman"
        self.assertNotEqual(preparation_hint(run, task), preparation_key("backends/docker", PINNED))

    def test_package_default_and_process_profile_readiness(self):
        run = {"dataset_package": {"id": "datasets/a", "version": "1"},
               "backend": {"implementation": {"id": "backends/docker"}, "config": {"data": {}}}}
        identity = {**run["dataset_package"], "digest": "sha256:" + "b" * 64}
        index = {"components": [{"component": identity, "roles": ["environment"]}]}
        self.assertEqual(preparation_hint(run, {}, index), preparation_key("backends/docker", {"dataset_package": identity}))
        run["backend"] = {"implementation": {"id": "backends/process"}, "config": {"data": {"runtime_profile": "native"}}}
        self.assertEqual(preparation_hint(run, {"runtime": PINNED}, index),
                         preparation_key("backends/process", {"runtime_profile": "native"}))


class ImageExportTests(unittest.TestCase):
    def test_engine_content_ids_are_normalized_before_publication(self):
        from subprocess import CompletedProcess
        from uenv.sdk.runtime_resources import export_image
        for value in ["sha256:" + "b" * 64, "b" * 64]:
            with self.subTest(value=value), patch("subprocess.run", return_value=CompletedProcess([], 0, value + "\n", "")) as run:
                self.assertEqual(export_image("podman", PINNED["image"], Path("image.tar")), "sha256:" + "b" * 64)
                self.assertEqual(run.call_args.args[0][1:3], ["image", "save"])
