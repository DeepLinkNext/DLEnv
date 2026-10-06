from jsonschema.exceptions import ValidationError
"""Publication boundary tests: real bundles and wheels, an in-memory Hub."""
from argparse import Namespace
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from uenv.sdk.data_publication import build_dataset_release, dataset_catalog, publish_dataset, publish_dataset_release
from uenv.sdk.package_loader import load_yaml
from uenv.sdk.package_release import verify_release

ROOT = Path(__file__).resolve().parents[1]


class RecordingHub:
    def __init__(self):
        self.events = []
        self.blobs = {}
        self.manifest = None

    def declare_data_publication(self, component, partitions):
        self.events.append("declare")
        self.declaration = {"dataset_package": component, "partitions": partitions}
        return self.declaration

    def publish_package(self, directory, component):
        self.events.append("package")
        verify_release(directory, component)
        self.package_files = {p.relative_to(directory).as_posix(): p.read_bytes()
                              for p in directory.rglob("*") if p.is_file()}

    def upload(self, path, *, media_type):
        self.events.append("upload")
        data = path.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        return {"digest": digest, "size_bytes": len(data), "media_type": media_type}

    def import_image(self, image):
        self.events.append("image")
        return {"image": image, "registry_image": "registry.example/uenv/task@" + image.rsplit("@", 1)[1], "platform": "linux/amd64"}

    def publish_data_manifest(self, manifest):
        self.events.append("manifest")
        self.manifest = deepcopy(manifest)
        return deepcopy(manifest)

    def dataset_release(self, dataset):
        if dataset != self.manifest["dataset"]:
            raise ValueError("Unexpected dataset identity")
        return {"manifest": deepcopy(self.manifest), "execution_index": json.loads(
            self.blobs[self.manifest["execution_index"]["digest"]])}


class DatasetPublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.bundle = Path(cls.temporary.name) / "bundle"
        cls.package = ROOT / "packages/datasets/gsm8k"
        fixture = ROOT / "tests/fixtures/manual_examples/datasets/gsm8k"
        cls.dataset = load_yaml(fixture / "dataset-ref.json")
        cls.source = fixture / "source.jsonl"
        cls.snapshot = build_dataset_release(cls.package, cls.dataset, cls.source, cls.bundle)

    def test_prepared_directory_retry_never_rebuilds_code_or_normalizes_again(self):
        from uenv.sdk.data_publication import publish_prepared_directory
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/"prepared"; root.mkdir()
            shutil.copytree(self.bundle,root/"0")
            component=self.snapshot["manifest"]["dataset_package"]
            hub=RecordingHub()
            with patch("uenv.sdk.data_publication.build_dataset_release",side_effect=AssertionError("must reuse frozen input")):
                first=publish_prepared_directory(hub,root,component)
                second=publish_prepared_directory(hub,root,component)
            self.assertEqual(first,second)
            self.assertNotIn("package",hub.events)
            self.assertEqual(hub.events.count("manifest"),2)
            self.assertEqual(hub.events[0], "declare")
            self.assertEqual(hub.events.count("declare"), 2)
            self.assertEqual(hub.declaration["partitions"], [self.dataset])
            self.assertEqual(first[0]["data"]["dataset"],self.dataset)
            different={**component,"digest":"sha256:"+"f"*64}
            before=len(hub.events)
            with self.assertRaisesRegex(ValueError,"MISMATCH"):
                publish_prepared_directory(hub,root,different)
            self.assertEqual(len(hub.events),before)

    def test_registry_publication_and_installed_protocol_do_not_download_image_bytes(self):
        from uenv.sdk.component_registry import prepare_components, builtin_backends
        from uenv.sdk.data_preparation import validate_dataset_releases
        import subprocess, sys
        image = "example/task@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "rows.jsonl"
            rows = [json.loads(line) for line in (self.bundle / "samples.jsonl").read_text().splitlines()]
            for row in rows: row["task"]["runtime"] = {"image": image}
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            bundle = root / "bundle"
            snapshot = build_dataset_release(self.package, self.dataset, source, bundle, normalized=True)
            hub = RecordingHub(); result = publish_dataset_release(hub, bundle)
            self.assertEqual(hub.events.count("image"), 1)
            manifest = result["data"]
            self.assertEqual(manifest["artifacts"], snapshot["manifest"]["artifacts"])
            snapshot["manifest"] = manifest
            (bundle / "dataset-release.json").write_text(json.dumps(snapshot))
            selection = {"datasets": [{**self.dataset, "source": str(bundle)}]}
            backend = builtin_backends(["docker"])
            (root / "rootfs").mkdir()
            ready = prepare_components(selection, root / "rootfs", backend)
            target = manifest["images"][0]["registry_image"]
            self.assertEqual(ready["images"], [{"backend_id":"backends/docker", "image":image,"registry_image":target}])
            request = dict(operation="installed",components=selection,rootfs=str(root / "rootfs"),backend=backend)
            actual = json.loads(subprocess.check_output([sys.executable,"-m","uenv.sdk.component_registry"],input=json.dumps(request),text=True))
            self.assertEqual(actual,ready)
            with patch("uenv.sdk.hub.HubClient",side_effect=AssertionError("No network during installed metadata resolution")):
                self.assertEqual(prepare_components(selection,root / "rootfs",backend),ready)
            self.assertFalse((root / "rootfs/resources").exists())
            for damage in ("duplicate","digest","unused","old_archive"):
                bad=deepcopy(snapshot); item=bad["manifest"]["images"][0]
                if damage=="duplicate": bad["manifest"]["images"].append(deepcopy(item))
                elif damage=="digest": item["registry_image"]=target.replace("a"*64,"b"*64)
                elif damage=="unused": item["image"]=image.replace("example/task","example/other")
                else: item["archive"]={}
                with self.subTest(damage=damage),self.assertRaises((ValueError,ValidationError)):validate_dataset_releases([bad])

    def test_existing_bundle_publishes_exact_code_data_and_identity(self):
        hub = RecordingHub()
        result = publish_dataset_release(hub, self.bundle)
        self.assertEqual(hub.dataset_release(self.dataset), self.snapshot)
        self.assertEqual(result, {"package": self.snapshot["manifest"]["dataset_package"],
                                  "data": self.snapshot["manifest"]})
        self.assertEqual(hub.package_files, {p.relative_to(self.bundle / "release").as_posix(): p.read_bytes()
                         for p in (self.bundle / "release").rglob("*") if p.is_file()})
        for digest, data in hub.blobs.items():
            self.assertEqual(data, (self.bundle / "blobs" / digest.removeprefix("sha256:")).read_bytes())
        self.assertEqual((hub.events[0], hub.events[-1]), ("package", "manifest"))

    def test_real_hub_shares_code_between_splits_and_rejects_all(self):
        import os
        from tests.dataset_fixtures import publication_hub
        binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not binary.is_file():
            self.skipTest("Requires actual Hub binary")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            train = {**self.dataset, "split": "train"}
            second = build_dataset_release(self.package, train, self.source, root / "splits/train/bundle",
                implementation_release=self.bundle / "release")
            shutil.copytree(self.bundle, root / "splits/test/bundle")
            spec = importlib.util.spec_from_file_location("full_dataset_publication", ROOT / "examples/datasets/full_dataset.py")
            example = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(example)
            example.write(root / "report.json", {"publications": {
                "train": {"purpose": "training", "count": len(second["execution_index"]["samples"]), "dataset": train},
                "test": {"purpose": "evaluation", "count": len(self.snapshot["execution_index"]["samples"]), "dataset": self.dataset},
            }})
            with publication_hub(root, binary) as hub:
                with patch("uenv.bridge.client_settings.load_client_settings", return_value=Namespace(hub=hub.origin.geturl())), patch("sys.stdout", new_callable=io.StringIO):
                    example.publish(Namespace(prepared=root))
                publish_dataset_release(hub, self.bundle)
                self.assertEqual(hub.dataset_release(train), second)
                self.assertEqual(hub.dataset_release(self.dataset), self.snapshot)
                self.assertEqual(second["manifest"]["dataset_package"], self.snapshot["manifest"]["dataset_package"])
                for dataset in [self.dataset, train]:
                    rows = hub.samples(dataset)
                    self.assertTrue(rows)
                    self.assertTrue(all(row["task"]["dataset"] == dataset for row in rows))
                invalid = deepcopy(self.snapshot["manifest"])
                invalid["dataset"]["split"] = "all"
                # Bypass client validation here to exercise the actual Hub boundary.
                import http.client
                connection = http.client.HTTPConnection(hub.origin.hostname, hub.origin.port, timeout=10)
                try:
                    for route, payload in [("/data/publish", invalid), ("/data/resolve", invalid["dataset"])]:
                        connection.request("POST", "/api/v1" + route, json.dumps(payload), {"Content-Type":"application/json"})
                        response = connection.getresponse()
                        response.read()
                        self.assertIn(response.status, [400, 422])
                finally:
                    connection.close()

    def test_invalid_bundle_is_rejected_before_any_hub_write(self):
        for damage in ("samples", "index", "schema", "wheel", "snapshot"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temp:
                bundle = Path(temp) / "bundle"
                shutil.copytree(self.bundle, bundle)
                manifest = self.snapshot["manifest"]
                if damage == "snapshot":
                    snapshot = deepcopy(self.snapshot)
                    snapshot["execution_index"]["samples"].reverse()
                    (bundle / "dataset-release.json").write_text(json.dumps(snapshot))
                else:
                    if damage == "wheel":
                        target = next((bundle / "release").rglob("*.whl"))
                    else:
                        ref = {"samples": manifest["files"][0], "index": manifest["execution_index"],
                               "schema": manifest["schemas"][0]}[damage]
                        target = bundle / "blobs" / ref["digest"].removeprefix("sha256:")
                    target.write_bytes(target.read_bytes() + b"corruption")
                hub = RecordingHub()
                with self.assertRaises(ValueError):
                    publish_dataset_release(hub, bundle)
                self.assertEqual(hub.events, [])

    def test_upload_mismatch_does_not_commit_data_manifest(self):
        hub = RecordingHub()
        with patch.object(hub, "upload", return_value={"digest": "sha256:" + "0" * 64,
                          "size_bytes": 0, "media_type": "application/x-ndjson"}):
            with self.assertRaisesRegex(ValueError, "DATASET_UPLOAD_MISMATCH"):
                publish_dataset_release(hub, self.bundle)
        self.assertIsNone(hub.manifest)

    def test_raw_source_publication_remains_compatible(self):
        hub = RecordingHub()
        result = publish_dataset(hub, self.package, self.dataset, self.source)
        self.assertEqual(hub.dataset_release(self.dataset), self.snapshot)
        self.assertEqual(result["data"], self.snapshot["manifest"])

    def test_shards_preserve_all_rows_order_and_execution_index(self):
        lines = (self.bundle / "samples.jsonl").read_bytes().splitlines(keepends=True)
        with tempfile.TemporaryDirectory() as temp, patch("uenv.sdk.data_publication.SHARD_BYTES", max(map(len, lines))):
            bundle = Path(temp) / "bundle"
            result = build_dataset_release(self.package, self.dataset, self.source, bundle)
            refs = result["manifest"]["files"]
            self.assertEqual(len(refs), len(lines))
            actual = b"".join((bundle / "blobs" / ref["digest"].removeprefix("sha256:")).read_bytes() for ref in refs)
            self.assertEqual(actual, b"".join(lines))
            self.assertEqual(result["execution_index"], self.snapshot["execution_index"])
            hub = RecordingHub()
            publish_dataset_release(hub, bundle)
            self.assertEqual(hub.dataset_release(self.dataset), result)

    def test_size_limits_reject_before_hub_writes(self):
        with patch("uenv.sdk.data_publication.MAX_JSON_BYTES", 1):
            hub = RecordingHub()
            with self.assertRaisesRegex(ValueError, "JSON_FILE_TOO_LARGE"):
                publish_dataset_release(hub, self.bundle)
            self.assertEqual(hub.events, [])
        with tempfile.TemporaryDirectory() as temp, patch("uenv.sdk.data_publication.MAX_SAMPLE_BYTES", 1):
            hub = RecordingHub()
            with self.assertRaisesRegex(ValueError, "SAMPLE_TOO_LARGE"):
                publish_dataset(hub, self.package, self.dataset, self.source)
            self.assertEqual(hub.events, [])
            with self.assertRaisesRegex(ValueError, "SAMPLE_TOO_LARGE"):
                publish_dataset_release(hub, self.bundle)
            self.assertEqual(hub.events, [])

    def test_duplicate_ids_across_shards_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp, patch("uenv.sdk.data_publication.SHARD_BYTES", 1):
            source = Path(temp) / "rows.jsonl"
            source.write_bytes((self.bundle / "samples.jsonl").read_bytes() * 2)
            with self.assertRaisesRegex(ValueError, "Duplicate sample_id"):
                build_dataset_release(self.package, self.dataset, source, Path(temp) / "bundle", normalized=True)

    def test_example_ignores_changed_or_missing_preparation_inputs(self):
        spec = importlib.util.spec_from_file_location("full_dataset_publication", ROOT / "examples/datasets/full_dataset.py")
        example = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(example)
        for staging in ("changed", "missing"):
            with self.subTest(staging=staging), tempfile.TemporaryDirectory() as temp:
                prepared = Path(temp)
                shutil.copytree(self.bundle, prepared / "splits/test/bundle")
                example.write(prepared / "report.json", {"publications": {"test": {
                    "purpose": "evaluation", "count": len(self.snapshot["execution_index"]["samples"]), "dataset": self.dataset}}})
                if staging == "changed":
                    rows = [json.loads(line) for line in (self.bundle / "samples.jsonl").read_bytes().splitlines()]
                    rows[0]["private_data"]["data"]["answer"] = "999"
                    (prepared / "normalized.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
                    (prepared / "dataset.json").write_text(json.dumps({**self.dataset, "revision": "changed"}))
                    (prepared / "package").mkdir()
                    (prepared / "artifacts").mkdir()
                    (prepared / "artifacts/extra.txt").write_text("unverified")
                hub = RecordingHub()
                with patch("uenv.sdk.hub.HubClient", return_value=hub), patch("uenv.bridge.client_settings.load_client_settings", return_value=Namespace(hub="https://unused.invalid", server="https://unused.invalid")), patch("sys.stdout", new_callable=io.StringIO) as output:
                    example.publish(Namespace(prepared=prepared))
                self.assertEqual(json.loads(output.getvalue())["data"], self.snapshot["manifest"])
                self.assertEqual(hub.dataset_release(self.dataset), self.snapshot)
                published = hub.blobs[self.snapshot["manifest"]["files"][0]["digest"]]
                self.assertEqual(json.loads(published.splitlines()[0])["private_data"]["data"]["answer"], "5")

    def test_empty_full_preparation_is_rejected_before_hub_writes(self):
        spec = importlib.util.spec_from_file_location("full_dataset_publication", ROOT / "examples/datasets/full_dataset.py")
        example = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(example)
        with tempfile.TemporaryDirectory() as temp:
            prepared = Path(temp)
            example.write(prepared / "report.json", {"publications": {}})
            with patch("uenv.sdk.hub.HubClient") as hub, patch("uenv.bridge.client_settings.load_client_settings", return_value=Namespace(hub="http://localhost:1")):
                with self.assertRaisesRegex(ValueError, "No prepared data splits"):
                    example.publish(Namespace(prepared=prepared))
            hub.assert_not_called()


class DatasetAttachmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.bundle = Path(cls.temporary.name) / "bundle"
        fixture = ROOT / "tests/fixtures/manual_examples/datasets/dscodebench"
        cls.snapshot = build_dataset_release(ROOT / "packages/datasets/dscodebench",
            load_yaml(fixture / "dataset-ref.json"), fixture / "source.jsonl", cls.bundle)

    def test_attachment_capabilities_are_verified_before_publication(self):
        dataset_catalog(self.bundle)
        for damage in ("declaration", "file", "uri", "media_type", "size", "digest"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temp:
                bundle = Path(temp) / "bundle"
                shutil.copytree(self.bundle, bundle)
                snapshot = deepcopy(self.snapshot)
                ref = snapshot["manifest"]["artifacts"][0]
                path = bundle / "blobs" / ref["digest"].removeprefix("sha256:")
                if damage == "declaration":
                    snapshot["manifest"]["artifacts"] = []
                elif damage == "file":
                    path.unlink()
                elif damage == "uri":
                    ref["uri"] = "https://example.invalid/changed"
                elif damage == "media_type":
                    ref["media_type"] = "application/changed"
                elif damage == "size":
                    ref["size_bytes"] += 1
                else:
                    ref["digest"] = "sha256:" + "0" * 64
                (bundle / "dataset-release.json").write_text(json.dumps(snapshot))
                hub = RecordingHub()
                with self.assertRaises((ValueError, FileNotFoundError)):
                    publish_dataset_release(hub, bundle)
                self.assertEqual(hub.events, [])

    def test_worker_startup_does_not_download_task_attachments(self):
        from uenv.sdk.component_registry import dataset_images, builtin_backends
        self.assertTrue(self.snapshot["manifest"]["artifacts"])
        with patch("uenv.sdk.hub.HubClient",side_effect=AssertionError("Task files arrive through Server")):
            self.assertEqual(dataset_images({"datasets":[self.snapshot]},builtin_backends(["process"])),{"images":[]})


class RegistryImagePreparationTests(unittest.TestCase):
    def test_complete_pinned_mapping_is_deduplicated_without_file_access(self):
        from uenv.sdk.component_registry import dataset_images, builtin_backends
        image="origin/task@sha256:"+"a"*64
        mapping={"image":image,"registry_image":image.replace("origin/task","registry/uenv/task"),"platform":"linux/amd64"}
        release={"manifest":{"images":[mapping]},"execution_index":{"samples":[{"runtime":{"image":image}}]}}
        metadata={"datasets":[release,deepcopy(release)]}
        backend=builtin_backends(["docker"])
        with patch("uenv.sdk.hub.HubClient",side_effect=AssertionError("No image transfer through Hub files")):
            self.assertEqual(len(dataset_images(metadata,backend)["images"]),1)
        metadata["datasets"][1]["manifest"]["images"][0]["registry_image"]=mapping["registry_image"].replace("registry/","other/")
        with self.assertRaisesRegex(ValueError,"CONFLICTING_DATASET_IMAGE"):dataset_images(metadata,backend)
        with self.assertRaisesRegex(ValueError,"DATASET_IMAGE_COVERAGE_MISMATCH"):
            dataset_images({"datasets":[{**release,"manifest":{"images":[]}}]},backend)

    def test_installed_operation_no_longer_requires_archive_cache(self):
        from uenv.sdk import component_registry
        with tempfile.TemporaryDirectory() as directory:
            request=dict(operation="installed",components={},rootfs=directory,backend={})
            output=io.StringIO()
            with patch("sys.stdin",io.StringIO(json.dumps(request))),patch("sys.stdout",output):component_registry.main()
            self.assertEqual(json.loads(output.getvalue())["images"],[])
            self.assertFalse((Path(directory)/"resources").exists())

class PublicationEntrypointTests(unittest.TestCase):
    def test_cli_prepared_publication_does_not_normalize_or_rebuild(self):
        from uenv.bridge.commands import main
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary) / "code.json"
            component.write_text(json.dumps({"id": "datasets/demo"}))
            settings = SimpleNamespace(hub="http://hub:19120")
            with patch("uenv.bridge.commands.load_client_settings", return_value=settings), \
                 patch("uenv.sdk.hub.HubClient") as hub, \
                 patch("uenv.sdk.data_publication.publish_prepared_directory", return_value=[]) as publish, \
                 patch("uenv.sdk.data_publication.publish_dataset_directory") as raw, \
                 redirect_stdout(io.StringIO()):
                main(["data", "publish", temporary, "--package", str(component), "--prepared", "--image-concurrency", "16"])
                publish.assert_called_once_with(hub.return_value, Path(temporary), {"id":"datasets/demo"}, image_concurrency=16)
                raw.assert_not_called()

    def test_cli_prepare_uses_sdk_and_does_not_publish(self):
        from uenv.bridge.commands import main
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            component = Path(temporary) / "code.json"; component.write_text("{}")
            with patch("uenv.bridge.commands.load_client_settings", return_value=SimpleNamespace(hub="http://hub:19120")), \
                 patch("uenv.sdk.hub.HubClient") as hub, \
                 patch("uenv.sdk.data_publication.prepare_dataset_directory", return_value=["0"]) as prepare, \
                 patch("uenv.sdk.data_publication.publish_prepared_directory") as publish, \
                 redirect_stdout(io.StringIO()):
                main(["data", "prepare", temporary, "--package", str(component), "--output", str(Path(temporary)/"prepared")])
                prepare.assert_called_once_with(hub.return_value, Path(temporary), {}, Path(temporary)/"prepared")
                publish.assert_not_called()

    def test_concurrent_image_preparation_has_bounded_parallelism(self):
        from uenv.sdk.data_publication import _prepare_images
        from threading import Barrier, Lock
        from types import SimpleNamespace
        barrier, lock = Barrier(2, timeout=5), Lock()
        active, maximum, calls = 0, 0, []
        images = ["origin/task@sha256:" + str(i)*64 for i in range(1, 5)]
        def import_image(image):
            nonlocal active, maximum
            with lock:
                calls.append(image); active += 1; maximum = max(maximum, active)
            barrier.wait()
            with lock: active -= 1
            return {"image":image, "registry_image":image.replace("origin/task", "registry/uenv/task"), "platform":"linux/amd64"}
        mirrored = {}
        _prepare_images(SimpleNamespace(import_image=import_image), images, mirrored, 2)
        self.assertEqual(maximum, 2)
        self.assertCountEqual(calls, images)
        self.assertEqual(set(mirrored), set(images))

    def test_image_failure_does_not_dispatch_the_remaining_queue(self):
        from uenv.sdk.data_publication import _prepare_images
        from types import SimpleNamespace
        calls = []
        def fail(image):
            calls.append(image); raise RuntimeError("mirror unavailable")
        with self.assertRaisesRegex(RuntimeError, "mirror unavailable"):
            _prepare_images(SimpleNamespace(import_image=fail), ["first", "second", "third"], {}, 1)
        self.assertEqual(calls, ["first"])

    def test_invalid_concurrency_has_no_publication_side_effects(self):
        from uenv.sdk.data_publication import publish_prepared_directory
        from unittest.mock import Mock
        for value in (True, 0, 17, 1.5):
            hub = Mock()
            with self.assertRaisesRegex(ValueError, "image_concurrency"):
                publish_prepared_directory(hub, "/does-not-exist", {}, image_concurrency=value)
            self.assertEqual(hub.mock_calls, [])

    def test_training_status_and_stop_use_the_same_management_endpoint(self):
        from uenv.bridge.commands import main
        from types import SimpleNamespace
        settings = SimpleNamespace(management="http://gateway:8090", management_token_file=None)
        with patch("uenv.bridge.commands.load_client_settings", return_value=settings), \
             patch("uenv.bridge.management_gateway.ManagementGatewayClient") as manager, \
             redirect_stdout(io.StringIO()):
            manager.return_value.request.return_value = {}
            main(["training", "status", "--id", "job/one"])
            manager.return_value.request.assert_called_once_with("/trainings/job%2Fone")
            manager.return_value.request.reset_mock()
            main(["training", "stop", "--id", "job", "--no-cancel-sampling"])
            manager.return_value.request.assert_called_once_with("/trainings/job/stop", {"cancel_sampling":False})
            manager.return_value.create_training.assert_not_called()


if __name__ == "__main__":
    unittest.main()
