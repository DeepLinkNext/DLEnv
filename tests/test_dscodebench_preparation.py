"""Pinned source repairs and the author-to-SDK preparation boundary."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/dscodebench")
from dscodebench import prepare_source
from dscodebench.dataset_adapter import DscodebenchAdapter
from dscodebench.source_repairs import repair_rows


def fixtures():
    return json.loads((ROOT / "tests/fixtures/dscodebench_source_repairs.json").read_text(encoding="utf-8"))["rows"]


class PreparationTests(unittest.TestCase):
    def test_repairs_match_validated_source_and_preserve_other_fields(self):
        rows = fixtures() + [dict(problem_id="untouched", value=123)]
        original = deepcopy(rows)
        repaired, changes = repair_rows(rows)
        self.assertEqual(rows, original)
        self.assertEqual(repaired[-1], original[-1])
        self.assertEqual(len(changes), 3)
        for before, after, change in zip(original, repaired, changes):
            differences = {key for key in before if before[key] != after[key]}
            self.assertEqual(differences, {change["field"]})
            compile(after[change["field"]], change["sample_id"], "exec")
        repaired_test = next(row["test_script"] for row in repaired if row["problem_id"] == "sklearn_71")
        self.assertEqual(hashlib.sha256(repaired_test.encode()).hexdigest(),
                         "b05f4b3f48cb41bab9fca14caad1f9f0f7ebcf7d0367741147f305ab5c094038")

    def test_changed_upstream_duplicate_or_missing_id_cannot_be_silently_repaired(self):
        modified = fixtures()
        modified[0]["test_script"] += "\n# changed upstream"
        for rows in (modified, fixtures()[:-1], fixtures() + fixtures()[:1]):
            with self.subTest(rows=len(rows)), self.assertRaisesRegex(ValueError, "DSCODEBENCH_REPAIR_SOURCE"):
                repair_rows(rows)

    def test_complete_preparation_preserves_input_and_normalizes_assets_via_sdk(self):
        rows = fixtures()
        rows += [dict(problem_id=name, test_script="def test_case_input_generator(n): return [1]*n",
                      ground_truth_code="def solve(x): return x")
                 for name in ["sklearn_65", "keras_64", "keras_61"] + [f"fixture_{i}" for i in range(994)]]
        for row in rows:
            row.update(library="numpy", code_problem="Return the input.")
        with tempfile.TemporaryDirectory() as temporary:
            source, output = Path(temporary) / "raw", Path(temporary) / "prepared"
            source.mkdir()
            raw = source / "DSCodeBench.json"
            raw.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            source_bytes = raw.read_bytes()
            hashes = {}
            for name in ("imdb.npz", "reuters.npz", "20news-bydate_py3.pkz", prepare_source.VGG_WEIGHT):
                asset = source / name
                asset.write_bytes(b"test resource " + name.encode())
                hashes[name] = prepare_source.digest(asset)
            with patch.object(prepare_source, "SOURCE_SHA", prepare_source.digest(raw)), \
                 patch.object(prepare_source, "CACHE_SHA", hashes["20news-bydate_py3.pkz"]), \
                 patch.dict(prepare_source.ASSETS, hashes):
                provenance = prepare_source.prepare(source, output)
                with self.assertRaisesRegex(ValueError, "never overwritten"):
                    prepare_source.prepare(source, output)
                # A corrupt resource must fail before exposing a publication.
                (source / "imdb.npz").write_bytes(b"corrupt")
                with self.assertRaisesRegex(ValueError, "DIGEST_MISMATCH"):
                    prepare_source.prepare(source, Path(temporary) / "rejected")
                self.assertFalse((Path(temporary) / "rejected").exists())
            prepared = [json.loads(line) for line in (output / "DSCodeBench.json").read_text().splitlines()]
            self.assertEqual(raw.read_bytes(), source_bytes)
            self.assertEqual([r["problem_id"] for r in prepared], [r["problem_id"] for r in rows])
            self.assertEqual(provenance["records"], 1000)
            self.assertEqual(len(provenance["source_changes"]), 3)
            uploads = []
            def artifact(raw):
                sha = "sha256:" + hashlib.sha256(raw).hexdigest()
                return dict(uri="uenv-hub-file://" + sha, digest=sha, size_bytes=len(raw), media_type="application/octet-stream")
            def upload(path, **kwargs):
                uploads.append(Path(path).name)
                return artifact(Path(path).read_bytes())
            adapter = DscodebenchAdapter().bind_preparation(upload_file=upload)
            for row in prepared:
                # Text artifacts are tested separately; exercise real SDK file upload here.
                normalized = dict(row, test_script=artifact(row["test_script"].encode()),
                                  ground_truth_code=artifact(row["ground_truth_code"].encode()))
                sample = adapter.normalize(normalized)
                self.assertEqual(sample.private_data.num_tests, 200)
                self.assertEqual(sample.private_data.test_seed, 42)
                self.assertEqual(sample.input.instruction, "Return the input.")
                self.assertNotIn("scoring_assets", sample.input.model_dump())
            self.assertCountEqual(uploads, ["20news-bydate_py3.pkz", "imdb.npz", "reuters.npz", prepare_source.VGG_WEIGHT + ".part0000"])
            keras = next(row for row in prepared if row["problem_id"] == "keras_61")
            self.assertEqual(keras["ground_truth_code"], next(row["ground_truth_code"] for row in rows if row["problem_id"] == "keras_61"))
            self.assertEqual(keras["evaluation_plan"]["timeout_ms"], 1800000)

    def test_vgg_weights_are_bounded_authenticated_and_reassembled_exactly(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            content = bytes(range(256))
            assets = {}
            # Small chunks exercise multiple attachment boundaries without a
            # real 553 MB fixture. The production assembler checks Keras' MD5.
            for index, offset in enumerate(range(0, len(content), 17)):
                name = prepare_source.VGG_WEIGHT + f".part{index:04d}"
                raw = content[offset:offset + 17]
                sha = hashlib.sha256(raw).hexdigest()
                (root / ("asset-" + sha)).write_bytes(raw)
                assets[name] = {"path": str(root / name), "sha256": sha}
            for name in ["20news-bydate_py3.pkz", "imdb.npz", "reuters.npz"]:
                assets[name] = {"path": name, "sha256": "f" * 64}
            rows = [{"problem_id": name} for name in ["keras_61", "keras_64", "sklearn_65"]]
            prepare_source.attach_assets(rows, assets)
            plan = rows[0]["evaluation_plan"]
            command = plan["setup_argv"][0][2].replace("/tmp/.keras/models", str(root / "cache"))
            command = command.replace("64373286793e3c8b2b4e3219cbf3544b", hashlib.md5(content).hexdigest())
            subprocess.run([__import__("sys").executable, "-c", command], cwd=root, check=True)
            target = root / "cache" / prepare_source.VGG_WEIGHT
            self.assertEqual(target.read_bytes(), content)
            (root / ("asset-" + next(iter(assets.values()))["sha256"])).write_bytes(b"corrupt")
            result = subprocess.run([__import__("sys").executable, "-c", command], cwd=root, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"DSCODEBENCH_WEIGHT_DIGEST_MISMATCH", result.stderr)

    def test_unverified_raw_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / "DSCodeBench.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "DIGEST_MISMATCH"):
                prepare_source.prepare(source, source / "output")
            self.assertFalse((source / "output").exists())


if __name__ == "__main__":
    unittest.main()
