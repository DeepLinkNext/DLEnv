"""Verify author lifecycle injection, wire validation and per-call budgets."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from uenv.sdk import Environment, Observation, SchemaRegistry, text_part
from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.worker.environment_host import EnvironmentHost
from uenv.worker.session import SandboxSession

ROOT = Path(__file__).resolve().parents[3]


class EnvironmentHostTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.session = SandboxSession({"session_id": "reset-test"}, self.directory.name)
        self.package = load_package(ROOT / "packages/datasets/gsm8k")
        self.plan = json.loads((ROOT / "tests/fixtures/contracts/episodes/gsm8k/execution_plan.json").read_text())
        self.registry = SchemaRegistry.bundled()
        for path in (ROOT / "tests/fixtures/contracts/packages/gsm8k/schemas").glob("*.json"):
            self.registry.register(json.loads(path.read_text()))
        self.artifacts = object()
        self.host = EnvironmentHost(self.package, self.plan["dataset_package"], self.registry, self.session, self.artifacts)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.session.freeze_tools)

    def prepare(self):
        self.host.prepare({"dataset_package": self.plan["dataset_package"],
                           "session": self.session.identity})

    def reset(self, timeout=1000):
        return self.host.reset({"task": self.plan["task"], "seed": 42, "remaining_timeout_ms": timeout})

    def test_worker_injects_capabilities_and_calls_new_author_api(self):
        calls = []

        class AuthorEnvironment(Environment):
            def reset(self, task, *, seed):
                calls.append((task.input.instruction, seed, self.session, self.artifacts))
                self.session.write_file("initialized", b"ready")
                return Observation(content=[text_part(task.input.instruction)])

            def state_snapshot(self):
                calls.append(self.session.read_file("initialized"))

            def close(self):
                calls.append("closed")

        self.package["environment"] = AuthorEnvironment
        self.prepare()
        result = self.reset()
        self.assertEqual(calls[0][1:], (42, self.session, self.artifacts))
        self.assertEqual(result["content"], [text_part(calls[0][0])])
        self.assertFalse(hasattr(self.host, "context"))
        for name in ("config", "context", "seed", "task", "deadline", "registry"):
            self.assertFalse(hasattr(self.host.environment, name))
        with self.assertRaisesRegex(Exception, "TOOLS_NOT_FROZEN"):
            self.host.state_snapshot({"remaining_timeout_ms": 1000})
        self.host.tools = SimpleNamespace(frozen=True)
        self.assertIsNone(self.host.state_snapshot({"remaining_timeout_ms": 1000}))
        self.assertEqual(calls[-1], b"ready")
        self.host.close()
        self.host.close()
        self.assertEqual(calls.count("closed"), 1)
        with self.assertRaisesRegex(Exception, "ENVIRONMENT_RESET_STATE_INVALID"):
            self.reset()

    def test_expired_reset_does_not_leave_a_stale_cleanup_deadline(self):
        clock = [100.0]
        closed = []

        class SlowEnvironment(Environment):
            def reset(self, task, *, seed):
                clock[0] += 2
                return Observation()

            def close(self):
                self.session.read_file("ready")
                closed.append(True)

        self.package["environment"] = SlowEnvironment
        self.prepare()
        self.session.write_file("ready", b"ok")
        with patch("uenv.worker.session.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                self.reset()
            self.host.close()
        self.assertEqual(closed, [True])

    def test_legacy_reset_is_rejected_before_execution(self):
        class LegacyEnvironment(Environment):
            def reset(self, task, context):
                return Observation()

        self.package["environment"] = LegacyEnvironment
        with self.assertRaises(TypeError):
            validate_author_package(self.package)

    def test_environment_constructor_no_longer_accepts_run_configuration(self):
        class ConfiguredEnvironment(Environment):
            def __init__(self, config, *, session, artifacts):
                super().__init__(session=session, artifacts=artifacts)

            def reset(self, task, *, seed):
                return Observation()

        self.package["environment"] = ConfiguredEnvironment
        with self.assertRaises(TypeError):
            validate_author_package(self.package)

    def test_zero_budget_does_not_enter_dataset_code(self):
        self.prepare()
        with patch.object(self.host.environment, "reset") as reset:
            with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                self.reset(0)
            reset.assert_not_called()

    def test_async_generator_lifecycle_methods_rejected(self):
        async def reset(self, task, *, seed):
            yield Observation()

        async def no_args(self):
            yield None

        for method, function in (("reset", reset), ("state_snapshot", no_args), ("close", no_args)):
            with self.subTest(method=method):
                class InvalidEnvironment(Environment):
                    def reset(self, task, *, seed):
                        return Observation()

                setattr(InvalidEnvironment, method, function)
                self.package["environment"] = InvalidEnvironment
                with self.assertRaisesRegex(TypeError, f"Environment.{method} must be synchronous"):
                    validate_author_package(self.package)


if __name__ == "__main__":
    unittest.main()
