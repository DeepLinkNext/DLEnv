"""Trusted dataset preparation. Runtime requests always use the same TaskSpec."""

from copy import deepcopy
import hashlib

from . import PreparedSample, model_json_schema, model_to_envelope
from .schema_registry import SchemaRegistry, canonical_bytes


def _digest(value):
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()


def normalize_rows(
    package, dataset, rows, *, registry=None, upload_file=None, run_spec=None
):
    """Run the selected package's Adapter; yield standardized task/private_data.

    Dataset identity belongs to the data source, not the selected code package.
    The caller supplies an immutable revision. No backend or Agent is selected.
    Package imports and normalization execute trusted author code.
    """
    registry = registry or SchemaRegistry.bundled()
    dataset = deepcopy(dataset)
    registry.validate("DatasetRef", dataset)
    if not dataset["revision"]:
        raise ValueError("A fixed data revision is required")
    for role, model in package.items():
        if role.endswith("_model"):
            identifier = model.__dict__.get("__schema_id__")
            if identifier and not identifier.startswith("uenv://schemas/vnext/"):
                registry.register(model_json_schema(model, identifier))

    def samples():
        adapter = package["adapter"]().bind_preparation(
            upload_file=upload_file, run_spec=run_spec
        )
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("A raw sample must be an object")
            prepared = adapter.normalize(deepcopy(row))
            if not isinstance(prepared, PreparedSample):
                raise TypeError("DatasetAdapter.normalize must return PreparedSample")
            if not isinstance(prepared.sample_id, str) or not prepared.sample_id:
                raise ValueError("Adapter must provide a non-empty stable sample_id")
            if prepared.sample_id in seen:
                raise ValueError("Duplicate sample_id in the selected data revision")
            seen.add(prepared.sample_id)
            if not isinstance(prepared.input, package["input_model"]):
                raise TypeError("Adapter input does not match the package input model")
            public = model_to_envelope(prepared.input)
            task = {
                "schema_version": "vnext.3",
                "task_id": _digest([dataset, prepared.sample_id]),
                "dataset": deepcopy(dataset),
                "sample_id": prepared.sample_id,
                "input": public,
                "input_digest": _digest(public),
            }
            if prepared.runtime is not None:
                from .runtime_resources import validate_runtime

                task["runtime"] = deepcopy(validate_runtime(prepared.runtime))
            registry.validate("TaskSpec", task)
            sample = {"task": task}
            if prepared.private_data is not None:
                private_model = package.get("private_data_model")
                if private_model is None or not isinstance(
                    prepared.private_data, private_model
                ):
                    raise TypeError(
                        "Adapter private_data does not match the package private model"
                    )
                private = model_to_envelope(prepared.private_data)
                registry.validate(private["schema_ref"], private["data"])
                sample["private_data"] = private
            yield sample

    return samples()


def validate_sample(sample, registry):
    """One validation boundary shared by local standardized and prepared data."""
    if not isinstance(sample, dict) or set(sample) - {"task", "private_data"}:
        raise ValueError("A sample contains task and optional private_data only")
    registry.validate("TaskSpec", sample.get("task"))
    if _digest(sample["task"]["input"]) != sample["task"]["input_digest"]:
        raise ValueError("Task input_digest does not match its input")
    if "private_data" in sample:
        registry.validate("TypedConfig", sample["private_data"])
    return deepcopy(sample)


def artifact_references(value):
    """Find explicit ArtifactRef values; a URI alone is never a file capability."""
    if isinstance(value, dict):
        if {"uri", "digest", "size_bytes", "media_type"} <= value.keys():
            SchemaRegistry.bundled().validate("ArtifactRef", value)
            yield value
        else:
            for child in value.values():
                yield from artifact_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from artifact_references(child)


def validate_package_sample(sample, *, task_schemas, private_schemas):
    """Check package ownership after ordinary schema validation, without imports.

    A valid schema from another installed dataset is not a valid input for the
    selected Environment. Absence of private data is allowed (e.g. collection).
    The Server repeats this check against its authoritative installed catalog.
    """
    if sample["task"]["input"]["schema_ref"] not in task_schemas:
        raise ValueError("COMPONENT_TASK_SCHEMA_MISMATCH")
    if (
        "private_data" in sample
        and sample["private_data"]["schema_ref"] not in private_schemas
    ):
        raise ValueError("SCORER_PRIVATE_SCHEMA_MISMATCH")
