"""Bounded evaluation must refill before a slow neighbour completes."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from uenv.bridge.evaluation import evaluate_prepared, window_batch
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
        self.rpc_timeout = 30
        self.rpc_budgets = []

    def submit_prepared(self, chunk, **options):
        self.rpc_budgets.append(options.get("timeout"))
        self.submissions.append(deepcopy(chunk))
        for episode in chunk["episodes"]:
            eid = episode["episode_id"]
            self.running.setdefault(eid, (self.clock.now + self.durations[int(eid)], episode))
        self.max_pending = max(self.max_pending, len(self.running))
        return {"batch_id": chunk["batch_id"], "episode_ids": [e["episode_id"] for e in chunk["episodes"]]}

    def results(self, run_id, after_sequence=0, **options):
        self.rpc_budgets.append(options.get("timeout"))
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
            server.submit_prepared = lambda chunk: (server.submissions.append(deepcopy(chunk)) or {
                "batch_id": chunk["batch_id"], "episode_ids": [e["episode_id"] for e in chunk["episodes"]]})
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

    def test_windows_8_16_32_use_distinct_episodes_and_refill_around_slow_neighbour(self):
        for width in (8, 16, 32):
            clock = Clock()
            server = Server(clock, [10] + [0.1] * 69)
            prepared = request(70)
            with self.subTest(width=width), \
                 patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
                 patch("uenv.bridge.result_reader.time.sleep", clock.advance):
                summary, rows = self.evaluate(server, prepared, batch_size=width)
            self.assertEqual(server.max_pending, width)
            self.assertEqual(summary["episodes"], 70)
            self.assertEqual(len({row["sample_id"] for row in rows}), 70)
            submitted = [e["episode_id"] for b in server.submissions for e in b["episodes"]]
            self.assertEqual(submitted, [str(i) for i in range(70)])
            self.assertEqual(rows[-1]["episode_id"], "0")
            self.assertLess(clock.now, 10.3)

    def test_submission_cap_fills_one_window_and_has_stable_distinct_membership(self):
        from uuid import uuid5, NAMESPACE_URL
        clock = Clock()
        server = Server(clock, [0] * 7)
        prepared = request(7)
        summary, rows = self.evaluate(server, prepared, batch_size=5, submission_batch_size=2)
        self.assertEqual([len(b["episodes"]) for b in server.submissions[:3]], [2, 2, 1])
        self.assertEqual(server.max_pending, 5)
        self.assertEqual(summary["episodes"], 7)
        default = window_batch(prepared, 5, 0, 5)
        self.assertEqual(default["batch_id"], str(uuid5(NAMESPACE_URL, "batch:window:5:0")))
        self.assertEqual(default, window_batch(prepared, 5, 0, 5, submission_batch_size=8))
        small = window_batch(prepared, 5, 0, 2, submission_batch_size=2)
        self.assertEqual(small, server.submissions[0])
        self.assertNotEqual(small["batch_id"], default["batch_id"])
        self.assertEqual(small, window_batch(prepared, 5, 0, 2, submission_batch_size=2))
        self.assertEqual(prepared, request(7))

    def test_events_are_isolated_and_terminal_is_flushed_before_observation(self):
        server = Server(Clock(), [0] * 3)
        events, receipts = [], []
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            def observe(event):
                events.append(deepcopy(event))
                if event["event"] == "submission_started":
                    event["episode_ids"].append("observer-mutated")
                elif event["event"] == "accepted":
                    event["receipt"]["episode_ids"].clear()
                elif event["event"] == "terminal":
                    written = [json.loads(row) for row in output.read_text().splitlines()]
                    self.assertEqual(written[-1], event["result"])
                    event["result"]["execution_status"] = "observer-mutated"
            summary = evaluate_prepared(server, request(3), batch_size=1, output=output,
                                        on_event=observe, on_submitted=receipts.append)
            self.assertEqual(summary["execution_status_counts"], {"completed": 3})
            self.assertEqual(len(receipts), 1)
            self.assertEqual([e["event"] for e in events],
                             ["submission_started", "accepted", "terminal"] * 3)
            self.assertEqual(len({e["result"]["episode_id"] for e in events if e["event"] == "terminal"}), 3)

    def test_unsubscribed_evaluation_does_not_copy_measurement_snapshots(self):
        from uenv.bridge import evaluation
        copy = evaluation.deepcopy
        def checked_copy(value):
            self.assertFalse(isinstance(value, dict) and "event" in value)
            return copy(value)
        with patch.object(evaluation, "deepcopy", side_effect=checked_copy):
            summary, _ = self.evaluate(Server(Clock(), [0]), request(1))
        self.assertEqual(summary["episodes"], 1)

    def test_observer_error_preserves_written_result_and_does_not_refill_or_cancel(self):
        server = Server(Clock(), [0] * 3)
        server.cancel_run = Mock()
        def observe(event):
            if event["event"] == "terminal":
                raise RuntimeError("observer failed")
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            with self.assertRaisesRegex(RuntimeError, "observer failed"):
                evaluate_prepared(server, request(3), batch_size=1, output=output, on_event=observe)
            self.assertEqual(len(output.read_text().splitlines()), 1)
        self.assertEqual(len(server.submissions), 1)
        server.cancel_run.assert_not_called()

    def test_overall_deadline_is_distinct_and_bounds_rpc_and_idle_with_partial_output(self):
        clock = Clock()
        server = Server(clock, [1, 10, 10])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            with patch("uenv.bridge.result_reader.time.monotonic", lambda: clock.now), \
                 patch("uenv.bridge.result_reader.time.sleep", clock.advance):
                with self.assertRaisesRegex(TimeoutError, "deadline.*not cancelled"):
                    evaluate_prepared(server, request(3), batch_size=1, timeout=20,
                                      overall_timeout=1.5, output=output)
            self.assertEqual(len(output.read_text().splitlines()), 1)
        self.assertAlmostEqual(clock.now, 1.5)
        self.assertEqual(len(server.submissions), 2)
        self.assertTrue(all(0 < value <= 1.5 for value in server.rpc_budgets))
        self.assertEqual(server.rpc_timeout, 30)

    def test_new_options_reject_before_any_submission(self):
        for options in ({"overall_timeout": value} for value in (-1, 0, True, float("nan"), float("inf"))):
            server = Server(Clock(), [0])
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.evaluate(server, request(1), **options)
            self.assertFalse(server.submissions)
        for options in ({"submission_batch_size": 0}, {"submission_batch_size": True}, {"on_event": 1}):
            server = Server(Clock(), [0])
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.evaluate(server, request(1), **options)
            self.assertFalse(server.submissions)

    def test_invalid_receipt_never_activates_or_polls_results(self):
        server = Server(Clock(), [0])
        server.submit_prepared = Mock(return_value={"batch_id": "wrong", "episode_ids": ["0"]})
        server.results = Mock()
        with self.assertRaisesRegex(ValueError, "RECEIPT_MISMATCH"):
            self.evaluate(server, request(1))
        server.results.assert_not_called()
