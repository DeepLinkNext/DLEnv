"""Author-side dataset package loading and run-file normalization."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import importlib
import inspect
import json
from pathlib import Path
import sys
import tomllib

import yaml

from uenv.sdk import (
    AgentRunner,
    DatasetAdapter,
    Environment,
    Scorer,
    UEnvModel,
    bind_schema,
    model_json_schema,
)
from uenv.sdk.schema_registry import SchemaRegistry


ALLOWED_DECLARATION_FIELDS = {
    "id",
    "version",
    "entrypoints",
    "models",
    "internet_access",
    "required_capabilities",
    "runtime",
    "required_tool_names",
}
MODEL_ROLES = {
    "input",
    "private_data",
    "environment_config",
    "scorer_config",
    "observation",
    "state",
    "agent_config",
}
RESERVED_MODEL_FIELDS = {
    "episode_id",
    "attempt_id",
    "lease",
    "schema_ref",
    "plan_digest",
    "input_digest",
    "run_id",
    "agent",
    "backend",
    "model",
    "tools",
    "scorer",
    "dataset_package",
    "scoring",
    "limits",
    "purpose",
    "timeout",
}
SUSPECT_MODEL_FIELDS = {"allowed_time": "RunSpec.limits.total_timeout_ms"}


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in keys:
                raise ValueError(
                    f"Duplicate YAML key {key!r} at line {key_node.start_mark.line + 1}"
                )
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def load_yaml(path: Path) -> dict:
    value = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    if not isinstance(value, dict):
        raise ValueError(f"Expected YAML object: {path}")
    return value


def load_symbol(reference: str):
    module_name, symbol_name = reference.split(":", 1)
    return getattr(importlib.import_module(module_name), symbol_name)


def discover_packages(root: Path) -> list[Path]:
    return sorted(path.parent for path in root.glob("*/dataset.yaml"))


def package_schema_id(declaration: dict, model: type[UEnvModel]) -> str:
    existing = model.__dict__.get("__schema_id__")
    if existing and existing.startswith("uenv://schemas/vnext/"):
        return existing
    return (
        f"uenv://packages/{declaration['id']}/{declaration['version']}/{model.__name__}"
    )


def declaration_path(package_dir):
    candidates = [
        Path(package_dir) / name
        for name in ("dataset.yaml", "agent.yaml", "tools.yaml")
        if (Path(package_dir) / name).is_file()
    ]
    if len(candidates) != 1:
        raise ValueError(
            "Exactly one of dataset.yaml, agent.yaml, tools.yaml is required"
        )
    return candidates[0]


def package_role(declaration):
    entries = declaration["entrypoints"]
    if "environment" in entries:
        return "dataset"
    if "agent" in entries:
        return "agent"
    return "tools"


def load_package(package_dir: Path) -> dict:
    package_dir = Path(package_dir).resolve()
    path = declaration_path(package_dir)
    declaration = load_yaml(path)
    validate_declaration(declaration)
    if path.name != package_role(declaration) + ".yaml":
        raise ValueError("Publication filename must match its entrypoints")
    project = tomllib.loads(
        (package_dir / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    if project.get("version") != declaration["version"]:
        raise ValueError(
            "pyproject.toml project.version must match publication version"
        )
    source = package_dir / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    result = {"directory": package_dir, "declaration": declaration, "tools": {}}
    for entry, role in (
        ("dataset_adapter", "adapter"),
        ("environment", "environment"),
        ("scorer", "scorer"),
        ("evaluation", "evaluation"),
        ("agent", "agent"),
    ):
        if entry in declaration["entrypoints"]:
            cls = load_symbol(declaration["entrypoints"][entry])
            result[role] = cls
            if (
                not Path(inspect.getfile(cls))
                .resolve()
                .is_relative_to(source.resolve())
                or f"{cls.__module__}:{cls.__name__}"
                != declaration["entrypoints"][entry]
            ):
                raise ValueError(
                    "Entrypoint must be declared in this package; use a fresh build process"
                )
    for role, reference in declaration.get("models", {}).items():
        if reference.startswith("uenv://schemas/vnext/"):
            if (
                not role.endswith("_config")
                or reference not in SchemaRegistry.bundled().extensions
            ):
                raise ValueError(
                    "Only registered system config schemas may be referenced directly"
                )
            continue
        model = load_symbol(reference)
        if not isinstance(model, type) or not issubclass(model, UEnvModel):
            raise TypeError(f"{reference} must inherit UEnvModel")
        bind_schema(model, package_schema_id(declaration, model))
        result[role + "_model"] = model
    validate_author_package(result)
    if "tools" in declaration["entrypoints"]:
        module_name = declaration["entrypoints"]["tools"]
    else:
        cls = result.get("environment") or result["agent"]
        module_name = cls.__module__.rsplit(".", 1)[0] + ".tools"
    tool_file = source / Path(*module_name.split(".")).with_suffix(".py")
    if tool_file.is_file():
        from uenv.sdk.tools import ToolDefinition

        module = importlib.import_module(module_name)
        if not Path(module.__file__).resolve().is_relative_to(source.resolve()):
            raise ValueError("Tool module loaded from another package")
        result["tools"] = {}
        for name, value in vars(module).items():
            if not isinstance(value, ToolDefinition):
                continue
            if value.native_factory is not None:
                if package_role(declaration) != "agent" or value.entrypoint is not None:
                    raise ValueError(
                        "Native tools must be exports of their Agent package"
                    )
                result["tools"][name] = replace(
                    value, entrypoint=f"{module_name}:{name}"
                )
            elif value.entrypoint == f"{module_name}:{name}":
                result["tools"][name] = value
    if package_role(declaration) == "tools" and not result["tools"]:
        raise ValueError("Independent tool package must export at least one @tool")
    for definition in result["tools"].values():
        if definition.config_model is not None:
            bind_schema(
                definition.config_model,
                package_schema_id(declaration, definition.config_model),
            )
            validate_model_fields(definition.config_model, declaration, config=True)
    return result


def validate_declaration(declaration: dict) -> None:
    unknown = set(declaration) - ALLOWED_DECLARATION_FIELDS
    if unknown:
        raise ValueError(f"Unknown publication fields: {sorted(unknown)}")
    for field in ("id", "version"):
        if not isinstance(declaration.get(field), str) or not declaration[field]:
            raise ValueError(f"{field} must be a non-empty string")
    entries = declaration.get("entrypoints")
    if not isinstance(entries, dict):
        raise ValueError("entrypoints must be an object")
    keys = set(entries)
    if {"dataset_adapter", "environment"} <= keys and not keys - {
        "dataset_adapter",
        "environment",
        "scorer",
        "evaluation",
    }:
        role = "dataset"
    elif keys == {"agent"}:
        role = "agent"
    elif keys == {"tools"}:
        role = "tools"
    else:
        raise ValueError("Choose dataset, agent, or tools entrypoints")
    if "evaluation" in keys and "scorer" not in keys:
        raise ValueError("evaluation requires a scorer in the same dataset package")
    for key, value in entries.items():
        pieces = value.split(":") if isinstance(value, str) else []
        if key == "tools":
            valid = len(pieces) == 1 and all(p.isidentifier() for p in value.split("."))
        else:
            valid = (
                len(pieces) == 2
                and all(p.isidentifier() for p in pieces[0].split("."))
                and pieces[1].isidentifier()
            )
        if not valid:
            raise ValueError("Use module:Class for roles and a module for tools")
    models = declaration.get("models", {})
    allowed_models = (
        MODEL_ROLES - {"agent_config"}
        if role == "dataset"
        else {"agent_config"}
        if role == "agent"
        else set()
    )
    if (
        not isinstance(models, dict)
        or set(models) - allowed_models
        or any(
            not isinstance(v, str) or len(v.split(":")) != 2 for v in models.values()
        )
    ):
        raise ValueError("Unknown publication model roles")
    if role == "dataset" and "input" not in models:
        raise ValueError("dataset.yaml models.input is required")
    if "scorer_config" in models and "scorer" not in entries:
        raise ValueError("scorer_config requires a scorer entrypoint")
    if role != "dataset" and set(declaration) & {"internet_access", "runtime"}:
        raise ValueError(
            "Runtime image and internet access belong to the dataset environment"
        )
    from .runtime_resources import validate_runtime
    validate_runtime(declaration.get("runtime"))
    if type(declaration.get("internet_access", False)) is not bool:
        raise ValueError("internet_access must be a boolean")
    for field in ("required_capabilities", "required_tool_names"):
        values = declaration.get(field, [])
        if (
            not isinstance(values, list)
            or any(not isinstance(v, str) or not v for v in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError(f"{field} must be unique non-empty strings")
    if role != "agent" and "required_tool_names" in declaration:
        raise ValueError("required_tool_names belongs to an Agent")


def validate_author_package(package: dict) -> list[str]:
    """Return semantic warnings; deterministic contract conflicts are errors."""
    declaration = package["declaration"]
    validate_declaration(declaration)
    for role, base in (
        ("adapter", DatasetAdapter),
        ("environment", Environment),
        ("scorer", Scorer),
        ("agent", AgentRunner),
    ):
        cls = package.get(role)
        if cls is not None and (
            not isinstance(cls, type)
            or cls.__bases__ != (base,)
            or inspect.isabstract(cls)
        ):
            raise TypeError(
                f"{role} must be a concrete direct subclass of {base.__name__}"
            )
    evaluation = package.get("evaluation")
    scorer = package.get("scorer")
    if scorer is not None:
        inspect.signature(scorer).bind(
            {}, run_tests=object(), read_artifact=object(), read_trajectory=object()
        )
        if (inspect.iscoroutinefunction(scorer.score)
                or inspect.isgeneratorfunction(scorer.score)
                or inspect.isasyncgenfunction(scorer.score)):
            raise TypeError("Scorer.score must be synchronous")
        inspect.signature(scorer.score).bind(object(), object())
    if evaluation is not None:
        if (not inspect.isfunction(evaluation) or inspect.iscoroutinefunction(evaluation)
                or inspect.isgeneratorfunction(evaluation) or inspect.isasyncgenfunction(evaluation)):
            raise TypeError("evaluation must be a function")
        inspect.signature(evaluation).bind(object(), object())
    environment = package.get("environment")
    if environment is not None:
        # Catch stale author APIs during package validation, before scheduling.
        inspect.signature(environment).bind({}, session=object(), artifacts=object())
        for method, args, kwargs in (
            ("reset", (object(), object()), {"seed": 0}),
            ("state_snapshot", (object(),), {}),
            ("close", (object(),), {}),
        ):
            function = getattr(environment, method)
            if (inspect.iscoroutinefunction(function) or inspect.isgeneratorfunction(function)
                    or inspect.isasyncgenfunction(function)):
                raise TypeError(f"Environment.{method} must be synchronous")
            inspect.signature(function).bind(*args, **kwargs)
    if environment is not None and any(
        name in environment.__dict__ for name in ("step", "parse_action")
    ):
        raise ValueError(
            "Define operations in tools.py; Environment has no step or parser"
        )
    warnings = []
    for role in sorted(MODEL_ROLES):
        model = package.get(role + "_model")
        if model is not None:
            warnings.extend(
                validate_model_fields(
                    model, declaration, config=role.endswith("_config")
                )
            )
    return warnings


def validate_model_fields(model, declaration, *, config=False):
    if package_schema_id(declaration, model).startswith("uenv://schemas/vnext/"):
        return []
    core = SchemaRegistry().core["$defs"]
    control_fields = RESERVED_MODEL_FIELDS | set(core["Limits"]["properties"])
    if config:
        control_fields |= set(core["GenerationConfig"]["properties"])
    warnings = []

    def check(schema, path):
        for name, child in schema.get("properties", {}).items():
            if name in control_fields:
                raise ValueError(f"{path}.{name} shadows system fields")
            if name in SUSPECT_MODEL_FIELDS:
                warnings.append(
                    f"{path}.{name} may duplicate {SUSPECT_MODEL_FIELDS[name]}; automatic validation cannot determine semantic equivalence"
                )
            check(child, path + "." + name)
        for keyword in ("items", "additionalProperties"):
            if isinstance(schema.get(keyword), dict):
                check(schema[keyword], path + "[]")
        for child in schema.get("anyOf", []):
            check(child, path)

    check(
        model_json_schema(model, package_schema_id(declaration, model)), model.__name__
    )
    return warnings


def build_manifest(package: dict, output: Path) -> dict:
    validate_author_package(package)
    declaration = package["declaration"]
    schema_dir = output / "schemas"
    schema_dir.mkdir(parents=True, exist_ok=True)
    artifacts = []
    schema_ids = {}
    roles = list(package["declaration"].get("models", {}))
    for role in roles:
        reference = declaration["models"][role]
        if reference.startswith("uenv://schemas/vnext/"):
            schema_ids[role] = reference
            continue
        model = package[role + "_model"]
        schema_id = package_schema_id(declaration, model)
        if schema_id.startswith("uenv://schemas/vnext/"):
            # Shared models retain the core definition; do not emit a package copy.
            schema_ids[role] = schema_id
            continue
        if schema_id in schema_ids.values():
            schema_ids[role] = schema_id
            continue
        schema = model_json_schema(model, schema_id)
        path = schema_dir / f"{model.__name__}.schema.json"
        content = (json.dumps(schema, ensure_ascii=False, indent=2) + "\n").encode()
        path.write_bytes(content)
        artifacts.append(
            {
                "uri": path.relative_to(output).as_posix(),
                "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
                "media_type": "application/schema+json",
            }
        )
        schema_ids[role] = schema_id
    manifest = {
        "id": declaration["id"],
        "version": declaration["version"],
        "entrypoints": deepcopy(declaration["entrypoints"]),
        "config_schemas": {
            role: schema_ids.get(role + "_config", "uenv://schemas/vnext/EmptyConfig")
            for role in ("environment", "scorer", "agent")
            if role in declaration["entrypoints"]
        },
        "required_capabilities": deepcopy(declaration.get("required_capabilities", [])),
        "artifacts": [],
        "provided_tools": [],
        "schemas": artifacts,
    }
    if package_role(declaration) == "dataset":
        manifest["task_schema"] = schema_ids["input"]
        manifest["internet_access"] = declaration.get("internet_access", False)
    if package_role(declaration) == "agent":
        manifest["required_tool_names"] = declaration.get("required_tool_names", [])
    for name, definition in package.get("tools", {}).items():
        tool_schema = deepcopy(definition.input_schema)
        tool_schema["$id"] = (
            f"uenv://packages/{declaration['id']}/{declaration['version']}/tools/{name}/input"
        )
        path = schema_dir / f"{name}.input.schema.json"
        content = (
            json.dumps(tool_schema, ensure_ascii=False, indent=2) + "\n"
        ).encode()
        path.write_bytes(content)
        reference = {
            "uri": path.relative_to(output).as_posix(),
            "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "media_type": "application/schema+json",
        }
        artifacts.append(reference)
        manifest["provided_tools"].append(
            {
                "implementation": {
                    "id": f"{declaration['id']}/tools/{name}",
                    "version": declaration["version"],
                },
                "entrypoint": definition.entrypoint,
                "config_schema": "uenv://schemas/vnext/EmptyConfig",
                "description": definition.description,
                "input_schema": reference,
                "execution_scope": definition.execution_scope,
                "required_capabilities": list(definition.required_capabilities),
                "side_effect": definition.side_effect,
            }
        )
        if definition.config_model is not None:
            model = definition.config_model
            config_id = package_schema_id(declaration, model)
            schema = model_json_schema(model, config_id)
            path = schema_dir / f"{name}.config.schema.json"
            content = (json.dumps(schema, ensure_ascii=False, indent=2) + "\n").encode()
            path.write_bytes(content)
            artifacts.append(
                {
                    "uri": path.relative_to(output).as_posix(),
                    "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                    "size_bytes": len(content),
                    "media_type": "application/schema+json",
                }
            )
            manifest["provided_tools"][-1]["config_schema"] = config_id
        if definition.companion is not None:
            manifest["provided_tools"][-1]["companion"] = deepcopy(definition.companion)
        if definition.native_factory is not None:
            manifest["provided_tools"][-1]["native"] = True
    if "private_data" in schema_ids:
        manifest["private_schema"] = schema_ids["private_data"]
    if "runtime" in declaration:
        manifest["runtime"] = deepcopy(declaration["runtime"])
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def expand_run(public_run: dict, index: dict, registry=None) -> dict:
    """Normalize public settings using the same installed metadata as Server.

    The index is an installation output. It never supplies a second RunSpec or
    changes the user's selected component. Defaults are filled only here.
    """
    if "schema_version" in public_run:
        raise ValueError("schema_version is generated by the submission boundary")
    registry = registry or SchemaRegistry.bundled()
    run = registry.apply_defaults("RunSpec", public_run)
    run["schema_version"] = "vnext.3"

    def select(reference, role):
        matches = [
            entry
            for entry in index["components"]
            if role in entry["roles"]
            and all(
                reference.get(k) == entry["component"][k] for k in ("id", "version")
            )
            and (
                "digest" not in reference
                or reference["digest"] == entry["component"]["digest"]
            )
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one installed {role} component")
        return matches[0]

    def config(schema_ref, value):
        value = registry.apply_defaults(schema_ref, value)
        registry.validate(schema_ref, value)
        return {"schema_ref": schema_ref, "data": value}

    dataset = select(run["dataset_package"], "environment")
    run["environment"] = config(
        dataset["role_config_schemas"]["environment"], run.get("environment", {})
    )
    scoring = run.get("scoring")
    if not isinstance(scoring, dict) or type(scoring.get("enabled")) is not bool:
        raise ValueError("scoring.enabled must be an explicit boolean")
    if set(scoring) - {"enabled", "config"}:
        raise ValueError("scoring accepts enabled and config only")
    if scoring["enabled"]:
        select(run["dataset_package"], "scorer")
        scoring["config"] = config(
            dataset["role_config_schemas"]["scorer"], scoring.get("config", {})
        )
    elif "config" in scoring:
        raise ValueError("scoring.config is forbidden when scoring is disabled")
    for role in ("agent", "backend"):
        component = select(run[role]["implementation"], role)
        run[role]["config"] = config(
            component["role_config_schemas"][role], run[role].get("config", {})
        )
    names = set()
    for binding in run["tools"]:
        if binding["name"] in names:
            raise ValueError("DUPLICATE_TOOL_NAME")
        names.add(binding["name"])
        component = select(binding["implementation"], "tool")
        owner = component["tool"].get("native_agent")
        if owner and any(
            owner[k] != run["agent"]["implementation"][k] for k in ("id", "version")
        ):
            raise ValueError("NATIVE_TOOL_AGENT_MISMATCH")
        binding["config"] = config(
            component["role_config_schemas"]["tool"], binding.get("config", {})
        )
    registry.validate("RunSpec", run)
    return run
