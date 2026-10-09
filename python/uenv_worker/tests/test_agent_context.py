import json
import unittest
import contextlib
import io
from copy import deepcopy
from pathlib import Path

from uenv.sdk import AgentRuntimeError, Observation, SchemaRegistry, UEnvModel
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

    async def test_unexpected_tool_failure_is_sticky_without_false_completion(self):
        class Peer:
            def __init__(self): self.calls = []
            def request(self, method, value):
                self.calls.append(method)
                return {"call": value}
        async def broken(call, callback):
            raise TypeError("private payload must not leave the task")
        peer = Peer()
        context = WorkerAgentContext(peer, SchemaRegistry.bundled(), [], broken)
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            with self.assertRaises(AgentRuntimeError) as first:
                await context.call_tool({"tool_call_id": "first"})
        self.assertEqual(first.exception.code, "COMPONENT_CALL_FAILED")
        self.assertNotIn("private payload", str(first.exception))
        self.assertIn("TypeError", diagnostics.getvalue())
        self.assertNotIn("private payload", diagnostics.getvalue())
        for operation in (context.generate([]), context.call_tool({"tool_call_id": "second"})):
            with self.assertRaises(AgentRuntimeError) as later:
                await operation
            self.assertIs(later.exception, first.exception)
        self.assertEqual(peer.calls, ["step.begin"])

    async def test_known_tool_error_keeps_original_code(self):
        class Peer:
            def request(self, method, value): return {"call": value}
        original = AgentRuntimeError({"code": "TOOL_BACKGROUND_WRITER_NOT_STOPPED"})
        async def broken(call, callback): raise original
        context = WorkerAgentContext(Peer(), SchemaRegistry.bundled(), [], broken)
        with self.assertRaises(AgentRuntimeError) as raised:
            await context.call_tool({"tool_call_id": "first"})
        self.assertIs(raised.exception, original)


class CountedSummaryContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_tools_uses_the_same_generate_rpc_and_default_keeps_original_wire(self):
        class Peer:
            def __init__(self): self.requests=[]
            def request(self, method, value):
                self.requests.append((method,deepcopy(value)))
                return {"response":[],"finish_reason":"stop"}
        peer=Peer();context=WorkerAgentContext(peer,SchemaRegistry.bundled(),[])
        messages=[{"role":"user","content":[]}]
        await context.generate(messages)
        await context.generate(messages,enable_tools=False)
        self.assertEqual(peer.requests,[("generate",messages),
                          ("generate",{"messages":messages,"enable_tools":False})])
        messages[0]["content"].append({"kind":"text","text":"changed"})
        self.assertEqual(peer.requests[1][1]["messages"][0]["content"],[])

    async def test_invalid_modes_never_reach_the_model_rpc(self):
        class Peer:
            def request(self,*args): raise AssertionError("invalid mode must not dispatch")
        context=WorkerAgentContext(Peer(),SchemaRegistry.bundled(),[])
        for invalid in (None,0,1,"none",[],{}):
            with self.subTest(invalid=invalid),self.assertRaises(AgentRuntimeError) as error:
                await context.generate([],enable_tools=invalid)
            self.assertEqual(error.exception.code,"INVALID_GENERATION_REQUEST")
