"""Author directory contract, verified code reuse and real publication entry."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from jsonschema import ValidationError

from uenv.sdk.data_publication import read_dataset_directory
from uenv.sdk.package_release import build_release
from contextlib import contextmanager
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class DatasetDirectoryTests(unittest.TestCase):
    def test_published_wheels_build_demo_data_or_reject_unpinned_v2(self):
        import shutil
        from tests.fixtures.manual_examples.scripts.make_swe_demo import create
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for source in sorted((ROOT / "packages/datasets").glob("*/package.yaml")):
                name = source.parent.name
                with self.subTest(dataset=name):
                    data = root / name
                    data.mkdir()
                    if name.startswith("swe_"):
                        row = create(root / (name + "-fixture"), name[4:])
                        # This schema test uses image-based tasks; execution of repository
                        # attachments is exercised by the service integration suite.
                        row["runtime_assets"] = []
                        (data / "source.jsonl").write_text(json.dumps(row) + "\n")
                    else:
                        shutil.copyfile(ROOT / "tests/fixtures/manual_examples/datasets" / name / "source.jsonl", data / "source.jsonl")
                    count = sum(bool(line.strip()) for line in (data / "source.jsonl").read_text().splitlines())
                    (data / "dataset.yaml").write_text(json.dumps({"id": name.replace("_", "-"), "splits": [
                        {"split": "train" if name == "swe_smith" else "test", "files": ["source.jsonl"], "count": count}]}))
                    release = root / (name + "-code")
                    component = build_release(source.parent, release)
                    output = root / (name + "-built")
                    result = subprocess.run([sys.executable, "-c",
                        "import sys; from uenv.sdk.data_publication import build_dataset_directory; build_dataset_directory(*sys.argv[1:])",
                        str(data), str(release), str(output)], capture_output=True, text=True)
                    if name == "swe_pro":
                        # V2 accepts only pinned official bytes. The synthetic demo
                        # must fail provenance validation, even from a built wheel.
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("SWE_PRO_V2_PARQUET_HASH_MISMATCH", result.stderr)
                        self.assertFalse((output / "0/dataset-release.json").exists())
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    snapshot = json.loads((output / "0/dataset-release.json").read_bytes())
                    self.assertEqual(snapshot["manifest"]["dataset_package"], component)
                    self.assertEqual(len(snapshot["execution_index"]["samples"]), count)

    def test_directory_preserves_and_verifies_declared_sample_attachments(self):
        import shutil
        from tests.fixtures.manual_examples.scripts.make_swe_demo import create
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = create(root / "fixture", "smith")
            data = root / "data"
            data.mkdir()
            shutil.copyfile(root / "fixture/repository.tar", data / "repository.tar")
            (data / "source.jsonl").write_text(json.dumps(row) + "\n")
            (data / "dataset.yaml").write_text(json.dumps({
                "id": "attachment-smith", "splits": [{"split": "train", "files": ["source.jsonl"], "count": 1}],
                "artifacts": ["repository.tar"],
            }))
            release = root / "release"
            build_release(ROOT / "packages/datasets/swe_smith", release)
            command = [sys.executable, "-c",
                "import sys; from uenv.sdk.data_publication import build_dataset_directory; build_dataset_directory(*sys.argv[1:])",
                str(data), str(release)]
            output = root / "built"
            result = subprocess.run(command + [str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            sample = json.loads((output / "0/samples.jsonl").read_text().splitlines()[0])
            self.assertEqual(sample["task"]["input"]["data"]["runtime_assets"], row["runtime_assets"])
            ref = row["runtime_assets"][0]
            snapshot = json.loads((output / "0/dataset-release.json").read_bytes())
            self.assertIn(ref, snapshot["manifest"]["artifacts"])
            self.assertEqual((output / "0/blobs" / ref["digest"].removeprefix("sha256:")).read_bytes(),
                             (data / "repository.tar").read_bytes())
            (data / "repository.tar").write_bytes(b"wrong attachment")
            failed = subprocess.run(command + [str(root / "mismatched")], capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Provide the local file for every sample attachment", failed.stderr)

    def test_partition_contract_and_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "rows.jsonl").write_text('{}\n')
            declaration = {"id": "example", "splits": [{"split": "train", "files": ["rows.jsonl"], "count": 2}]}
            def write(value):
                (root / "dataset.yaml").write_text(json.dumps(value))
            write(declaration)
            identity, partitions = read_dataset_directory(root)
            self.assertEqual(identity, "example")
            self.assertEqual(partitions[0].files, (root / "rows.jsonl",))
            write({**declaration, "artifacts": ["rows.jsonl"]})
            self.assertEqual(read_dataset_directory(root), (identity, partitions))
            for bad in ({**declaration, "package": "duplicated-authority"},
                        *({**declaration, "artifacts": value} for value in (
                            None, "rows.jsonl", [""], [1], ["rows.jsonl", "./rows.jsonl"],
                            [str(root / "rows.jsonl")], ["../outside.jsonl"], ["missing.jsonl"])),
                        {**declaration, "splits": []},
                        {**declaration, "splits": declaration["splits"] * 2},
                        {**declaration, "splits": [{"split": "all", "files": ["rows.jsonl"]}]},
                        {**declaration, "splits": [{"split": "test", "files": [str(root / "rows.jsonl")]}]},
                        {**declaration, "splits": [{"split": "test", "files": ["rows.jsonl"], "count": True}]}):
                write(bad)
                with self.subTest(bad=bad), self.assertRaises((ValueError, ValidationError, OSError)):
                    read_dataset_directory(root)

    def test_real_cli_publishes_source_then_data_without_source(self):
        from tests.dataset_fixtures import publication_hub
        binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not binary.is_file():
            self.skipTest("Requires real Hub binary")
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            code, data = root / "code", root / "data"
            shutil.copytree(ROOT / "packages/datasets/gsm8k", code)
            data.mkdir()
            rows = [{"question": "2+3?", "answer": "#### 5"}, {"question": "6*7?", "answer": "#### 42"}]
            for split in ("train", "test"):
                (data / (split + ".jsonl")).write_text(''.join(json.dumps(row) + '\n' for row in rows))
            spec = {"id": "directory-gsm8k", "splits": [{"split": split, "files": [split + ".jsonl"], "count": 2} for split in ("train", "test")]}
            (data / "dataset.yaml").write_text(json.dumps(spec))
            with publication_hub(root, binary) as hub:
                prefix = [sys.executable, "-m", "uenv.bridge.commands"]
                subprocess.run(prefix + ["package", "publish", str(code), "--hub", hub.origin.geturl(), "--output", str(root / "package.json")], check=True)
                component = json.loads((root / "package.json").read_bytes())
                shutil.rmtree(code)
                result = subprocess.run(prefix + ["data", "publish", str(data), "--package", str(root / "package.json"), "--hub", hub.origin.geturl()], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                publications = json.loads(result.stdout)
                self.assertEqual(len(publications), 2)
                for publication in publications:
                    self.assertEqual(publication["package"], component)
                    identity = publication["data"]["dataset"]
                    samples = list(hub.iter_samples(identity))
                    self.assertEqual(len(samples), 2)
                    self.assertEqual(samples[0]["task"]["input"]["data"]["instruction"], "2+3?")
                # A count failure in the second split must precede all Hub data writes.
                spec["id"] = "incomplete"
                spec["splits"][1]["count"] = 3
                (data / "dataset.yaml").write_text(json.dumps(spec))
                failed = subprocess.run(prefix + ["data", "publish", str(data), "--package", str(root / "package.json"), "--hub", hub.origin.geturl()], capture_output=True, text=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("Incomplete partition", failed.stderr)
                self.assertEqual(hub.list_datasets(id="incomplete")["datasets"], [])


class DatasetDirectoryRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        code = cls.root / "code"
        shutil.copytree(ROOT / "packages/datasets/gsm8k", code)
        with (code / "package.yaml").open("a") as stream:
            stream.write("\nruntime:\n  image: example/task@sha256:" + "a" * 64 + "\n")
        cls.release = cls.root / "release"
        result = subprocess.run([sys.executable, "-c",
            "from uenv.sdk.package_release import build_release; import sys,json; print(json.dumps(build_release(*sys.argv[1:])))",
            str(code), str(cls.release)], capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.component = json.loads(result.stdout)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temporary.cleanup)
        self.case = Path(temporary.name)
        self.data = self.case / "data"
        self.data.mkdir()
        for name, question in [("one", "1+1?"), ("two", "2+2?")]:
            (self.data / (name + ".jsonl")).write_text(json.dumps({"question": question, "answer": "#### 2"}) + "\n")
        self.declare([{"split": "test", "files": ["one.jsonl"]}])

    def declare(self, splits):
        (self.data / "dataset.yaml").write_text(json.dumps({"id": "regression-gsm8k", "splits": splits}))

    def build(self, output):
        code = "import sys; from uenv.sdk.data_publication import build_dataset_directory; build_dataset_directory(*sys.argv[1:])"
        result = subprocess.run([sys.executable, "-c", code, str(self.data), str(self.release),
            str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(path.read_bytes()) for path in sorted(output.glob("*/dataset-release.json"))]

    def test_gsm8k_numbers_the_whole_split_across_files_and_resets_between_splits(self):
        self.declare([{"split": "train", "files": ["one.jsonl", "two.jsonl"], "count": 2},
                      {"split": "test", "files": ["one.jsonl"], "count": 1}])
        built = self.build(self.case / "built")
        self.assertEqual([[entry["sample_id"] for entry in part["execution_index"]["samples"]] for part in built], [["0", "1"], ["0"]])
        self.assertEqual(built, self.build(self.case / "again"))

    def test_offline_build_preserves_fixed_images_without_calling_an_engine(self):
        first = self.build(self.case / "first")[0]
        self.assertNotIn("images", first["manifest"])
        self.assertEqual(first["execution_index"]["samples"][0]["runtime"], {"image": "example/task@sha256:" + "a" * 64})
        self.assertEqual(first, self.build(self.case / "again")[0])

    def test_changed_declaration_during_package_preparation_fails_before_any_publication(self):
        from uenv.sdk.data_publication import publish_dataset_directory
        from unittest.mock import Mock
        @contextmanager
        def existing_python(requirements, *, environment=None):
            yield sys.executable, os.environ.copy()
        hub = Mock()
        hub.publication_id.side_effect = lambda identity: identity
        def install(*args):
            self.declare([{"split": "test", "files": ["one.jsonl"]}, {"split": "train", "files": ["two.jsonl"]}])
            return self.release, self.component
        hub.install_package.side_effect = install
        with patch("uenv.sdk.package_release.publication_python", existing_python):
            with self.assertRaises(subprocess.CalledProcessError):
                publish_dataset_directory(hub, self.data, self.component)
        hub.upload.assert_not_called()
        hub.publish_data_manifest.assert_not_called()



if __name__ == "__main__":
    unittest.main()
