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
                    run_spec={"agent": {"config": {"data": {"system_prompt": "Solve."}}}},
                )
            )
        self.assertEqual(len(samples), 130)
        self.assertEqual(len({s["task"]["sample_id"] for s in samples}), 130)
        self.assertEqual(samples[-1]["private_data"]["data"]["answer"], "129")


if __name__ == "__main__":
    unittest.main()
