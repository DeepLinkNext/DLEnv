"""Public entrypoints must use the installed unified protocol implementation."""

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstallationAssetsTest(unittest.TestCase):
    def invoke(self, *args):
        return subprocess.run(
            args, cwd=ROOT, capture_output=True, text=True, timeout=20
        )

    def test_checkout_and_installed_command_share_help(self):
        source = self.invoke(sys.executable, str(ROOT / "uenv"), "--help")
        installed = self.invoke(str(Path(sys.executable).parent / "uenv"), "--help")
        self.assertEqual(source.returncode, 0, source.stderr)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(source.stdout, installed.stdout)
        self.assertIn("package", source.stdout)
        self.assertIn("data", source.stdout)

    def test_run_uses_same_bridge_arguments(self):
        source = self.invoke(sys.executable, str(ROOT / "uenv"), "run", "--help")
        bridge = self.invoke(str(Path(sys.executable).parent / "uenv-bridge"), "--help")
        self.assertEqual(source.returncode, 0, source.stderr)
        self.assertEqual(
            source.stdout.replace("uenv", "COMMAND").split(),
            bridge.stdout.replace("uenv-bridge", "COMMAND").split(),
        )

    def test_old_routing_arguments_are_rejected(self):
        for args in (("environments",), ("run", "--env-type", "qa")):
            result = self.invoke(sys.executable, str(ROOT / "uenv"), *args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("error:", result.stderr)


if __name__ == "__main__":
    unittest.main()
