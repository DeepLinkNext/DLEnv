"""Installer verification must reject tampering before touching an existing install."""

import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from release_files import verify_checksums, write_checksums
from install_release import release_directory, platform_wheels, main as install


class ReleaseVerification(unittest.TestCase):
    def test_build_environment_records_actual_tools_without_changing_platform_contract(self):
        from build_release import build_environment
        with patch('build_release.subprocess.check_output', side_effect=['rustc actual\n', 'cargo actual\n']), \
             patch('build_release.platform.freedesktop_os_release', return_value={'ID': 'test'}):
            info = build_environment()
        self.assertEqual(info['rustc'], 'rustc actual')
        self.assertEqual(info['cargo'], 'cargo actual')
        self.assertEqual(info['os_release'], {'ID': 'test'})

    def test_checksum_rejects_changed_missing_and_undeclared_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            target = root / "bin/server"
            target.write_bytes(b"binary")
            write_checksums(root)
            verify_checksums(root)
            target.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                verify_checksums(root)
            target.write_bytes(b"binary")
            (root / "bin/SHA256SUMS").write_text("undeclared")
            with self.assertRaises(ValueError):
                verify_checksums(root)
            (root / "bin/SHA256SUMS").unlink()
            target.unlink()
            with self.assertRaises(ValueError):
                verify_checksums(root)

    def test_archive_rejects_traversal_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            for name, kind in (
                ("../escape", tarfile.REGTYPE),
                ("release/link", tarfile.SYMTYPE),
            ):
                path = Path(temp) / "bad.tar"
                with tarfile.open(path, "w") as archive:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    if kind == tarfile.SYMTYPE:
                        member.linkname = "/etc/passwd"
                    archive.addfile(member, io.BytesIO(b""))
                with self.assertRaises(ValueError):
                    with release_directory(path):
                        pass
            self.assertFalse((Path(temp).parent / "escape").exists())

    def test_platform_mismatch_rejected_before_creating_prefix(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "release"
            source.mkdir()
            (source / "platform.json").write_text(
                json.dumps(
                    {
                        "system": "Unsupported",
                        "machine": "other",
                        "python": [0, 0],
                        "implementation": "other",
                    }
                )
            )
            write_checksums(source)
            prefix = root / "install"
            with self.assertRaisesRegex(ValueError, "does not match"):
                install(["--bundle", str(source), "--prefix", str(prefix)])
            self.assertFalse(prefix.exists())

    def test_root_distribution_metadata_is_distinct_from_vendored_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for name in ("uenv-sdk", "uenv-bridge", "uenv-worker-python", "setuptools"):
                with zipfile.ZipFile(directory / (name + ".whl"), "w") as wheel:
                    wheel.writestr(
                        name.replace("-", "_") + "-1.0.dist-info/METADATA",
                        f"Name: {name}\nVersion: 1.0\n",
                    )
                    if name == "setuptools":
                        wheel.writestr(
                            "setuptools/_vendor/packaging-1.0.dist-info/METADATA",
                            "Name: packaging\nVersion: 1.0\n",
                        )
            self.assertEqual(
                set(platform_wheels(directory)),
                {
                    "uenv-sdk[grpc,build]==1.0",
                    "uenv-bridge[training,web]==1.0",
                    "uenv-worker-python==1.0",
                },
            )
            with zipfile.ZipFile(directory / "setuptools.whl", "a") as wheel:
                wheel.writestr(
                    "another-1.0.dist-info/METADATA", "Name: another\nVersion: 1.0\n"
                )
            with self.assertRaisesRegex(ValueError, "Invalid wheel metadata"):
                platform_wheels(directory)

    def test_existing_installation_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "keep").write_bytes(b"existing")
            with self.assertRaises(SystemExit) as error:
                install(["--bundle", "does-not-exist", "--prefix", str(root)])
            self.assertEqual(error.exception.code, 2)
            self.assertEqual((root / "keep").read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
