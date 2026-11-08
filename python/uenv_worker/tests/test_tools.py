"""Explicit Observation execution tests; Worker gating is tested in Rust."""

import unittest
from copy import deepcopy
from types import SimpleNamespace

from jsonschema import ValidationError
from uenv.sdk import Observation, tool
from uenv.sdk.schema_registry import SchemaRegistry
from uenv.sdk.tools import ToolDefinition
from uenv.sdk.errors import RpcError
from uenv.worker.agent_context import WorkerAgentContext
from uenv.worker.tool_host import ToolHost

AGENT = {"id": "agents/example", "version": "1", "digest": "sha256:" + "a" * 64}


def binding(name, native=False):
    value = {
        "name": name,
        "implementation": {
            "id": f"agents/example/tools/{name}" if native else f"tools/{name}",
            "version": "1",
            "digest": AGENT["digest"],
        },
        "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}},
        "execution_scope": "agent_state" if native else "sandbox",
        "required_capabilities": [],
    }
    if native:
        value["native_agent"] = deepcopy(AGENT)
    return value


class ToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_admission_and_execution_reject_identical_invalid_calls(self):
        from uenv.worker.task_host import TaskHost
        executed = []
        b = binding("checked")
        definition = ToolDefinition("Checked", {
            "type":"object", "properties":{"value":{"type":"integer"}},
            "required":["value"], "additionalProperties":False,
        }, lambda args, ctx: executed.append(args) or Observation([]))
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare([b], {b["implementation"]["id"]:definition}, {"checked":SimpleNamespace(config={})}, AGENT)
        self.addAsyncCleanup(host.freeze)
        adapter = SimpleNamespace(host=host)
        valid = {"name":"checked", "implementation":b["implementation"], "arguments":{"value":1}, "tool_call_id":"c1"}
        for changes, code in [
            ({"arguments":{"value":"wrong"}}, "INVALID_TOOL_ARGUMENTS"),
            ({"arguments":{"value":1,"context":{}}}, "TOOL_CONTEXT_IS_SYSTEM_INJECTED"),
            ({"name":"unknown"}, "TOOL_CALL_BINDING_MISMATCH"),
            ({"implementation":{**b["implementation"],"version":"other"}}, "TOOL_CALL_BINDING_MISMATCH"),
        ]:
            call = {**valid, **changes}
            with self.subTest(code=code), self.assertRaisesRegex(RpcError, code):
                TaskHost.validate_tool(adapter, {"binding":b, "call":call})
            for callback in (None, lambda args, ctx: executed.append(args) or Observation([])):
                with self.subTest(code=code, native=callback is not None), self.assertRaisesRegex(RpcError, code):
                    await host.execute(call, callback)
        self.assertEqual(executed, [])
        self.assertIsNone(TaskHost.validate_tool(adapter, {"binding":b,"call":valid}))
        await host.execute(valid)
        self.assertEqual(executed,[{"value":1}])

    def test_checkpoint_replay_is_explicit_and_boolean(self):
        def example() -> Observation:
            return Observation([])
        self.assertFalse(tool(example).checkpoint_replay_safe)
        self.assertTrue(tool(checkpoint_replay_safe=True)(example).checkpoint_replay_safe)
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "must be bool"):
                tool(checkpoint_replay_safe=value)(example)

    def test_tool_declaration_requires_observation_return_annotation(self):
        def example():
            raise AssertionError("Declaration validation must not execute the tool")

        for annotation in (str, int, dict, list, type(None), None):
            with self.subTest(annotation=annotation):
                example.__annotations__ = (
                    {} if annotation is None else {"return": annotation}
                )
                with self.assertRaisesRegex(TypeError, "return type must be Observation"):
                    tool(example)

    async def test_declared_observation_rejects_ordinary_runtime_values(self):
        for value in ("text", 5, None, [], {}, {"content": []}):
            with self.subTest(value=value):
                @tool
                async def invalid() -> Observation:
                    return value

                with self.assertRaisesRegex(TypeError, "must return Observation"):
                    await invalid.execute({}, None)

    async def test_host_validates_direct_and_native_callback_results(self):
        b = binding("result", True)
        value = Observation(content=[])
        definition = ToolDefinition("Result", {"type": "object"}, lambda args, ctx: value)
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare(
            [b], {b["implementation"]["id"]: definition},
            {"result": SimpleNamespace(config={})}, AGENT,
        )
        self.addAsyncCleanup(host.freeze)
        call = {
            "name": "result", "implementation": b["implementation"],
            "arguments": {}, "tool_call_id": "result-1",
        }
        result = await host.execute(call)
        self.assertEqual(result["observation"], {
            "content": [], "terminated": False, "episode_truncated": False,
        })
        for value in ("text", 5, None, [], {"content": []}):
            for callback in (None, lambda args, ctx: value):
                with self.subTest(value=value, callback=callback is not None):
                    with self.assertRaisesRegex(TypeError, "must return Observation"):
                        await host.execute(call, callback)
        value = Observation(content="text")
        self.assertEqual((await host.execute(call))["observation"]["content"],
                         [{"kind": "text", "text": "text"}])
        for value in (Observation(content={"kind": "text", "text": 5}),
                      Observation(content={"kind": "unknown", "text": "text"})):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                await host.execute(call)

    async def test_freeze_cancels_only_tool_owned_background_tasks(self):
        import asyncio

        writes = []

        @tool
        async def background() -> Observation:
            async def writer():
                await asyncio.sleep(0.05)
                writes.append("unexpected")

            asyncio.create_task(writer())
            return Observation(content='started')

        b = binding("background")
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare(
            [b],
            {b["implementation"]["id"]: background},
            {"background": SimpleNamespace(config={})},
            AGENT,
        )
        unrelated = asyncio.create_task(asyncio.sleep(0.1, result="alive"))
        await host.execute(
            {
                "name": "background",
                "implementation": b["implementation"],
                "arguments": {},
                "tool_call_id": "background-1",
            }
        )
        await host.freeze()
        self.assertEqual(await unrelated, "alive")
        self.assertEqual(writes, [])
        self.assertTrue(host.frozen)

    async def test_shared_state_is_serial_and_freeze_waits_for_active_call(self):
        import asyncio

        entered, release = asyncio.Event(), asyncio.Event()

        @tool
        async def slow(*, context) -> Observation:
            entered.set()
            await release.wait()
            context.writes.append("done")
            return Observation(content='done')

        b = binding("slow")
        context = SimpleNamespace(config={}, writes=[])
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare([b], {b["implementation"]["id"]: slow}, {"slow": context}, AGENT)
        call = {
            "name": "slow",
            "implementation": b["implementation"],
            "arguments": {},
            "tool_call_id": "1",
        }
        running = asyncio.create_task(host.execute(call))
        await entered.wait()
        queued = asyncio.create_task(host.execute({**call, "tool_call_id": "2"}))
        freezing = asyncio.create_task(host.freeze())
        await asyncio.sleep(0)
        self.assertFalse(freezing.done())
        release.set()
        await running
        with self.assertRaisesRegex(RuntimeError, "FROZEN"):
            await queued
        await freezing
        self.assertEqual(context.writes, ["done"])

    async def test_different_native_format_uses_same_selected_table_and_result(self):
        executions = []

        @tool
        def add(value: int, *, context) -> Observation:
            """Add to the current value."""
            executions.append("python")
            return Observation(content=str(context.base + value))

        class NativeAction:
            def __init__(self, amount):
                self.amount = amount

        def original_executor(action, context):
            self.assertIsInstance(action, NativeAction)
            executions.append("native")
            return SimpleNamespace(answer=context.base + action.amount)

        # Fake framework conversion belongs only to this test fixture.
        def execute_native(arguments, context):
            output = original_executor(NativeAction(**arguments), context)
            return Observation(str(output.answer))

        native = ToolDefinition(
            "Native add",
            {
                "type": "object",
                "properties": {"amount": {"type": "integer"}},
                "required": ["amount"],
                "additionalProperties": False,
            },
            execute_native,
        )
        bindings = [binding("add"), binding("native_add", True)]
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare(
            bindings,
            {
                bindings[0]["implementation"]["id"]: add,
                bindings[1]["implementation"]["id"]: native,
            },
            {b["name"]: SimpleNamespace(config={}, base=2) for b in bindings},
            AGENT,
        )
        requests = []

        class Peer:
            def request(self, method, value):
                if method == "step.begin":
                    requests.append(deepcopy(value))
                    return {"call": value}
                if method == "step.complete":
                    return value
                raise AssertionError(method)

        client = WorkerAgentContext(
            Peer(), SchemaRegistry.bundled(), bindings, host.execute
        )
        for b, arguments in zip(bindings, [{"value": 3}, {"amount": 3}]):
            result = await client.call_tool(
                {
                    "tool_call_id": b["name"],
                    "implementation": b["implementation"],
                    "name": b["name"],
                    "arguments": arguments,
                }
            )
            self.assertIsInstance(result, Observation)
            self.assertEqual(result.content, [{"kind": "text", "text": "5"}])
        self.assertEqual(executions, ["python", "native"])
        self.assertEqual(len(requests), 2)
        self.assertNotIn("context", add.input_schema["properties"])

    async def test_bad_arguments_and_context_do_not_execute(self):
        executions = []

        @tool
        def echo(value: int) -> Observation:
            executions.append(value)
            return Observation(content=str(value))

        b = binding("echo")
        host = ToolHost(SchemaRegistry.bundled())
        host.prepare(
            [b],
            {b["implementation"]["id"]: echo},
            {"echo": SimpleNamespace(config={})},
            AGENT,
        )
        for args in (
            {"value": "1"},
            {"value": True},
            {},
            {"value": 1, "extra": 2},
            {"value": 1, "context": {}},
        ):
            with (
                self.subTest(args=args),
                self.assertRaises(RpcError),
            ):
                await host.execute(
                    {
                        "name": "echo",
                        "implementation": b["implementation"],
                        "arguments": args,
                        "tool_call_id": "x",
                    }
                )
        self.assertEqual(executions, [])
        await host.freeze()
        with self.assertRaisesRegex(RuntimeError, "FROZEN"):
            await host.execute({"name": "echo"})

    async def test_denied_transport_never_calls_executor(self):
        from unittest.mock import AsyncMock
        from uenv.sdk import AgentRuntimeError

        class DeniedPeer:
            def request(self, method, call):
                if method != "step.begin":
                    raise AssertionError(method)
                raise RpcError("TOOL_CALL_LIMIT")

        executor = AsyncMock()
        client = WorkerAgentContext(
            DeniedPeer(), SchemaRegistry.bundled(), [], executor
        )
        with self.assertRaisesRegex(AgentRuntimeError, "TOOL_CALL_LIMIT"):
            await client.call_tool({"name": "native", "tool_call_id": "denied"})
        executor.assert_not_awaited()

    def test_native_owner_version_and_duplicate_bindings_are_rejected(self):
        b = binding("native", True)
        for owner, changed in (
            ({}, b),
            (AGENT, {**b, "implementation": {**b["implementation"], "version": "2"}}),
        ):
            with self.assertRaisesRegex(ValueError, "NATIVE_TOOL"):
                ToolHost(SchemaRegistry.bundled()).prepare([changed], {}, {}, owner)
        definition = ToolDefinition(
            "Test native tool", {"type": "object"},
            lambda args, ctx: Observation(content='ok'),
        )
        with self.assertRaisesRegex(ValueError, "DUPLICATE_TOOL_NAME"):
            ToolHost(SchemaRegistry.bundled()).prepare(
                [b, deepcopy(b)],
                {b["implementation"]["id"]: definition},
                {b["name"]: SimpleNamespace(config={})},
                AGENT,
            )


if __name__ == "__main__":
    unittest.main()
