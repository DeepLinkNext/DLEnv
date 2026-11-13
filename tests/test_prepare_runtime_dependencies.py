"""Exercise offline locked role preparation with real pip and isolated imports."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.runtime import prepare_runtime


def write_test_wheel(directory, name, files, dependencies=(), *, version="1.0", extras=()):
    """Small installable dependency fixtures shared by offline builder tests."""
    normalized = name.replace("-", "_")
    dist = f"{normalized}-{version}.dist-info"
    target = directory / f"{normalized}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(target, "w") as wheel:
        for path, content in files.items():
            wheel.writestr(path, content)
        wheel.writestr(f"{dist}/METADATA", "Metadata-Version: 2.1\n"
                       f"Name: {name}\nVersion: {version}\n"
                       + "".join(f"Provides-Extra: {item}\n" for item in extras)
                       + "".join(f"Requires-Dist: {item}\n" for item in dependencies))
        wheel.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(f"{dist}/RECORD", "")
    return target


class LockedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rootfs = self.root / "rootfs"
        self.rootfs.mkdir()
        (self.root / "archive").touch()
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()
        self.lock = self.root / "requirements.lock"
        self.lines = []
        self.wheel("uenv-worker-python", {
            "uenv/__init__.py": "",
            "uenv/sdk/__init__.py": "class SchemaRegistry:\n @staticmethod\n def bundled(): pass\n",
            "uenv/worker/__init__.py": "",
            "uenv/worker/task_host.py": "",
            "mcp.py": "",
            "uvicorn.py": "",
        })

    def wheel(self, name, files, dependencies=()):
        target = write_test_wheel(self.wheels, name, files, dependencies)
        self.lines.append(f"{name}==1.0 --hash=sha256:{hashlib.sha256(target.read_bytes()).hexdigest()}")
        return target

    def prepare(self, probes=(), prepare_system_libraries=None, bundle_system_runtime=None):
        self.lock.write_text("\n".join(self.lines) + "\n")
        real_run = subprocess.run

        def archive(_archive, _digest, temporary):
            runtime = temporary / "python"
            (runtime / "bin").mkdir(parents=True)
            (runtime / "lib").mkdir()
            (runtime / "bin/python3").touch()
            return runtime

        def run(command, **kwargs):
            # Exercise real pip/probe; the standalone archive is covered separately.
            command = [sys.executable, *command[1:]]
            return real_run(command, **kwargs, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        with patch.object(prepare_runtime, "checked_archive", archive), \
             patch.object(prepare_runtime, "bundle_system_runtime", side_effect=bundle_system_runtime, return_value={}), \
             patch.object(prepare_runtime.subprocess, "check_output", return_value="[3, 12]"), \
             patch.object(prepare_runtime.subprocess, "run", run):
            prepare_runtime.prepare(self.rootfs, self.root / "archive", "0" * 64, self.wheels,
                                    requirements_lock=self.lock, probe_imports=probes,
                                    prepare_system_libraries=prepare_system_libraries)

    def test_release_libraries_are_prepared_after_wheels_before_sealing(self):
        events = []
        def provide(rootfs, python, library):
            self.assertTrue((python / "bin/python3").is_file())
            self.assertTrue((library / "uenv/worker/task_host.py").is_file())
            (rootfs / "libpthread.so.0").write_bytes(b"trusted platform dependency")
            events.append("prepared")
        def seal(rootfs, python, library):
            self.assertEqual(events, ["prepared"])
            self.assertEqual((rootfs / "libpthread.so.0").read_bytes(), b"trusted platform dependency")
            events.append("sealed")
            return {}
        self.prepare(prepare_system_libraries=provide, bundle_system_runtime=seal)
        self.assertEqual(events, ["prepared", "sealed"])
        self.assertTrue((self.rootfs / "opt/uenv/runtime.json").is_file())

    def test_library_preparation_failure_does_not_publish(self):
        def fail(*args):
            raise ValueError("missing trusted library")
        with self.assertRaisesRegex(ValueError, "missing trusted library"):
            self.prepare(prepare_system_libraries=fail)
        self.assert_unpublished()

    def assert_unpublished(self):
        base = self.rootfs / "opt/uenv"
        self.assertFalse((base / "runtime.json").exists())
        self.assertFalse((base / "runtime").exists())
        self.assertFalse((base / "python").exists())
        self.assertEqual(list(base.glob(".runtime-*")), [])

    def test_locked_extra_dependency_is_available_to_isolated_probe(self):
        self.wheel("profile-library", {"profile_library/__init__.py": "", "profile_library/profiles.py": "REGISTRY = {}\n"})
        self.prepare(["profile_library.profiles"])
        manifest = json.loads((self.rootfs / "opt/uenv/runtime.json").read_text())
        self.assertEqual(manifest["requirements_sha256"], hashlib.sha256(self.lock.read_bytes()).hexdigest())
        self.assertEqual(manifest["probe_imports"], ["profile_library.profiles"])
        with self.assertRaisesRegex(ValueError, "new platform rootfs"):
            self.prepare()

    def test_incorrect_wheel_hash_does_not_publish(self):
        self.lines[0] = "uenv-worker-python==1.0 --hash=sha256:" + "0" * 64
        with self.assertRaises(subprocess.CalledProcessError):
            self.prepare()
        self.assert_unpublished()

    def test_unlocked_transitive_dependency_does_not_publish(self):
        self.wheel("transitive", {"transitive.py": ""})
        self.lines.pop()
        self.wheel("profile-library", {"profile_library.py": ""}, ["transitive>=1"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.prepare()
        self.assert_unpublished()

    def test_lazy_missing_dependency_fails_before_publish(self):
        self.wheel("profile-library", {"profile_library/__init__.py": "", "profile_library/profiles.py": "import absent_dependency\n"})
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.prepare(["profile_library.profiles"])
        self.assertIn(b"absent_dependency", caught.exception.stderr)
        self.assert_unpublished()

    def test_missing_locked_wheel_does_not_publish(self):
        target = self.wheel("profile-library", {"profile_library.py": ""})
        target.unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            self.prepare()
        self.assert_unpublished()

    def test_bytecode_failure_does_not_publish(self):
        with patch.object(prepare_runtime, "compile_runtime_bytecode", side_effect=RuntimeError("compile failed")):
            with self.assertRaisesRegex(RuntimeError, "compile failed"):
                self.prepare()
        self.assert_unpublished()

    def test_lock_rejects_unpinned_external_and_nested_sources(self):
        for invalid in ["a>=1", "a==1", "--extra-index-url https://example.org", "-r other.lock",
                        "a @ https://example.org/a.whl", "./a.whl", "a==1.* --hash=sha256:" + "0" * 64]:
            with self.subTest(invalid=invalid):
                self.lock.write_text("\n".join([self.lines[0], invalid]))
                with self.assertRaisesRegex(ValueError, "Invalid runtime lock"):
                    prepare_runtime.locked_requirements(self.lock)

    def test_lock_accepts_pip_multiline_hashes_and_requires_core(self):
        self.lock.write_text(self.lines[0].replace(" --hash", " \\\n    --hash") + "\n")
        self.assertEqual(prepare_runtime.locked_requirements(self.lock), self.lock.read_bytes())
        with self.assertRaisesRegex(ValueError, "uenv-agent-openhands"):
            prepare_runtime.locked_requirements(self.lock, openhands=True)


if __name__ == "__main__":
    unittest.main()
