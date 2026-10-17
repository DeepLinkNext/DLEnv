"""R0 result reconnect reuses the durable result cursor; it is not execution resume."""

import unittest
from threading import Event
import importlib.util
from pathlib import Path

_RESULT_READER = (
    Path(__file__).resolve().parents[1]
    / "python/uenv_bridge/src/uenv/bridge/result_reader.py"
)
_SPEC = importlib.util.spec_from_file_location("uenv_bridge_result_reader", _RESULT_READER)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
ResultReader = _MODULE.ResultReader


class _Registry:
    def validate(self, name, value):
        if name != "BatchRequest":
            raise AssertionError(name)


class _Client:
    registry = _Registry()

    def __init__(self, event):
        self.event = event
        self.cancel_calls = 0
        self.read_calls = 0

    def results(self, run_id, *, after_sequence):
        self.read_calls += 1
        if self.read_calls > 1 and after_sequence == 0:
            return [self.event]
        return []

    def cancel(self, *args, **kwargs):
        self.cancel_calls += 1


class ResultReaderReconnectTests(unittest.TestCase):
    def test_new_reader_observes_same_terminal_result_without_cancel(self):
        prepared = {
            "batch_id": "batch-1",
            "run_spec": {"run_id": "run-1"},
            "episodes": [{
                "episode_id": "episode-1",
                "task": {"sample_id": "sample-1", "dataset": {"id": "set-1"}},
            }],
        }
        result = {
            "run_id": "run-1", "episode_id": "episode-1", "sample_id": "sample-1",
            "dataset": {"id": "set-1"}, "execution_status": "completed",
        }
        client = _Client({"sequence": 1, "result": result})

        # The first process stops polling without invoking Cancel.
        stop = Event()
        disconnected = ResultReader(client, prepared, timeout=1, stop_event=stop,
                                    on_idle=stop.set)
        disconnected.activate(["episode-1"])
        with self.assertRaises(InterruptedError):
            list(disconnected)

        # A new process uses the same prepared identity and reads the stored event.
        reconnected = ResultReader(client, prepared, timeout=1)
        reconnected.activate(reconnected.pending)
        self.assertEqual(list(reconnected), [result])
        self.assertEqual(client.read_calls, 2)
        self.assertEqual(client.cancel_calls, 0)

    def test_instance_interaction_results_do_not_require_dataset_identity(self):
        prepared = {
            "batch_id": "batch-instance",
            "run_spec": {"run_id": "run-instance", "execution_kind": "instance_interaction"},
            "episodes": [{"episode_id": "episode-instance", "task": {}}],
        }
        result = {
            "run_id": "run-instance", "episode_id": "episode-instance",
            "execution_kind": "instance_interaction", "execution_status": "completed",
        }
        client = _Client({"sequence": 1, "result": result})
        reader = ResultReader(client, prepared, timeout=1)
        reader.activate(["episode-instance"])

        self.assertEqual(list(reader), [result])
        self.assertEqual(client.cancel_calls, 0)


if __name__ == "__main__":
    unittest.main()
