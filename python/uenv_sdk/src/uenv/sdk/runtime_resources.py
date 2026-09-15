"""Publication validation and optional, opaque scheduling hints.

No registry or container-engine calls occur during submission. Runtime selection
for execution belongs to Worker; the hint below never changes that selection.
"""
from hashlib import sha256
from jsonschema import ValidationError

from .schema_registry import SchemaRegistry, canonical_bytes


def validate_runtime(runtime):
    """Published defaults, samples and explicit overrides use fixed content."""
    if runtime is not None:
        try:
            SchemaRegistry.bundled().validate("RuntimeSpec", runtime)
        except (ValueError, ValidationError) as error:
            raise ValueError(
                "runtime.image must contain a fixed @sha256: digest before "
                "publication or submission; mutable image tags are not accepted"
            ) from error
    return runtime


def preparation_key(backend_id, resource):
    """Internal cache identity; identical canonical encoding is used by Worker."""
    return "sha256:" + sha256(canonical_bytes({
        "backend_id": backend_id, "resource": resource,
    })).hexdigest()


def preparation_hint(run, task, index=None):
    backend = run["backend"]
    config = backend["config"]["data"]
    if "runtime_profile" in config:
        return preparation_key(backend["implementation"]["id"], config)
    runtime = run.get("runtime", task.get("runtime"))
    if runtime is not None:
        validate_runtime(runtime)
        return preparation_key(backend["implementation"]["id"], runtime)
    reference = run["dataset_package"]
    if "digest" not in reference and index is not None:
        matches = [entry["component"] for entry in index["components"]
                   if "environment" in entry["roles"]
                   and all(reference.get(k) == entry["component"][k] for k in ("id", "version"))]
        if len(matches) == 1:
            reference = matches[0]
    if "digest" not in reference:
        return None
    # Worker maps a fixed package identity to its verified default image locally.
    return preparation_key(backend["implementation"]["id"], {"dataset_package": reference})
