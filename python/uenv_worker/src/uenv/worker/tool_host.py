"""Tool definitions and host-side format conversion, with no budget authority.

The task process executes after Worker admission through step.begin, then
submits the result through step.complete. Native values stay in this process.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import (
    Observation,
    text_part,
    to_wire,
)
from uenv.sdk.errors import RpcError
from uenv.sdk.tools import ToolContext, ToolDefinition

_TOOL_OWNER = ContextVar("uenv_tool_owner", default=None)


@dataclass(frozen=True)
class _RegisteredTool:
    # Shallow record: context/session/executor identity remains task-local and shared.
    binding: dict
    definition: ToolDefinition
    context: ToolContext


def _track_tool_tasks(loop):
    """Track child tasks by their creator, not by unrelated loop activity."""
    existing = loop.get_task_factory()
    if getattr(existing, "_uenv_tracker", False):
        return

    def factory(loop, coro, **kwargs):
        context = kwargs.get("context")
        owner = context.get(_TOOL_OWNER) if context is not None else _TOOL_OWNER.get()
        task = (
            existing(loop, coro, **kwargs)
            if existing
            else asyncio.Task(coro, loop=loop, **kwargs)
        )
        if owner is not None:
            owner._background_tasks.add(task)
        return task

    factory._uenv_tracker = True
    loop.set_task_factory(factory)


class ToolHost:
    """Attempt-local executable table assembled from the selected bindings.

    Native factories are supplied by the selected Agent integration. They read
    framework definitions instead of duplicating the parameter schema in UEnv.
    Agent and tool code share a sandbox, not a Python security boundary.
    """

    def __init__(self, registry):
        self.registry = registry
        self._tools: dict[str, _RegisteredTool] = {}
        self._frozen = False
        self._prepared = False
        self._lock = asyncio.Lock()
        self._background_tasks = set()
        self._background_threads = set()
        self._settled = False

    @property
    def frozen(self):
        return self._settled

    def validate_call(self, binding, call):
        registered = self._tools.get(call["name"])
        if (
            registered is None
            or registered.binding != binding
            or call["implementation"] != binding["implementation"]
        ):
            raise RpcError("TOOL_CALL_BINDING_MISMATCH")
        if "context" in call["arguments"]:
            raise RpcError("TOOL_CONTEXT_IS_SYSTEM_INJECTED")
        try:
            Draft202012Validator(registered.definition.input_schema).validate(call["arguments"])
        except ValidationError:
            raise RpcError("INVALID_TOOL_ARGUMENTS") from None

    def prepare(self, bindings, definitions, contexts, agent):
        if self._prepared or self._frozen:
            raise RuntimeError("TOOL_HOST_ALREADY_PREPARED")
        staged = {}
        for binding in bindings:
            name = binding["name"]
            if name in staged:
                raise ValueError("DUPLICATE_TOOL_NAME")
            owner = binding.get("native_agent")
            if owner is not None:
                if owner != agent:
                    raise ValueError("NATIVE_TOOL_AGENT_MISMATCH")
                if any(
                    binding["implementation"][k] != owner[k]
                    for k in ("version", "digest")
                ):
                    raise ValueError("NATIVE_TOOL_VERSION_MISMATCH")
            key = binding["implementation"]["id"]
            definition = replace(
                definitions[key], input_schema=deepcopy(definitions[key].input_schema)
            )
            self.registry.validate("TypedConfig", binding["config"])
            Draft202012Validator.check_schema(definition.input_schema)
            context = contexts[name]
            # The Host constructs contexts using the one resolved config.
            if context.config != binding["config"]["data"]:
                raise ValueError("TOOL_CONFIG_MISMATCH")
            staged[name] = _RegisteredTool(deepcopy(binding), definition, context)
        self._tools = staged
        self._prepared = True
        return [deepcopy(value.binding) for value in staged.values()]

    async def execute(self, call, execute=None):
        # One reference Host serializes operations, including tools sharing an
        # Environment. Production may parallelize only independent resources.
        async with self._lock:
            _track_tool_tasks(asyncio.get_running_loop())
            threads = set(threading.enumerate())
            token = _TOOL_OWNER.set(self)
            try:
                return await self._execute(call, execute)
            finally:
                _TOOL_OWNER.reset(token)
                self._background_threads.update(set(threading.enumerate()) - threads)

    async def _execute(self, call, execute=None):
        if self._frozen:
            raise RuntimeError("TOOL_HOST_FROZEN")
        registered = self._tools.get(call["name"])
        self.validate_call(registered.binding if registered is not None else None, call)
        definition, context = registered.definition, registered.context
        arguments = deepcopy(call["arguments"])
        json.dumps(arguments, allow_nan=False)
        try:
            value = (execute or definition.execute)(arguments, context)
            if inspect.isawaitable(value):
                value = await value
        except (
            FileNotFoundError,
            FileExistsError,
            IsADirectoryError,
            NotADirectoryError,
        ) as error:
            # These ordinary workspace mistakes are safe public feedback. Never
            # disclose arbitrary exception text, paths, credentials or internals.
            messages = {
                FileNotFoundError: (
                    "TOOL_FILE_NOT_FOUND",
                    "File not found. Check the path.",
                ),
                FileExistsError: ("TOOL_FILE_EXISTS", "File already exists."),
                IsADirectoryError: (
                    "TOOL_EXPECTED_FILE",
                    "The path refers to a directory.",
                ),
                NotADirectoryError: (
                    "TOOL_EXPECTED_DIRECTORY",
                    "The path requires a directory.",
                ),
            }
            code, message = next(
                value for kind, value in messages.items() if isinstance(error, kind)
            )
            return {
                "tool_call_id": call["tool_call_id"],
                "status": "error",
                "observation": to_wire(Observation([text_part(message)])),
                "output_truncated": False,
                "error": {
                    "code": code,
                    "phase": "tool",
                    "message": message,
                    "retryable": False,
                    "operation_id": call["tool_call_id"],
                },
            }
        if not isinstance(value, Observation):
            raise TypeError("Tool must return Observation")
        observation = to_wire(value)
        self.registry.validate("Observation", observation)
        if (observation["terminated"] or observation["episode_truncated"]) and getattr(
            context, "environment", None
        ) is None:
            raise ValueError("TOOL_HAS_NO_ENVIRONMENT_STATE")
        return {
            "tool_call_id": call["tool_call_id"],
            "status": "ok",
            "observation": observation,
            "output_truncated": False,
        }

    async def freeze(self):
        if self._settled:
            return
        self._frozen = True
        async with self._lock:
            for task in tuple(self._background_tasks):
                task.cancel()
            if self._background_tasks:
                await asyncio.gather(*self._background_tasks, return_exceptions=True)
            seen = set()
            for registered in self._tools.values():
                for shutdown in (
                    registered.definition.shutdown,
                    getattr(registered.context, "freeze", None),
                ):
                    if shutdown is not None and shutdown not in seen:
                        seen.add(shutdown)
                        result = shutdown()
                        if inspect.isawaitable(result):
                            await result
            if any(thread.is_alive() for thread in self._background_threads):
                # Unknown threads cannot safely be stopped inside Python.
                # Fail the freeze; Worker must close/kill the role process and
                # must not score a supposedly immutable view.
                raise RuntimeError("TOOL_BACKGROUND_WRITER_NOT_STOPPED")
            self._settled = True
