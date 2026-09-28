"""Archive boundaries for offline Python runtime preparation."""

import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.runtime.prepare_runtime import checked_archive


class RuntimePreparationTests(unittest.TestCase):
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
