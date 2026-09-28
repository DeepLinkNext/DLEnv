"""Bundled caches remain valid after relocation without trusting stale source."""

import hashlib
import marshal
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.runtime.prepare_runtime import compile_runtime_bytecode


class RuntimeBytecodeTests(unittest.TestCase):
    def compile(self, runtime):
        run = subprocess.run

        def use_test_interpreter(command, **kwargs):
            # Only the downloaded CPython executable is substituted. The helper
            # executes its real compiler command on actual fixture source files.
            self.assertEqual(command[0], str(runtime / "bin/python3"))
            return run([sys.executable, *command[1:]], **kwargs)

        with patch("deploy.runtime.prepare_runtime.subprocess.run", side_effect=use_test_interpreter):
            compile_runtime_bytecode(runtime)

    def fixture(self, root):
        runtime = root / "runtime"
        library = runtime / "lib"
        library.mkdir(parents=True)
        (library / "cached_fixture.py").write_text(
            'VALUE = "before"\ndef nested():\n    return VALUE\n', encoding="utf-8"
        )
        return runtime

    def import_fixture(self, runtime, **kwargs):
        script = """
import sys
events = []
sys.addaudithook(lambda name, args: events.append(str(args[1]))
                if name == 'compile' else None)
sys.path.insert(0, sys.argv[1])
import cached_fixture
print(cached_fixture.nested())
print(cached_fixture.nested.__code__.co_filename)
print(repr([name for name in events if name.endswith('cached_fixture.py')]))
"""
        return subprocess.check_output(
            [sys.executable, "-I", "-B", "-S", "-c", script, str(runtime / "lib")],
            text=True, **kwargs,
        ).splitlines()

    def test_relocated_cache_is_used_with_isolated_no_site_no_write_interpreter(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self.fixture(root)
            self.compile(runtime)
            target = root / "relocated"
            runtime.rename(target)
            before = {p.relative_to(target): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in target.rglob("*") if p.is_file()}
            output = self.import_fixture(target)
            self.assertEqual(output[0], "before")
            self.assertEqual(Path(output[1]), target / "lib/cached_fixture.py")
            self.assertEqual(output[2], "[]")
            self.assertEqual(before, {
                p.relative_to(target): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in target.rglob("*") if p.is_file()
            })

    def test_checked_hash_rejects_changed_source_with_same_size_and_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = self.fixture(Path(temporary))
            self.compile(runtime)
            source = runtime / "lib/cached_fixture.py"
            stat = source.stat()
            cache = next(runtime.rglob("*.pyc"))
            before = cache.read_bytes()
            source.write_text(source.read_text().replace("before", "after!"), encoding="utf-8")
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(source.stat().st_size, stat.st_size)
            output = self.import_fixture(runtime)
            self.assertEqual(output[0], "after!")
            self.assertIn("cached_fixture.py", output[2])
            self.assertEqual(cache.read_bytes(), before)  # -B never rewrites the release.

    def test_cache_bytes_do_not_depend_on_build_path_or_source_mtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            a, b = self.fixture(root / "a"), self.fixture(root / "different-build-path")
            os.utime(b / "lib/cached_fixture.py", (1000000000, 1000000000))
            self.compile(a)
            self.compile(b)
            cache = next(a.rglob("*.pyc")).read_bytes()
            self.assertEqual(cache, next(b.rglob("*.pyc")).read_bytes())
            self.assertEqual(int.from_bytes(cache[4:8], "little"), 3)
            code = marshal.loads(cache[16:])
            self.assertEqual(Path(code.co_filename), Path("lib/cached_fixture.py"))
            for value in code.co_consts:
                if hasattr(value, "co_filename"):
                    self.assertEqual(value.co_filename, code.co_filename)

    @unittest.skipUnless(sys.platform == "linux", "Linux read-only filesystem permissions")
    def test_unprivileged_import_uses_read_only_library(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self.fixture(root)
            self.compile(runtime)
            root.chmod(0o755)
            for path in runtime.rglob("*"):
                path.chmod(0o555 if path.is_dir() else 0o444)
            runtime.chmod(0o555)

            def drop_privileges():
                if os.geteuid() == 0:
                    os.setgroups([])
                    os.setgid(65534)
                    os.setuid(65534)

            try:
                output = self.import_fixture(runtime, preexec_fn=drop_privileges)
                self.assertEqual(output[0], "before")
                self.assertEqual(output[2], "[]")
                probe = subprocess.run(
                    [sys.executable, "-I", "-B", "-S", "-c",
                     "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('no')",
                     str(runtime / "lib/new.py")],
                    preexec_fn=drop_privileges, capture_output=True, text=True,
                )
                self.assertNotEqual(probe.returncode, 0)
                self.assertIn("PermissionError", probe.stderr)
            finally:
                runtime.chmod(0o755)
                for path in runtime.rglob("*"):
                    path.chmod(0o755 if path.is_dir() else 0o644)

    def test_invalid_source_fails_build_instead_of_silently_shipping_missing_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = self.fixture(Path(temporary))
            (runtime / "lib/broken.py").write_text("def :", encoding="utf-8")
            with self.assertRaises(subprocess.CalledProcessError):
                self.compile(runtime)


if __name__ == "__main__":
    unittest.main()
