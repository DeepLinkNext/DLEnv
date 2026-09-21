"""Actual task-local HTTP calls need no bearer credential and retain lifecycle checks."""
import asyncio
from types import SimpleNamespace
import unittest

from aiohttp import ClientSession
from uenv.worker.interfaces.mcp_server import McpToolServer


class McpServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_without_credentials_preserve_selection_and_freeze(self):
        calls = []

        async def call_tool(name, arguments):
            calls.append((name, arguments))
            return {"content": [{"kind": "text", "text": "5"}]}

        server = McpToolServer({"add": SimpleNamespace(
            description="Add", input_schema={"type": "object"})}, call_tool)
        try:
            self.assertEqual(server.client_config, {"mcpServers": {"uenv": {"url": server.url}}})
            async with ClientSession(headers={"Accept": "application/json, text/event-stream"}) as client:
                async def rpc(method, params):
                    async with client.post(server.url, json={"jsonrpc": "2.0", "id": 1,
                                          "method": method, "params": params}) as response:
                        self.assertEqual(response.status, 200)
                        return (await response.json())["result"]

                result = await rpc("tools/list", {})
                self.assertEqual([tool["name"] for tool in result["tools"]], ["add"])
                result = await rpc("tools/call", {"name": "add", "arguments": {"a": 2, "b": 3}})
                self.assertFalse(result.get("isError", False))
                self.assertEqual(result["content"][0]["text"], "5")
                server.freeze()
                result = await rpc("tools/call", {"name": "add", "arguments": {}})
                self.assertTrue(result["isError"])
                self.assertEqual(result["content"][0]["text"], "TOOL_HOST_FROZEN")
                self.assertEqual(len(calls), 1)
        finally:
            await asyncio.to_thread(server.close)
        self.assertFalse(server.thread.is_alive())
