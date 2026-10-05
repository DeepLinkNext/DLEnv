"""Publication boundary tests: real bundles and wheels, an in-memory Hub."""
from argparse import Namespace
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
        data = b"test archive"
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        return {"image": image, "image_id": "sha256:" + "b" * 64,
                "archive": {"uri": "uenv-hub-file://" + digest, "digest": digest,
                            "size_bytes": len(data), "media_type": "application/x-tar"}}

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

    def test_images_share_blob_publication_and_offline_worker_cache(self):
        from uenv.sdk.component_registry import prepare_components, prepare_dataset_resources, builtin_backends
        from uenv.sdk.data_preparation import validate_dataset_releases
        image = "example/task@sha256:" + "a" * 64
        image_id = "sha256:" + "b" * 64
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "rows.jsonl"
            rows = [json.loads(line) for line in (self.bundle / "samples.jsonl").read_text().splitlines()]
            for row in rows:
                row["task"]["runtime"] = {"image": image}
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            bundle = root / "bundle"
            snapshot = build_dataset_release(self.package, self.dataset, source, bundle, normalized=True)
            self.assertNotIn("images", snapshot["manifest"])
            hub = RecordingHub()
            result = publish_dataset_release(hub, bundle)
            manifest = result["data"]
            self.assertEqual(hub.events.count("image"), 1)
            self.assertEqual(hub.events[-1], "manifest")
            resource = manifest["images"][0]
            self.assertEqual(resource["image_id"], image_id)
            self.assertIn(resource["archive"], manifest["artifacts"])
            self.assertTrue(all(row["runtime"] == {"image": image} for row in snapshot["execution_index"]["samples"]))
            # Build an offline copy of the published release with downloaded blobs.
            snapshot["manifest"] = manifest
            (bundle / "dataset-release.json").write_text(json.dumps(snapshot))
            (bundle / "blobs" / resource["archive"]["digest"].removeprefix("sha256:")).write_bytes(b"test archive")
            selection = {"datasets": [{**self.dataset, "source": str(bundle)}]}
            backend = builtin_backends(["docker"])
            (root / "rootfs").mkdir()
            ready = prepare_components(selection, root / "rootfs", backend, resource_cache=Path(temporary) / "worker-files/dataset-resources")
            self.assertEqual(ready["images"][0]["archive"]["image_id"], image_id)
            self.assertNotIn("files", ready)  # Task inputs arrive through Server.
            cached = Path(ready["images"][0]["archive"]["path"])
            self.assertFalse(cached.exists())  # Startup only resolves locations.
            # Use the same subprocess protocol as Worker, also with an installed SDK.
            import subprocess, sys
            request = dict(operation="resources", components=selection, rootfs=str(root / "rootfs"),
                backend=backend, resource_cache=str(cached.parent), required_images=[image])
            fetched = json.loads(subprocess.check_output(
                [sys.executable, "-m", "uenv.sdk.component_registry"],
                input=json.dumps(request), text=True))
            self.assertEqual(fetched["images"], ready["images"])
            shutil.rmtree(bundle)
            selection["datasets"][0]["source"] = "removed-bundle"
            with patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("cached resources must remain usable offline")):
                again = prepare_components(selection, root / "rootfs", backend, {"endpoint": "https://unused"}, resource_cache=Path(temporary) / "worker-files/dataset-resources")
            self.assertEqual(again, ready)
            self.assertEqual(cached.read_bytes(), b"test archive")
            cached.unlink()
            with patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("Process does not use container archives")):
                process = prepare_components(selection, root / "rootfs", builtin_backends(["process"]), resource_cache=Path(temporary) / "worker-files/dataset-resources")
            self.assertEqual(process["images"], [])
            self.assertNotIn("files", process)
            for damage in ("duplicate", "undeclared", "unused"):
                bad = deepcopy(snapshot)
                if damage == "duplicate": bad["manifest"]["images"].append(resource)
                elif damage == "undeclared": bad["manifest"]["artifacts"] = []
                else: bad["manifest"]["images"][0]["image"] = "example/other@sha256:" + "c" * 64
                with self.subTest(damage=damage), self.assertRaises(ValueError):
                    validate_dataset_releases([bad])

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
        from uenv.sdk.component_registry import prepare_dataset_resources, builtin_backends
        manifest = self.snapshot["manifest"]
        self.assertTrue(manifest["artifacts"])
        selection = {"datasets": [manifest["dataset"]]}
        with tempfile.TemporaryDirectory() as temporary, patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("Task files must arrive through Server")):
            result = prepare_dataset_resources(selection, temporary, {"datasets": [self.snapshot]},
                builtin_backends(["process"]), {"endpoint": "http://unused"}, None, resource_cache=Path(temporary) / "worker-files/dataset-resources")
        self.assertEqual(result, {"images": []})



class SharedImagePreparationTests(unittest.TestCase):
    def setUp(self):
        from uenv.sdk.component_registry import builtin_backends
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.payload = b"small immutable image archive"
        self.digest = "sha256:" + hashlib.sha256(self.payload).hexdigest()
        self.ref = dict(uri="archive.tar", digest=self.digest, size_bytes=len(self.payload), media_type="application/x-tar")
        dataset = dict(id="cache-test", revision=self.digest, split="test", subset="")
        self.manifest = dict(dataset=dataset, artifacts=[self.ref], execution_index={}, images=[
            dict(image="example/image@" + self.digest, image_id=self.digest, archive=self.ref)])
        self.selection = dict(datasets=[dataset])
        self.backend = builtin_backends(["docker"])
        self.cache = self.root / "worker-files/dataset-resources"

    def prepare(self, rootfs, *, cache=None, hub=None, manifest=None, selection=None):
        from uenv.sdk.component_registry import prepare_dataset_resources
        return prepare_dataset_resources(selection or self.selection, rootfs,
            dict(datasets=[dict(manifest=manifest or self.manifest)]), self.backend, hub, None,
            resource_cache=cache or self.cache)

    def test_resolve_only_never_reads_or_downloads_archive_bytes(self):
        from uenv.sdk.component_registry import prepare_dataset_resources
        self.cache.mkdir(parents=True)
        archive = self.cache / self.digest.removeprefix("sha256:")
        for present in (False, True):
            if present:
                archive.write_bytes(b"corrupt archive must not matter to installed engine")
            with patch("uenv.sdk.package_release._file_digest", side_effect=AssertionError("No archive read")), \
                 patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("No Hub access")):
                result = prepare_dataset_resources(self.selection, self.root / "runtime",
                    {"datasets": [{"manifest": self.manifest}]}, self.backend, {"endpoint": "https://hub"},
                    None, resource_cache=self.cache, required_images=[])
            self.assertEqual(result["images"][0]["archive"]["path"], str(archive))
            self.assertEqual(result["images"][0]["archive"]["image_id"], self.digest)

    def test_only_requested_image_is_fetched_and_unknown_selection_fails(self):
        from uenv.sdk.component_registry import prepare_dataset_resources
        from uenv.sdk.hub import HubClient
        manifest = deepcopy(self.manifest)
        other = deepcopy(manifest["images"][0])
        other["image"] = "example/other@sha256:" + "f" * 64
        other["archive"]["digest"] = "sha256:" + "e" * 64
        manifest["images"].append(other)
        manifest["artifacts"].append(other["archive"])
        calls = []
        def download(client, query, path):
            calls.append(query)
            path.write_bytes(self.payload)
        def prepare(required):
            return prepare_dataset_resources(self.selection, self.root / "runtime",
                {"datasets": [{"manifest": manifest}]}, self.backend, {"endpoint": "https://hub"},
                None, resource_cache=self.cache, required_images=required)
        with patch.object(HubClient, "_download", download):
            result = prepare([manifest["images"][0]["image"]])
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(result["images"]), 2)
            self.assertFalse((self.cache / ("e" * 64)).exists())
            # A removed archive is recoverable on the next genuine image miss.
            (self.cache / self.digest.removeprefix("sha256:")).unlink()
            prepare([manifest["images"][0]["image"]])
            self.assertEqual(len(calls), 2)
            with self.assertRaisesRegex(ValueError, "DATASET_IMAGE_NOT_DECLARED"):
                prepare(["unknown"])
            self.assertEqual(len(calls), 2)

    def test_runtime_replacement_reuses_worker_cache_and_workers_do_not_share_it(self):
        from uenv.sdk.hub import HubClient
        calls = []
        def download(client, query, path):
            calls.append(query)
            path.write_bytes(self.payload)
        with patch.object(HubClient, "_download", download):
            first = self.prepare(self.root / "runtime-a", hub={"endpoint": "https://hub"})
            second = self.prepare(self.root / "runtime-b", hub={"endpoint": "https://hub"})
            self.assertEqual(len(calls), 1)
            other = self.prepare(self.root / "runtime-b", cache=self.root / "other-worker/dataset-resources",
                                 hub={"endpoint": "https://hub"})
        self.assertEqual(first, second)
        self.assertNotEqual(first["images"][0]["archive"]["path"], other["images"][0]["archive"]["path"])
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.root / "runtime-a/resources").exists())
        self.assertFalse((self.root / "runtime-b/resources").exists())

    def test_corrupt_persistent_archive_is_rejected_or_atomically_repaired(self):
        from uenv.sdk.hub import HubClient
        self.cache.mkdir(parents=True)
        archive = self.cache / self.digest.removeprefix("sha256:")
        archive.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "Dataset resource missing"):
            self.prepare(self.root / "runtime")
        self.assertEqual(archive.read_bytes(), b"corrupt")
        with patch.object(HubClient, "_download", lambda client, query, path: path.write_bytes(self.payload)):
            self.prepare(self.root / "runtime", hub={"endpoint": "https://hub"})
        self.assertEqual(archive.read_bytes(), self.payload)
        changed = deepcopy(self.manifest)
        changed["images"][0]["archive"]["size_bytes"] += 1
        with self.assertRaisesRegex(ValueError, "Dataset resource missing"):
            self.prepare(self.root / "runtime", manifest=changed)
        self.assertFalse(list(self.cache.glob(".download-*")))

    def test_verified_legacy_migration_retains_source_and_needs_no_second_migration(self):
        old = self.root / "runtime/resources" / self.digest.removeprefix("sha256:")
        old.parent.mkdir(parents=True)
        old.write_bytes(self.payload)
        with patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("No redownload")):
            ready = self.prepare(self.root / "runtime")
            archived = Path(ready["images"][0]["archive"]["path"])
            self.assertTrue(old.samefile(archived))
            self.assertEqual(old.read_bytes(), self.payload)
            old.write_bytes(b"x" * len(self.payload))
            with self.assertRaisesRegex(ValueError, "Dataset resource missing"):
                self.prepare(self.root / "runtime")
            old.write_bytes(self.payload)
            # Removing the old runtime cannot remove the retained resource inode.
            shutil.rmtree(old.parent.parent)
            self.assertEqual(self.prepare(self.root / "replacement"), ready)
        self.assertEqual(archived.read_bytes(), self.payload)

    def test_legacy_cross_filesystem_fallback_and_integrity_checks(self):
        import errno
        old = self.root / "runtime/resources" / self.digest.removeprefix("sha256:")
        old.parent.mkdir(parents=True)
        old.write_bytes(self.payload)
        with patch("os.link", side_effect=OSError(errno.EXDEV, "different filesystem")):
            ready = self.prepare(self.root / "runtime")
        archived = Path(ready["images"][0]["archive"]["path"])
        self.assertFalse(old.samefile(archived))
        self.assertEqual(archived.read_bytes(), self.payload)
        archived.unlink()
        old.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "Dataset resource missing"):
            self.prepare(self.root / "runtime")
        self.assertFalse(archived.exists())
        self.assertFalse(list(self.cache.glob(".resource-*")))

    def test_changed_bytes_during_legacy_migration_are_not_published(self):
        old = self.root / "runtime/resources" / self.digest.removeprefix("sha256:")
        old.parent.mkdir(parents=True)
        old.write_bytes(self.payload)
        def changed_link(original, staged):
            staged.write_bytes(b"x" * len(self.payload))
        with patch("os.link", changed_link), self.assertRaisesRegex(ValueError, "DATASET_FILE_INTEGRITY_MISMATCH"):
            self.prepare(self.root / "runtime")
        self.assertFalse((self.cache / old.name).exists())
        self.assertFalse(list(self.cache.glob(".resource-*")))

    def test_legacy_link_failure_does_not_silently_copy_large_archives(self):
        import errno
        old = self.root / "runtime/resources" / self.digest.removeprefix("sha256:")
        old.parent.mkdir(parents=True)
        old.write_bytes(self.payload)
        with patch("os.link", side_effect=OSError(errno.EACCES, "permission denied")), \
             patch("shutil.copyfile", side_effect=AssertionError("Only EXDEV permits copy")):
            with self.assertRaises(OSError):
                self.prepare(self.root / "runtime")
        self.assertEqual(old.read_bytes(), self.payload)
        self.assertFalse(list(self.cache.iterdir()))

    def test_installed_operation_requires_worker_cache_boundary(self):
        from uenv.sdk import component_registry
        request = dict(operation="installed", components={}, rootfs=str(self.root), backend={},
                       resource_cache=str(self.cache))
        with patch("sys.stdin", io.StringIO(json.dumps(request))), patch("sys.stdout", io.StringIO()):
            component_registry.main()
        self.assertFalse((self.root / "resources").exists())
        del request["resource_cache"]
        with patch("sys.stdin", io.StringIO(json.dumps(request))), self.assertRaises(KeyError):
            component_registry.main()

    def test_shared_archive_verified_once_but_not_trusted_across_calls(self):
        from uenv.sdk.component_registry import prepare_dataset_resources, builtin_backends
        from uenv.sdk.package_release import _file_digest
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = b"verified image archive"
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            ref = dict(uri="archive.tar", digest=digest, size_bytes=len(payload), media_type="application/x-tar")
            cache = root / "worker-files/dataset-resources"
            cache.mkdir(parents=True)
            archive = cache / digest.removeprefix("sha256:")
            archive.write_bytes(payload)
            image = dict(image="example/image@" + digest, image_id=digest, archive=ref)
            releases = [dict(manifest=dict(dataset=dict(id=name, revision=digest, split="test", subset=""),
                        artifacts=[deepcopy(ref)], images=[deepcopy(image)])) for name in ("a", "b")]
            selection = dict(datasets=[x["manifest"]["dataset"] for x in releases])
            backend = builtin_backends(["docker"])
            with patch("uenv.sdk.package_release._file_digest", wraps=_file_digest) as verify:
                result = prepare_dataset_resources(selection, root, dict(datasets=releases), backend, None, None, resource_cache=Path(temporary) / "worker-files/dataset-resources")
            self.assertEqual(len(result["images"]), 1)
            self.assertEqual(verify.call_count, 1)
            conflicting = deepcopy(releases)
            conflicting[1]["manifest"]["images"][0]["image_id"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(ValueError, "CONFLICTING_DATASET_IMAGE"):
                prepare_dataset_resources(selection, root, dict(datasets=conflicting), backend, None, None, resource_cache=Path(temporary) / "worker-files/dataset-resources")
            archive.write_bytes(b"tampered image archive")
            with self.assertRaisesRegex(ValueError, "Dataset resource missing"):
                prepare_dataset_resources(selection, root, dict(datasets=releases), backend, None, None, resource_cache=Path(temporary) / "worker-files/dataset-resources")

if __name__ == "__main__":
    unittest.main()
