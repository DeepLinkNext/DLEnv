import asyncio
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from uenv.sdk.package_loader import load_package
from uenv.worker.session import SandboxSession as Session
from unittest.mock import Mock
from uenv.sdk import Observation

ROOT = Path(__file__).resolve().parents[1]


class WorkspaceToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_package(ROOT / "packages/tools/workspace")
        from uenv_workspace_tools import tools

        cls.tools = tools

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = Session({}, self.temp.name)
        self.addCleanup(self.session.freeze_tools)
        self.context = SimpleNamespace(
            workspace=self.session, remaining_timeout_ms=lambda: 300
        )

    def execute(self, name, **arguments):
        return asyncio.run(getattr(self.tools, name).execute(arguments, self.context))

    def test_write_read_and_command_share_one_workspace(self):
        written = self.execute("write_file", path="answer.txt", content="five")
        self.assertEqual(written, Observation(content=[]))
        self.assertEqual(
            self.execute("read_file", path="answer.txt"),
            Observation(content='five'),
        )
        result = self.execute("terminal", argv=["/bin/cat", "answer.txt"], cwd=".")
        self.assertIn('"stdout": "five"', result.content[0]["text"])

    def test_path_escape_large_reads_and_frozen_writes_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "OUTSIDE_ROOT"):
            self.execute("read_file", path="../outside")
        Path(self.temp.name, "large.txt").write_bytes(b"x" * (64 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "FILE_LIMIT"):
            self.execute("read_file", path="large.txt")
        self.session.freeze_tools()
        with self.assertRaisesRegex(RuntimeError, "FROZEN"):
            self.execute("write_file", path="answer.txt", content="changed")

    def test_export_sends_exact_workspace_bytes_to_existing_file_interface(self):
        content = b"binary\x00data"
        Path(self.temp.name, "output.bin").write_bytes(content)
        reference = {
            "uri": "test",
            "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "media_type": "application/octet-stream",
        }
        self.context.artifacts = Mock()
        self.session._artifacts = self.context.artifacts
        self.context.artifacts.put_bytes.return_value = reference
        observation = self.execute(
            "export_file", path="output.bin", media_type="application/octet-stream"
        )
        self.context.artifacts.put_bytes.assert_called_once_with(
            content, "application/octet-stream"
        )
        self.assertEqual(
            observation.content, [{"kind": "artifact", "artifact": reference}]
        )

    def test_command_uses_injected_remaining_time(self):
        self.context.remaining_timeout_ms = lambda: 0
        with self.assertRaises(ValueError):
            self.execute("terminal", argv=["/bin/true"], cwd=".")
