import json
from pathlib import Path
import unittest
from copy import deepcopy
from jsonschema import ValidationError

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_package
from uenv.sdk.data_preparation import normalize_rows, validate_sample

ROOT = Path(__file__).resolve().parents[3]


class DataPreparation(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        self.package = load_package(ROOT / "packages/datasets/gsm8k")
        self.dataset = {
            "id": "own-math-data",
            "revision": "immutable-v1",
            "split": "train",
            "subset": "",
        }
        self.row = {"id": "item-1", "question": "2+3?", "answer": "Reasoning.\n#### 5"}

    def prepare(self, rows=None):
        return list(
            normalize_rows(
                self.package, self.dataset, rows or [self.row], registry=self.registry
            )
        )

    def test_adapter_produces_public_task_and_separate_answer_with_stable_identity(
        self,
    ):
        first = self.prepare()[0]
        self.assertEqual(first, self.prepare()[0])
        self.assertEqual(first["task"]["dataset"], self.dataset)
        self.assertEqual(first["task"]["input"]["data"], {"instruction": "2+3?"})
        self.assertEqual(first["private_data"]["data"], {"answer": "5"})
        self.assertNotIn("private_data", first["task"])
        self.assertNotIn("episode_id", first["task"])
        validate_sample(first, self.registry)

    def test_sample_identity_keeps_author_id_scoped_to_dataset_and_version(self):
        first = self.prepare()[0]
        for field, value in (("id", "other-data"), ("revision", "v2"),
                             ("split", "test"), ("subset", "other")):
            with self.subTest(field=field):
                dataset = dict(self.dataset, **{field: value})
                other = next(iter(normalize_rows(self.package, dataset, [self.row],
                                                 registry=self.registry)))
                self.assertEqual(first["task"]["sample_id"], other["task"]["sample_id"])
                self.assertNotEqual(first["task"]["dataset"], other["task"]["dataset"])
        legacy = deepcopy(first)
        legacy["task"]["task_id"] = "obsolete-derived-id"
        with self.assertRaises(ValidationError):
            validate_sample(legacy, self.registry)

    def test_duplicate_samples_and_missing_revision_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.prepare([self.row, self.row])
        self.dataset["revision"] = ""
        with self.assertRaisesRegex(ValueError, "revision"):
            self.prepare()

    def test_binary_material_uses_the_same_preparation_upload_capability(self):
        import tempfile

        calls = []
        reference = {
            "uri": "example",
            "digest": "sha256:" + "a" * 64,
            "size_bytes": 4,
            "media_type": "image/png",
        }

        def upload(path, *, media_type):
            calls.append((Path(path).read_bytes(), media_type))
            return reference

        adapter = self.package["adapter"]().bind_preparation(upload_file=upload)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "image.png"
            path.write_bytes(b"\x89PNG")
            self.assertEqual(
                adapter.store_file(path, media_type="image/png"), reference
            )
        self.assertEqual(calls, [(b"\x89PNG", "image/png")])
        with self.assertRaisesRegex(ValueError, "MATERIAL_UPLOAD_REQUIRED"):
            self.package["adapter"]().store_file("not-read-without-capability")

    def test_revision_changes_identity_and_modified_input_invalidates_digest(self):
        sample = self.prepare()[0]
        self.dataset["revision"] = "immutable-v2"
        revised = self.prepare()[0]
        self.assertEqual(sample["task"]["sample_id"], revised["task"]["sample_id"])
        self.assertNotEqual(sample["task"]["dataset"], revised["task"]["dataset"])
        sample["task"]["input"]["data"]["instruction"] = "Modified"
        with self.assertRaisesRegex(ValueError, "input_digest"):
            validate_sample(sample, self.registry)

    def test_bridge_uses_same_submission_path_and_omits_unused_private_material(self):
        from uenv.bridge import UEnvClient

        batch = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_text()
        )
        run = batch["run_spec"]
        # This test uses the current author package, not the historical fixture build.
        run["dataset_package"] = {**run["dataset_package"], **{
            key:self.package["declaration"][key] for key in ("id","version")}}
        with UEnvClient("http://127.0.0.1:1", registry=self.registry) as client:
            normalized = self.prepare()
            from tests.dataset_fixtures import install_samples
            install_samples(client, run["dataset_package"], normalized)
            raw = client.prepare_raw(
                run,
                [self.row],
                package_directory=self.package["directory"],
                dataset=self.dataset,
            )
            standard = client.prepare(run, normalized)
            repeated = client.prepare(run, normalized)
            self.assertEqual(standard["episodes"][0]["task"], repeated["episodes"][0]["task"])
            self.assertNotEqual(standard["episodes"][0]["episode_id"], repeated["episodes"][0]["episode_id"])
            self.assertEqual(
                raw["episodes"][0]["task"], standard["episodes"][0]["task"]
            )
            self.assertEqual(raw["run_spec"], standard["run_spec"])
            run["purpose"] = "trajectory_collection"
            run["scoring"] = {"enabled": False}
            normalized[0]["private_data"] = {"malformed": "irrelevant when not scoring"}
            public = client.prepare(run, normalized)
            self.assertNotIn("private_data", public["episodes"][0])
            mismatched = deepcopy(run)
            mismatched["dataset_package"]["version"] = "another-version"
            with self.assertRaisesRegex(ValueError, "DATASET_PACKAGE_MISMATCH"):
                client.prepare_raw(
                    mismatched,
                    [self.row],
                    package_directory=self.package["directory"],
                    dataset=self.dataset,
                )


if __name__ == "__main__":
    unittest.main()
