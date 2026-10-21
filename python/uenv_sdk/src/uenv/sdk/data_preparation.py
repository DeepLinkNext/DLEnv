"""Trusted dataset preparation. Runtime requests always use the same TaskSpec."""

from copy import deepcopy
from collections.abc import Mapping
from functools import lru_cache
import hashlib
import json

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
                "dataset": deepcopy(dataset),
                "sample_id": prepared.sample_id,
                "input": public,
                "input_digest": _digest(public),
            }
            if prepared.runtime is not None:
                from .runtime_resources import validate_runtime

                task["runtime"] = deepcopy(validate_runtime(prepared.runtime))
            if "runtime" not in task and "runtime" in package["declaration"]:
                task["runtime"] = deepcopy(package["declaration"]["runtime"])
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


def sample_entry(sample):
    task = sample["task"]
    entry = {"sample_id": task["sample_id"], "task_digest": _digest(task)}
    if "runtime" in task:
        entry["runtime"] = deepcopy(task["runtime"])
    if "private_data" in sample:
        entry["private_digest"] = _digest(sample["private_data"])
    return entry


def _validate_release(release, registry):
    manifest, index = release["manifest"], release["execution_index"]
    registry.validate("HubDataManifest", manifest)
    registry.validate("DatasetExecutionIndex", index)
    ref = manifest["execution_index"]
    encoded_index = canonical_bytes(index)
    if ref["digest"] != "sha256:" + hashlib.sha256(encoded_index).hexdigest() or ref["size_bytes"] != len(encoded_index):
        raise ValueError("DATASET_INDEX_DIGEST_MISMATCH")
    images = {}
    used = {entry["runtime"]["image"] for entry in index["samples"] if "runtime" in entry}
    for image in manifest.get("images", []):
        if image["image"] in images or image["image"] not in used:
            raise ValueError("INVALID_DATASET_IMAGE_ASSOCIATION")
        if image["image"].rsplit("@", 1)[1] != image["registry_image"].rsplit("@", 1)[1]:
            raise ValueError("DATASET_IMAGE_DIGEST_MISMATCH")
        images[image["image"]] = image
    if len({s["sample_id"] for s in index["samples"]}) != len(index["samples"]):
        raise ValueError("DUPLICATE_SAMPLE_ID")


@lru_cache(maxsize=4)
def _validate_release_bytes(payload):
    # Cache successful validation of exact bytes, never a caller-owned object or
    # an asserted revision/digest. Endpoint resolution and sample binding remain
    # the caller's responsibility; this only reuses bundled contract validation.
    _validate_release(json.loads(payload), SchemaRegistry.bundled())


class _DatasetReleases(Mapping):
    """Owned validated snapshots and their derived sample lookup tables.

    Exposed records are copies: caller mutations cannot invalidate an index or
    change the publication identity used by later sample binding.
    """
    def __init__(self, releases):
        self._releases = deepcopy(releases)
        self._entries = {
            key: {entry['sample_id']: entry for entry in release['execution_index']['samples']}
            for key, release in self._releases.items()
        }
        self._identities = {
            key: {'dataset': release['manifest']['dataset'],
                  'manifest_digest': _digest(release['manifest'])}
            for key, release in self._releases.items()
        }

    def __getitem__(self, key):
        return deepcopy(self._releases[key])

    def __iter__(self):
        return iter(self._releases)

    def __len__(self):
        return len(self._releases)

    def binding(self, dataset, sample_id):
        key = canonical_bytes(dataset)
        if key not in self._releases:
            raise ValueError("DATASET_RELEASE_NOT_INSTALLED: resolve the selected publication metadata first")
        return deepcopy((self._releases[key]['manifest']['dataset_package'],
                         self._entries[key].get(sample_id), self._identities[key]))


def validate_dataset_releases(releases, registry=None):
    """Verify immutable data identities and consistent shared implementation versions."""
    datasets, packages = {}, {}
    for release in releases:
        if registry is not None:
            _validate_release(release, registry)
        else:
            payload = canonical_bytes(release)
            # Bound retained keys to 64 MiB per process. Large releases still
            # receive the same validation, without retaining their bytes.
            if len(payload) <= 16 * 1024 * 1024:
                _validate_release_bytes(payload)
            else:
                _validate_release(release, SchemaRegistry.bundled())
        manifest = release["manifest"]
        key = canonical_bytes(manifest["dataset"])
        component = manifest["dataset_package"]
        code = (component["id"], component["version"])
        if code in packages and packages[code] != component["digest"]:
            raise ValueError("IMMUTABLE_PACKAGE_CONFLICT")
        if key in datasets and datasets[key] != release:
            raise ValueError("IMMUTABLE_DATASET_CONFLICT")
        datasets[key], packages[code] = release, component["digest"]
    return _DatasetReleases(datasets)


def validate_bound_sample(sample, component, releases, runtime=None, *, scoring=True):
    package, entry, identity = releases.binding(sample['task']['dataset'], sample['task']['sample_id'])
    if any(package.get(k) != v for k, v in component.items()):
        raise ValueError("DATASET_PACKAGE_MISMATCH")
    actual = sample_entry(sample)
    if entry is None or (scoring and "private_digest" in entry and "private_digest" not in actual) or actual["task_digest"] != entry["task_digest"] or (
        "private_digest" in actual and actual["private_digest"] != entry.get("private_digest")
    ):
        raise ValueError("DATASET_SAMPLE_MISMATCH")
    if runtime is not None and runtime != entry.get("runtime"):
        raise ValueError("DATASET_RUNTIME_MISMATCH")
    return identity
