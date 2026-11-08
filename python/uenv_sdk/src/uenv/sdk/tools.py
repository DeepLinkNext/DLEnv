"""Public tool definitions and schema conversion.

Worker owns admission, budgets and lifecycle; tool executors run in the task process.
"""

from __future__ import annotations

import inspect
from copy import deepcopy
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol, get_type_hints

from jsonschema import Draft202012Validator

from . import (
    Observation,
    Environment,
    Workspace,
    UEnvModel,
    model_json_schema,
)


class ToolContext(Protocol):
    """Worker's default public capabilities, with no private scoring materials.

    This structural annotation does not enforce runtime authorization. Custom
    test contexts may provide only the attributes a particular tool consumes.
    Workspace and freeze are deliberately absent outside the sandbox scope.
    """

    config: dict
    service_endpoint: str | None
    artifacts: object
    environment: Environment | None
    remaining_timeout_ms: Callable[[], int]


class SandboxToolContext(ToolContext, Protocol):
    """Additional capabilities injected only with a sandbox Environment host."""

    workspace: Workspace
    freeze: Callable[[], None | Awaitable[None]]


@dataclass(frozen=True)
class ToolDefinition:
    description: str
    input_schema: dict
    execute: Callable[..., Observation | Awaitable[Observation]] | None
    entrypoint: str | None = None
    execution_scope: str = "sandbox"
    required_capabilities: tuple[str, ...] = ()
    side_effect: str = "non_idempotent"
    shutdown: Callable | None = None
    native_factory: object | None = None
    config_model: type[UEnvModel] | None = None
    companion: dict | None = None
    # True only when replaying the result plus the restored workspace suffices;
    # no executor memory, external session or background process is required.
    checkpoint_replay_safe: bool = False


def tool(
    function=None,
    *,
    execution_scope="sandbox",
    required_capabilities=(),
    side_effect="non_idempotent",
    config_model=None,
    companion=None,
    checkpoint_replay_safe=False,
):
    """Declare a tool returning Observation; context is injected by the Host."""
    if function is None:
        return lambda fn: tool(
            fn,
            execution_scope=execution_scope,
            required_capabilities=required_capabilities,
            side_effect=side_effect,
            config_model=config_model,
            companion=companion,
            checkpoint_replay_safe=checkpoint_replay_safe,
        )
    if execution_scope not in ("sandbox", "agent_state", "external_service"):
        raise ValueError("INVALID_TOOL_EXECUTION_SCOPE")
    if execution_scope == "external_service":
        required_capabilities = tuple(
            sorted(set(required_capabilities) | {"internet_access.v1"})
        )
    if companion is not None:
        required_capabilities = tuple(
            sorted(set(required_capabilities) | {"companion_container.v1"})
        )
    if side_effect not in ("read_only", "idempotent", "non_idempotent"):
        raise ValueError("INVALID_TOOL_SIDE_EFFECT")
    if config_model is not None and (
        not isinstance(config_model, type) or not issubclass(config_model, UEnvModel)
    ):
        raise TypeError("Tool config_model must inherit UEnvModel")
    if type(checkpoint_replay_safe) is not bool:
        raise TypeError("checkpoint_replay_safe must be bool")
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
    if hints.get("return") is not Observation:
        raise TypeError("Tool return type must be Observation")

    async def execute(arguments, context: ToolContext) -> Observation:
        values = model(**arguments)
        kwargs = {name: getattr(values, name) for name in annotations}
        if "context" in signature.parameters:
            kwargs["context"] = context
        result = function(**kwargs)
        result = await result if inspect.isawaitable(result) else result
        if not isinstance(result, Observation):
            raise TypeError("Tool must return Observation")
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
        companion=deepcopy(companion),
        checkpoint_replay_safe=checkpoint_replay_safe,
    )
