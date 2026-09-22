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


def export_image(engine, image, destination):
    """Export one immutable image as a Docker archive understood by both engines."""
    import re
    import subprocess
    validate_runtime({"image": image})
    def inspect():
        return subprocess.run([str(engine), "image", "inspect", "--format", "{{.Id}}", image],
                              capture_output=True, text=True, timeout=60)
    result = inspect()
    if result.returncode:
        subprocess.run([str(engine), "image", "pull", image], check=True, timeout=1800)
        result = inspect()
    result.check_returncode()
    image_id = result.stdout.strip()
    # Podman returns the config digest without the algorithm prefix.
    if re.fullmatch(r"[0-9a-f]{64}", image_id):
        image_id = "sha256:" + image_id
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("INVALID_IMAGE_CONTENT_ID")
    subprocess.run([str(engine), "image", "save", "--output", str(destination), image],
                   check=True, timeout=1800)
    return image_id
