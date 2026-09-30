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
        self.assertFalse((installed / "package.yaml").exists())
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


    def test_hub_catalog_uses_declared_roles_and_validates_paging(self):
        from unittest.mock import patch
        from uenv.sdk.hub import HubClient

        manifest, *_ = verify_release(self.release, self.component)
        client = HubClient("http://127.0.0.1:1")
        page = {"releases": [manifest], "next_offset": 8}
        with patch.object(client, "_json", return_value=page) as read:
            self.assertEqual(client.list_packages(role="dataset", offset=7, limit=1), page)
            read.assert_called_once_with("/packages/list", {
                "role": "dataset", "search": "", "offset": 7, "limit": 1,
            })
            with self.assertRaisesRegex(ValueError, "role mismatch"):
                client.list_packages(role="agent", offset=7, limit=1)
        for invalid in ({"releases": [manifest, manifest]},
                        {"releases": [manifest], "next_offset": 9},
                        {"releases": [], "next_offset": 7}):
            with self.subTest(page=invalid), patch.object(client, "_json", return_value=invalid):
                with self.assertRaises(ValueError):
                    client.list_packages(role="dataset", offset=7, limit=2)

    def test_hub_source_read_keeps_fixed_release_and_missing_is_explicit(self):
        from unittest.mock import patch
        from uenv.sdk.hub import HubClient
        from uenv.sdk.package_release import SOURCE_MEDIA_TYPE
        import shutil

        manifest, *_ = verify_release(self.release, self.component)
        source = next(ref for ref in manifest["artifacts"] if ref["media_type"] == SOURCE_MEDIA_TYPE)
        client = HubClient("http://127.0.0.1:1")
        def read_file(query, destination):
            self.assertEqual(query, {"package": self.component, "artifact": source})
            shutil.copyfile(self.release / source["uri"], destination)
        with patch.object(client, "package", return_value=(manifest, self.component)), \
             patch.object(client, "_download", side_effect=read_file):
            result = client.package_sources(self.component)
        self.assertEqual(result["component"], self.component)
        self.assertIn("package.yaml", result["files"])
        old = deepcopy(manifest)
        old["artifacts"] = [ref for ref in old["artifacts"] if ref["media_type"] != SOURCE_MEDIA_TYPE]
        with patch.object(client, "package", return_value=(old, self.component)), \
             patch.object(client, "_download") as download:
            with self.assertRaisesRegex(FileNotFoundError, "PACKAGE_SOURCE_UNAVAILABLE"):
                client.package_sources(self.component)
            download.assert_not_called()


class SourceArchiveTests(unittest.TestCase):
    def test_archive_is_reproducible_and_excludes_private_files(self):
        from uenv.sdk.package_release import write_source_archive, read_source_archive
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=root/"source"; source.mkdir()
            (source/"module.py").write_text("VALUE=1\n")
            (source/".env").write_text("API_KEY=secret")
            (source/"cert.key").write_text("private key")
            (source/"__pycache__").mkdir(); (source/"__pycache__/junk.pyc").write_bytes(b"cache")
            write_source_archive(source,root/"one.zip"); write_source_archive(source,root/"two.zip")
            self.assertEqual((root/"one.zip").read_bytes(),(root/"two.zip").read_bytes())
            self.assertEqual(read_source_archive(root/"one.zip"),{"module.py":"VALUE=1\n"})
            (source/"outside").symlink_to(root/"one.zip")
            with self.assertRaisesRegex(ValueError,"SYMLINK"):
                write_source_archive(source,root/"bad.zip")

    def test_unsafe_or_duplicate_binary_members_are_rejected(self):
        import io, warnings, zipfile
        from uenv.sdk.package_release import read_source_archive
        for names in [("../escape",),("same.bin","same.bin"),("/absolute",),("a\\b",)]:
            with self.subTest(names=names), warnings.catch_warnings():
                warnings.simplefilter("ignore",UserWarning)
                data=io.BytesIO()
                with zipfile.ZipFile(data,"w") as archive:
                    for name in names: archive.writestr(name,b"\xff")
                data.seek(0)
                with self.assertRaises(ValueError): read_source_archive(data)

    def test_wheel_is_built_from_the_archived_input_not_mutating_checkout(self):
        import shutil, zipfile
        from unittest.mock import patch
        from uenv.sdk import package_release
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=root/"source"
            shutil.copytree(ROOT/"packages/agents/plain_agent",source)
            original=package_release.write_source_archive
            def snapshot_then_change(source_dir,destination):
                original(source_dir,destination)
                (source/"agent.yaml").write_text("deliberately: invalid")
            with patch.object(package_release,"write_source_archive",side_effect=snapshot_then_change):
                component=build_release(source,root/"release")
            manifest=json.loads((root/"release/manifest.json").read_bytes())
            self.assertEqual(manifest["id"],component["id"])
            with zipfile.ZipFile(root/"release/source.zip") as archive:
                self.assertNotIn(b"deliberately",archive.read("agent.yaml"))
            self.assertFalse((root/"release/.source").exists())


if __name__ == "__main__":
    unittest.main()
