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
        cls.dataset = load_yaml(fixture / "dataset.yaml")
        cls.source = fixture / "source.jsonl"
        cls.snapshot = build_dataset_release(cls.package, cls.dataset, cls.source, cls.bundle)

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
        with patch("uenv.sdk.data_publication.MAX_FILE_BYTES", 1):
            hub = RecordingHub()
            with self.assertRaisesRegex(ValueError, "BLOB_TOO_LARGE"):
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
                shutil.copytree(self.bundle, prepared / "bundle")
                if staging == "changed":
                    rows = [json.loads(line) for line in (self.bundle / "samples.jsonl").read_bytes().splitlines()]
                    rows[0]["private_data"]["data"]["answer"] = "999"
                    (prepared / "normalized.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
                    (prepared / "dataset.json").write_text(json.dumps({**self.dataset, "revision": "changed"}))
                    (prepared / "package").mkdir()
                    (prepared / "artifacts").mkdir()
                    (prepared / "artifacts/extra.txt").write_text("unverified")
                hub = RecordingHub()
                with patch("uenv.sdk.hub.HubClient", return_value=hub), patch.dict(
                    "os.environ", {"UENV_HUB_URL": "https://unused.invalid", "UENV_HUB_PUBLISH_TOKEN": "unused"}
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    example.publish(Namespace(prepared=prepared))
                self.assertEqual(json.loads(output.getvalue())["data"], self.snapshot["manifest"])
                self.assertEqual(hub.dataset_release(self.dataset), self.snapshot)
                published = hub.blobs[self.snapshot["manifest"]["files"][0]["digest"]]
                self.assertEqual(json.loads(published.splitlines()[0])["private_data"]["data"]["answer"], "5")


class DatasetAttachmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.bundle = Path(cls.temporary.name) / "bundle"
        fixture = ROOT / "tests/fixtures/manual_examples/datasets/dscodebench"
        cls.snapshot = build_dataset_release(ROOT / "packages/datasets/dscodebench",
            load_yaml(fixture / "dataset.yaml"), fixture / "source.jsonl", cls.bundle)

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


if __name__ == "__main__":
    unittest.main()
