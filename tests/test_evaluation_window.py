"""Bounded evaluation must refill before a slow neighbour completes."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from uenv.bridge.evaluation import evaluate_prepared
from uenv.bridge.client import UEnvClient


def request(count=4):
    return {"run_spec": {"run_id": "run"}, "batch_id": "batch", "episodes": [
        {"episode_id": str(i), "request_id": "request-" + str(i), "sample_index": i,
         "task": {"sample_id": str(i), "dataset": {"id": "data"}}}
        for i in range(count)]}


class Clock:
    now = 0
    def advance(self, delay):
        self.now += delay


class Server:
    """A completion log with deterministic task durations, not a scoring mock."""
    def __init__(self, clock, durations):
        self.clock, self.durations = clock, durations
        self.registry = SimpleNamespace(validate=lambda *args: None)
        self.submissions, self.running, self.records, self.cursors = [], {}, [], []
        self.max_pending = 0

    def submit_prepared(self, chunk):
        self.submissions.append(deepcopy(chunk))
        for episode in chunk["episodes"]:
            eid = episode["episode_id"]
            self.running.setdefault(eid, (self.clock.now + self.durations[int(eid)], episode))
        self.max_pending = max(self.max_pending, len(self.running))
        return {"batch_id": chunk["batch_id"]}

    def results(self, run_id, after_sequence=0):
        self.cursors.append(after_sequence)
        for eid, (deadline, episode) in list(self.running.items()):
            if deadline <= self.clock.now:
                del self.running[eid]
                self.records.append({"sequence": len(self.records) + 1, "result": {
                    "run_id": run_id, "episode_id": eid, **episode["task"],
                    "execution_status": "completed", "score": {"status": "ok", "reward": 1}}})
        return [e for e in self.records if e["sequence"] > after_sequence]


class EvaluationWindowTests(unittest.TestCase):
    def evaluate(self, client, prepared, **options):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            summary = evaluate_prepared(client, prepared, output=output, **options)
            return summary, [json.loads(row) for row in output.read_text().splitlines()]

    def test_refills_before_slow_result_with_bounded_pending_and_one_cursor(self):
        clock = Clock()
        server = Server(clock, [10, 1, 1, 1])
        original = request()
        with patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
             patch("uenv.bridge.result_reader.time.sleep", clock.advance):
            summary, rows = self.evaluate(server, original, batch_size=2)
        self.assertEqual([row["episode_id"] for row in rows], ["1", "2", "3", "0"])
        self.assertEqual(server.max_pending, 2)
        self.assertLess(clock.now, 10.3)  # Serialized chunks require at least 11 seconds.
        self.assertEqual(summary["episodes"], 4)
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(original, request())
        self.assertEqual(server.cursors, sorted(server.cursors))

    def test_retry_reuses_batch_identity_and_keeps_early_cached_results(self):
        clock = Clock()
        server = Server(clock, [2, 1, 1, 1])
        with patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
             patch("uenv.bridge.result_reader.time.sleep", clock.advance):
            self.evaluate(server, request(), batch_size=2)
            first = deepcopy(server.submissions)
            # All results, including not-yet-resubmitted tail batches, are now in the log.
            server.running.clear()
            server.submit_prepared = lambda chunk: server.submissions.append(deepcopy(chunk))
            summary, rows = self.evaluate(server, request(), batch_size=2)
        self.assertEqual(first, server.submissions[len(first):])
        self.assertEqual(summary["episodes"], 4)
        self.assertEqual(len({row["episode_id"] for row in rows}), 4)

    def test_timeout_applies_to_each_new_submission_not_the_entire_evaluation(self):
        clock = Clock()
        server = Server(clock, [1, 1, 1, 1])
        with patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
             patch("uenv.bridge.result_reader.time.sleep", clock.advance):
            summary, _ = self.evaluate(server, request(), batch_size=1, timeout=2)
        self.assertEqual(summary["episodes"], 4)
        self.assertGreater(clock.now, 4)

    def test_reverse_cached_results_need_no_second_rpc(self):
        server = Server(Clock(), [0] * 20)
        prepared = request(20)
        records = [{"sequence": i + 1, "result": {
            "run_id": "run", "episode_id": episode["episode_id"], **episode["task"],
            "execution_status": "completed"}}
            for i, episode in enumerate(reversed(prepared["episodes"]))]
        server.results = Mock(side_effect=[records, RuntimeError("redundant RPC")])
        summary, _ = self.evaluate(server, prepared, batch_size=1)
        self.assertEqual(summary["episodes"], 20)
        self.assertEqual(server.results.call_count, 1)

    def test_timeout_keeps_written_results_and_stops_further_submission(self):
        clock = Clock()
        server = Server(clock, [20, 1, 20, 1])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            with patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
                 patch("uenv.bridge.result_reader.time.sleep", clock.advance):
                with self.assertRaisesRegex(TimeoutError, "not cancelled"):
                    evaluate_prepared(server, request(), batch_size=2, timeout=3, output=output)
            self.assertEqual(len(output.read_text().splitlines()), 1)
        self.assertEqual([len(c["episodes"]) for c in server.submissions], [2, 1])

    def test_wrong_identity_never_frees_a_slot(self):
        server = Server(Clock(), [0, 0, 0, 0])
        server.results = lambda *a, **kw: [{"sequence": 1, "result": {
            "episode_id": "0", "run_id": "run", "sample_id": "wrong", "dataset": {"id": "data"}}}]
        with self.assertRaisesRegex(ValueError, "Result identity"):
            self.evaluate(server, request(), batch_size=2)
        self.assertEqual(len(server.submissions), 1)

    def test_rejected_refill_preserves_completed_output(self):
        server = Server(Clock(), [0, 0, 0, 0])
        submit = server.submit_prepared
        def submit_once(chunk):
            if server.submissions:
                raise RuntimeError("rejected")
            return submit(chunk)
        server.submit_prepared = submit_once
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                evaluate_prepared(server, request(), batch_size=1, output=output)
            self.assertEqual(len(output.read_text().splitlines()), 1)

    def test_invalid_timeout_rejects_before_submission(self):
        for timeout in (-1, 0, float("nan"), float("inf"), True):
            server = Server(Clock(), [0])
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.evaluate(server, request(1), timeout=timeout)
            self.assertFalse(server.submissions)

    def test_result_reader_interruption_does_not_cancel_tasks(self):
        server = Server(Clock(), [0])
        with self.assertRaises(InterruptedError):
            list(UEnvClient.iter_results(server, request(1), stop_event=SimpleNamespace(is_set=lambda: True)))
        self.assertFalse(server.cursors)

    def test_existing_output_is_never_overwritten_or_resubmitted(self):
        server = Server(Clock(), [0])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            output.write_text("old")
            with self.assertRaises(FileExistsError):
                evaluate_prepared(server, request(1), output=output)
            self.assertEqual(output.read_text(), "old")
        self.assertFalse(server.submissions)
