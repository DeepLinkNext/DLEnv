"""Result download overload must not abort training or hide partial-stream errors."""
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import grpc
from uenv.bridge.client import UEnvClient
from uenv.v1.services_pb2 import FileChunk
from test_submission_backpressure import RpcFailure


class ResultDownloadBackpressureTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.read = Mock()
        self.client = SimpleNamespace(registry=object(), rpc_timeout=0.12,
                                      stub=SimpleNamespace(ReadResultFile=self.read))
        self.result = {"episode_id": "episode-1", "attempt_id": 1}
        self.ref = {"size_bytes": 3, "digest": "sha256:" + hashlib.sha256(b"abc").hexdigest()}
        for name, options in (
            ("encode", {"return_value": object()}),
            ("time.monotonic", {"side_effect": lambda: self.clock}),
            ("time.sleep", {"side_effect": self.sleep}),
            ("random.uniform", {"side_effect": lambda low, high: high}),
        ):
            patcher = patch("uenv.bridge.client." + name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.clock += seconds

    def stream(self, chunks=(), error=None):
        def messages():
            yield from chunks
            if error:
                raise error
        return self.make_stream(messages())

    @staticmethod
    def make_stream(iterator):
        class Stream:
            cancel = Mock()
            def __iter__(self):
                return iterator
        return Stream()

    def download(self):
        return UEnvClient.read_result_file(self.client, self.result, self.ref)

    def test_pre_stream_capacity_retries_with_remaining_deadline(self):
        rejected = self.stream(error=RpcFailure(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                               "RESULT_DOWNLOAD_CAPACITY"))
        accepted = self.stream([FileChunk(data=b"a"), FileChunk(data=b"bc")])
        self.read.side_effect = [rejected, accepted]
        self.assertEqual(self.download(), b"abc")
        self.assertEqual(self.read.call_count, 2)
        self.assertAlmostEqual(self.read.call_args.kwargs["timeout"], 0.07)
        rejected.cancel.assert_called_once()
        accepted.cancel.assert_called_once()

    def test_persistent_capacity_uses_one_timeout_budget(self):
        self.read.side_effect = lambda *a, **kw: self.stream(error=RpcFailure(
            grpc.StatusCode.RESOURCE_EXHAUSTED, "RESULT_DOWNLOAD_CAPACITY"))
        with self.assertRaises(RpcFailure):
            self.download()
        self.assertEqual(self.read.call_count, 2)
        self.assertAlmostEqual(self.clock, 0.12)

    def test_partial_stream_and_other_errors_never_retry(self):
        for chunks, status, detail in (
            ([FileChunk(data=b"a")], grpc.StatusCode.RESOURCE_EXHAUSTED, "RESULT_DOWNLOAD_CAPACITY"),
            ([], grpc.StatusCode.PERMISSION_DENIED, "RESULT_FILE_ACCESS_DENIED"),
            ([], grpc.StatusCode.UNAVAILABLE, "connection lost"),
            ([], grpc.StatusCode.RESOURCE_EXHAUSTED, "OTHER_CAPACITY"),
        ):
            with self.subTest(status=status, detail=detail, chunks=bool(chunks)):
                stream = self.stream(chunks, RpcFailure(status, detail))
                self.read.reset_mock(); self.read.return_value = stream
                with self.assertRaises(RpcFailure):
                    self.download()
                self.read.assert_called_once()
                stream.cancel.assert_called_once()
                self.assertEqual(self.clock, 0)

    def test_invalid_size_digest_and_missing_data_still_fail(self):
        for chunks in ([FileChunk(data=b"abcd")], [FileChunk(data=b"bad")],
                       [FileChunk(data=b"ab")], [FileChunk()]):
            with self.subTest(chunks=chunks):
                stream = self.stream(chunks)
                self.read.reset_mock(); self.read.return_value = stream
                with self.assertRaises(ValueError):
                    self.download()
                self.read.assert_called_once()
                stream.cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
