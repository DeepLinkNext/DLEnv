"""Trusted bootstrap for separately isolated component roles.

Only deployment-selected, read-only installed packages are imported here.
Task input and private scoring data arrive later on distinct RPC channels.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_release import load_release


def settings():
    return json.loads(os.environ["UENV_BOOTSTRAP"])


def registry(config):
    result = SchemaRegistry.bundled()
    for schema in config["schemas"]:
        result.register(schema)
    return result


def package(config):
    return load_release(Path(config["package_directory"]), config["dataset_package"])


def definitions(loaded, config, scope):
    from uenv.sdk.tools import ToolDefinition

    bindings = config.get("tool_bindings", [])
    selected = {
        b["implementation"]["id"]
        for b in bindings
        if b["execution_scope"] == scope and "native_agent" not in b
    }
    declaration = loaded["declaration"]
    result = {
        f"{declaration['id']}/tools/{name}": value
        for name, value in loaded.get("tools", {}).items()
        if f"{declaration['id']}/tools/{name}" in selected
    }
    for installed in config.get("component_packages", []):
        prefix = installed["component"]["id"] + "/tools/"
        if not any(identifier.startswith(prefix) for identifier in selected):
            continue
        package = load_release(installed["directory"], installed["component"])
        result.update(
            {
                prefix + name: value
                for name, value in package["tools"].items()
                if prefix + name in selected
            }
        )
    if scope == "agent_state":
        # Remote tools need a schema in the Agent host, never their executors.
        def remote_only(*args, **kwargs):
            raise RuntimeError("REMOTE_TOOL_REQUIRES_WORKER_STEP")

        for binding in bindings:
            if (
                binding["execution_scope"] != "agent_state"
                and "native_agent" not in binding
            ):
                schema = config["tool_schemas"][binding["name"]]
                result[binding["implementation"]["id"]] = ToolDefinition(
                    schema["description"], schema["input_schema"], remote_only
                )
    return result


def create_environment():
    from .environment_host import EnvironmentHost

    config = settings()
    loaded = package(config)
    return EnvironmentHost(
        loaded,
        config["dataset_package"],
        registry(config),
        None,
        None,
        definitions(loaded, config, "sandbox"),
    )


def create_scorer():
    from .scorer_host import ScorerHost

    config = settings()
    return ScorerHost(package(config), config["dataset_package"], registry(config))


def create_agent():
    from .component_host import ComponentHost

    config = settings()
    loaded = package(config)
    model = loaded["input_model"]

    installed = config["agent_package"]
    agent_release = load_release(installed["directory"], installed["component"])
    agent_types = {config["agent_id"]: agent_release["agent"]}
    native = {}
    for name, entrypoint in config.get("native_factories", {}).items():
        value = agent_release["tools"][entrypoint.split(":")[1]]
        native[name] = getattr(value, "native_factory", None) or value
    return ComponentHost(
        registry(config),
        definitions(loaded, config, "agent_state"),
        native_factories=native,
        input_models={model.__schema_id__: model},
        agent_types=agent_types,
        workspace="/workspace",
    )


def create_model():
    # This trusted transport never imports dataset or Agent executors.
    from .model_host import ModelHost

    config = settings()
    tools = {
        name: SimpleNamespace(**value)
        for name, value in config.get("tool_schemas", {}).items()
    }
    credentials = json.loads(os.environ.get("UENV_MODEL_CREDENTIALS", "{}"))
    return ModelHost(
        registry(config),
        tools,
        lambda reference: credentials[reference] if reference else "",
    )


def create_external_service():
    from .external_tool_host import ExternalToolHost

    config = settings()
    return ExternalToolHost(
        registry(config), definitions(package(config), config, "external_service")
    )
