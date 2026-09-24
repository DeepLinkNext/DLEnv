"""Publication and submission reject divergent data/code/resource identities."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from uenv.sdk.data_publication import build_dataset_release, dataset_catalog
from uenv.sdk.data_preparation import validate_dataset_releases, validate_bound_sample

ROOT = Path(__file__).resolve().parents[1]


class DatasetBinding(unittest.TestCase):
    def test_splits_share_code_and_samples_remain_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "raw.jsonl"
            source.write_text(json.dumps({"id":"one", "question":"2+3?", "answer":"#### 5"})+"\n")
            data = {"id":"datasets/fixture", "revision":"one", "split":"test", "subset":""}
            release = build_dataset_release(ROOT / "packages/datasets/gsm8k",data,source,root / "bundle")
            installed = dataset_catalog(root / "bundle")
            self.assertEqual(installed["datasets"], [release])
            snapshots = validate_dataset_releases(installed["datasets"])
            sample = json.loads((root / "bundle/samples.jsonl").read_bytes())
            component = release["manifest"]["dataset_package"]
            validate_bound_sample(sample, component, snapshots)
            wrong = deepcopy(component); wrong["digest"] = "sha256:" + "0"*64
            with self.assertRaisesRegex(ValueError,"DATASET_PACKAGE_MISMATCH"):
                validate_bound_sample(sample, wrong, snapshots)
            with self.assertRaisesRegex(ValueError,"DATASET_RUNTIME_MISMATCH"):
                validate_bound_sample(sample,component,snapshots,{"image":"other@sha256:"+"a"*64})
            train_source = root / "train.jsonl"
            train_source.write_text(json.dumps({"id":"one", "question":"3+4?", "answer":"#### 7"})+"\n")
            second = build_dataset_release(ROOT / "packages/datasets/gsm8k",
                {**data, "split": "train"}, train_source, root / "train", implementation_release=root / "bundle/release")
            self.assertEqual(second["manifest"]["dataset_package"], component)
            both = validate_dataset_releases([release, second])
            train_sample = json.loads((root / "train/samples.jsonl").read_bytes())
            validate_bound_sample(train_sample, component, both)
            validate_bound_sample(sample, component, both)
            crossed = deepcopy(sample); crossed["task"]["dataset"]["split"] = "train"
            with self.assertRaisesRegex(ValueError, "DATASET_SAMPLE_MISMATCH"):
                validate_bound_sample(crossed, component, both)
            conflicting = deepcopy(second)
            conflicting["manifest"]["dataset_package"]["digest"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(ValueError, "IMMUTABLE_PACKAGE_CONFLICT"):
                validate_dataset_releases([release, conflicting])
            from jsonschema import ValidationError
            with self.assertRaises(ValidationError):
                build_dataset_release(ROOT / "packages/datasets/gsm8k",
                    {**data, "split": "all"}, source, root / "all")
            sample["private_data"]["data"] = {}
            with self.assertRaisesRegex(ValueError,"DATASET_SAMPLE_MISMATCH"):
                validate_bound_sample(sample,component,snapshots)
            sample.pop("private_data")
            with self.assertRaisesRegex(ValueError,"DATASET_SAMPLE_MISMATCH"):
                validate_bound_sample(sample,component,snapshots)
            validate_bound_sample(sample,component,snapshots,scoring=False)
            ref=release["manifest"]["files"][0]
            (root / "bundle/blobs" / ref["digest"].removeprefix("sha256:")).write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError,"DATASET_FILE_INTEGRITY_MISMATCH"):
                dataset_catalog(root / "bundle")
