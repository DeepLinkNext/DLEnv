"""Agent-side public capabilities over the Worker transport."""

import asyncio
import json
from copy import deepcopy

from uenv.sdk import AgentContext, AgentRuntimeError, Observation, task_from_wire

from .rpc import RpcError, report_component_exception


def observation_from_result(result):
    # Recoverable tool failures already carry the same public feedback recorded
    # by Worker. Never append an unrecorded error message to the model history.
    if result["status"] == "cancelled":
        raise AgentRuntimeError(result["error"])
    return Observation(**deepcopy(result["observation"]))


class WorkerAgentContext(AgentContext):
    def __init__(self, peer, registry, tools, execute_tool=None):
        self._peer, self._registry = peer, registry
        self._tools = deepcopy(tools)
        self._task = None
        self._observation = Observation()
        self._seed = None
        self._execute_tool = execute_tool
        self._step_lock = asyncio.Lock()
        self._tool_failure = None
        self._mcp_factory = None
        self._mcp_pending = {}

    @property
    def mcp_config(self):
        if self._mcp_factory is None:
            raise AgentRuntimeError({"code": "MCP_NOT_PREPARED"})
        return deepcopy(self._mcp_factory())

    def bind_task(self, task, observation, seed, input_model):
        if self._task is not None:
            raise RpcError("AGENT_ALREADY_RUNNING")
        self._registry.validate("TaskSpec", task)
        self._registry.validate("Observation", observation)
        self._task = task_from_wire(task, input_model)
        self._observation = Observation(**deepcopy(observation))
        self._seed = seed

    @property
    def task(self):
        return deepcopy(self._task)

    @property
    def observation(self):
        return deepcopy(self._observation)

    @property
    def tools(self):
        return tuple(deepcopy(self._tools))

    @property
    def seed(self):
        return self._seed

    async def _request(self, method, value):
        try:
            return await asyncio.to_thread(self._peer.request, method, deepcopy(value))
        except RpcError as error:
            raise AgentRuntimeError({"code": error.code}) from error

    async def generate(self, messages, *, enable_tools=True):
        if self._tool_failure is not None:
            raise self._tool_failure
        if type(enable_tools) is not bool:
            raise AgentRuntimeError({"code": "INVALID_GENERATION_REQUEST"})
        request = messages if enable_tools else {"messages": messages, "enable_tools": False}
        generation = await self._request("generate", request)
        python_names = {b["name"] for b in self._tools if "native_agent" not in b}
        self._mcp_pending = {
            c["tool_call_id"]: deepcopy(c)
            for c in generation.get("tool_calls", [])
            if c["name"] in python_names
        }
        return generation

    async def call_mcp_tool(self, name, arguments):
        # MCP carries name/arguments, not UEnv's internal generation identity.
        # Claim an existing generated call; never invent an identity or retry.
        encoded = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        for key, call in list(self._mcp_pending.items()):
            if (
                call["name"] == name
                and json.dumps(
                    call["arguments"],
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                == encoded
            ):
                self._mcp_pending.pop(key)
                return await self.call_tool(call)
        raise AgentRuntimeError({"code": "TOOL_CALL_NOT_GENERATED"})

    async def call_tool(self, call, *, execute=None):
        # One local entry for Python and framework tools. Worker owns the
        # admission/completion transaction; native objects never cross RPC.
        async with self._step_lock:
            if self._tool_failure is not None:
                raise self._tool_failure
            self._mcp_pending.pop(call["tool_call_id"], None)
            if self._execute_tool is None:
                raise AgentRuntimeError({"code": "TOOL_EXECUTOR_UNAVAILABLE"})
            admitted = await self._request("step.begin", call)
            if "result" in admitted:
                result = admitted["result"]
            else:
                effective = admitted["call"]
                try:
                    result = await self._execute_tool(effective, execute)
                except Exception as error:
                    # An admitted call without a reply is uncertain. Do not
                    # fabricate completion or let a framework hide the original
                    # failure by trying the next generation/tool transaction.
                    if isinstance(error, AgentRuntimeError):
                        self._tool_failure = error
                        raise
                    report_component_exception(error)
                    failure = AgentRuntimeError({
                        "code": error.code if isinstance(error, RpcError)
                        else "COMPONENT_CALL_FAILED",
                        "phase": "tool",
                        "operation_id": effective["tool_call_id"],
                    })
                    self._tool_failure = failure
                    raise failure from error
                result = await self._request("step.complete", result)
            self._registry.validate("ToolResult", result)
            self._observation = observation_from_result(result)
            return self.observation
