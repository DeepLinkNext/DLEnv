"""Attempt-local MCP service over authenticated loopback HTTP.

It exposes the selected Python definitions and delegates every call to Worker
step. It never executes tools itself. Both SDK and native MCP clients use the
same bindings; URLs/tokens are ephemeral Host details, not RunSpec fields.
"""

import asyncio
import base64
import logging
import secrets
import socket
import threading
import time
from contextlib import asynccontextmanager

from uenv.sdk import AgentRuntimeError, to_wire
from uenv.sdk.content import text_content
from uenv.sdk.errors import RpcError


class McpToolServer:
    def __init__(self, definitions, call_tool, read_artifact=None):
        import mcp.types as types
        import uvicorn
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from starlette.applications import Starlette
        from starlette.routing import Mount

        self.token = secrets.token_urlsafe(32)
        token = self.token

        class RedactToken(logging.Filter):
            def filter(self, record):
                record.msg = record.getMessage().replace(token, "[redacted]")
                record.args = ()
                return True

        self._redactor = RedactToken()
        self._log_handlers = list(logging.getLogger().handlers)
        for handler in self._log_handlers:
            handler.addFilter(self._redactor)
        self._frozen = threading.Event()
        self._closed = False
        server = Server("uenv")

        @server.list_tools()
        async def list_tools():
            return [
                types.Tool(
                    name=name,
                    description=value.description,
                    inputSchema=value.input_schema,
                )
                for name, value in definitions.items()
            ]

        @server.call_tool()
        async def invoke(name, arguments):
            try:
                if self._frozen.is_set():
                    raise RpcError("TOOL_HOST_FROZEN")
                if name not in definitions:
                    raise RpcError("TOOL_NOT_SELECTED")
                observation = to_wire(await call_tool(name, arguments))
            except (AgentRuntimeError, RpcError) as error:
                # Preserve Worker failure identity; SDKs must not turn budget
                # rejection into an invented successful tool observation.
                return types.CallToolResult(
                    isError=True,
                    content=[types.TextContent(type="text", text=error.code)],
                    structuredContent={"error": {"code": error.code}},
                )
            except Exception:
                return types.CallToolResult(
                    isError=True,
                    content=[types.TextContent(type="text", text="MCP_TOOL_FAILED")],
                    structuredContent={"error": {"code": "MCP_TOOL_FAILED"}},
                )
            # ToolResult remains the internal canonical result. MCP content is
            # solely its public model-facing view, not a second execution result.
            content = []
            for part in observation["content"]:
                if part["kind"] == "text":
                    content.append(types.TextContent(type="text", text=part["text"]))
                elif part["kind"] == "structured":
                    content.append(
                        types.TextContent(
                            type="text",
                            text=text_content([part]),
                        )
                    )
                elif part["kind"] == "artifact":
                    artifact = part["artifact"]
                    if artifact["media_type"] in {
                        "image/png",
                        "image/jpeg",
                        "image/webp",
                        "image/gif",
                    }:
                        if (
                            read_artifact is None
                            or not 0 < artifact["size_bytes"] <= 1024 * 1024
                        ):
                            raise ValueError("MCP_IMAGE_UNAVAILABLE")
                        data = await asyncio.to_thread(read_artifact, artifact)
                        if len(data) != artifact["size_bytes"]:
                            raise ValueError("MCP_IMAGE_SIZE_MISMATCH")
                        content.append(
                            types.ImageContent(
                                type="image",
                                mimeType=artifact["media_type"],
                                data=base64.b64encode(data).decode(),
                            )
                        )
                        continue
                    content.append(
                        types.ResourceLink(
                            type="resource_link",
                            uri=artifact["uri"],
                            name=artifact["uri"].rsplit("/", 1)[-1],
                            mimeType=artifact["media_type"],
                        )
                    )
                else:
                    raise ValueError("MCP_CONTENT_KIND_NOT_SUPPORTED")
            return types.CallToolResult(content=content, structuredContent=observation)

        manager = StreamableHTTPSessionManager(
            app=server, stateless=True, json_response=True
        )

        @asynccontextmanager
        async def lifespan(app):
            async with manager.run():
                yield

        app = Starlette(
            routes=[Mount("/mcp", app=manager.handle_request)], lifespan=lifespan
        )
        token = self.token

        async def authenticated(scope, receive, send):
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                auth = headers.get(b"authorization", b"").decode()
                if not secrets.compare_digest(auth, "Bearer " + token):
                    await send(
                        {"type": "http.response.start", "status": 401, "headers": []}
                    )
                    await send({"type": "http.response.body", "body": b"Unauthorized"})
                    return
            await app(scope, receive, send)

        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/mcp/"
        self.server = uvicorn.Server(
            uvicorn.Config(
                authenticated,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=2,
            )
        )
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True
        )
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() >= deadline:
                self.close()
                raise RuntimeError("MCP_START_FAILED")
            time.sleep(0.01)

    @property
    def client_config(self):
        return {
            "mcpServers": {
                "uenv": {
                    "url": self.url,
                    "headers": {"Authorization": "Bearer " + self.token},
                }
            }
        }

    def freeze(self):
        self._frozen.set()

    def close(self):
        if self._closed:
            return
        self.freeze()
        self.server.should_exit = True
        self.thread.join(timeout=5)
        self.socket.close()
        if self.thread.is_alive():
            raise RuntimeError("MCP_CLOSE_TIMEOUT")
        for handler in self._log_handlers:
            handler.removeFilter(self._redactor)
        self._closed = True
