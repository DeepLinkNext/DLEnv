"""Public tool definitions, schema conversion and Agent tool clients.

Worker owns tool execution, admission, budgets and lifecycle.
"""

from __future__ import annotations

import inspect
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Callable, get_type_hints

from jsonschema import Draft202012Validator

from . import (
    Observation,
    UEnvModel,
    model_json_schema,
    structured_part,
    text_part,
)


@dataclass(frozen=True)
class ToolDefinition:
    description: str
    input_schema: dict
    execute: Callable
    entrypoint: str | None = None
    execution_scope: str = "sandbox"
    required_capabilities: tuple[str, ...] = ()
    side_effect: str = "non_idempotent"
    shutdown: Callable | None = None
    native_factory: object | None = None
    config_model: type[UEnvModel] | None = None


def tool(
    function=None,
    *,
    execution_scope="sandbox",
    required_capabilities=(),
    side_effect="non_idempotent",
    config_model=None,
):
    """Declare a Python tool; reserve keyword-only context for Host injection."""
    if function is None:
        return lambda fn: tool(
            fn,
            execution_scope=execution_scope,
            required_capabilities=required_capabilities,
            side_effect=side_effect,
            config_model=config_model,
        )
    if execution_scope not in ("sandbox", "agent_state", "external_service"):
        raise ValueError("INVALID_TOOL_EXECUTION_SCOPE")
    if execution_scope == "external_service":
        required_capabilities = tuple(
            sorted(set(required_capabilities) | {"internet_access.v1"})
        )
    if side_effect not in ("read_only", "idempotent", "non_idempotent"):
        raise ValueError("INVALID_TOOL_SIDE_EFFECT")
    if config_model is not None and (
        not isinstance(config_model, type) or not issubclass(config_model, UEnvModel)
    ):
        raise TypeError("Tool config_model must inherit UEnvModel")
    signature = inspect.signature(function)
    hints = get_type_hints(function, include_extras=True)
    annotations, defaults = {}, {}
    for name, parameter in signature.parameters.items():
        if name == "context":
            if parameter.kind != parameter.KEYWORD_ONLY:
                raise TypeError("Tool context must be keyword-only")
            continue
        if parameter.kind not in (
            parameter.POSITIONAL_OR_KEYWORD,
            parameter.KEYWORD_ONLY,
        ):
            raise TypeError("Tool parameters must have explicit names")
        if name not in hints:
            raise TypeError(f"Tool parameter needs a type: {name}")
        annotations[name] = hints[name]
        if parameter.default is not parameter.empty:
            defaults[name] = parameter.default
    model = type(
        function.__name__ + "Arguments",
        (UEnvModel,),
        {
            "__annotations__": annotations,
            **defaults,
        },
    )
    schema = model_json_schema(
        model, f"urn:uenv:tool:{function.__module__}:{function.__name__}"
    )
    Draft202012Validator.check_schema(schema)
    if "return" not in hints:
        raise TypeError("Tool return needs a type")
    output_validator = None
    if hints["return"] is not Observation:
        output_model = type(
            function.__name__ + "Return",
            (UEnvModel,),
            {"__annotations__": {"value": hints["return"]}},
        )
        output_validator = Draft202012Validator(
            model_json_schema(output_model, schema["$id"] + ":return")
        )

    async def execute(arguments, context):
        values = model(**arguments)
        kwargs = {name: getattr(values, name) for name in annotations}
        if "context" in signature.parameters:
            kwargs["context"] = context
        result = function(**kwargs)
        result = await result if inspect.isawaitable(result) else result
        if output_validator is not None:
            output_validator.validate(
                {
                    "value": result.model_dump()
                    if isinstance(result, UEnvModel)
                    else result
                }
            )
        elif not isinstance(result, Observation):
            raise TypeError("Tool declared Observation but returned another type")
        return result

    return ToolDefinition(
        inspect.getdoc(function) or function.__name__,
        schema,
        execute,
        f"{function.__module__}:{function.__name__}",
        execution_scope,
        tuple(required_capabilities),
        side_effect,
        config_model=config_model,
    )


def observation_from_output(value):
    if isinstance(value, Observation):
        return value
    if isinstance(value, str):
        return Observation([text_part(value)])
    if isinstance(value, UEnvModel):
        return Observation([structured_part(value)])
    if value is None or isinstance(value, (bool, int, float, list, dict)):
        return Observation(
            [text_part(json.dumps(value, ensure_ascii=False, allow_nan=False))]
        )
    raise TypeError("Unsupported tool return type")


class NativeToolAdapter:
    """Framework integrator supplies conversion once; authors do not implement it.

    decode converts JSON to the native Action; encode converts the original
    native return to Observation. The original result can remain in Agent Host
    memory, so the framework need not reconstruct private session objects from RPC.
    """

    def __init__(self, description, input_schema, decode, execute, encode):
        self._decode, self._execute, self._encode = decode, execute, encode
        self.definition = ToolDefinition(
            description, deepcopy(input_schema), self.execute
        )

    @classmethod
    def from_openhands(cls, native_tool, conversation, encode_observation):
        """Use the SDK's existing schema, Action validator and original executor.

        No OpenHands import is required until an integration supplies an actual
        ToolDefinition. encode_observation is the integration's common content
        conversion, not a function each dataset/tool author must implement.
        The native tool here must be the saved original, never its step proxy.
        """
        return cls(
            native_tool.description,
            native_tool.action_type.model_json_schema(),
            native_tool.action_type.model_validate,
            lambda action, context: native_tool(action, conversation),
            encode_observation,
        )

    async def execute(self, arguments, context):
        action = self._decode(arguments)
        result = self._execute(action, context)
        if inspect.isawaitable(result):
            result = await result
        return self._encode(result)


def verify_agent_tools(bindings, actual_tools):
    """Fail before generation if framework defaults add or replace any tool."""
    expected = {item["name"]: item for item in bindings}
    names = [item["name"] for item in actual_tools]
    if len(names) != len(set(names)) or expected != {
        item["name"]: item for item in actual_tools
    }:
        raise ValueError("AGENT_TOOL_TABLE_MISMATCH")
    # Names alone do not prove an execution hook was installed: integration tests
    # must also exercise the proxy and show that every invocation reaches step.


class AgentToolClient:
    """Only calls the Worker transport; never invokes a native executor directly."""

    def __init__(self, step):
        self._step = step

    async def call_tool(self, call):
        return await self._step(deepcopy(call))
