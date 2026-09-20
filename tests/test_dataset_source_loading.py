"""Source-format regressions derived from the 142 dataset field inventory.

Fixtures are constructed here; no real dataset rows or private answers are committed.
"""

from pathlib import Path
from copy import deepcopy
import json
import tempfile
import unittest
from unittest.mock import patch

from uenv.bridge import UEnvClient
from uenv.sdk import DatasetAdapter
from uenv.sdk.data_preparation import normalize_rows
from uenv.sdk.package_loader import load_package
from uenv.sdk.run_config import expand_run

ROOT = Path(__file__).resolve().parents[1]


class DatasetSourceLoading(unittest.TestCase):
    def test_swe_pro_accepts_source_list_literals_but_never_executes_them(self):
        self.package("swe_pro")
        from swe_pro.dataset_adapter import normalize_test_ids

        self.assertEqual(
            normalize_test_ids("""["test doesn't exist", 'second test']"""),
            ["test doesn't exist", "second test"],
        )
        for value in ("__import__('os').getcwd()", "{'test': 1}", "('test',)", "[1]"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_test_ids(value)

    def test_swe_source_missing_materials_are_reported_without_inventing_defaults(self):
        for name in ("swe_lite", "swe_verified", "swe_pro", "swe_smith"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(
                    ValueError,
                    "SWE_SOURCE_FIELDS_REQUIRED: base_commit"
                    + ("" if name == "swe_smith" else ", test_patch")
                ),
            ):
                self.normalize(
                    self.package(name),
                    [
                        dict(
                            instance_id="source",
                            repo="owner/repo",
                            problem_statement="Fix",
                            FAIL_TO_PASS=[],
                            PASS_TO_PASS=[],
                        )
                    ],
                )

    def test_gsm8k_publication_needs_no_run_and_does_not_import_system_configuration(
        self,
    ):
        package = self.package("gsm8k")
        source = {
            "prompt": [
                {"role": "system", "content": "Archived training instruction"},
                {"role": "user", "content": "2 + 3?"},
            ],
            "reward_model": {"ground_truth": "5"},
        }
        sample = self.normalize(package, [source])[0]
        self.assertEqual(sample["task"]["input"]["data"]["instruction"], "2 + 3?")
        self.assertEqual(sample["private_data"]["data"]["answer"], "5")
        self.assertNotIn("Archived training instruction", json.dumps(sample))
        run = {
            "agent": {
                "config": {"data": {"system_prompt": "Archived training instruction"}}
            }
        }
        self.assertEqual(self.normalize(package, [source], run_spec=run)[0], sample)
        source["prompt"][0]["content"] = {"invalid": "system text"}
        with self.assertRaisesRegex(ValueError, "SYSTEM_PROMPT_MUST_BE_TEXT"):
            self.normalize(package, [source])

    def bridge_run(self, name):
        run = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes" / name / "run_spec.json"
            ).read_text()
        )
        # This test prepares raw rows with the current source package.
        run["dataset_package"]["version"] = self.package(name)["declaration"]["version"]
        client = UEnvClient("http://localhost:1")
        self.addCleanup(client.close)
        return client, run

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
                rows,
                **options,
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
        row = {"QUESTION": "Question", "CONTEXTS": ["Context"], "final_decision": "yes"}
        client, run = self.bridge_run("pubmedqa")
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
            from tests.dataset_fixtures import install_samples
            install_samples(client, run["dataset_package"], normalize_rows(self.package("pubmedqa"), options["dataset"], [{**row,"id":"123"}]))
            by_file = client.prepare_raw(run, path, **options)
            by_rows = client.prepare_raw(run, [{**row, "id": "123"}], **options)
        self.assertEqual(by_file["run_spec"], by_rows["run_spec"])
        for key in ("task", "private_data"):
            self.assertEqual(by_file["episodes"][0][key], by_rows["episodes"][0][key])

    def test_gsm8k_raw_preparation_uses_the_expanded_run_configuration(self):
        client, expanded = self.bridge_run("gsm8k")
        expanded["agent"]["config"]["data"]["system_prompt"] = "Solve carefully."
        # An installed index fixes config schemas; the public run omits TypedConfig wrappers.
        client.index = {
            "components": [
                {
                    "component": {
                        **expanded["dataset_package"],
                        "digest": "sha256:" + "1" * 64,
                    },
                    "roles": ["environment", "scorer"],
                    "task_schemas": [
                        self.package("gsm8k")["input_model"].__schema_id__
                    ],
                    "private_schemas": [
                        self.package("gsm8k")["private_data_model"].__schema_id__
                    ],
                    "role_config_schemas": {
                        "environment": expanded["environment"]["schema_ref"],
                        "scorer": expanded["scoring"]["config"]["schema_ref"],
                    },
                },
                *[
                    {
                        "component": {
                            **expanded[role]["implementation"],
                            "digest": "sha256:" + "2" * 64,
                        },
                        "roles": [role],
                        "role_config_schemas": {
                            role: expanded[role]["config"]["schema_ref"]
                        },
                    }
                    for role in ("agent", "backend")
                ],
            ]
        }
        public = deepcopy(expanded)
        public.pop("schema_version")
        public["environment"] = public["environment"]["data"]
        public["scoring"]["config"] = public["scoring"]["config"]["data"]
        for role in ("agent", "backend"):
            public[role]["config"] = public[role]["config"]["data"]
        unchanged = deepcopy(public)
        row = {
            "prompt": [
                {"role": "system", "content": "Solve carefully."},
                {"role": "user", "content": "1 + 1?"},
            ],
            "reward_model": {"ground_truth": "2"},
        }
        options = {
            "package_directory": ROOT / "packages/datasets/gsm8k",
            "dataset": {
                "id": "test",
                "revision": "fixed",
                "split": "test",
                "subset": "",
            },
        }
        from tests.dataset_fixtures import install_samples
        install_samples(client, expanded["dataset_package"], normalize_rows(self.package("gsm8k"), options["dataset"], [row], run_spec=expanded))
        with patch("uenv.sdk.run_config.expand_run", wraps=expand_run) as expand:
            actual = client.prepare_raw(public, [row], **options)
            self.assertEqual(expand.call_count, 1)
        expected = client.prepare_raw(expanded, [row], **options)
        self.assertEqual(public, unchanged)
        self.assertEqual(actual["run_spec"], expected["run_spec"])
        for key in ("task", "private_data"):
            self.assertEqual(actual["episodes"][0][key], expected["episodes"][0][key])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rows.jsonl"
            path.write_text(json.dumps(row) + "\n", encoding="utf-8")
            from_file = client.prepare_raw(public, path, **options)
            self.assertEqual(
                from_file["episodes"][0]["task"], actual["episodes"][0]["task"]
            )
        public["agent"]["config"]["system_prompt"] = "A different instruction."
        with self.assertRaisesRegex(ValueError, "DIFFERS_FROM_RUNSPEC"):
            client.prepare_raw(public, [row], **options)

    def test_gsm8k_rejects_invalid_sample_ids_before_string_conversion(self):
        package = self.package("gsm8k")
        for sample_id in (None, [], {}, True, False, 1.5, "", " \t"):
            with (
                self.subTest(sample_id=sample_id),
                self.assertRaisesRegex(ValueError, "SAMPLE_ID"),
            ):
                self.normalize(
                    package, [{"id": sample_id, "question": "1+1?", "answer": "2"}]
                )
        with self.assertRaisesRegex(ValueError, "SAMPLE_ID"):
            self.normalize(package, [{"question": "1+1?", "answer": "2"}])
        for sample_id in (0, 123, "00123", "sample-a"):
            sample = self.normalize(
                package, [{"id": sample_id, "question": "1+1?", "answer": "2"}]
            )[0]
            self.assertEqual(sample["task"]["sample_id"], str(sample_id))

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

        result = self.normalize(
            package, [{**source, "evaluation_plan": plan}], upload_file=upload
        )[0]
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
            self.normalize(
                package,
                [{**source, "evaluation_plan": {**plan, "test_argv": ["ignored"]}}],
                upload_file=upload,
            )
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
            self.normalize(
                package,
                [source],
                run_spec={
                    "agent": {"config": {"data": {"system_prompt": "different"}}}
                },
            )
        with self.assertRaisesRegex(ValueError, "SYSTEM_AND_USER"):
            self.normalize(
                package,
                [
                    {
                        **source,
                        "prompt": source["prompt"]
                        + [{"role": "assistant", "content": "2"}],
                    }
                ],
                run_spec=run,
            )
        with self.assertRaisesRegex(ValueError, "VERL_SOURCE_FIELDS"):
            self.normalize(package, [{**source, "answer": "3"}], run_spec=run)


if __name__ == "__main__":
    unittest.main()
