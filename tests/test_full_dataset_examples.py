"""Verify dataset use restrictions, complete paging and training coverage."""
import importlib.util
import json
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
    @classmethod
    def setUpClass(cls):
        cls.example = module(ROOT / "examples/datasets/full_dataset.py")

    def test_configure_training_uses_published_dataset_identity(self):
        from uenv.sdk.package_loader import load_yaml
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            identity = {"id":"full-gsm8k", "revision":"sha256:"+"1"*64, "split":"train", "subset":""}
            self.example.write(root / "report.json", {"name":"gsm8k", "publications":{
                "train": {"purpose":"training", "count":7473, "dataset":identity}}})
            run_path = root / "train.yaml"
            with patch("uenv.bridge.client_settings.load_client_settings",return_value=Namespace(hub="http://localhost:19120")), patch("uenv.bridge.client.resolve_hub_run") as resolve:
                self.example.configure(Namespace(prepared=root, split="train", backend="process",
                    model_endpoint="http://127.0.0.1:9000/v1", model_id="test", credential_ref="", image=None, output=run_path))
            resolve.assert_called_once()
            configured = load_yaml(run_path)
            self.assertEqual(configured["dataset"], identity)
            self.assertEqual(configured["purpose"], "training")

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
        actual = {p.parent.name for p in (ROOT / "examples/datasets").glob("*/source.json")}
        self.assertEqual(names, actual)
        training = set()
        for name in names:
            spec = self.example.read(ROOT / "examples/datasets" / name / "source.json")
            purposes = {item["purpose"] for item in spec["splits"].values()}
            if "training" in purposes:
                training.add(name)
            self.assertEqual((ROOT / "examples/datasets" / name / "train.yaml").exists(), "training" in purposes)
            self.assertEqual((ROOT / "examples/datasets" / name / "evaluation.yaml").exists(), "evaluation" in purposes)
        self.assertEqual(training, {"gsm8k", "pubmedqa", "swe_smith"})

    def test_pubmed_official_folds_are_disjoint_and_complete(self):
        official = self.example.read(ROOT / "examples/datasets/pubmedqa/official-splits.json")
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

    def test_training_rejects_evaluation_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.example.write(root / "report.json", {"publications": {"test": {
                "purpose": "evaluation", "count": 1, "dataset": {"split": "test", "subset": ""}}}})
            with self.assertRaisesRegex(ValueError, "not training"):
                self.example.selection(root, "test", "training")

    def test_changed_raw_source_fails_before_preparation(self):
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp)
            (raw / "train.json").write_bytes(b"[]")
            spec = {"files": [{"path": "train.json", "size_bytes": 2, "sha256": self.example.sha(raw / "train.json")}]}
            self.example.check_sources(spec, raw)
            (raw / "train.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "changed"):
                self.example.check_sources(spec, raw)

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

    def test_swe_runtime_mapping_is_published_and_missing_images_block_configuration(self):
        example = self.example
        generate = module(ROOT / "tests/fixtures/manual_examples/scripts/make_swe_demo.py").create
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            row = generate(root / "raw", "verified")
            # This synthetic image identity is only a schema-test fixture; no image is pulled.
            runtime = {"image": "example.invalid/fixture@sha256:" + "a" * 64}
            source = root / "raw/source.jsonl"
            spec = {"name": "swe_verified", "requires_sample_runtime": True, "files": [{"path": "source.jsonl", "sha256": example.sha(source), "size_bytes": source.stat().st_size, "records": 1, "partition": "test"}], "partitions": {"test": 1}, "splits": {"test": {"purpose": "evaluation", "count": 1, "split": "test", "subset": ""}}, "raw_count": 1, "accepted_count": 1}
            # Fixture attachment is supplied by the real Adapter via a local upload callback.
            # make_swe_demo supplies a digest ref, so remove its repository attachment for this
            # image-based variant; production full SWE rows also rely on image repositories.
            row["runtime_assets"] = []
            source.write_text(json.dumps(row) + "\n")
            spec["files"][0].update(sha256=example.sha(source), size_bytes=source.stat().st_size)
            (root / "examples/swe_verified").mkdir(parents=True)
            example.write(root / "examples/swe_verified/source.json", spec)
            args = Namespace(name="swe_verified", raw=root / "raw", output=root / "without-image", runtime_map=None)
            def prepare_in_fresh_process():
                # The package loader deliberately rejects cached imports from another copy.
                command = [sys.executable, "-c", "import importlib.util,sys; from pathlib import Path; s=importlib.util.spec_from_file_location('full_example',sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); m.HERE=Path(sys.argv[2]); sys.argv=[sys.argv[0],*sys.argv[3:]]; m.main()", str(ROOT / "examples/datasets/full_dataset.py"), str(root / "examples"), "prepare", "--name", args.name, "--raw", str(args.raw), "--output", str(args.output)]
                if args.runtime_map:
                    command.extend(["--runtime-map", str(args.runtime_map)])
                subprocess.run(command, check=True, capture_output=True, text=True)
            with patch.object(example, "HERE", root / "examples"):
                prepare_in_fresh_process()
                report = example.read(args.output / "report.json")
                self.assertEqual(report["missing_runtime_count"], 1)
                with self.assertRaisesRegex(ValueError, "per-sample fixed images"):
                    example.configure(Namespace(prepared=args.output, split="test", backend="docker"))
                args.runtime_map = root / "runtime-map.json"
                example.write(args.runtime_map, {"test/" + row["instance_id"]: runtime})
                args.output = root / "with-image"
                prepare_in_fresh_process()
            report = example.read(args.output / "report.json")
            self.assertEqual((report["bound_runtime_count"], report["missing_runtime_count"]), (1, 0))
            sample = json.loads((args.output / "splits/test/bundle/samples.jsonl").read_text())
            self.assertEqual(sample["task"]["runtime"], runtime)
            self.assertNotEqual(example.read(root / "without-image/splits/test/dataset.json"), example.read(root / "with-image/splits/test/dataset.json"))


if __name__ == "__main__":
    unittest.main()
