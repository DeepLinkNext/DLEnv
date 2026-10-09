"""Verify dataset use restrictions, complete paging and training coverage."""
import importlib.util
import json
import hashlib
from uenv.sdk.source_files import check_sources
import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from unittest.mock import Mock, patch
from argparse import Namespace

ROOT = Path(__file__).resolve().parents[1]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


class FullDatasetExamplesTests(unittest.TestCase):


    def test_gsm8k_adapter_reads_official_jsonl_without_conversion(self):
        from uenv.sdk.package_loader import load_package
        adapter = load_package(ROOT / "packages/datasets/gsm8k")["adapter"]
        rows = [{"question": "2+3?", "answer": "#### 5"}, {"question": "6*7?", "answer": "#### 42"}]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "test.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            loaded = list(adapter.read_rows(path))
            self.assertEqual(loaded, rows)
            normalizer = adapter()
            samples = [normalizer.normalize(row) for row in loaded]
            self.assertEqual([sample.sample_id for sample in samples], ["0", "1"])
            self.assertEqual([sample.private_data.answer for sample in samples], ["5", "42"])

    def test_every_integrated_dataset_and_only_real_training_partitions(self):
        names = {p.parent.name for p in (ROOT / "packages/datasets").glob("*/package.yaml")}
        actual = {p.parts[-3] for p in (ROOT / "packages/datasets").glob("*/src/*/sources/source.json")}
        self.assertEqual(names, actual)
        training = set()
        for name in names:
            spec = json.loads((ROOT / "packages/datasets" / name / "src" / name / "sources/source.json").read_bytes())
            purposes = {item["purpose"] for item in spec["splits"].values()}
            if "training" in purposes:
                training.add(name)
            self.assertEqual((ROOT / "examples/datasets" / name / "train.yaml").exists(), "training" in purposes)
            self.assertEqual((ROOT / "examples/datasets" / name / "evaluation.yaml").exists(), "evaluation" in purposes)
        self.assertEqual(training, {"gsm8k", "pubmedqa", "swe_smith"})

    def test_pubmed_official_folds_are_disjoint_and_complete(self):
        official = json.loads((ROOT / "packages/datasets/pubmedqa/src/pubmedqa/sources/official-splits.json").read_bytes())
        test = set(official["test"])
        self.assertEqual(len(test), 500)
        dev_sets = []
        for fold in official["folds"].values():
            train, dev = set(fold["train"]), set(fold["dev"])
            self.assertEqual((len(train), len(dev)), (450, 50))
            self.assertFalse(train & dev or train & test or dev & test)
            self.assertEqual(len(train | dev | test), 1000)
            dev_sets.append(dev)
        self.assertEqual(len(set.union(*dev_sets)), 500)
        self.assertEqual(sum(map(len, dev_sets)), 500)


    def test_changed_raw_source_fails_before_preparation(self):
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp)
            (raw / "train.json").write_bytes(b"[]")
            spec = {"files": [{"path": "train.json", "size_bytes": 2, "sha256": hashlib.sha256((raw / "train.json").read_bytes()).hexdigest()}]}
            check_sources(spec, raw)
            (raw / "train.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "changed"):
                check_sources(spec, raw)

    def test_direct_evaluation_wait_submits_full_split_including_tail(self):
        from uenv.bridge.cli import main
        from uenv.bridge.evaluation import evaluate_prepared
        calls = []
        class Client:
            registry = Mock()
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def prepare_hub(self, *args, **kwargs):
                return {"run_spec": {"run_id": "full-test"}, "batch_id": "full-test", "episodes": [
                    {"episode_id":str(i),"task": {"sample_id": str(i),"dataset":{}}} for i in range(1319)]}
            def submit_prepared(self, chunk):
                calls.extend(e["task"]["sample_id"] for e in chunk["episodes"])
            def results(self, run_id, after_sequence=0):
                for i in range(after_sequence, len(calls)):
                    yield {"sequence":i+1,"result":{"episode_id":calls[i],"run_id":run_id,
                        "sample_id":calls[i],"dataset":{},"execution_status":"completed",
                        "score":{"status":"ok","reward":1}}}
            def evaluate_prepared(self, prepared, **kwargs):
                return evaluate_prepared(self, prepared, **kwargs)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "evaluation.yaml").write_text('{"dataset": {}}')
            with patch("uenv.bridge.cli.UEnvClient", Client), patch("uenv.bridge.cli.load_client_settings", return_value=Namespace(server="http://unused", hub="http://unused")):
                result = main(["--direct", "--run", str(root / "evaluation.yaml"), "--wait", "--output", str(root / "results.jsonl")])
            self.assertEqual(result, 0)
            self.assertEqual(calls, [str(i) for i in range(1319)])
            self.assertEqual(len((root / "results.jsonl").read_text().splitlines()), 1319)



if __name__ == "__main__":
    unittest.main()
