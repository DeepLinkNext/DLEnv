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
    def test_prebuilt_package_commands_publish_built_identity(self):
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

    def test_tutorial_tools_publish_source_and_execute_downloaded_wheel(self):
        from tests.dataset_fixtures import publication_hub
        binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not binary.is_file():
            self.skipTest("Requires actual Hub binary")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with publication_hub(root, binary) as hub:
                published = json.loads(subprocess.check_output(
                    [sys.executable, "-m", "uenv.bridge.commands", "package", "publish",
                     str(ROOT / "examples/tutorial_tools"), "--hub", hub.origin.geturl()], text=True))
                self.assertEqual(published["id"], "tools/tutorial")
                installed, identity = hub.install_package(published, root / "cache")
                script = (
                    "import asyncio,json,sys; from uenv.sdk.package_release import load_release; "
                    "p=load_release(sys.argv[1],json.loads(sys.argv[2])); "
                    "assert set(p['tools'])=={'add','greet','read_text'}; "
                    "r=asyncio.run(p['tools']['add'].execute({'left':2,'right':3},None)); "
                    "print(json.dumps(r.content))"
                )
                result = subprocess.check_output(
                    [sys.executable, "-c", script, str(installed), json.dumps(identity)], text=True)
                self.assertEqual(json.loads(result), [{"kind": "text", "text": "5"}])

    def test_download_reuses_verified_files_and_rejects_changed_companions(self):
        from uenv.sdk import source_files as module
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            spec_dir = root / "scitab"
            spec_dir.mkdir()
            data = b'[{"id":"original"}]'
            entry = {"path": "data.json", "size_bytes": len(data),
                     "sha256": hashlib.sha256(data).hexdigest(), "source_url": "https://example.org/data"}
            companion = {**entry, "path": "scoring.py"}
            (spec_dir / "source.json").write_text(json.dumps({"files": [entry], "companions": [companion]}))
            output = root / "raw"
            with patch.object(module.urllib.request, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(data)) as network:
                module.download(output, spec_dir)
                self.assertEqual(network.call_count, 2)
            with patch.object(module.urllib.request, "urlopen") as network:
                module.download(output, spec_dir)
                network.assert_not_called()
                (output / "scoring.py").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    module.download(output, spec_dir)
                self.assertEqual((output / "scoring.py").read_bytes(), b"changed")

    def test_swe_images_only_publish_complete_verified_mapping(self):
        module = load("python/uenv_sdk/src/uenv/sdk/source_preparation.py")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tasks = [{"sample_id": "django__django-1", "base_commit": "a" * 40, "repo": "django/django"}]
            (root / "report.json").write_text(json.dumps({"name": "swe_verified", "accepted_count": 1}))
            (root / "runtime-required.json").write_text(json.dumps(tasks))
            image = "swebench/sweb.eval.x86_64.django_1776_django-1@sha256:" + "1" * 64
            with patch.object(module.subprocess, "check_output", return_value=json.dumps([image])), patch.object(module.subprocess, "run") as run:
                module.prepare_images("swe_verified", tasks, root / "map.json", "docker", image_for_task=lambda task: "swebench/sweb.eval.x86_64." + task["sample_id"].lower().replace("__", "_1776_") + ":latest", repository_path=lambda task: "/testbed")
                self.assertEqual(json.loads((root / "map.json").read_text()), {tasks[0]["sample_id"]: {"image": image}})
                self.assertIn(tasks[0]["base_commit"] + "^{commit}", run.call_args.args[0])
            with patch.object(module.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "pull")):
                with self.assertRaises(subprocess.CalledProcessError):
                    module.prepare_images("swe_verified", tasks, root / "failed.json", "docker", image_for_task=lambda task: "swebench/sweb.eval.x86_64." + task["sample_id"].lower().replace("__", "_1776_") + ":latest", repository_path=lambda task: "/testbed")
                self.assertFalse((root / "failed.json").exists())

    def test_swe_partial_retry_keeps_pinned_images_and_rechecks_commit(self):
        module = load("python/uenv_sdk/src/uenv/sdk/source_preparation.py")
        tasks = [{"sample_id": f"example__repo-{n}", "base_commit": "a" * 40,
                  "repo": "example/repo"} for n in (1, 2)]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "images.json"
            progress = output.with_name(output.name + ".partial")
            def inspect(command, **kwargs):
                return json.dumps([command[-1].removesuffix(":latest") + "@sha256:" + "1" * 64])
            with patch.object(module, "pull", side_effect=[None, RuntimeError("interrupted")]), \
                 patch.object(module.subprocess, "check_output", side_effect=inspect), \
                 patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    module.prepare_images("swe_verified", tasks, output, "docker", image_for_task=lambda task: "swebench/sweb.eval.x86_64." + task["sample_id"].lower().replace("__", "_1776_") + ":latest", repository_path=lambda task: "/testbed")
            self.assertFalse(output.exists())
            saved = json.loads(progress.read_bytes())["images"]
            first = saved[tasks[0]["sample_id"]]["image"]
            self.assertEqual(len(saved), 1)
            with patch.object(module, "pull") as pull, \
                 patch.object(module.subprocess, "check_output", side_effect=inspect) as resolve, \
                 patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
                module.prepare_images("swe_verified", tasks, output, "docker", image_for_task=lambda task: "swebench/sweb.eval.x86_64." + task["sample_id"].lower().replace("__", "_1776_") + ":latest", repository_path=lambda task: "/testbed")
                self.assertEqual(resolve.call_count, 1)
                self.assertEqual(pull.call_args_list[0].args, ("docker", first))
                verified = [call.args[0] for call in run.call_args_list if call.args[0][1] == "run"]
                self.assertEqual(len(verified), 2)
                self.assertIn(first, verified[0])
                self.assertIn(tasks[0]["base_commit"] + "^{commit}", verified[0])
            self.assertEqual(json.loads(output.read_bytes())[tasks[0]["sample_id"]], saved[tasks[0]["sample_id"]])
            self.assertFalse(progress.exists())

    def test_swe_partial_mapping_rejects_changed_source_before_engine_calls(self):
        module = load("python/uenv_sdk/src/uenv/sdk/source_preparation.py")
        tasks = [{"sample_id": "example__repo-1", "base_commit": "a" * 40, "repo": "example/repo"}]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "images.json"
            progress = output.with_name(output.name + ".partial")
            for invalid in ({"source": "changed", "images": {}}, [], {"images": {}}):
                progress.write_text(json.dumps(invalid))
                with patch.object(module, "pull") as pull, patch.object(module.subprocess, "run") as run:
                    with self.assertRaisesRegex(ValueError, "Partial image mapping"):
                        module.prepare_images("swe_verified", tasks, output, "docker", image_for_task=lambda task: "swebench/sweb.eval.x86_64." + task["sample_id"].lower().replace("__", "_1776_") + ":latest", repository_path=lambda task: "/testbed")
                    pull.assert_not_called()
                    run.assert_not_called()
                self.assertFalse(output.exists())

    def test_swe_failed_checkpoint_preserves_previous_verified_mapping(self):
        module = load("python/uenv_sdk/src/uenv/sdk/source_preparation.py")
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "images.json.partial"
            module.save_mapping(output, {"images": {"first": "verified"}})
            before = output.read_bytes()
            with patch.object(Path, "replace", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    module.save_mapping(output, {"images": {"second": "verified"}})
            self.assertEqual(output.read_bytes(), before)
            self.assertFalse(list(output.parent.glob(".uenv-images-*")))

    def test_swe_source_retry_reuses_mapping_and_commits_only_complete_files(self):
        module = load("packages/datasets/swe_verified/src/swe_verified/prepare_source.py")
        from uenv.sdk import source_preparation as mechanics
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "raw"
            raw.mkdir()

            spec_root = root / "swe_verified"
            spec_root.mkdir()
            module.source_resources = lambda: spec_root
            files = []
            for split in ("test", "dev"):
                source = raw / (split + ".jsonl")
                source.write_text(json.dumps({"instance_id": "example__repo-" + split,
                    "repo": "example/repo", "base_commit": "a" * 40}) + "\n")
                files.append({"path": source.name, "partition": split, "records": 1,
                    "size_bytes": source.stat().st_size, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()})
            (spec_root / "source.json").write_text(json.dumps({"files": files, "splits": {
                split: {"split": split, "subset": "", "count": 1} for split in ("test", "dev")}}))
            declaration = raw / "dataset.yaml"
            declaration.write_text("original declaration\n")
            original_open = Path.open
            def fail_later_file(path, *args, **kwargs):
                if path.name == "dev.prepared.jsonl":
                    raise OSError("simulated disk full")
                return original_open(path, *args, **kwargs)
            def inspect(command, **kwargs):
                return json.dumps([command[-1].removesuffix(":latest") + "@sha256:" + "1" * 64])
            with patch.object(mechanics, "pull") as pull, \
                 patch.object(mechanics.subprocess, "check_output", side_effect=inspect), \
                 patch.object(mechanics.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
                with patch.object(Path, "open", fail_later_file), self.assertRaisesRegex(OSError, "disk full"):
                    module.prepare_raw(raw, "docker")
                mapping = (raw / "uenv-images.json").read_bytes()
                self.assertFalse(list(raw.glob("*.prepared.jsonl")))
                self.assertEqual(declaration.read_text(), "original declaration\n")
                self.assertFalse(list(raw.glob(".uenv-*")))
                module.prepare_raw(raw, "docker")
                self.assertEqual(pull.call_count, 2)
                expected = {p.name: p.read_bytes() for p in raw.iterdir() if p.is_file()}
                module.prepare_raw(raw, "docker")
                self.assertEqual(expected, {p.name: p.read_bytes() for p in raw.iterdir() if p.is_file()})
                self.assertEqual((raw / "uenv-images.json").read_bytes(), mapping)
                self.assertEqual(pull.call_count, 2)
                self.assertEqual([x["split"] for x in json.loads(declaration.read_bytes())["splits"]], ["test", "dev"])
                damaged = json.loads(mapping)
                damaged["example__repo-test"]["image"] = "unrelated/repo@sha256:" + "1" * 64
                (raw / "uenv-images.json").write_text(json.dumps(damaged))
                with self.assertRaisesRegex(ValueError, "another image repository"):
                    module.prepare_raw(raw, "docker")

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
        result = {"episode_id": "e", "sample_id": "t", "dataset": {"id": "example", "revision": "v1", "split": "test", "subset": ""}, "score": {"reward": 0.5, "status": "ok"}}
        output = module.to_framework_output(result, generations)
        self.assertEqual(output.reward, 0.5)
        self.assertEqual(output.generations[0].loss_mask, [1, 0])
        self.assertEqual(output.generations[0].parameter_version_min, 4)
        output.generations[0].output_ids.append(9)
        self.assertEqual(generations[0]["output_token_ids"], [2, 3])


class FrameworkLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_exported_training_input_loads_hub_metadata_before_submission(self):
        from copy import deepcopy
        import yaml
        from uenv.bridge import UEnvClient
        from uenv.bridge.training_data import prepare_training
        from uenv.sdk.package_release import build_release
        from tests.dataset_fixtures import publication_hub

        binary = Path(os.environ.get('UENV_SERVICE_BIN_DIR', ROOT/'target/debug'))/'uenv-hub'
        if not binary.is_file():
            self.skipTest('Requires actual isolated Hub binary')
        module = load('examples/framework/adapter.py')
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            with publication_hub(root, binary) as hub:
                component=build_release(ROOT/'packages/agents/plain_agent',root/'plain')
                hub.publish_package(root/'plain',component)
                raw=root/'raw.jsonl';raw.write_text('{"id":"one","question":"2+3?","answer":"#### 5"}\n')
                dataset={'id':'framework-test','revision':'v1','split':'train','subset':''}
                hub.publish_dataset(ROOT/'packages/datasets/gsm8k',dataset,raw)
                connection=root/'client.yaml'
                connection.write_text(yaml.safe_dump({'server':'http://127.0.0.1:1','hub':hub.origin.geturl()}))
                run=yaml.safe_load((ROOT/'examples/datasets/gsm8k/train.yaml').read_text())
                run['dataset']=dataset
                run['agent']['implementation']={'id':component['id'],'version':component['version']}
                run_file=root/'train.yaml';run_file.write_text(yaml.safe_dump(run))
                exported=root/'input'
                prepare_training(run_file,exported,config=connection)
                rows=[json.loads(line) for line in (exported/'samples.jsonl').read_text().splitlines()]
                # Only the Server boundary is replaced. Export, Hub schema lookup,
                # immutable sample validation and model gateway use real code.
                with patch.object(UEnvClient,'submit_prepared',return_value={}) as submit, \
                     patch.object(UEnvClient,'training_results',return_value=iter(())):
                    result=await module.sample_batch(rows,lambda request:None,{},
                        run_file=exported/'train.yaml',client_config=connection,port=0)
                    self.assertEqual(result,[])
                    prepared=submit.call_args.args[0]
                    self.assertEqual(prepared['episodes'][0]['task'],rows[0]['task'])
                    submit.reset_mock()
                    invalid=deepcopy(rows);invalid[0]['private_data']['data']['answer']='changed'
                    with self.assertRaisesRegex(ValueError,'DATASET_SAMPLE_MISMATCH'):
                        await module.sample_batch(invalid,lambda request:None,{},
                            run_file=exported/'train.yaml',client_config=connection,port=0)
                    submit.assert_not_called()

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
                                       tokenizer={}, port=0)
        self.assertIsNone(gateway.runner)
        self.assertIsNone(gateway.endpoint)
