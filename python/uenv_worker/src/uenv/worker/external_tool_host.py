"""Tools for external services, in their own isolated process without a Session."""

import asyncio
import time
from copy import deepcopy
from types import SimpleNamespace

from .rpc import RpcError
from .session import RpcFileStore
from .tools import ToolHost


class ExternalToolHost:
    def __init__(self, registry, definitions):
        self.host = ToolHost(registry)
        self.definitions = definitions
        self.loop = asyncio.new_event_loop()
        self.deadline = 0.0
        self.closed = False

    def bind(self, peer):
        self.artifacts = RpcFileStore(peer)
        return {
            "tools.prepare": self.prepare,
            "tools.validate": self.validate,
            "tools.execute": self.execute,
            "tools.freeze": self.freeze,
            "host.close": self.close,
        }

    def prepare(self, params):
        tools = params["tools"]
        if any(
            b["execution_scope"] != "external_service" or "native_agent" in b
            for b in tools
        ):
            raise RpcError("TOOL_EXECUTION_SCOPE_MISMATCH")
        contexts = {
            b["name"]: SimpleNamespace(
                config=deepcopy(b["config"]["data"]),
                environment=None,
                artifacts=self.artifacts,
                remaining_timeout_ms=lambda: max(
                    0, int((self.deadline - time.monotonic()) * 1000)
                ),
            )
            for b in tools
        }
        return self.host.prepare(tools, self.definitions, contexts, {})

    def validate(self, params):
        self.host.validate_call(params["binding"], params["call"])

    def execute(self, params):
        self.validate(params)
        self.deadline = time.monotonic() + params["call"]["timeout_ms"] / 1000
        try:
            return self.loop.run_until_complete(self.host.execute(params["call"]))
        finally:
            self.deadline = 0.0

    def freeze(self, params=None):
        self.loop.run_until_complete(self.host.freeze())

    def close(self, params=None):
        if not self.closed:
            try:
                self.freeze()
            finally:
                self.closed = True
                self.loop.close()
