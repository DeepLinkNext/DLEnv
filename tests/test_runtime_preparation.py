"""Archive boundaries for offline Python runtime preparation."""

import hashlib
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import subprocess
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from prepare_runtime import checked_archive, offline_install_env


class RuntimePreparationTests(unittest.TestCase):
    def test_offline_install_ignores_external_wheelhouse_and_pip_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for folder,version in (("declared","1.0"),("external","9.0")):
                directory=root/folder;directory.mkdir()
                name=f"uenv_offline_probe-{version}"
                with zipfile.ZipFile(directory/f"{name}-py3-none-any.whl","w") as wheel:
                    wheel.writestr("uenv_offline_probe/__init__.py",f"VERSION = '{version}'\n")
                    wheel.writestr(name+".dist-info/METADATA",f"Metadata-Version: 2.1\nName: uenv-offline-probe\nVersion: {version}\n")
                    wheel.writestr(name+".dist-info/WHEEL","Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
                    wheel.writestr(name+".dist-info/RECORD","")
            config=root/"pip.conf"
            config.write_text(f"[global]\nfind-links = {root/'external'}\n")
            with patch.dict(os.environ,{"PIP_FIND_LINKS":str(root/'external'),"PIP_CONFIG_FILE":str(config)}):
                result=subprocess.run([sys.executable,"-m","pip","install","--no-index","--find-links",
                    str(root/'declared'),"--target",str(root/'installed'),"uenv-offline-probe"],
                    env=offline_install_env(),text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn("'1.0'",(root/'installed/uenv_offline_probe/__init__.py').read_text())

    def archive(self, root, entries):
        path = root / "python.tar.gz"
        with tarfile.open(path, "w:gz") as target:
            for name, kind, value in entries:
                item = tarfile.TarInfo(name)
                item.mode = 0o755
                if kind == "symlink":
                    item.type, item.linkname = tarfile.SYMTYPE, value
                    target.addfile(item)
                else:
                    data = value.encode()
                    item.size = len(data)
                    target.addfile(item, io.BytesIO(data))
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_verified_interpreter_relative_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path, digest = self.archive(
                root,
                [
                    ("python/bin/python3.12", "file", "#!/bin/sh\nexit 0\n"),
                    ("python/bin/python3", "symlink", "python3.12"),
                ],
            )
            result = checked_archive(path, digest, root / "extract")
            self.assertTrue((result / "bin/python3").is_file())

    def test_bad_hash_does_not_extract(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path, _ = self.archive(root, [])
            with self.assertRaisesRegex(ValueError, "integrity"):
                checked_archive(path, "0" * 64, root / "extract")
            self.assertFalse((root / "extract").exists())

    def test_parent_paths_and_escaping_symlinks_rejected(self):
        for entry in [
            ("python/../../outside", "file", "no"),
            ("python/bin/python3", "symlink", "../../../outside"),
            ("python/bin/python3", "symlink", "/bin/python3"),
        ]:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path, digest = self.archive(root, [entry])
                with self.assertRaises(ValueError):
                    checked_archive(path, digest, root / "extract")
                self.assertFalse((root / "outside").exists())
