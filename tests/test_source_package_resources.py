"""Source metadata and training resources work without a source checkout or examples."""
import hashlib
from importlib.resources import files
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import patch
from uenv.sdk.source_files import download
from uenv.bridge.integrations.verl.configuration import export_templates, agent_loop_path
from uenv.bridge.integrations.verl import jobs

class SourceResourcesTests(unittest.TestCase):
    def test_source_version_is_owned_by_dataset_package(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError, "not declared"):
                download(Path(d), files("scitab").joinpath("sources"), "v2")

    def test_pubmedqa_prepares_all_original_folds_from_package_resources(self):
        from pubmedqa import prepare_source
        official = json.loads(files("pubmedqa").joinpath("sources/official-splits.json").read_text())
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            rows = {i: {"original": i} for i in set(official["test"]).union(*(set(s) for f in official["folds"].values() for s in f.values()))}
            (root / "ori_pqal.json").write_text(json.dumps(rows))
            # Only source-file integrity is isolated; the real official fold membership is exercised.
            spec = json.loads(files("pubmedqa").joinpath("sources/source.json").read_text())
            payload = (root / "ori_pqal.json").read_bytes()
            spec["files"] = [{"path": "ori_pqal.json", "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}]
            resources = root / "resources"; resources.mkdir()
            (resources / "source.json").write_text(json.dumps(spec))
            (resources / "official-splits.json").write_text(json.dumps(official))
            with patch.object(prepare_source, "files", return_value=root):
                # Traversable source layout is the same in an installed wheel.
                resources.rename(root / "sources")
                prepare_source.prepare(root)
            self.assertEqual(len(json.loads((root / "test.json").read_text())), 500)
            for fold in range(10):
                self.assertEqual(len(json.loads((root / f"fold{fold}-train.json").read_text())), 450)
                self.assertEqual(len(json.loads((root / f"fold{fold}-dev.json").read_text())), 50)

    def test_native_and_managed_recipes_need_no_release_or_examples_directory(self):
        import yaml
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            settings={"release_directory": str(root / "does-not-exist")}
            out=export_templates(root / "config")
            self.assertEqual({p.name for p in out.iterdir()}, {"verl_sync.yaml", "verl_async.yaml"})
            moved = root / "moved-config"
            out.rename(moved)
            out = moved
            for mode in ("sync", "async"):
                native=yaml.safe_load((out / f"verl_{mode}.yaml").read_text())
                managed=jobs.template(settings, mode)
                loop=native["actor_rollout_ref"]["rollout"]["agent"]["agent_loop_config_path"]
                self.assertTrue(Path(loop).is_file())
                self.assertNotIn(out, Path(loop).parents)
                self.assertEqual(native, managed)
                self.assertEqual(yaml.safe_load(Path(loop).read_text()),
                    [{"name": "uenv", "_target_": "uenv.bridge.integrations.verl.agent_loop.UEnvAgentLoop"}])
                self.assertEqual(native["data"],managed["data"])
                self.assertEqual(native["algorithm"],managed["algorithm"])
            with self.assertRaises(FileExistsError):export_templates(out)

    def test_shipped_training_configs_are_ready_without_export(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        for mode in ("sync", "async"):
            ready = yaml.safe_load((root / "training-config" / f"verl_{mode}.yaml").read_text())
            packaged = yaml.safe_load(files("uenv.bridge.integrations.verl").joinpath("recipes", f"verl_{mode}.yaml").read_text())
            self.assertEqual(ready, packaged)
        with tempfile.TemporaryDirectory() as d:
            result = subprocess.run([sys.executable, "-m", "uenv.bridge.integrations.verl.configuration",
                                     "--agent-loop-path"], cwd=d, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), agent_loop_path())
            self.assertTrue(Path(result.stdout.strip()).is_file())
            self.assertEqual(list(Path(d).iterdir()), [])
