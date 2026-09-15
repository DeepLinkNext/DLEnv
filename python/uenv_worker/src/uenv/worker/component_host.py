"""Managed Python process entrypoint and concrete Agent/Tool/Model RPC handlers.

The launcher supplies a trusted factory from a verified installed package. RPC
requests cannot import arbitrary modules or replace that factory. Private scorer
data must not be supplied to this Agent process.
"""

import asyncio
import importlib
import sys
import threading
import time
from copy import deepcopy
from types import SimpleNamespace

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import AgentRunner, UEnvModel

from .agent_context import WorkerAgentContext
from .rpc import RpcError, RpcPeer
from .tools import ToolHost


class ComponentHost:
    def __init__(
        self,
        registry,
        python_definitions,
        native_factories=None,
        workspace=".",
        contexts=None,
        agent_types=None,
        input_models=None,
        environment_host=None,
        tool_services=None,
    ):
        self.registry = registry
        self.tool_services = deepcopy(tool_services or {})
        self.environment_host = environment_host
        self._tool_deadline = 0.0
        if not agent_types:
            raise ValueError("AGENT_PACKAGE_REQUIRED")
        self.agent_types = agent_types
        self.input_models = input_models or {}
        self.python_definitions = python_definitions
        self.native_factories = native_factories or {}
        self.workspace = workspace
        self.contexts = contexts
        self.bindings = None
        self.agent_spec = None
        self._closed = False
        self.host = ToolHost(registry)
        if environment_host is not None:
            environment_host.tools = self.host
        self.integration = None
        self.mcp_server = None
        self._mcp_lock = threading.Lock()
        self._tools_frozen = False
        self.definitions = {}
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()

    def bind(self, peer):
        self.peer = peer
        environment_handlers = (
            self.environment_host.bind(peer) if self.environment_host else {}
        )
        return {
            **{
                k: v
                for k, v in environment_handlers.items()
                if k.startswith("environment.")
            },
            "tools.prepare": self.prepare_tools,
            "agent.prepare": self.prepare_agent,
            "agent.run": self.run_agent,
            "tools.validate": self.validate_tool,
            "tools.freeze": self.freeze_tools,
            "host.close": self.close,
        }

    def prepare_tools(self, params):
        if self.bindings is not None:
            raise RpcError("TOOL_HOST_ALREADY_PREPARED")
        self.bindings = deepcopy(params["tools"])
        return self.bindings

    def prepare_agent(self, params):
        local = params["tools"]
        if self.agent_spec is not None or local != self.bindings:
            raise RpcError("AGENT_TOOL_TABLE_MISMATCH")
        self.agent_spec = deepcopy(params["agent"])
        implementation = self.agent_spec["implementation"]
        self.registry.validate("TypedConfig", self.agent_spec["config"])
        agent_type = self.agent_types.get(implementation["id"])
        if not isinstance(agent_type, type) or not issubclass(agent_type, AgentRunner):
            raise RpcError("AGENT_ENTRYPOINT_UNAVAILABLE")
        self.agent = agent_type(self.agent_spec["config"]["data"])
        self.context = WorkerAgentContext(
            self.peer, self.registry, self.bindings, self.execute_local
        )
        from .session import RpcFileStore

        self.context.artifacts = RpcFileStore(self.peer)
        self.context.tool_services = deepcopy(self.tool_services)
        selected_python = {
            b["name"]: self.python_definitions[b["implementation"]["id"]]
            for b in self.bindings
            if "native_agent" not in b
        }
        self.context._mcp_factory = lambda: self.mcp_config(selected_python)
        # Only integrations with native framework state need this preparation
        # hook. Every agent, including OpenHands, still runs via AgentRunner.
        prepare = getattr(self.agent, "prepare", None)
        if prepare is not None:
            prepare(
                self.context,
                self.bindings,
                self.native_factories,
                selected_python,
                self.workspace,
                params["model_id"],
            )
            self.integration = self.agent.integration
            self.definitions = {
                **selected_python,
                **self.integration.tool_definitions(),
            }
        else:
            if any("native_agent" in b for b in self.bindings):
                raise RpcError("NATIVE_TOOL_AGENT_MISMATCH")
            self.definitions = selected_python
        from .session import RpcFileStore

        artifacts = RpcFileStore(self.peer)
        contexts = self.contexts or {}
        for binding in self.bindings:
            name = binding["name"]
            if name in contexts:
                continue
            env = self.environment_host
            values = dict(
                config=deepcopy(binding["config"]["data"]),
                service_endpoint=self.tool_services.get(name),
                environment=(
                    env.environment
                    if env and binding["execution_scope"] == "sandbox"
                    else None
                ),
                artifacts=artifacts,
                remaining_timeout_ms=lambda: max(
                    0, int((self._tool_deadline - time.monotonic()) * 1000)
                ),
            )
            if env and binding["execution_scope"] == "sandbox":
                values.update(session=env.session, freeze=env.session.freeze_tools)
            contexts[name] = SimpleNamespace(**values)
        definitions_by_id = {
            b["implementation"]["id"]: self.definitions[b["name"]]
            for b in self.bindings
        }
        self.host.prepare(self.bindings, definitions_by_id, contexts, implementation)
        return self.bindings

    def validate_tool(self, params):
        call, binding = params["call"], params["binding"]
        if binding not in self.bindings:
            raise RpcError("TOOL_EXECUTION_SCOPE_MISMATCH")
        if (
            binding not in self.bindings
            or call["implementation"] != binding["implementation"]
            or call["name"] != binding["name"]
        ):
            raise RpcError("TOOL_CALL_BINDING_MISMATCH")
        try:
            Draft202012Validator(self.definitions[call["name"]].input_schema).validate(
                call["arguments"]
            )
        except ValidationError:
            raise RpcError("INVALID_TOOL_ARGUMENTS") from None
        if "context" in call["arguments"]:
            raise RpcError("TOOL_CONTEXT_IS_SYSTEM_INJECTED")
        return None

    def mcp_config(self, definitions):
        # One task-local service, created only when an Agent requests MCP.
        # Protocol handling uses its own thread; execution returns to the same
        # task loop and ToolHost as direct SDK calls.
        with self._mcp_lock:
            if self._closed or self._tools_frozen:
                raise RpcError("TOOL_HOST_FROZEN")
            if not definitions:
                return {}
            if self.mcp_server is None:
                from .interfaces.mcp_server import McpToolServer

                async def call(name, arguments):
                    return await asyncio.wrap_future(
                        asyncio.run_coroutine_threadsafe(
                            self.context.call_mcp_tool(name, arguments), self.loop
                        )
                    )

                self.mcp_server = McpToolServer(
                    definitions, call, self.context.artifacts.read_artifact
                )
            return self.mcp_server.client_config

    async def execute_local(self, call, execute=None):
        self._tool_deadline = time.monotonic() + call["timeout_ms"] / 1000
        try:
            return await self.host.execute(call, execute)
        finally:
            self._tool_deadline = 0.0

    def freeze_tools(self, params):
        with self._mcp_lock:
            self._tools_frozen = True
            if self.mcp_server:
                self.mcp_server.freeze()
        asyncio.run_coroutine_threadsafe(self.host.freeze(), self.loop).result()
        return None

    def run_agent(self, params):
        schema_id = params["task"]["input"]["schema_ref"]
        model = self.input_models.get(schema_id)
        if model is None:
            # Agent needs a typed public view but need not import environment
            # executable code. Reconstruct it from the validated package schema.
            schema = self.registry.extensions[schema_id]
            from typing import Any

            model = type(
                "PublicInput",
                (UEnvModel,),
                {
                    "__annotations__": {name: Any for name in schema["properties"]},
                    "__schema_id__": schema_id,
                    **{
                        name: None
                        for name in schema["properties"]
                        if name not in schema.get("required", [])
                    },
                },
            )
        self.context.bind_task(
            params["task"], params["observation"], params["seed"], model
        )
        return asyncio.run_coroutine_threadsafe(
            self.agent.run(self.context), self.loop
        ).result()

    def close(self, params=None):
        if self._closed:
            return None
        self._closed = True
        try:
            try:
                try:
                    self.freeze_tools({})
                finally:
                    if self.integration:
                        self.integration.close()
            finally:
                try:
                    if self.mcp_server:
                        self.mcp_server.close()
                finally:
                    if self.environment_host:
                        self.environment_host.close()
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.loop_thread.join(timeout=5)
        return None


def main():
    # Keep the protocol stdout separate from framework/extension prints.
    protocol_out = sys.stdout.buffer
    sys.stdout = sys.stderr
    module_name, function = sys.argv[1].split(":", 1)
    factory = getattr(importlib.import_module(module_name), function)
    component = factory()
    handlers = {}
    peer = RpcPeer(sys.stdin.buffer, protocol_out, handlers, start=False)
    handlers.update(component.bind(peer))
    peer.start()
    try:
        peer.wait()
    finally:
        component.close()


if __name__ == "__main__":
    main()
