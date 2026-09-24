"""Scoring commands retain a workspace without loading scoring inputs."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from uenv.worker.sandbox_host import ScoringSandboxHost


@unittest.skipUnless(os.name == "posix", "Linux execution")
class SandboxHostTests(unittest.TestCase):
    def test_workspace_persists_and_nonzero_is_returned(self):
        with tempfile.TemporaryDirectory() as root:
            host = ScoringSandboxHost(workspace=root)
            try:
                def run(code):
                    return host.run(dict(argv=[sys.executable, "-c", code], cwd=".", remaining_timeout_ms=3000))
                self.assertEqual(run("open('output','wb').write(b'hello')")["exit_code"], 0)
                result = run("import sys;sys.stdout.buffer.write(open('output','rb').read());sys.exit(3)")
                self.assertEqual(bytes(result["stdout"]), b"hello")
                self.assertEqual(result["exit_code"], 3)
            finally:
                host.close()

    def test_snapshot_is_copied_and_source_unchanged(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as root:
            Path(source, "candidate.py").write_text("original")
            host = ScoringSandboxHost(workspace=root, source=source, copy_task_workspace=True)
            Path(root, "candidate.py").write_text("changed")
            self.assertEqual(Path(source, "candidate.py").read_text(), "original")
            host.close()

    def test_timeout_stops_command(self):
        with tempfile.TemporaryDirectory() as root:
            host = ScoringSandboxHost(workspace=root)
            try:
                with self.assertRaises((TimeoutError, subprocess.TimeoutExpired)):
                    host.run(dict(argv=[sys.executable, "-c", "import time; time.sleep(10)"], cwd=".", remaining_timeout_ms=100))
                self.assertFalse(host.session._processes)
            finally:
                host.close()

    def test_snapshot_rejects_special_files(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as root:
            os.mkfifo(Path(source, "pipe"))
            with self.assertRaisesRegex(ValueError, "UNSUPPORTED_SNAPSHOT_FILE"):
                ScoringSandboxHost(workspace=root, source=source, copy_task_workspace=True)

    def test_snapshot_preserves_backend_workspace_permissions(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as root:
            Path(source, "input.txt").write_text("input")
            os.chmod(source, 0o755)
            os.chmod(root, 0o1777)
            host = ScoringSandboxHost(workspace=root, source=source, copy_task_workspace=True)
            self.assertEqual(Path(root).stat().st_mode & 0o7777, 0o1777)
            self.assertEqual(Path(root, "input.txt").read_text(), "input")
            host.close()
