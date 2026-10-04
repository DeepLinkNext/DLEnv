"""Real MCP HTTP with a framework-neutral client and managed TaskHost."""

import asyncio
import base64
import hashlib
from copy import deepcopy
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from uenv.sdk import AgentRunner, SchemaRegistry, tool, Observation
from uenv.sdk.errors import RpcError
from uenv.worker.task_host import TaskHost


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.executions = []
        self.methods = []
        self.denied = False
        self.cancelled = False
        self.delay = 0

        @tool
        async def echo(value: str | None = None) -> Observation:
            self.executions.append(value)
            await asyncio.sleep(self.delay)
            return Observation(content=str(value))

        identity = {
            "id": "agents/test",
            "version": "1.0.0",
            "digest": "sha256:" + "1" * 64,
        }
        config = {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}}
        self.binding = {
            "name": "echo",
            "implementation": {**identity, "id": "tools/echo"},
            "execution_scope": echo.execution_scope,
            "required_capabilities": [],
            "config": config,
        }
        self.calls = [
            {
                "name": "echo",
                "arguments": {"value": None},
                "generation_id": "g1",
                "tool_call_id": "c1",
                "implementation": self.binding["implementation"],
                "timeout_ms": 1000,
            }
        ]
        owner = self

        class Peer:
            def request(self, method, value):
                owner.methods.append(method)
                if method == "generate":
                    return {"tool_calls": deepcopy(owner.calls)}
                if method == "step.begin":
                    if owner.denied:
                        raise RpcError("TOOL_CALL_LIMIT")
                    return {"call": value}
                if method == "step.complete":
                    if owner.cancelled:
                        return {
                            **value,
                            "status": "cancelled",
                            "error": {
                                "code": "CANCELLED",
                                "phase": "tool",
                                "message": "Cancelled",
                                "retryable": False,
                                "operation_id": value["tool_call_id"],
                            },
                        }
                    return value
                raise AssertionError(method)

        class ClientAgent(AgentRunner):
            async def run(self, context):
                # Framework-neutral integration: no OpenHands imports or
                # per-tool adapters. Discovery uses only public SDK config.
                config = context.mcp_config["mcpServers"]["uenv"]
                async with streamablehttp_client(**config) as (read, write, _):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        generation = await context.generate([])
                        call = generation["tool_calls"][0]
                        result = await client.call_tool(call["name"], call["arguments"])
                        return result.structuredContent["content"]

        self.host = TaskHost(
            SchemaRegistry.bundled(),
            {"tools/echo": echo},
            agent_types={identity["id"]: ClientAgent},
        )
        self.host.bind(Peer())
        self.host.prepare_tools({"tools": [self.binding]})
        self.host.prepare_agent(
            {
                "tools": [self.binding],
                "agent": {"implementation": identity, "config": config},
                "model_id": "test",
            }
        )
        self.context = self.host.context

    async def asyncTearDown(self):
        await asyncio.to_thread(self.host.close)

    async def generate(self):
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self.context.generate([]), self.host.loop)
        )

    async def test_framework_neutral_agent_uses_managed_mcp(self):
        result = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                self.host.agent.run(self.context), self.host.loop
            )
        )
        self.assertEqual(result, [{"kind": "text", "text": "None"}])
        self.assertEqual(self.executions, [None])
        self.assertEqual(self.methods, ["generate", "step.begin", "step.complete"])

    async def test_discovery_calls_identity_replay_and_close_without_credentials(self):
        config = self.context.mcp_config["mcpServers"]["uenv"]
        self.assertEqual(self.context.mcp_config["mcpServers"]["uenv"], config)
        self.assertEqual(set(config), {"url"})
        async with httpx.AsyncClient(headers={"Accept": "application/json, text/event-stream"}) as client:
            response = await client.post(config["url"], json={})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["code"], -32602)
        async with streamablehttp_client(**config) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                self.assertEqual(
                    [t.name for t in (await client.list_tools()).tools], ["echo"]
                )
                rejected = await client.call_tool("echo", {"value": None})
                self.assertEqual(
                    rejected.structuredContent["error"]["code"],
                    "TOOL_CALL_NOT_GENERATED",
                )
                await self.generate()
                result = await client.call_tool("echo", {"value": None})
                self.assertFalse(result.isError)
                self.assertEqual(
                    result.structuredContent["content"], [{"kind": "text", "text": "None"}]
                )
                replay = await client.call_tool("echo", {"value": None})
                self.assertTrue(replay.isError)
                self.assertEqual(self.executions, [None])
                self.assertEqual(
                    self.methods, ["generate", "step.begin", "step.complete"]
                )
                self.host.mcp_server.freeze()
                await self.generate()
                frozen = await client.call_tool("echo", {"value": None})
                self.assertEqual(
                    frozen.structuredContent["error"]["code"], "TOOL_HOST_FROZEN"
                )
        server = self.host.mcp_server
        await asyncio.to_thread(self.host.close)
        self.assertFalse(server.thread.is_alive())
        await asyncio.to_thread(server.close)

    async def test_budget_rejection_never_executes(self):
        self.denied = True
        config = self.context.mcp_config["mcpServers"]["uenv"]
        async with streamablehttp_client(**config) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                await self.generate()
                result = await client.call_tool("echo", {"value": None})
                self.assertEqual(
                    result.structuredContent["error"]["code"], "TOOL_CALL_LIMIT"
                )
                self.assertEqual(self.executions, [])
                self.assertNotIn("step.complete", self.methods)

    async def test_changed_arguments_cannot_claim_generated_call(self):
        await self.generate()
        with self.assertRaisesRegex(Exception, "TOOL_CALL_NOT_GENERATED"):
            await self.context.call_mcp_tool("echo", {})
        self.assertEqual(self.executions, [])

    async def test_worker_cancelled_result_propagates_through_mcp(self):
        self.cancelled = True
        config = self.context.mcp_config["mcpServers"]["uenv"]
        async with streamablehttp_client(**config) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                await self.generate()
                result = await client.call_tool("echo", {"value": None})
                self.assertTrue(result.isError)
                self.assertEqual(self.methods.count("step.begin"), 1)
                self.assertEqual(self.methods.count("step.complete"), 1)

    async def test_image_is_exposed_as_mcp_image_and_canonical_reference(self):
        from uenv.sdk import Observation
        from uenv.worker.interfaces.mcp_server import McpToolServer

        data = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF1sAAAAASUVORK5CYII="
        )
        reference = {
            "uri": "uenv-file://test/image",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "media_type": "image/png",
        }
        observation = Observation(reference)

        async def call(name, args):
            return observation

        def read(artifact):
            self.assertEqual(artifact, reference)
            return data

        server = McpToolServer(
            {"echo": self.host.python_definitions["tools/echo"]}, call, read
        )
        try:
            config = server.client_config["mcpServers"]["uenv"]
            async with streamablehttp_client(**config) as (reader, writer, _):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    result = await client.call_tool("echo", {})
                    self.assertEqual(result.content[0].type, "image")
                    self.assertEqual(base64.b64decode(result.content[0].data), data)
                    self.assertEqual(
                        result.structuredContent["content"], observation.content
                    )
        finally:
            await asyncio.to_thread(server.close)

    async def test_hash_artifact_link_preserves_canonical_reference(self):
        from uenv.worker.interfaces.mcp_server import McpToolServer

        for uri in ("uenv-file://sha256:" + "a" * 64, "file:///test/patch.diff"):
            with self.subTest(uri=uri):
                reference = {"uri": uri, "digest": "sha256:" + "a" * 64,
                             "size_bytes": 12, "media_type": "text/x-diff"}
                observation = Observation(reference)

                async def call(name, args):
                    return observation

                def no_read(artifact):
                    self.fail("A resource link must not read artifact bytes")

                server = McpToolServer(
                    {"echo": self.host.python_definitions["tools/echo"]}, call, no_read
                )
                try:
                    config = server.client_config["mcpServers"]["uenv"]
                    async with streamablehttp_client(**config) as (read, write, _):
                        async with ClientSession(read, write) as client:
                            await client.initialize()
                            result = await client.call_tool("echo", {})
                            self.assertFalse(result.isError)
                            self.assertEqual(result.content[0].type, "resource_link")
                            expected = uri.replace("uenv-file://", "uenv-file:", 1)
                            self.assertEqual(str(result.content[0].uri), expected)
                            self.assertEqual(result.structuredContent["content"],
                                             observation.content)
                            self.assertEqual(observation.content[0]["artifact"], reference)
                finally:
                    await asyncio.to_thread(server.close)

    async def test_unselected_and_invalid_calls_do_not_execute(self):
        config = self.context.mcp_config["mcpServers"]["uenv"]
        async with streamablehttp_client(**config) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                await self.generate()
                self.assertTrue((await client.call_tool("not_selected", {})).isError)
                self.assertTrue((await client.call_tool("echo", {"value": 17})).isError)
                self.assertEqual(self.executions, [])

    async def test_freeze_failure_still_closes_client_and_service(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        self.context.mcp_config
        server = self.host.mcp_server
        closed = Mock()
        self.host.agent.close = closed

        async def failed_freeze():
            raise RuntimeError("freeze failed")

        self.host.host.freeze = failed_freeze
        with self.assertRaisesRegex(RuntimeError, "freeze failed"):
            await asyncio.to_thread(self.host.close)
        closed.assert_called_once()
        self.assertFalse(server.thread.is_alive())
        self.assertFalse(self.host.loop_thread.is_alive())
