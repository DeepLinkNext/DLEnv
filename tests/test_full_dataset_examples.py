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
        cls.trainer = module(ROOT / "examples/verl/train.py")

    def test_configure_output_executes_evaluation_and_training_with_fixed_identity(self):
        from uenv.sdk.data_publication import build_dataset_release, publish_dataset_release
        from uenv.sdk.package_release import build_release
        from uenv.sdk.package_loader import load_yaml
        from tests.dataset_fixtures import publication_hub
        hub_binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not hub_binary.is_file():
            self.skipTest("Requires actual Hub binary")
        example = self.example
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = ROOT / "tests/fixtures/manual_examples/datasets/gsm8k"
            identity = load_yaml(fixture / "dataset-ref.json")
            snapshot = build_dataset_release(ROOT / "packages/datasets/gsm8k", identity, fixture / "source.jsonl", root / "splits/test/bundle")
            agent = build_release(ROOT / "packages/agents/plain_agent", root / "agent")
            rows = [json.loads(line) for line in (root / "splits/test/bundle/samples.jsonl").read_bytes().splitlines()]
            ids = [row["task"]["sample_id"] for row in rows]
            with publication_hub(root, hub_binary) as hub, patch("uenv.bridge.client_settings.load_client_settings", return_value=Namespace(hub=hub.origin.geturl(), server="http://localhost:1")):
                publish_dataset_release(hub, root / "splits/test/bundle")
                hub.publish_package(root / "agent", agent)
                tools = build_release(ROOT / "packages/tools/arithmetic", root / "tools")
                hub.publish_package(root / "tools", tools)
                client = Mock()
                client.prepare_hub.return_value = {"episodes":rows}
                client.evaluate_prepared.return_value = {"execution_status_counts":{"completed":len(rows)},
                    "scored_episodes":len(rows), "mean_reward":1, "score_errors":0, "episodes":len(rows)}
                manager = Mock()
                manager.__enter__ = Mock(return_value=client)
                manager.__exit__ = Mock(return_value=False)
                for purpose, command in (("training", "training-input"),):
                    with self.subTest(purpose=purpose):
                        example.write(root / "report.json", {"name":"gsm8k", "publications":{
                            "test": {"purpose":purpose, "count":len(ids), "dataset":identity}}})
                        run_path = root / (purpose + ".yaml")
                        example.configure(Namespace(prepared=root, split=identity["split"], backend="process",
                            model_endpoint="http://127.0.0.1:9000/v1", model_id="test", credential_ref="", image=None, output=run_path))
                        configured = load_yaml(run_path)
                        self.assertNotIn("dataset_package", configured)
                        self.assertEqual(configured["dataset"], identity)
                        from uenv.bridge.client import resolve_hub_run
                        resolved_gsm8k, _ = resolve_hub_run(configured, hub)
                        self.assertEqual([t["name"] for t in resolved_gsm8k["tools"]], ["add", "subtract", "multiply", "divide"])
                        self.assertEqual(resolved_gsm8k["tools"][2]["config"]["data"], {})
                        if purpose == "evaluation":
                            from uenv.bridge.client import resolve_hub_run
                            collect = load_yaml(ROOT / "examples/quickstart/collect-tools.yaml")
                            collect["dataset"] = configured["dataset"]
                            collect["model"] = configured["model"]
                            resolved, _ = resolve_hub_run(collect, hub)
                            self.assertEqual([t["name"] for t in resolved["tools"]], ["add", "multiply"])
                        args = Namespace(command=command, prepared=root, split=identity["split"], run=run_path, output=root / purpose, page_size=100, batch_size=10, timeout=600, seed=0)
                        with patch("uenv.bridge.UEnvClient", return_value=manager):
                            example.execute(args)
                        submitted = client.prepare_hub.call_args.args[0]
                        self.assertNotIn("dataset_package", submitted)
                        self.assertEqual(submitted["dataset"]["sample_ids"], ids)
                        self.assertEqual(example.read(args.output / "summary.json")["samples"], len(ids))
                        if purpose == "training":
                            self.assertEqual([json.loads(line) for line in (args.output / "samples.jsonl").read_text().splitlines()], rows)
                        configured["dataset"]["revision"] = "changed"
                        example.write(run_path, configured)
                        args.output = root / (purpose + "-bad")
                        with patch("uenv.sdk.hub.HubClient") as network, self.assertRaises(ValueError):
                            example.execute(args)
                        network.assert_not_called()
                        self.assertFalse(args.output.exists())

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

    def test_full_paging_beyond_hub_default_and_last_page(self):
        ids = [str(i) for i in range(7473)]
        chunks = list(self.example.pages(ids, 1000))
        self.assertEqual([x for chunk in chunks for x in chunk], ids)
        self.assertEqual(len(chunks[-1]), 473)
        for size in (0, -1, 1001):
            with self.assertRaises(ValueError):
                list(self.example.pages(ids, size))

    def test_training_epochs_visit_all_rows_once_per_epoch(self):
        rows = [{"task": {"sample_id": str(i)}} for i in range(7473)]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "samples.jsonl"
            path.write_text("\n".join(json.dumps(row) for row in rows))
            batches = list(self.trainer.sample_batches(path, 32, epochs=2))
            self.assertEqual([x for batch in batches for x in batch], rows * 2)
            self.assertEqual(len(batches[-1]), 17)
            self.assertEqual([x for b in self.trainer.sample_batches(path, 32) for x in b], rows)
            with self.assertRaises(ValueError):
                list(self.trainer.sample_batches(path, 32, epochs=0))
            with self.assertRaises(ValueError):
                list(self.trainer.sample_batches(path, 32, epochs=1, steps=1))

    def test_training_reader_streams_and_fixed_step_mode_cycles(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "samples.jsonl"
            path.write_text('1\n2\n3\n')
            self.assertEqual(list(self.trainer.sample_batches(path, 2, steps=3)), [[1, 2], [3, 1], [2, 3]])
            path.write_text('1\n2\ninvalid-json\n')
            source = self.trainer.sample_batches(path, 2)
            # A later invalid row must not be eagerly read before the first batch.
            self.assertEqual(next(source), [1, 2])
            with self.assertRaises(json.JSONDecodeError):
                next(source)
            path.write_text('\n')
            with self.assertRaisesRegex(ValueError, 'Nonempty'):
                next(self.trainer.sample_batches(path, 2))

    def test_changed_raw_source_fails_before_preparation(self):
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp)
            (raw / "train.json").write_bytes(b"[]")
            spec = {"files": [{"path": "train.json", "size_bytes": 2, "sha256": self.example.sha(raw / "train.json")}]}
            self.example.check_sources(spec, raw)
            (raw / "train.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "changed"):
                self.example.check_sources(spec, raw)

    def test_standard_evaluation_wait_submits_full_split_including_tail(self):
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
                    {"task": {"sample_id": str(i)}} for i in range(1319)]}
            def submit_prepared(self, chunk):
                calls.extend(e["task"]["sample_id"] for e in chunk["episodes"])
            def iter_results(self, chunk, **kwargs):
                for episode in chunk["episodes"]:
                    yield {"execution_status": "completed", "score": {"status": "ok", "reward": 1}}
            def evaluate_prepared(self, prepared, **kwargs):
                return evaluate_prepared(self, prepared, **kwargs)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "evaluation.yaml").write_text('{"dataset": {}}')
            with patch("uenv.bridge.cli.UEnvClient", Client), patch("uenv.bridge.cli.load_client_settings", return_value=Namespace(server="http://unused", hub="http://unused")):
                result = main(["--run", str(root / "evaluation.yaml"), "--wait", "--output", str(root / "results.jsonl")])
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
