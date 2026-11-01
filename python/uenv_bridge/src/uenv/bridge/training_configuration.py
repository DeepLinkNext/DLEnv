"""Authored training inputs and fixed recipe validation shared by native adapters."""
from copy import deepcopy
import json
import math
from pathlib import Path


def load_training_files(run_path, trainer_path, *, framework):
    """Resolve authored file paths before registration and fingerprinting."""
    from uenv.sdk.package_loader import load_yaml
    from .integrations import get_framework
    run_path, trainer_path = Path(run_path).absolute(), Path(trainer_path).absolute()
    run, trainer = load_yaml(run_path), load_yaml(trainer_path)
    tls = trainer.get("uenv", {}).get("tls")
    if isinstance(tls, dict):
        for key in ("cert", "key"):
            if isinstance(tls.get(key), str) and tls[key].strip():
                tls[key] = str((trainer_path.parent / Path(tls[key]).expanduser()).resolve())
    adapter = get_framework(framework)
    if hasattr(adapter, "resolve_user_paths"):
        adapter.resolve_user_paths(run, trainer, run_path.parent, trainer_path.parent)
    return run, trainer

def launch_request(run, trainer, *, mode="sync", validation_run=None):
    """Extract authored orchestration input; native training receives only its recipe.

    This is shared by CLI and HTTP callers. Validation and preparation remain in
    jobs.validate_config/create, including held-out identity and overlap checks.
    """
    if not isinstance(run, dict) or not isinstance(trainer, dict):
        raise ValueError("EXPECTED_RUN_TRAINER_MODE")
    if mode not in {"sync", "async"}:
        raise ValueError("INVALID_TRAINING_MODE")
    recipe = deepcopy(trainer)
    extension = recipe.get("uenv", {})
    if not isinstance(extension, dict):
        raise ValueError("INVALID_TRAINING_SETTING_TYPE")
    validation = extension.pop("validation_run", None)
    if validation is not None and validation_run is not None and validation != validation_run:
        raise ValueError("VALIDATION_RUN_CONFLICT")
    if validation is None:
        validation = deepcopy(validation_run)
    body = {"run": deepcopy(run), "trainer": recipe, "mode": mode}
    if validation is not None:
        if not isinstance(validation, dict):
            raise ValueError("VALIDATION_RUN_MISMATCH")
        body["validation_run"] = validation
    return body

def validate_chat_template_kwargs(settings):
    """Accept scalar model-template options while fixing native token format."""
    if not isinstance(settings, dict):
        raise ValueError("Chat template settings must be a mapping")
    if settings.keys() & {"tokenize", "add_generation_prompt", "return_dict", "return_tensors",
                          "chat_template", "conversation", "tools", "documents", "continue_final_message",
                          "return_assistant_tokens_mask", "padding", "truncation", "max_length", "tokenizer_kwargs"}:
        raise ValueError("Chat template settings cannot override the native token-record format")
    for key, value in settings.items():
        if (not isinstance(key, str) or not key or type(value) not in (str, bool, int, float, type(None))
                or (isinstance(value, str) and ("${" in value or "\x00" in value))
                or (type(value) is float and not math.isfinite(value))):
            raise ValueError("Invalid scalar chat template setting")
    return deepcopy(settings)

def merge_recipe(expected, supplied, *, fixed_paths=()):
    def merge(base, change, path=""):
        if path in fixed_paths:
            return deepcopy(base)
        if path == "/data/apply_chat_template_kwargs":
            return validate_chat_template_kwargs(change)
        if isinstance(base, dict):
            if not isinstance(change, dict) or set(change) - set(base):
                raise ValueError("UNKNOWN_TRAINING_SETTING")
            return {key: merge(value, change.get(key, value), path + "/" + key) for key, value in base.items()}
        if isinstance(change, str) and ("${" in change or "\x00" in change):
            raise ValueError("DYNAMIC_TRAINING_CONFIG_NOT_ALLOWED")
        if isinstance(change, (dict, list)) and not isinstance(base, type(change)):
            raise ValueError("INVALID_TRAINING_SETTING_TYPE")
        if isinstance(change, list):
            if any(isinstance(v, (dict, list)) or (isinstance(v, str) and "${" in v) for v in change):
                raise ValueError("DYNAMIC_TRAINING_CONFIG_NOT_ALLOWED")
        if type(base) is float:
            # JSON has one number type. Browser JSON.stringify writes 1.0 as 1,
            # while YAML recipe defaults retain float; preserve their semantics.
            if type(change) not in (int, float):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE")
            try:
                value = float(change)
            except (OverflowError, ValueError):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE") from None
            if not math.isfinite(value):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE")
            return value
        if base is not None and isinstance(base, (bool, int)) and type(change) is not type(base):
            raise ValueError("INVALID_TRAINING_SETTING_TYPE")
        return deepcopy(change)

    supplied = deepcopy(supplied)
    tls = supplied.get("uenv", {}).get("tls") if isinstance(supplied, dict) else None
    if tls is not None:
        if (not isinstance(tls, dict) or set(tls) != {"cert", "key"}
                or any(not isinstance(v, str) or not Path(v).is_absolute() or "${" in v or "\x00" in v for v in tls.values())):
            raise ValueError("INVALID_TRAINING_TLS")
        # TLS is the documented nullable recipe field, not an executable hook.
        supplied["uenv"]["tls"] = None
    cfg = merge(expected, supplied)
    if tls is not None:
        cfg["uenv"]["tls"] = tls
    return cfg

def _validation_run(body):
    """A Hub partition with the same execution settings, not a browser file path."""
    value = body.get("validation_run")
    if value is None:
        return None
    run = body["run"]
    if not isinstance(value, dict) or not isinstance(value.get("dataset"), dict) or not value["dataset"]:
        raise ValueError("HELD_OUT_VALIDATION_INPUT_REQUIRED")
    if value.get("purpose") != "training":
        raise ValueError("VALIDATION_RUN_MISMATCH")
    ignored = {"dataset", "dataset_package"}
    if {k: v for k, v in run.items() if k not in ignored} != {k: v for k, v in value.items() if k not in ignored}:
        raise ValueError("VALIDATION_RUN_MISMATCH")
    if value["dataset"] == run.get("dataset"):
        raise ValueError("TRAIN_VALIDATION_OVERLAP")
    return value

def _sample_identities(path):
    identities = set()
    with Path(path).open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            task = row.get("task") if isinstance(row, dict) else None
            if (not isinstance(task, dict) or not isinstance(task.get("dataset"), dict)
                    or not isinstance(task.get("sample_id"), str) or not task["sample_id"]):
                raise ValueError("INVALID_PREPARED_SAMPLE_IDENTITY")
            identity = (json.dumps(task["dataset"], sort_keys=True, allow_nan=False), task["sample_id"])
            if identity in identities:
                raise ValueError("DUPLICATE_PREPARED_SAMPLE")
            identities.add(identity)
    if not identities:
        raise ValueError("EMPTY_PREPARED_SAMPLES")
    return identities
