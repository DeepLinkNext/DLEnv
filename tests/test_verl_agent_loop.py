"""CPU tests of the VeRL extension boundary; framework doubles are explicit.

These exercise UEnv lifecycle/configuration, not GPU sampling or a real VeRL
optimizer. The production module imports the actual AgentLoopBase without a
fallback implementation.
"""

import asyncio
from copy import deepcopy
import importlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from uenv.bridge.integrations.verl.adapter import VerlAdapter

ROOT = Path(__file__).resolve().parents[1]


class VerlAgentLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.identity = {"id":"tokenizers/test", "version":"1.0.0", "digest":"sha256:"+"1"*64}

    async def test_cancel_waits_for_submission_then_cancels_only_own_episodes(self):
        started, release = threading.Event(), threading.Event()
        client = Mock()
        client.prepare.return_value = {
            "run_spec": {"purpose": "training"},
            "episodes": [{"episode_id": "owned"}],
        }

        def submit(prepared):
            started.set()
            if not release.wait(2):
                raise TimeoutError("test submit")

        client.submit_prepared.side_effect = submit
        task = asyncio.create_task(
            VerlAdapter.run_batch(
                client,
                {},
                [],
                tokenizer=self.identity,
            )
        )
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            client.cancel.assert_not_called()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            client.cancel.assert_called_once_with(
                "owned", reason="Trainer cancelled its rollout"
            )
            client.training_results.assert_not_called()
        finally:
            release.set()
            if not task.done():
                task.cancel()

    async def test_stream_yields_before_later_results_and_close_cancels_owned_batch(self):
        from contextlib import aclosing
        client = Mock()
        client.prepare.return_value = {'run_spec': {'purpose': 'training'}, 'episodes': [{'episode_id': 'owned'}]}
        consumed = []
        def results(*args, **kwargs):
            consumed.append(1)
            yield ('first', [])
            consumed.append(2)
            yield ('second', [])
        client.training_results.side_effect = results
        with patch.object(VerlAdapter, 'to_framework_output', side_effect=lambda r, g: r):
            async with aclosing(VerlAdapter.iter_batch(client, {}, [], tokenizer={})) as stream:
                self.assertEqual(await anext(stream), 'first')
                self.assertEqual(consumed, [1])
            client.cancel.assert_called_once_with('owned', reason='Trainer cancelled its rollout')

    async def test_cancel_stops_reader_before_client_can_be_closed(self):
        started, finished = threading.Event(), threading.Event()
        client = Mock()
        client.prepare.return_value = {'run_spec': {'purpose': 'training'}, 'episodes': [{'episode_id': 'owned'}]}
        def results(*args, stop_event, **kwargs):
            started.set()
            try:
                stop_event.wait(2)
                raise InterruptedError('stopped')
                yield
            finally:
                finished.set()
        client.training_results.side_effect = results
        task = asyncio.create_task(VerlAdapter.run_batch(client, {}, [], tokenizer={}))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        self.assertTrue(finished.is_set())
        client.cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
