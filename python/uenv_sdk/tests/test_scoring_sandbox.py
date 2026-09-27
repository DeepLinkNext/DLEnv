import base64
import unittest
from uenv.sdk.workspace import RemoteWorkspace


class RemoteWorkspaceTests(unittest.TestCase):
    def test_chunked_binary_roundtrip_export_and_expiry(self):
        content = bytearray()
        calls = []
        artifact = dict(uri="uenv-file://example", digest="sha256:example", size_bytes=0, media_type="application/octet-stream")
        def request(operation, **params):
            calls.append(operation)
            if operation == "open":
                self.assertEqual(params, {})
                return {"session_id": 1}
            self.assertEqual(params["session_id"], 1)
            if operation == "write":
                decoded = base64.b64decode(params["content"], validate=True)
                self.assertLessEqual(len(decoded), 256 * 1024)
                self.assertEqual(params["offset"], len(content))
                content.extend(decoded)
            elif operation == "read":
                return {"content": base64.b64encode(content[params["offset"]:params["offset"] + 256 * 1024]).decode("ascii")}
            elif operation == "export":
                return artifact
            elif operation == "run":
                return dict(exit_code=2, stdout=[255], stderr=[])
        sandbox = RemoteWorkspace(request)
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

    def test_entering_without_operations_allocates_no_backend(self):
        calls = []
        with RemoteWorkspace(lambda *args, **kwargs: calls.append(args)) as workspace:
            self.assertEqual(str(workspace.root), "/workspace")
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(RuntimeError, "NOT_ACTIVE"):
            workspace.read_file("input")

    def test_cleanup_preserves_original_failure(self):
        calls = []
        def request(operation, **params):
            calls.append(operation)
            if operation == "open":
                return {"session_id": 1}
            if operation == "write":
                return None
            raise TimeoutError("expired")
        with self.assertRaisesRegex(ValueError, "original"):
            with RemoteWorkspace(request) as workspace:
                workspace.write_file("input", b"x")
                raise ValueError("original")
        self.assertEqual(calls, ["open", "write", "close"])

    def test_missing_file_is_distinct_from_infrastructure_failure(self):
        from uenv.sdk.errors import RpcError
        code = "SCORING_FILE_NOT_FOUND"
        def request(operation, **params):
            if operation == "open":
                return {"session_id": 1}
            if operation == "close":
                return None
            raise RpcError(code)
        with RemoteWorkspace(request) as sandbox:
            with self.assertRaises(FileNotFoundError):
                sandbox.read_file("missing.json")
            code = "SCORER_TIMEOUT"
            with self.assertRaises(RpcError) as error:
                sandbox.read_file("missing.json")
            self.assertEqual(error.exception.code, code)

    def test_rejects_invalid_or_oversized_chunks(self):
        for encoded in ([0,255], None, "%%%", "/x==", "AAAA\n", "A" * (((256*1024+2)//3)*4), "A"*400000):
            with self.subTest(encoded_type=type(encoded).__name__):
                def request(operation, **params):
                    if operation == "open": return {"session_id": 1}
                    if operation == "read": return {"content": encoded}
                with RemoteWorkspace(request) as workspace:
                    with self.assertRaises(ValueError): workspace.read_file("input")

    def test_empty_file_roundtrip(self):
        writes=[]
        def request(operation, **params):
            if operation == "open": return {"session_id": 1}
            if operation == "write": writes.append(params)
            if operation == "read": return {"content": ""}
        with RemoteWorkspace(request) as workspace:
            workspace.write_file("empty", b"")
            self.assertEqual(workspace.read_file("empty"), b"")
        self.assertEqual(writes[0]["content"], "")
        self.assertEqual(writes[0]["offset"], 0)
