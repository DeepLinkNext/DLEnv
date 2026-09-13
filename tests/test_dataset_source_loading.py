"""Source-format regressions derived from the 142 dataset field inventory.

Fixtures are constructed here; no real dataset rows or private answers are committed.
"""

from pathlib import Path
import json
import tempfile
import unittest

from uenv.bridge import UEnvClient
from uenv.sdk import DatasetAdapter, SchemaRegistry
from uenv.sdk.data_preparation import normalize_rows
from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]


class DatasetSourceLoading(unittest.TestCase):
    def package(self, name):
        return load_package(ROOT / "packages/datasets" / name)

    def normalize(self, package, rows, **options):
        return list(
            normalize_rows(
                package,
                {
                    "id": "source-format-test",
                    "revision": "fixed",
                    "split": "test",
                    "subset": "",
                },
                rows, **options,
            )
        )

    def test_default_reader_uses_jsonl_content_independent_of_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dataset.json"
            path.write_text('{"id":1}\n\n{"id":2}\n', encoding="utf-8")
            self.assertEqual(
                list(DatasetAdapter.read_rows(path)), [{"id": 1}, {"id": 2}]
            )

    def test_pubmedqa_keeps_outer_source_identifier_and_rejects_conflicts(self):
        package = self.package("pubmedqa")
        row = {
            "QUESTION": "Does treatment help?",
            "CONTEXTS": ["A study."],
            "final_decision": "maybe",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.json"
            path.write_text(json.dumps({"12345": row}), encoding="utf-8")
            rows = list(package["adapter"].read_rows(path))
            result = self.normalize(package, rows)[0]
            self.assertEqual(result["task"]["sample_id"], "12345")
            self.assertEqual(result["private_data"]["data"]["answer"], "maybe")
            jsonl = Path(directory) / "prepared-source.jsonl"
            jsonl.write_text(
                json.dumps({**row, "id": "12345"}) + "\n", encoding="utf-8"
            )
            self.assertEqual(
                self.normalize(package, package["adapter"].read_rows(jsonl)), [result]
            )
            path.write_text(
                json.dumps({"12345": {**row, "id": "other"}}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "ID_CONFLICT"):
                list(package["adapter"].read_rows(path))

    def test_scitab_array_and_olymmath_rows_without_file_level_labels(self):
        scitab = self.package("scitab")
        row = {
            "id": "claim-1",
            "claim": "A exceeds B",
            "table_column_names": ["A", "B"],
            "table_content_values": [["2", "1"]],
            "label": "support",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sci_tab.json"
            path.write_text(json.dumps([row]), encoding="utf-8")
            self.assertEqual(list(scitab["adapter"].read_rows(path)), [row])
        math = self.normalize(
            self.package("olymmath"),
            [
                {
                    "unique_id": "math-1",
                    "problem": "1+1",
                    "answer": "2",
                    "subject": "Algebra",
                }
            ],
        )[0]
        self.assertEqual(math["task"]["input"]["data"]["instruction"], "1+1")
        self.assertIsNone(math["task"]["input"]["data"].get("language"))
        self.assertIsNone(math["task"]["input"]["data"].get("difficulty"))

    def test_sdk_file_and_row_inputs_reach_same_normalization_boundary(self):
        package = self.package("pubmedqa")
        row = {"QUESTION": "Question", "CONTEXTS": ["Context"], "final_decision": "yes"}
        client = object.__new__(UEnvClient)
        client.registry = SchemaRegistry.bundled()
        client.index = {}
        client.prepare = lambda run, samples, **options: list(samples)
        run = {
            "dataset_package": {
                key: package["declaration"][key] for key in ("id", "version")
            }
        }
        options = {
            "package_directory": ROOT / "packages/datasets/pubmedqa",
            "dataset": {
                "id": "test",
                "revision": "fixed",
                "split": "test",
                "subset": "",
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.json"
            path.write_text(json.dumps({"123": row}), encoding="utf-8")
            by_file = client.prepare_raw(run, path, **options)
            by_rows = client.prepare_raw(run, [{**row, "id": "123"}], **options)
        self.assertEqual(by_file, by_rows)

    def test_dscodebench_prepares_private_files_without_exposing_answers(self):
        import hashlib

        package = self.package("dscodebench")
        plan = {
            "setup_argv": [],
            "test_argv": [],
            "cwd": "/workspace",
            "timeout_ms": 120000,
        }
        source = {
            "problem_id": "ds-test",
            "library": "stdlib",
            "code_problem": "Implement an increment.",
            "ground_truth_code": "def solve(x):\n    return x + 1\n",
            "test_script": "def test_case_input_generator(n):\n    return list(range(n))\n",
        }
        files = {}

        def upload(path, *, media_type):
            data = Path(path).read_bytes()
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            reference = {
                "uri": "uenv-file://" + digest,
                "digest": digest,
                "size_bytes": len(data),
                "media_type": media_type,
            }
            files[digest] = data
            return reference

        result = self.normalize(package, [{**source, "evaluation_plan": plan}], upload_file=upload)[0]
        private = result["private_data"]["data"]
        self.assertEqual(
            files[private["tests"]["digest"]].decode(), source["test_script"]
        )
        self.assertEqual(
            files[private["reference_solution"]["digest"]].decode(),
            source["ground_truth_code"],
        )
        self.assertEqual(private["num_tests"], 200)
        self.assertEqual(private["test_seed"], 42)
        self.assertEqual(result["task"]["input"]["data"]["entry_point"], "")
        self.assertNotIn("ground_truth_code", result["task"]["input"]["data"])
        self.assertNotIn(source["ground_truth_code"], json.dumps(result["task"]))
        self.assertEqual(private["evaluation_plan"], plan)
        with self.assertRaisesRegex(ValueError, "TEST_ARGV"):
            self.normalize(package, [{**source, "evaluation_plan": {**plan, "test_argv": ["ignored"]}}], upload_file=upload)
        with self.assertRaisesRegex(ValueError, "CONFLICTING_SOURCE_FIELDS"):
            self.normalize(package, [{**source, "tests": {}}], upload_file=upload)
        self.assertEqual(len(files), 2)

    def test_gsm8k_verl_preparation_preserves_prompt_and_private_answer(self):
        package = self.package("gsm8k")
        source = {
            "data_source": "gsm8k",
            "prompt": [
                {"role": "system", "content": "System instruction"},
                {"role": "user", "content": "  What is 1 + 1?  "},
            ],
            "reward_model": {"style": "rule", "ground_truth": "2"},
            "extra_info": {"solution": "Private reasoning is not model input."},
        }
        run = {"agent": {"config": {"data": {"system_prompt": "System instruction"}}}}
        sample = self.normalize(package, [source], run_spec=run)[0]
        self.assertEqual(len(sample["task"]["sample_id"]), 64)
        self.assertEqual(
            sample["task"]["input"]["data"]["instruction"],
            source["prompt"][1]["content"],
        )
        self.assertEqual(sample["private_data"]["data"]["answer"], "2")
        self.assertNotIn("Private reasoning", json.dumps(sample["task"]))
        self.assertNotIn("system_prompt", sample["task"]["input"]["data"])
        with self.assertRaisesRegex(ValueError, "DIFFERS_FROM_RUNSPEC"):
            self.normalize(package, [source], run_spec={"agent": {"config": {"data": {"system_prompt": "different"}}}})
        with self.assertRaisesRegex(ValueError, "SYSTEM_AND_USER"):
            self.normalize(package, [{**source, "prompt": source["prompt"] + [{"role": "assistant", "content": "2"}]}], run_spec=run)
        with self.assertRaisesRegex(ValueError, "VERL_SOURCE_FIELDS"):
            self.normalize(package, [{**source, "answer": "3"}], run_spec=run)


if __name__ == "__main__":
    unittest.main()
