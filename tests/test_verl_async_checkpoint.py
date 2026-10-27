"""Exercise patched native VeRL methods on CPU; GPU restart acceptance is separate.

Set UENV_VERL_SOURCE to the pinned checkout, as for test_verl_native.py.
Only infrastructure (Ray, tensors and disk serialization) is replaced here.
"""
import ast
import asyncio
import hashlib
from collections import deque
from contextlib import nullcontext
import json
import os
from pathlib import Path
import pickle
import shutil
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from uenv.bridge.integrations.verl.setup import configure


class Loader:
    def __init__(self, count):
        self.count, self.cursor = count, 0

    def __iter__(self):
        while self.cursor < self.count:
            value = self.cursor
            self.cursor += 1
            yield value

    def state_dict(self):
        return {"cursor": self.cursor}

    def load_state_dict(self, state):
        self.cursor = state["cursor"]


def save(value, path):
    Path(path).write_bytes(pickle.dumps(value))


def load(path, **_):
    return pickle.loads(Path(path).read_bytes())


class NativeCheckpointTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        source = os.environ.get("UENV_VERL_SOURCE")
        if not source:
            raise unittest.SkipTest("Set UENV_VERL_SOURCE to the pinned VeRL checkout")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        spec = json.loads((Path(__file__).parents[1] / "python/uenv_bridge/src/uenv/bridge/integrations/verl/compat.json").read_text())
        for name in spec["files"]:
            target = cls.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(source) / name, target)
        configure(cls.root)

    def methods(self, file, name, names, *, source_text=None, **extra):
        tree = ast.parse(source_text if source_text is not None else
                         (self.root / "verl/experimental/fully_async_policy" / file).read_text())
        original = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == name)
        methods = [x for x in original.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name in names]
        self.assertEqual({x.name for x in methods}, set(names))
        extracted = ast.ClassDef(name=name, bases=[], keywords=[], body=methods, decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=[extracted], type_ignores=[]))
        namespace = dict(asyncio=asyncio, os=os, torch=SimpleNamespace(save=save, load=load),
                         ray=SimpleNamespace(cloudpickle=pickle, get=lambda x: x),
                         RolloutSample=SimpleNamespace, prepare_single_generation_data=lambda x, _: x,
                         Any=object, DictConfig=object, deque=deque)
        namespace.update(extra)
        exec(compile(module, file, "exec"), namespace)
        return namespace[name]

    def rollouter(self, count=450):
        klass = self.methods("fully_async_rollouter.py", "FullyAsyncRollouter", [
            "_feed_samples", "_create_continuous_iterator", "save_checkpoint", "load_checkpoint",
            "acknowledge_samples", "_process_single_sample_streaming",
        ], RolloutSample=SimpleNamespace,
            find_latest_ckpt_path=lambda _: None)
        obj = klass()
        obj.config = SimpleNamespace(trainer=SimpleNamespace(total_epochs=1, resume_mode="resume_path", default_hdfs_dir=None,
                                                            default_local_dir="unused", resume_from_path="unused"),
                                     async_training=SimpleNamespace(trigger_parameter_sync_step=1))
        obj.required_samples = 90
        obj.train_dataloader = Loader(count)
        obj.pending_samples, obj.completed_samples = {}, {}
        obj.data_epoch, obj.global_steps = 0, 1
        obj.total_rollout_steps = count
        obj.dataloader_lock = asyncio.Lock()
        obj.pending_queue = asyncio.Queue(maxsize=128)
        obj.total_generated_samples = obj.dropped_stale_samples = obj.processed_sample_count = 0
        obj._step_generated_samples = 0
        obj.staleness_samples = 0
        return obj

    async def write_checkpoint(self, obj, directory):
        fs = ModuleType("verl.utils.fs")
        fs.local_mkdir_safe = lambda path: Path(path).mkdir(parents=True, exist_ok=True)
        with patch.dict(sys.modules, {"verl.utils.fs": fs}):
            await obj.save_checkpoint(directory)

    async def test_unpatched_cursor_only_checkpoint_reproduces_67_of_90_remainder(self):
        file = "fully_async_rollouter.py"
        relative = "verl/experimental/fully_async_policy/" + file
        spec = json.loads((Path(__file__).parents[1] /
                          "python/uenv_bridge/src/uenv/bridge/integrations/verl/compat.json").read_text())
        change = spec["files"][relative]
        original = (self.root / relative).read_text()
        for before, after in reversed(change["replacements"]):
            self.assertEqual(original.count(after), 1)
            original = original.replace(after, before)
        self.assertEqual(hashlib.sha256(original.encode()).hexdigest(), change["before_sha256"])
        klass = self.methods(file, "FullyAsyncRollouter", ["save_checkpoint", "load_checkpoint"],
                             source_text=original, find_latest_ckpt_path=lambda _: None)
        obj = self.rollouter()
        obj.save_checkpoint = klass.save_checkpoint.__get__(obj)
        obj.train_dataloader.cursor = 383
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "global_step_2"
            await self.write_checkpoint(obj, str(checkpoint))
            resumed = self.rollouter()
            resumed.load_checkpoint = klass.load_checkpoint.__get__(resumed)
            resumed.config.trainer.resume_from_path = str(checkpoint)
            resumed.load_checkpoint()
            remaining = list(resumed.train_dataloader)
        self.assertEqual(len(remaining), 67)
        self.assertEqual(450 - 180 - len(remaining), 203)
        trainer = self.methods("fully_async_trainer.py", "FullyAsyncTrainer",
                               ["_get_samples_from_queue"], time=time)()
        queue = iter([(item, 0) for item in remaining] + [(None, 0)])
        trainer.required_samples = 90
        trainer.dynamic_schedule_enabled = False
        async def get_sample():
            return next(queue)
        trainer.message_queue_client = SimpleNamespace(get_sample=get_sample)
        self.assertEqual(await trainer._get_samples_from_queue(), (None, None))

    async def test_checkpoint_sample_identity_mismatch_does_not_restore_loader(self):
        obj = self.rollouter()
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "global_step_2"
            checkpoint.mkdir()
            obj.config.trainer.resume_from_path = str(checkpoint)
            save({"async_sample_state_version": 1, "dataloader": {"cursor": 383},
                  "next_sample_step": 384, "epoch": 0,
                  "pending": {"expected": pickle.dumps(SimpleNamespace(sample_id="different"))},
                  "completed": {}}, checkpoint / "data.pt")
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                obj.load_checkpoint()
        self.assertEqual(obj.train_dataloader.cursor, 0)
        self.assertEqual(obj.pending_samples, {})

    async def test_trainer_publishes_latest_only_after_model_and_sample_save_succeed(self):
        klass = self.methods("fully_async_trainer.py", "FullyAsyncTrainer", ["_save_checkpoint"])
        class Options(dict):
            __getattr__ = dict.__getitem__
        with tempfile.TemporaryDirectory() as directory:
            latest = Path(directory) / "latest_checkpointed_iteration.txt"
            latest.write_text("1")
            obj = klass()
            obj.config = SimpleNamespace(trainer=Options(default_local_dir=directory, default_hdfs_dir=None))
            obj.current_param_version, obj.use_critic = 2, False
            calls = []
            def save_actor(*args, **kwargs):
                self.assertEqual(latest.read_text(), "1")
                calls.append("actor")
            def save_samples(path):
                self.assertEqual(latest.read_text(), "1")
                calls.append("samples")
                raise OSError("sample snapshot failed")
            obj.actor_rollout_wg = SimpleNamespace(save_checkpoint=save_actor)
            obj.rollouter = SimpleNamespace(save_checkpoint=SimpleNamespace(remote=save_samples))
            with self.assertRaisesRegex(OSError, "snapshot failed"):
                obj._save_checkpoint()
            self.assertEqual(calls, ["actor", "samples"])
            self.assertEqual(latest.read_text(), "1")
            calls.clear()
            obj.rollouter.save_checkpoint.remote = lambda path: calls.append("samples")
            obj._save_checkpoint()
            self.assertEqual(calls, ["actor", "samples"])
            self.assertEqual(latest.read_text(), "2")

    async def test_resume_preserves_383_cursor_with_180_consumed_and_203_unconsumed(self):
        obj = self.rollouter()
        obj.train_dataloader.cursor, obj.global_steps = 383, 384
        # 180 optimizer-consumed, 73 generated, 130 not yet completed.
        for i in range(383):
            sample = SimpleNamespace(sample_id=f"sample_0_{i + 1}", epoch=0,
                                     full_batch={"row": i, "tokens": [i], "logprobs": [-0.2], "version": 2}, rollout_status={})
            target = obj.completed_samples if i < 253 else obj.pending_samples
            target[sample.sample_id] = pickle.dumps(sample)
        obj.acknowledge_samples([f"sample_0_{i + 1}" for i in range(180)])
        expected_ready = dict(obj.completed_samples)
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "global_step_2"
            await self.write_checkpoint(obj, str(checkpoint))
            resumed = self.rollouter()
            resumed.config.trainer.resume_from_path = str(checkpoint)
            resumed.load_checkpoint()
            self.assertEqual(resumed.global_steps, 384)
            ready = []
            async def put(payload):
                ready.append(pickle.loads(payload))
                return True
            resumed.message_queue_client = SimpleNamespace(put_sample=put)
            feeder = asyncio.create_task(resumed._feed_samples())
            pending = []
            while (sample := await resumed.pending_queue.get()) is not None:
                pending.append(sample)
            await feeder
            restored = [s.sample_id for s in ready + pending]
            self.assertEqual(len(restored), len(set(restored)))
            self.assertEqual(set(restored), {f"sample_0_{i + 1}" for i in range(180, 450)})
            self.assertEqual(len(ready), 73)
            self.assertEqual(len(pending), 197)
            self.assertEqual(resumed.completed_samples, expected_ready)
            self.assertEqual(resumed.train_dataloader.cursor, 450)

    async def test_feeder_blocked_on_queue_snapshot_includes_blocked_item(self):
        obj = self.rollouter(150)
        obj.message_queue_client = SimpleNamespace()
        feeder = asyncio.create_task(obj._feed_samples())
        await asyncio.sleep(0)
        self.assertEqual(obj.pending_queue.qsize(), 128)
        self.assertEqual(len(obj.pending_samples), 129)
        with tempfile.TemporaryDirectory() as directory:
            await self.write_checkpoint(obj, directory)
            state = load(Path(directory) / "data.pt")
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
        self.assertEqual(state["dataloader"]["cursor"], len(state["pending"]))
        self.assertEqual(state["next_sample_step"], 130)

    async def test_completed_before_queue_put_ack_cannot_race_checkpoint(self):
        obj = self.rollouter(1)
        entered, release = asyncio.Event(), asyncio.Event()
        class Batch:
            non_tensor_batch = {}
            def __len__(self):
                return 1
        sample = SimpleNamespace(sample_id="sample_0_1", full_batch=Batch(), rollout_status={})
        obj.pending_samples[sample.sample_id] = b'pending'
        async def generate(_):
            return Batch()
        async def stats():
            return {}
        async def put(_=None, **kwargs):
            entered.set()
            await release.wait()
            return True
        # Use a module-level serializable batch substitute in the transport.
        globals_ = obj._process_single_sample_streaming.__func__.__globals__
        globals_["np"] = SimpleNamespace(array=lambda values, dtype: values)
        globals_["ray"] = SimpleNamespace(cloudpickle=SimpleNamespace(dumps=lambda s: s.sample_id.encode()))
        obj.async_rollout_manager = SimpleNamespace(generate_sequences_single=generate)
        obj.get_statistics = stats
        obj.message_queue_client = SimpleNamespace(put_sample=put)
        task = asyncio.create_task(obj._process_single_sample_streaming(sample))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertNotIn(sample.sample_id, obj.pending_samples)
        self.assertIn(sample.sample_id, obj.completed_samples)
        obj.acknowledge_samples([sample.sample_id])
        with tempfile.TemporaryDirectory() as directory:
            await self.write_checkpoint(obj, directory)
            state = load(Path(directory) / "data.pt")
        self.assertEqual(state["completed"], {})
        release.set()
        await task
        self.assertEqual(obj.completed_samples, {})

    async def test_old_missing_and_duplicate_checkpoints_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "global_step_2"
            checkpoint.mkdir()
            obj = self.rollouter()
            obj.config.trainer.resume_from_path = str(checkpoint)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                obj.load_checkpoint()
            save({"cursor": 383}, checkpoint / "data.pt")
            with self.assertRaisesRegex(ValueError, "lose training data"):
                obj.load_checkpoint()
            save({"async_sample_state_version": 1, "pending": {"x": b"x"}, "completed": {"x": b"x"}}, checkpoint / "data.pt")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                obj.load_checkpoint()

    async def test_ack_is_atomic_and_duplicate_ack_fails(self):
        obj = self.rollouter()
        obj.completed_samples = {"a": b"a", "b": b"b"}
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            obj.acknowledge_samples(["a", "missing"])
        self.assertEqual(obj.completed_samples, {"a": b"a", "b": b"b"})
        with self.assertRaises(ValueError):
            obj.acknowledge_samples(["a", "a"])
        obj.acknowledge_samples(["a"])
        with self.assertRaises(ValueError):
            obj.acknowledge_samples(["a"])

    async def test_resume_keeps_epoch_and_does_not_restart_finished_data(self):
        obj = self.rollouter(4)
        obj.config.trainer.total_epochs = 2
        obj.total_rollout_steps = 8
        obj.data_epoch, obj.global_steps, obj.train_dataloader.cursor = 1, 7, 2
        obj.message_queue_client = SimpleNamespace()
        await obj._feed_samples()
        self.assertEqual([obj.pending_queue.get_nowait().sample_id for _ in range(2)],
                         ["sample_1_7", "sample_1_8"])
        self.assertIsNone(obj.pending_queue.get_nowait())
        self.assertEqual(obj.global_steps, 9)
        # The data source may reset its iterator after exhaustion. A completed
        # checkpoint must never request another row even in that case.
        obj.pending_samples.clear()
        obj.train_dataloader.cursor = 0
        await obj._feed_samples()
        self.assertIsNone(obj.pending_queue.get_nowait())
        self.assertEqual(obj.train_dataloader.cursor, 0)

    async def test_failed_snapshot_does_not_replace_previous_checkpoint(self):
        obj = self.rollouter()
        with tempfile.TemporaryDirectory() as directory:
            await self.write_checkpoint(obj, directory)
            previous = (Path(directory) / "data.pt").read_bytes()
            original = obj.save_checkpoint.__func__.__globals__["torch"].save
            def fail_save(state, path):
                Path(path).write_bytes(b"interrupted")
                raise OSError("disk failed")
            obj.save_checkpoint.__func__.__globals__["torch"].save = fail_save
            try:
                with self.assertRaisesRegex(OSError, "disk failed"):
                    await self.write_checkpoint(obj, directory)
            finally:
                obj.save_checkpoint.__func__.__globals__["torch"].save = original
            self.assertEqual((Path(directory) / "data.pt").read_bytes(), previous)

    async def test_generation_failure_propagates_and_stops_monitor(self):
        def create(coro, **_):
            return asyncio.create_task(coro)
        klass = self.methods("fully_async_rollouter.py", "FullyAsyncRollouter", ["fit"], safe_create_task=create)
        obj = klass()
        obj.message_queue_client = object()
        obj.lock = asyncio.Lock()
        obj._resume_event = asyncio.Event()
        cancelled = asyncio.Event()
        async def fail():
            await asyncio.sleep(0)
            raise RuntimeError("queue capacity failure")
        async def monitor():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        obj._streaming_generation_main, obj._async_monitor_loop = fail, monitor
        with self.assertRaisesRegex(RuntimeError, "queue capacity failure"):
            await obj.fit()
        self.assertTrue(cancelled.is_set())

    async def test_queue_capacity_never_silently_discards_a_sample(self):
        klass = self.methods("message_queue.py", "MessageQueue", ["__init__", "put_sample", "get_sample"])
        queue = klass(None, max_queue_size=1)
        await queue.put_sample(b"first")
        with self.assertRaisesRegex(RuntimeError, "refusing to discard"):
            await queue.put_sample(b"second")
        self.assertEqual(await queue.get_sample(), (b"first", 0))
        self.assertEqual(queue.dropped_samples, 0)

    async def test_optimizer_ack_precedes_checkpoint_and_failure_does_not_ack(self):
        klass = self.methods("fully_async_trainer.py", "FullyAsyncTrainer", ["fit_step"],
                             marked_timer=lambda *args, **kwargs: nullcontext(), time=time)
        calls = []
        obj = klass()
        obj.global_steps = obj.epoch = 0
        obj.current_param_version = 0
        obj.config = SimpleNamespace(global_profiler=SimpleNamespace(steps=None))
        obj.timing_raw = {}
        obj.dynamic_resource_controller = None
        obj.dynamic_schedule_enabled = False
        obj._record_train_resource_utilization = lambda **kwargs: None
        obj.optimizer_sample_ids = ["sample-1"]
        obj.rollouter = SimpleNamespace(acknowledge_samples=SimpleNamespace(remote=lambda ids: calls.append(("ack", ids))))
        async def generate(_):
            return object()
        async def async_noop():
            pass
        obj._fit_generate = generate
        obj._fit_update_weights = obj._fit_validate = async_noop
        for name in ("compute_reward", "compute_log_prob", "compute_ref_log_prob", "compute_critic", "compute_advantage", "update_critic", "dump_data", "collect_metrics"):
            setattr(obj, "_fit_" + name, lambda batch: batch)
        for name in ("start_profile", "update_local_step", "stop_profile", "torch_memory", "postprocess_step"):
            setattr(obj, "_fit_" + name, lambda **kwargs: None)
        obj._fit_update_actor = lambda batch: (calls.append("optimizer"), batch)[1]
        obj._fit_save_checkpoint = lambda: calls.append("checkpoint")
        await obj.fit_step()
        self.assertEqual(calls, ["optimizer", ("ack", ["sample-1"]), "checkpoint"])
        calls.clear()
        def fail(_):
            raise RuntimeError("optimizer failed")
        obj._fit_update_actor = fail
        with self.assertRaisesRegex(RuntimeError, "optimizer failed"):
            await obj.fit_step()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
