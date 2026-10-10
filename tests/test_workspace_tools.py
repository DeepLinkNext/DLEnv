import asyncio
import hashlib
import subprocess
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
        if hasattr(self.context, "artifacts"):
            self.session._artifacts = self.context.artifacts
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

    def test_exact_edit_rejects_ambiguous_missing_and_empty_matches_without_writes(self):
        path = Path(self.temp.name, "source.py")
        path.write_bytes(b"value = 1\nvalue = 1\n")
        original = path.read_bytes()
        for old in ("", "missing", "value = 1"):
            with self.subTest(old=old):
                feedback = self.execute("edit_file", path="source.py", old_text=old, new_text="changed")
                self.assertIn("EDIT_REQUIRES_", feedback.content[0]["text"])
            self.assertEqual(path.read_bytes(), original)

    def test_git_generates_applicable_patch_from_actual_edits(self):
        root = Path(self.temp.name)
        def git(*args):
            return subprocess.run(["git", *args], cwd=root, check=True,
                                  capture_output=True)
        git("init")
        path = root / "source.py"
        path.write_bytes(b"def answer():\n    return 1\n")
        git("add", "source.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
        self.execute("edit_file", path="source.py", old_text="    return 1", new_text="    value = 2\n    return value")
        self.context.remaining_timeout_ms = lambda: 5000
        self.context.artifacts = Mock()
        reference = {"uri": "test-patch", "digest": "sha256:" + "0" * 64,
                     "size_bytes": 1, "media_type": "text/x-diff"}
        self.context.artifacts.put_bytes.return_value = reference
        observation = self.execute("export_git_diff", cwd=".")
        content, media = self.context.artifacts.put_bytes.call_args.args
        self.assertEqual(content, git("diff", "--binary", "HEAD", "--").stdout)
        self.assertEqual(media, "text/x-diff")
        self.assertEqual(observation.content, [{"kind": "artifact", "artifact": reference}])
        # Applying to the untouched base proves Git, not the model, owns hunk counts.
        git("restore", "source.py")
        subprocess.run(["git", "apply", "-"], cwd=root, input=content, check=True, capture_output=True)
        self.assertEqual(path.read_bytes(), b"def answer():\n    value = 2\n    return value\n")

    def test_one_call_edits_and_exports_an_applicable_git_artifact(self):
        root = Path(self.temp.name)
        def git(*args):
            return subprocess.run(["git", *args], cwd=root, check=True,
                                  capture_output=True)
        git("init")
        path = root / "source.py"
        path.write_bytes(b"def answer():\n    return 1\n")
        git("add", "source.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
        original_head = git("rev-parse", "HEAD").stdout
        original_index = git("ls-files", "--stage").stdout
        self.context.remaining_timeout_ms = lambda: 5000
        self.context.artifacts = Mock()
        reference = {"uri":"one-call-patch", "digest":"sha256:" + "b"*64,
                     "size_bytes":1, "media_type":"text/x-diff"}
        self.context.artifacts.put_bytes.return_value = reference
        answer = self.execute("edit_file_and_export_git_diff", cwd=".",
                              path="source.py", old_text="    return 1",
                              new_text="    value = 2\n    return value")
        content, media = self.context.artifacts.put_bytes.call_args.args
        self.assertEqual(answer, Observation(reference))
        self.assertEqual(content, git("diff", "--binary", "HEAD", "--").stdout)
        self.assertEqual(media, "text/x-diff")
        self.assertEqual(git("rev-parse", "HEAD").stdout, original_head)
        self.assertEqual(git("ls-files", "--stage").stdout, original_index)
        git("restore", "source.py")
        subprocess.run(["git", "apply", "--check", "-"], cwd=root, input=content,
                       check=True, capture_output=True)
        subprocess.run(["git", "apply", "-"], cwd=root, input=content,
                       check=True, capture_output=True)
        self.assertEqual(path.read_bytes(), b"def answer():\n    value = 2\n    return value\n")

    def test_one_call_invalid_match_never_exports_or_changes_source(self):
        path = Path(self.temp.name, "source.py")
        path.write_bytes(b"same\nsame\n")
        self.context.artifacts = Mock()
        for old in ("", "missing", "same"):
            with self.subTest(old=old):
                feedback = self.execute("edit_file_and_export_git_diff", cwd=".", path="source.py",
                                        old_text=old, new_text="different")
                self.assertIn("EDIT_REQUIRES_", feedback.content[0]["text"])
                self.assertFalse(any(item["kind"] == "artifact" for item in feedback.content))
            self.assertEqual(path.read_bytes(), b"same\nsame\n")
        self.context.artifacts.put_bytes.assert_not_called()

    def test_one_call_export_failure_is_not_a_successful_patch(self):
        path = Path(self.temp.name, "source.py")
        path.write_bytes(b"old\n")
        self.context.artifacts = Mock()
        self.context.remaining_timeout_ms = lambda: 5000
        # This workspace has no Git repository. The edit is real, but export fails.
        with self.assertRaisesRegex(RuntimeError, "GIT_DIFF_EXPORT_FAILED"):
            self.execute("edit_file_and_export_git_diff", cwd=".", path="source.py",
                         old_text="old", new_text="new")
        self.assertEqual(path.read_bytes(), b"new\n")
        self.context.artifacts.put_bytes.assert_not_called()
