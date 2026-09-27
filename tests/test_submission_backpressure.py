"""Submission overload is retried only when Server explicitly refused acceptance."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import grpc
from uenv.bridge.client import UEnvClient


class RpcFailure(grpc.RpcError):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail

    def code(self):
        return self.status

    def details(self):
        return self.detail


class SubmissionBackpressureTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.request, self.receipt = object(), object()
        self.submit = Mock()
        self.client = SimpleNamespace(registry=object(), rpc_timeout=0.12,
                                      stub=SimpleNamespace(SubmitBatch=self.submit))
        for name, options in (
            ('encode', {'return_value': self.request}),
            ('decode', {'return_value': self.receipt}),
            ('time.monotonic', {'side_effect': lambda: self.clock}),
            ('time.sleep', {'side_effect': self.sleep}),
            ('random.uniform', {'side_effect': lambda low, high: high}),
        ):
            patcher = patch('uenv.bridge.client.' + name, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.clock += seconds

    def test_capacity_retry_preserves_request_and_original_deadline(self):
        self.submit.side_effect = [RpcFailure(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                             'SUBMISSION_CAPACITY'), object()]
        self.assertIs(UEnvClient.submit_prepared(self.client, {}), self.receipt)
        self.assertEqual(self.submit.call_count, 2)
        self.assertTrue(all(call.args == (self.request,) for call in self.submit.call_args_list))
        self.assertAlmostEqual(self.submit.call_args.kwargs['timeout'], 0.07)

    def test_overload_exhausts_budget_without_an_extra_request(self):
        error = RpcFailure(grpc.StatusCode.RESOURCE_EXHAUSTED, 'SUBMISSION_CAPACITY')
        self.submit.side_effect = error
        with self.assertRaises(RpcFailure) as caught:
            UEnvClient.submit_prepared(self.client, {})
        self.assertIs(caught.exception, error)
        self.assertAlmostEqual(self.clock, self.client.rpc_timeout)
        self.assertEqual(self.submit.call_count, 2)

    def test_unknown_outcome_and_other_rejections_are_not_retried(self):
        for status, detail in (
            (grpc.StatusCode.UNAVAILABLE, 'connection lost'),
            (grpc.StatusCode.DEADLINE_EXCEEDED, 'deadline'),
            (grpc.StatusCode.RESOURCE_EXHAUSTED, 'OTHER_CAPACITY'),
            (grpc.StatusCode.INVALID_ARGUMENT, 'SUBMISSION_CAPACITY'),
        ):
            with self.subTest(status=status, detail=detail):
                self.submit.reset_mock()
                error = RpcFailure(status, detail)
                self.submit.side_effect = error
                with self.assertRaises(RpcFailure) as caught:
                    UEnvClient.submit_prepared(self.client, {})
                self.assertIs(caught.exception, error)
                self.submit.assert_called_once()
                self.assertEqual(self.clock, 0)

    def test_immediate_success_does_not_wait(self):
        self.assertIs(UEnvClient.submit_prepared(self.client, {}), self.receipt)
        self.submit.assert_called_once()
        self.assertEqual(self.clock, 0)


if __name__ == '__main__':
    unittest.main()
