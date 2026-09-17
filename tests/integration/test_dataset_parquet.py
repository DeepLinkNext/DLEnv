"""CPU source-format integration; install gsm8k[parquet] in preparation environment."""

import tempfile
import unittest
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from uenv.sdk.package_loader import load_package
from uenv.sdk.data_preparation import normalize_rows

ROOT = Path(__file__).resolve().parents[2]


class DatasetParquet(unittest.TestCase):
    def test_swe_packages_share_streaming_reader_and_keep_dataset_normalization(self):
        import hashlib

        def upload(path, *, media_type):
            content = Path(path).read_bytes()
            digest = "sha256:" + hashlib.sha256(content).hexdigest()
            return dict(
                uri="uenv-file://" + digest,
                digest=digest,
                size_bytes=len(content),
                media_type=media_type,
            )

        for name in ("swe_lite", "swe_verified", "swe_pro", "swe_smith"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                package = load_package(ROOT / "packages/datasets" / name)
                rows = [
                    dict(
                        instance_id=f"sample-{i}",
                        repo="owner/repo",
                        base_commit="a" * 40,
                        problem_statement="Fix the issue",
                        test_patch="test patch",
                        patch="reference patch",
                        FAIL_TO_PASS=["test_case"],
                        PASS_TO_PASS=[],
                        test_cmd="python -m unittest",
                    )
                    for i in range(130)
                ]
                path = Path(directory) / "source.parquet"
                pq.write_table(pa.Table.from_pylist(rows), path)
                loaded = list(package["adapter"].read_rows(path))
                self.assertEqual(loaded, rows)
                samples = list(
                    normalize_rows(
                        package,
                        dict(
                            id="parquet-test", revision="fixed", split="test", subset=""
                        ),
                        loaded,
                        upload_file=upload,
                    )
                )
                self.assertEqual(len(samples), 130)
                self.assertEqual(samples[-1]["task"]["sample_id"], "sample-129")
                self.assertNotIn("reference patch", str(samples[-1]["task"]))
                self.assertEqual(
                    samples[-1]["private_data"]["data"]["test_patch"]["size_bytes"], 10
                )

    def test_gsm8k_reads_batches_and_preserves_row_order(self):
        package = load_package(ROOT / "packages/datasets/gsm8k")
        rows = [
            {
                "data_source": "gsm8k",
                "prompt": [
                    {"role": "system", "content": "Solve."},
                    {"role": "user", "content": f"Question {i}"},
                ],
                "reward_model": {"style": "rule", "ground_truth": str(i)},
                "extra_info": {"solution": "Private solution"},
            }
            for i in range(130)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "train.parquet"
            pq.write_table(pa.Table.from_pylist(rows), path)
            loaded = list(package["adapter"].read_rows(path))
            self.assertEqual(loaded, rows)
            samples = list(
                normalize_rows(
                    package,
                    {
                        "id": "gsm8k",
                        "revision": "constructed-v1",
                        "split": "train",
                        "subset": "",
                    },
                    loaded,
                    run_spec={
                        "agent": {"config": {"data": {"system_prompt": "Solve."}}}
                    },
                )
            )
        self.assertEqual(len(samples), 130)
        self.assertEqual(len({s["task"]["sample_id"] for s in samples}), 130)
        self.assertEqual(samples[-1]["private_data"]["data"]["answer"], "129")


if __name__ == "__main__":
    unittest.main()
