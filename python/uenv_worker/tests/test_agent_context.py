import json
import unittest
from copy import deepcopy
from pathlib import Path

from uenv.sdk import Observation, SchemaRegistry, UEnvModel
from uenv.worker.agent_context import WorkerAgentContext


class AgentContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_context_returns_observation_and_copies_task_and_seed(self):
        root = Path(__file__).resolve().parents[3]
        plan = json.loads(
            (
                root / "tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
            ).read_text(encoding="utf-8")
        )

        class Input(UEnvModel):
            __schema_id__ = plan["task"]["input"]["schema_ref"]
            instruction: str

        feedback = {
            "content": [{"kind": "text", "text": "tool feedback"}],
            "terminated": False,
            "episode_truncated": False,
        }

        class Peer:
            def request(self, method, value):
                self.method = method
                if method == "step.begin":
                    return {"call": value}
                return {
                    "tool_call_id": "call-1",
                    "status": "ok",
                    "observation": deepcopy(feedback),
                    "output_truncated": False,
                }

        peer = Peer()
        registry = SchemaRegistry.bundled()
        for schema in (root / "tests/fixtures/contracts/packages/gsm8k/schemas").glob(
            "*.json"
        ):
            registry.register(json.loads(schema.read_text(encoding="utf-8")))

        async def execute(call, callback):
            self.assertEqual(peer.method, "step.begin")
            return {
                "tool_call_id": "call-1",
                "status": "ok",
                "observation": deepcopy(feedback),
                "output_truncated": False,
            }

        context = WorkerAgentContext(peer, registry, [], execute)
        context.bind_task(
            plan["task"],
            {"content": [], "terminated": False, "episode_truncated": False},
            42,
            Input,
        )
        self.assertEqual(context.seed, 42)
        context.task.input.instruction = "changed"
        self.assertNotEqual(context.task.input.instruction, "changed")
        observed = await context.call_tool({"tool_call_id": "call-1"})
        self.assertIsInstance(observed, Observation)
        self.assertEqual(observed.content, feedback["content"])
        self.assertEqual(peer.method, "step.complete")
        observed.content.clear()
        self.assertEqual(context.observation.content, feedback["content"])
