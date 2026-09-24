import unittest
from uenv.sdk.session import ScoringSandbox


class ScoringSandboxTests(unittest.TestCase):
    def test_chunked_binary_roundtrip_export_and_expiry(self):
        content = bytearray()
        calls = []
        artifact = dict(uri="uenv-file://example", digest="sha256:example", size_bytes=0, media_type="application/octet-stream")
        def request(operation, **params):
            calls.append(operation)
            if operation == "open":
                self.assertFalse(params["copy_task_workspace"])
                return {"session_id": 1}
            self.assertEqual(params["session_id"], 1)
            if operation == "write":
                self.assertLessEqual(len(params["content"]), 256 * 1024)
                self.assertEqual(params["offset"], len(content))
                content.extend(params["content"])
            elif operation == "read":
                return {"content": list(content[params["offset"]:params["offset"] + 256 * 1024])}
            elif operation == "export":
                return artifact
            elif operation == "run":
                return dict(exit_code=2, stdout=[255], stderr=[])
        sandbox = ScoringSandbox(request, False)
        with sandbox:
            data = bytes(range(256)) * 2048
            sandbox.write_file("input", data)
            self.assertEqual(sandbox.read_file("input"), data)
            self.assertIs(sandbox.export_file("input"), artifact)
            self.assertEqual(sandbox.run(["program"])["stdout"], b"\xff")
        self.assertEqual(calls[-1], "close")
        with self.assertRaisesRegex(RuntimeError, "NOT_ACTIVE"):
            sandbox.read_file("input")
        with self.assertRaisesRegex(RuntimeError, "ALREADY_USED"):
            sandbox.__enter__()

    def test_cleanup_preserves_original_failure(self):
        calls = []
        def request(operation, **params):
            calls.append(operation)
            if operation == "open":
                return {"session_id": 1}
            raise TimeoutError("expired")
        with self.assertRaisesRegex(ValueError, "original"):
            with ScoringSandbox(request, False):
                raise ValueError("original")
        self.assertEqual(calls, ["open", "close"])

    def test_missing_file_is_distinct_from_infrastructure_failure(self):
        from uenv.sdk.errors import RpcError
        code = "SCORING_FILE_NOT_FOUND"
        def request(operation, **params):
            if operation == "open":
                return {"session_id": 1}
            if operation == "close":
                return None
            raise RpcError(code)
        with ScoringSandbox(request, False) as sandbox:
            with self.assertRaises(FileNotFoundError):
                sandbox.read_file("missing.json")
            code = "SCORER_TIMEOUT"
            with self.assertRaises(RpcError) as error:
                sandbox.read_file("missing.json")
            self.assertEqual(error.exception.code, code)
