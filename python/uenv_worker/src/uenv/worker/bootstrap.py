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
    # Consume process construction data once. Child shells should not inherit
    # the package/schema table (which can exceed terminal environment limits).
    return json.loads(os.environ.pop("UENV_BOOTSTRAP"))


def registry(config):
    result = SchemaRegistry.bundled()
    for schema in config["schemas"]:
        result.register(schema)
    return result


def package(config):
    return load_release(Path(config["package_directory"]), config["dataset_package"])


def definitions(loaded, config, scope):

    bindings = config.get("tool_bindings", [])
    selected = {
        b["implementation"]["id"]
        for b in bindings
        if (scope is None or b["execution_scope"] == scope) and "native_agent" not in b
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
    return result


def create_scorer():
    from .scorer_host import ScorerHost

    config = settings()
    return ScorerHost(package(config), config["dataset_package"], registry(config))


def create_agent():
    from .task_host import TaskHost
    from .environment_host import EnvironmentHost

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
    # Both hosts share this task process and the same immutable schema set.
    task_registry = registry(config)
    return TaskHost(
        task_registry,
        definitions(loaded, config, None),
        native_factories=native,
        input_models={model.__schema_id__: model},
        agent_types=agent_types,
        workspace="/workspace",
        tool_services=config.get("tool_services", {}),
        environment_host=EnvironmentHost(
            loaded, config["dataset_package"], task_registry, None, None
        ),
    )


def create_model():
    # This trusted transport never imports dataset or Agent executors.
    from .model_host import ModelHost

    config = settings()
    tools = {
        name: SimpleNamespace(**value)
        for name, value in config.get("tool_schemas", {}).items()
    }
    credentials = json.loads(os.environ.pop("UENV_MODEL_CREDENTIALS", "{}"))
    return ModelHost(
        registry(config),
        tools,
        lambda reference: credentials.get(reference, "") if reference else "",
        authorized_model=config["model"],
    )
