"""Both author entry points share file/command behavior without sharing files."""
import base64
import hashlib
from pathlib import Path
import tempfile
import unittest
from uenv.sdk import Environment, Scorer, Workspace
from uenv.sdk.workspace import RemoteWorkspace
from uenv.worker.session import SandboxSession, RpcFileStore, environment_operation


class WorkspaceContractTests(unittest.TestCase):
    def test_local_and_remote_file_contract(self):
        with tempfile.TemporaryDirectory() as root:
            local = SandboxSession({}, root)
            self.addCleanup(local.freeze_tools)
            content = bytearray()
            def request(operation, **params):
                if operation == "open":
                    content.clear()
                    return {"session_id": 1}
                if operation == "write":
                    if params["offset"] == 0:
                        content.clear()
                    content.extend(base64.b64decode(params["content"], validate=True))
                if operation == "read":
                    chunk = content[params["offset"]:params["offset"] + 256*1024]
                    return {"content": base64.b64encode(chunk).decode("ascii")}
            with RemoteWorkspace(request) as remote:
                for workspace in (local, remote):
                    data = b"a" * (1024*1024 + 7)
                    self.assertIsNone(workspace.write_file("data", data))
                    self.assertEqual(workspace.read_file("data"), data)
                    workspace.write_file("data", b"")
                    self.assertEqual(workspace.read_file("data"), b"")
                    with self.assertRaisesRegex(TypeError, "BYTES"):
                        workspace.write_file("data", "text")
                    with self.assertRaisesRegex(ValueError, "TIMEOUT_INVALID"):
                        workspace.run(["python3"], 0)
            self.assertFalse(hasattr(Environment, "session"))
            self.assertFalse(hasattr(Scorer, "sandbox"))

    def test_export_streams_large_binary_and_returns_final_reference(self):
        saved = bytearray()
        class Peer:
            def request(self, method, params):
                self_test.assertEqual(method, "file.write_artifact")
                self_test.assertEqual(params["offset"], len(saved))
                self_test.assertLessEqual(len(params["content"]), 256*1024)
                saved.extend(params["content"])
                if len(saved) == params["size_bytes"]:
                    return {"digest": "sha256:" + hashlib.sha256(saved).hexdigest()}
        self_test = self
        with tempfile.TemporaryDirectory() as root:
            workspace = SandboxSession({}, root, artifacts=RpcFileStore(Peer()))
            self.addCleanup(workspace.freeze_tools)
            data = bytes(range(256)) * 8192
            with environment_operation(5000):
                workspace.write_file("report", data)
                ref = workspace.export_file("report")
            self.assertEqual(saved, data)
            self.assertEqual(ref["digest"], "sha256:" + hashlib.sha256(data).hexdigest())

    def test_repeated_sample_executions_have_independent_directories(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            first, second = SandboxSession({}, one), SandboxSession({}, two)
            first.write_file("answer", b"first")
            second.write_file("answer", b"second")
            self.assertEqual(first.read_file("answer"), b"first")
            self.assertEqual(second.read_file("answer"), b"second")
