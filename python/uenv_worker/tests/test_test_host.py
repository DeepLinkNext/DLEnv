"""The grading callback transports names, and owns temporary file cleanup."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from uenv.worker.test_host import TestHost


class GradingTransferTests(unittest.TestCase):
    def host(self, workspace, callback):
        host = TestHost.__new__(TestHost)
        host.session = SimpleNamespace(workspace=workspace)
        host.deadline = time.monotonic() + 20
        host.peer = SimpleNamespace(request=callback)
        return host

    def test_large_files_do_not_enter_rpc_and_are_cleaned(self):
        data = b"x" * (9 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            def callback(method, params):
                self.assertEqual(method, "test.run_program")
                self.assertLess(len(json.dumps(params)), 1024)
                transfer = workspace / params["transfer"]
                self.assertEqual((transfer / "inputs/request.json").read_bytes(), data)
                (transfer / "outputs/result.json").write_bytes(data)
                return dict(exit_code=0, stdout="", stderr="", output_files=["result.json"])
            result = self.host(workspace, callback).run_program(
                argv=["python3", "program.py"], files={"request.json": data}, output_files=["result.json"])
            self.assertEqual(result["output_files"]["result.json"], data)
            self.assertEqual(list(workspace.iterdir()), [])

    def test_callback_failure_or_deadline_removes_private_files(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout), tempfile.TemporaryDirectory() as temporary:
                workspace = Path(temporary)
                def callback(method, params):
                    if timeout:
                        host.deadline = 0
                        return dict(exit_code=0, stdout="", stderr="", output_files=[])
                    raise RuntimeError("EPISODE_CANCELLED")
                host = self.host(workspace, callback)
                with self.assertRaises((RuntimeError, TimeoutError)):
                    host.run_program(argv=["python3"], files={"input.json": "private"})
                self.assertEqual(list(workspace.iterdir()), [])

    def test_rejects_paths_before_creating_transfer(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            host = self.host(workspace, lambda *args: self.fail("must not call RPC"))
            for name in ("../answer", "/tmp/answer", ".", ".."):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    host.run_program(argv=["python3"], files={name: "secret"})
            self.assertEqual(list(workspace.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
