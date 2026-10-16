"""Verify author lifecycle injection, wire validation and per-call budgets."""

import json
import asyncio
import base64
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from uenv.sdk import Environment, Observation, SchemaRegistry
from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.worker.environment_host import EnvironmentHost
from uenv.worker.session import SandboxSession
from uenv.worker.agent_context import WorkerAgentContext
from uenv.worker.openai_model_provider import OpenAIModelProvider

ROOT = Path(__file__).resolve().parents[3]


class EnvironmentHostTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.session = SandboxSession({"session_id": "reset-test"}, self.directory.name)
        self.package = load_package(ROOT / "packages/datasets/gsm8k")
        self.plan = json.loads((ROOT / "tests/fixtures/contracts/episodes/gsm8k/execution_plan.json").read_text())
        from uenv.sdk.modeling import model_json_schema
        self.plan["task"]["input"]["schema_ref"] = self.package["input_model"].__schema_id__
        self.registry = SchemaRegistry.bundled()
        self.registry.register(model_json_schema(self.package["input_model"], self.package["input_model"].__schema_id__))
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
                calls.append((task.input.instruction, seed, self.workspace, self.artifacts))
                self.workspace.write_file("initialized", b"ready")
                return Observation(content=task.input.instruction)

            def close(self):
                calls.append("closed")

        self.package["environment"] = AuthorEnvironment
        self.prepare()
        result = self.reset()
        self.assertEqual(calls[0][1:], (42, self.session, self.artifacts))
        self.assertEqual(result["content"], [{"kind": "text", "text": calls[0][0]}])
        self.assertEqual(self.session.read_file("initialized"), b"ready")
        self.assertFalse(hasattr(self.host, "context"))
        for name in ("config", "context", "seed", "task", "deadline", "registry"):
            self.assertFalse(hasattr(self.host.environment, name))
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
                self.workspace.read_file("ready")
                closed.append(True)

        self.package["environment"] = SlowEnvironment
        self.prepare()
        self.session.write_file("ready", b"ok")
        with patch("uenv.worker.session.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                self.reset()
            self.host.close()
        self.assertEqual(closed, [True])

    def test_mixed_author_content_reaches_model_and_keeps_reference_in_history(self):
        image = b"image fixture"
        reference = {
            "uri": "uenv-file://sha256:" + hashlib.sha256(image).hexdigest(),
            "digest": "sha256:" + hashlib.sha256(image).hexdigest(),
            "size_bytes": len(image), "media_type": "image/png",
        }
        class AuthorEnvironment(Environment):
            def reset(self, task, *, seed):
                return Observation([task.input.instruction, reference, "Compare:", reference, "Explain."])
        self.package["environment"] = AuthorEnvironment
        self.prepare()
        observation = self.reset()
        plan = self.plan
        calls = []
        def read(ref):
            self.assertEqual(ref, reference)
            return image
        provider = OpenAIModelProvider({}, read_artifact=read)
        class Peer:
            def request(self, method, messages):
                if method != "generate":raise AssertionError(method)
                value = provider.generate({
                    "model": plan["model"], "messages": messages, "tools": [],
                    "generation_id": "mixed-1", "seed": 42, "remaining_timeout_ms": 1000,
                })
                calls.append(value)
                return value
        context = WorkerAgentContext(Peer(), self.registry, [])
        context.bind_task(plan["task"], observation, 42, self.package["input_model"])
        agent = load_package(ROOT / "packages/agents/plain_agent")["agent"](
            {"history_policy": "full", "system_prompt": "Read the images.", "final_answer_tool": ""})
        response = {"model": plan["model"]["model_id"], "choices": [
            {"finish_reason": "stop", "message": {"content": "answer"}}
        ], "usage": {"completion_tokens": 1}}
        with patch("uenv.worker.openai_model_provider.open_model_request",
                   return_value=io.BytesIO(json.dumps(response).encode())) as send:
            answer = asyncio.run(agent.run(context))
        self.assertEqual(answer, [{"kind": "text", "text": "answer"}])
        messages = json.loads(send.call_args.args[0].data)["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": "Read the images."})
        self.assertEqual([p["type"] for p in messages[1]["content"]],
                         ["text", "image_url", "text", "image_url", "text"])
        self.assertEqual(messages[1]["content"][1]["image_url"]["url"],
                         "data:image/png;base64," + base64.b64encode(image).decode())
        self.assertEqual(calls[0]["messages"][1]["content"], observation["content"])
        self.assertEqual(calls[0]["messages"][1]["content"][1]["artifact"], reference)

    def test_finalize_preserves_default_and_rejects_duplicate(self):
        self.prepare(); self.reset()
        answer = [{"kind": "text", "text": "answer"}]
        params = {"final_answer": answer, "remaining_timeout_ms": 1000}
        self.assertEqual(self.host.finalize(params), answer)
        with self.assertRaisesRegex(Exception, "ENVIRONMENT_FINALIZE_STATE_INVALID"):
            self.host.finalize(params)

    def test_finalize_runs_with_own_budget_and_propagates_failure(self):
        class Finalizer(Environment):
            def reset(self, task, *, seed):
                return Observation()
            def finalize(self, task, final_answer):
                self.workspace.write_file("snapshot", b"exact \n")
                raise RuntimeError("SNAPSHOT_FAILED")
        self.package["environment"] = Finalizer
        self.prepare(); self.reset()
        self.session.freeze_tools()
        with self.assertRaisesRegex(RuntimeError, "SNAPSHOT_FAILED"):
            self.host.finalize({"final_answer": [], "remaining_timeout_ms": 1000})
        self.assertEqual(self.session.read_file("snapshot"), b"exact \n")
        with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
            self.session.write_file("late", b"forbidden")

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
                super().__init__(workspace=session, artifacts=artifacts)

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

        for method, function in (("reset", reset), ("close", no_args)):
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
