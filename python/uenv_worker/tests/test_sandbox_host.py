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

    def test_timeout_stops_command(self):
        with tempfile.TemporaryDirectory() as root:
            host = ScoringSandboxHost(workspace=root)
            try:
                with self.assertRaises((TimeoutError, subprocess.TimeoutExpired)):
                    host.run(dict(argv=[sys.executable, "-c", "import time; time.sleep(10)"], cwd=".", remaining_timeout_ms=100))
                self.assertFalse(host.session._processes)
            finally:
                host.close()
