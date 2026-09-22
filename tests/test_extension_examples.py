"""Behavior checks for the documented acquisition and framework integration entries."""
import importlib.util
import io
import hashlib
import json
import os
import sys
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(relative):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ExtensionExamplesTests(unittest.TestCase):
    def test_documented_package_commands_publish_built_identity(self):
        from tests.dataset_fixtures import publication_hub
        binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not binary.is_file():
            self.skipTest("Requires actual Hub binary")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "components").mkdir()
            cli = [sys.executable, "-m", "uenv.bridge.commands", "package"]
            with publication_hub(root, binary) as hub:
                for name in ["tutorial_agent", "tutorial_tools"]:
                    subprocess.run(cli + ["validate", str(ROOT / "examples" / name)], check=True, capture_output=True)
                    bundle = root / name
                    component = json.loads(subprocess.check_output(cli + ["build", str(ROOT / "examples" / name), "--output", str(bundle)], text=True))
                    identity = root / "components" / (name + ".json")
                    identity.write_text(json.dumps(component))
                    published = json.loads(subprocess.check_output(cli + ["publish", str(bundle), "--component", str(identity), "--hub", hub.origin.geturl()], text=True))
                    self.assertEqual(published, component)
                    self.assertEqual(hub.package(component)[1], component)

    def test_download_reuses_verified_files_and_rejects_changed_companions(self):
        module = load("examples/datasets/download.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            module.__file__ = str(root / "download.py")
            spec_dir = root / "scitab"
            spec_dir.mkdir()
            data = b'[{"id":"original"}]'
            entry = {"path": "data.json", "size_bytes": len(data),
                     "sha256": hashlib.sha256(data).hexdigest(), "source_url": "https://example.org/data"}
            companion = {**entry, "path": "scoring.py"}
            (spec_dir / "source.json").write_text(json.dumps({"files": [entry], "companions": [companion]}))
            output = root / "raw"
            with patch.object(module.urllib.request, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(data)) as network:
                module.download(output, "scitab")
                self.assertEqual(network.call_count, 2)
            with patch.object(module.urllib.request, "urlopen") as network:
                module.download(output, "scitab")
                network.assert_not_called()
                (output / "scoring.py").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    module.download(output, "scitab")
                self.assertEqual((output / "scoring.py").read_bytes(), b"changed")

    def test_swe_images_only_publish_complete_verified_mapping(self):
        module = load("examples/datasets/prepare_swe_images.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tasks = [{"sample_id": "test/django__django-1", "base_commit": "a" * 40, "repo": "django/django"}]
            (root / "report.json").write_text(json.dumps({"name": "swe_verified", "accepted_count": 1}))
            (root / "runtime-required.json").write_text(json.dumps(tasks))
            image = "swebench/sweb.eval.x86_64.django_1776_django-1@sha256:" + "1" * 64
            with patch.object(module.subprocess, "check_output", return_value=json.dumps([image])), patch.object(module.subprocess, "run") as run:
                module.prepare(root, root / "map.json", "docker")
                self.assertEqual(json.loads((root / "map.json").read_text()), {tasks[0]["sample_id"]: {"image": image}})
                self.assertIn(tasks[0]["base_commit"] + "^{commit}", run.call_args.args[0])
                module.prefetch(root / "map.json", "podman")
                self.assertEqual(run.call_args.args[0][-1], image)
            with patch.object(module.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "pull")):
                with self.assertRaises(subprocess.CalledProcessError):
                    module.prepare(root, root / "failed.json", "docker")
                self.assertFalse((root / "failed.json").exists())

    def test_framework_conversion_preserves_private_material_and_per_turn_alignment(self):
        module = load("examples/framework/adapter.py")
        sample = module.TaskSample({"sample_id": "one"}, {"answer": "private"})
        request = module.to_uenv_request(sample)
        self.assertNotIn("answer", request["task"])
        request["private_data"]["answer"] = "changed"
        self.assertEqual(sample.private_data["answer"], "private")
        generations = [{"generation_id": "g1", "input_token_ids": [1], "output_token_ids": [2, 3],
                        "output_logprobs": [-0.1, -0.2], "loss_mask": [1, 0],
                        "policy_version": "policy-4", "parameter_version": 4}]
        result = {"episode_id": "e", "task_id": "t", "score": {"reward": 0.5, "status": "ok"}}
        output = module.to_framework_output(result, generations)
        self.assertEqual(output.reward, 0.5)
        self.assertEqual(output.generations[0].loss_mask, [1, 0])
        self.assertEqual(output.generations[0].parameter_version, 4)
        output.generations[0].output_ids.append(9)
        self.assertEqual(generations[0]["output_token_ids"], [2, 3])


class FrameworkLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_documented_local_http_and_remote_tls_boundary(self):
        from uenv.bridge.model_gateway import ModelGateway
        gateway = ModelGateway(lambda request: None)
        with self.assertRaisesRegex(ValueError, "require TLS"):
            await gateway.start(host="0.0.0.0", port=0)
        self.assertIsNone(gateway.runner)
        try:
            endpoint = await gateway.start(host="127.0.0.1", port=0)
            self.assertTrue(endpoint.startswith("http://127.0.0.1:"))
        finally:
            await gateway.close()

    async def test_example_closes_real_gateway_after_consumer_failure(self):
        module = load("examples/framework/adapter.py")
        from uenv.bridge.model_gateway import ModelGateway
        gateway = ModelGateway(lambda request: None)

        async def failing(*args, **kwargs):
            raise ValueError("training rejected")
            yield  # async iterator contract

        with patch.object(module, "ModelGateway", return_value=gateway), patch.object(module, "iter_training_batch", failing):
            with self.assertRaisesRegex(ValueError, "training rejected"):
                await module.run_batch(None, {"model": {}}, [], generate=lambda request: None,
                                       current_parameter_version=lambda: 0, tokenizer={}, port=0)
        self.assertIsNone(gateway.runner)
        self.assertIsNone(gateway.endpoint)
