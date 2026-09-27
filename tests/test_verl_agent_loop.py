"""CPU tests of the VeRL extension boundary; framework doubles are explicit.

These exercise UEnv lifecycle/configuration, not GPU sampling or a real VeRL
optimizer. The production module imports the actual AgentLoopBase without a
fallback implementation.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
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

    async def test_ready_batch_submits_before_queued_preparation(self):
        loop = asyncio.get_running_loop()
        preparing, submitted = asyncio.Event(), asyncio.Event()
        release_prepare, release_other = threading.Event(), threading.Event()
        client = Mock()

        def prepare(*args, **kwargs):
            loop.call_soon_threadsafe(preparing.set)
            if not release_prepare.wait(3):
                raise TimeoutError("test prepare")
            return {"run_spec": {"purpose": "training"}, "episodes": []}

        client.prepare.side_effect = prepare
        client.submit_prepared.side_effect = lambda _: loop.call_soon_threadsafe(submitted.set)
        client.training_results.return_value = iter(())
        with ThreadPoolExecutor(max_workers=1) as executor:
            async def bounded_thread(function, *args, **kwargs):
                return await loop.run_in_executor(executor, partial(function, *args, **kwargs))

            with patch("asyncio.to_thread", side_effect=bounded_thread):
                task = asyncio.create_task(VerlAdapter.run_batch(client, {}, [], tokenizer={}))
                other = None
                try:
                    await asyncio.wait_for(preparing.wait(), 1)
                    other = loop.run_in_executor(executor, release_other.wait, 3)
                    release_prepare.set()
                    # A queued slow preparation must not delay this ready batch's RPC.
                    await asyncio.wait_for(submitted.wait(), 1)
                finally:
                    release_prepare.set()
                    release_other.set()
                    if other is not None:
                        await other
                    await asyncio.wait_for(task, 3)
        client.submit_prepared.assert_called_once()
        client.cancel.assert_not_called()

    async def test_cancel_during_prepare_waits_and_does_not_submit(self):
        loop = asyncio.get_running_loop()
        preparing = asyncio.Event()
        release, finished = threading.Event(), threading.Event()
        client = Mock()

        def prepare(*args, **kwargs):
            loop.call_soon_threadsafe(preparing.set)
            try:
                if not release.wait(3):
                    raise TimeoutError("test prepare")
                return {"run_spec": {"purpose": "training"}, "episodes": [{"episode_id": "unused"}]}
            finally:
                finished.set()

        client.prepare.side_effect = prepare
        task = asyncio.create_task(VerlAdapter.run_batch(client, {}, [], tokenizer={}))
        try:
            await asyncio.wait_for(preparing.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(task.done(), "caller must not close the client while prepare is running")
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        self.assertTrue(finished.is_set())
        client.submit_prepared.assert_not_called()
        client.training_results.assert_not_called()
        client.cancel.assert_not_called()

    async def test_preparation_error_does_not_submit_or_cancel_unsubmitted_ids(self):
        for failure in (ValueError("invalid sample"), None):
            client = Mock()
            client.prepare.side_effect = failure
            client.prepare.return_value = {"run_spec": {"purpose": "evaluation"},
                                           "episodes": [{"episode_id": "unused"}]}
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                await VerlAdapter.run_batch(client, {}, [], tokenizer={})
            client.submit_prepared.assert_not_called()
            client.cancel.assert_not_called()

    async def test_uncertain_submission_cancels_only_prepared_episodes(self):
        client = Mock()
        client.prepare.return_value = {"run_spec": {"purpose": "training"},
                                       "episodes": [{"episode_id": "owned"}]}
        client.submit_prepared.side_effect = TimeoutError("response lost")
        with self.assertRaises(TimeoutError):
            await VerlAdapter.run_batch(client, {}, [], tokenizer={})
        client.cancel.assert_called_once_with("owned", reason="Trainer cancelled its rollout")
        client.training_results.assert_not_called()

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
