"""Publication tests use real wheels; runtime imports happen in fresh processes."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from uenv.sdk.package_release import build_release, install_release, verify_release

ROOT = Path(__file__).resolve().parents[3]


class PackageReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.release = cls.root / "release"
        cls.component = build_release(ROOT / "packages/datasets/gsm8k", cls.release)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_real_wheel_can_load_without_any_author_declaration(self):
        installed = install_release(self.release, self.root / "cache", self.component)
        self.assertFalse((installed / "dataset.yaml").exists())
        self.assertFalse((installed / "pyproject.toml").exists())
        self.assertFalse((installed / "src").exists())
        script = """
from uenv.sdk.package_release import load_release
import json,sys
p=load_release(sys.argv[1],json.loads(sys.argv[2]))
assert p['environment'].__name__ == 'Gsm8kEnvironment'
assert p['scorer'].__name__ == 'Gsm8kScorer'
assert p['input_model'](instruction='hello').instruction == 'hello'
"""
        result = subprocess.run([sys.executable, "-c", script, str(installed), json.dumps(self.component)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(install_release(self.release, self.root / "cache", self.component), installed)

    def test_cached_wheel_tampering_is_rejected_before_import(self):
        installed = install_release(self.release, self.root / "corrupt-cache", self.component)
        wheel = next((installed / "code").glob("*.whl"))
        wheel.chmod(0o644)  # Simulate an administrator or disk fault altering cached bytes.
        wheel.write_bytes(wheel.read_bytes() + b"corruption")
        with self.assertRaisesRegex(ValueError, "INTEGRITY"):
            install_release(self.release, self.root / "corrupt-cache", self.component)

    def test_manifest_identity_and_reference_escape_are_rejected(self):
        changed = deepcopy(self.component)
        changed["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(ValueError, "IDENTITY"):
            verify_release(self.release, changed)
        from uenv.sdk.package_release import _relative
        for value in ("../hidden", "/absolute", "x/../hidden", "x\\hidden", "x//hidden"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _relative(value)

    def test_publication_never_overwrites_and_is_reproducible(self):
        with self.assertRaises(FileExistsError):
            build_release(ROOT / "packages/datasets/gsm8k", self.release)
        component = build_release(ROOT / "packages/datasets/gsm8k", self.root / "rebuilt")
        self.assertEqual(component, self.component)


if __name__ == "__main__":
    unittest.main()
