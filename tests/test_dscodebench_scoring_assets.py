"""Offline resources retain the SDK artifact boundary and scoring isolation."""
import hashlib
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/dscodebench")
from dscodebench.dataset_adapter import DscodebenchAdapter
from dscodebench.scorer import DscodebenchScorer


class ScoringAssetTests(unittest.TestCase):
    def artifact(self, raw=b"trusted offline input"):
        sha = hashlib.sha256(raw).hexdigest()
        return dict(uri="uenv-hub-file://sha256:" + sha, digest="sha256:" + sha,
                    size_bytes=len(raw), media_type="application/octet-stream")

    def row(self, **extra):
        return dict(problem_id="arbitrary_problem", library="numpy", code_problem="solve",
                    test_script=self.artifact(), ground_truth_code=self.artifact(), **extra)

    def test_path_upload_and_existing_reference_preserve_binary_and_source(self):
        uploads = []
        def upload(path, **options):
            raw = Path(path).read_bytes()
            uploads.append((raw, options))
            return self.artifact(raw)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "offline.bin"
            path.write_bytes(b"\x00\xfftrusted resource")
            reference = self.artifact()
            row = self.row(scoring_assets=[str(path), reference])
            sample = DscodebenchAdapter().bind_preparation(upload_file=upload).normalize(row)
            self.assertEqual(uploads, [(path.read_bytes(), {"media_type": "application/octet-stream"})])
            self.assertEqual(sample.private_data.scoring_assets[0], self.artifact(path.read_bytes()))
            sample.private_data.scoring_assets[1]["size_bytes"] = 99
            self.assertEqual(reference["size_bytes"], len(b"trusted offline input"))
            self.assertNotIn("scoring_assets", sample.input.model_dump())

    def test_missing_assets_default_empty_and_invalid_material_is_rejected(self):
        self.assertEqual(DscodebenchAdapter().normalize(self.row()).private_data.scoring_assets, [])
        with self.assertRaises(TypeError):
            DscodebenchAdapter().normalize(self.row(scoring_assets=[42]))
        with self.assertRaises(Exception):
            DscodebenchAdapter().normalize(self.row(scoring_assets=[{"uri": "unvalidated"}]))

    def test_resources_are_staged_before_setup_in_each_fresh_scoring_workspace(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                workspace = Mock()
                workspace.run.return_value = dict(exit_code=0, stdout=b"", stderr=b"")
                factory = Mock()
                factory.return_value.__enter__ = Mock(return_value=workspace)
                factory.return_value.__exit__ = Mock(return_value=False)
                artifact = self.artifact()
                copy = Mock(side_effect=ValueError("ARTIFACT_DIGEST_MISMATCH")) if failure else Mock(side_effect=lambda reference, output: output.write(b"trusted offline input"))
                scorer = DscodebenchScorer(workspace=Mock(), workspace_factory=factory,
                                          read_artifact=Mock(), copy_artifact=copy, read_trajectory=Mock())
                scorer.create_workspace = factory
                scorer._deadline = time.monotonic() + 60
                scorer._input_directory = None
                scorer._scoring_assets = [artifact]
                scorer._plan = dict(setup_argv=[["prepare", "asset-" + artifact["digest"][7:]]], cwd="/workspace")
                cache = tempfile.TemporaryDirectory()
                self.addCleanup(cache.cleanup)
                scorer._asset_directory = Path(cache.name)
                if failure:
                    with self.assertRaisesRegex(ValueError, "ARTIFACT_DIGEST_MISMATCH"):
                        scorer._run_program(argv=["score"], files={})
                    workspace.run.assert_not_called()
                else:
                    # A fresh workspace has no author-created directories.
                    # Model the real Workspace write contract, rather than
                    # letting a mock silently accept a missing parent path.
                    with tempfile.TemporaryDirectory() as directory:
                        def write(path, content):
                            destination = Path(directory) / path
                            self.assertEqual(destination.parent, Path(directory))
                            destination.write_bytes(content)
                        workspace.write_file.side_effect = write
                        scorer._run_program(argv=["score"], files={})
                        self.assertEqual((Path(directory) / ("asset-" + artifact["digest"][7:])).read_bytes(), b"trusted offline input")
                    workspace.write_file.assert_called_once_with("asset-" + artifact["digest"][7:], b"trusted offline input")
                    self.assertEqual([c.args[0] for c in workspace.run.call_args_list], [["prepare", "asset-" + artifact["digest"][7:]], ["score"]])
                factory.return_value.__exit__.assert_called_once()

    def test_assets_are_read_once_and_isolated_from_each_program_mutation(self):
        artifact = self.artifact()
        reads, staged = [], []
        def copy(reference, output):
            reads.append(reference)
            output.write(b"trusted offline input")
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "private"
            cache.mkdir()
            scorer = DscodebenchScorer(workspace=Mock(), workspace_factory=Mock(),
                                      read_artifact=Mock(), copy_artifact=copy, read_trajectory=Mock())
            scorer._deadline = time.monotonic() + 60
            scorer._input_directory = None
            scorer._scoring_assets = [artifact]
            scorer._asset_directory = cache
            scorer._plan = dict(setup_argv=[], cwd="/workspace")
            for stage in ("reference", "candidate", "compare"):
                sandbox = Mock()
                sandbox.__enter__ = Mock(return_value=sandbox)
                sandbox.__exit__ = Mock(return_value=False)
                scorer.create_workspace = Mock(return_value=sandbox)
                def write(name, value):
                    staged.append((stage, value))
                    # This is a sandbox's independent mutable copy.
                    changed = bytearray(value)
                    changed[0] = 0
                sandbox.write_file.side_effect = write
                sandbox.run.return_value = dict(exit_code=0, stdout=b"", stderr=b"")
                scorer._run_program(argv=[stage], files={})
            self.assertEqual(reads, [artifact])
            self.assertEqual(staged, [(stage, b"trusted offline input") for stage in ("reference", "candidate", "compare")])
            scorer._read_artifact.assert_not_called()


if __name__ == "__main__":
    unittest.main()
