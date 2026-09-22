"""Author-side dataset publication; all dataset rules remain in its Adapter."""

from pathlib import Path
from contextlib import ExitStack
import json
import tempfile

from .data_preparation import (
    artifact_references,
    normalize_rows,
    validate_sample,
    validate_package_sample,
    sample_entry,
)
from .package_loader import load_package
from .package_release import build_release
from .schema_registry import SchemaRegistry, canonical_bytes

# Keep individual JSON documents bounded; binary resources use streamed files.
MAX_JSON_BYTES = 512 * 1024 * 1024
MAX_SAMPLE_BYTES = 8 * 1024 * 1024
SHARD_BYTES = 128 * 1024 * 1024


def build_dataset_release(
    directory, dataset, source, destination, *, normalized=False, artifact_files=(), implementation_release=None, image_engine=None
):
    """Build one fixed code/data publication for online upload or offline installation.

    One path or a non-empty list/tuple of paths is accepted in either mode.
    Raw source loading is owned by DatasetAdapter.read_rows. Standardized input
    is JSONL. File paths must be supplied explicitly, never guessed from a URI.
    No Agent/Backend/model configuration is needed or inferred for publication.
    implementation_release optionally reuses an already built, verified package
    of the same identity when publishing multiple splits.
    """
    paths = list(source) if isinstance(source, (list, tuple)) else [source]
    if not paths:
        raise ValueError("Provide at least one source file")
    paths = [Path(path) for path in paths]
    for path in paths:
        if not path.is_file():
            raise ValueError(f"Source file does not exist: {path}")
    package = load_package(Path(directory).resolve())
    if "adapter" not in package:
        raise ValueError("Dataset publication requires a dataset package")
    registry = SchemaRegistry.bundled()
    registry.validate("DatasetRef", dataset)
    if not dataset["revision"].strip():
        raise ValueError("A fixed data revision is required")
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=False)
    release = root / "release"
    if implementation_release is None:
        component = build_release(directory, release)
    else:
        # Reuse verified immutable bytes across splits without rebuilding the
        # same implementation wheel for every data partition.
        import shutil
        from .package_release import package_catalog
        from .package_release import _digest
        supplied = Path(implementation_release)
        built = json.loads((supplied / "manifest.json").read_bytes())
        component = {"id": built["id"], "version": built["version"], "digest": _digest(canonical_bytes(built))}
        package_catalog(supplied, component)
        if any(built[key] != package["declaration"][key] for key in ("id", "version")):
            raise ValueError("DATASET_PACKAGE_MISMATCH")
        shutil.copytree(supplied, release)
    manifest = json.loads((release / "manifest.json").read_bytes())
    schemas = [release / reference["uri"] for reference in manifest["schemas"]]
    for path in schemas:
        registry.register(json.loads(path.read_bytes()))
    uploaded = {}

    def upload(path, *, media_type="application/octet-stream"):
        import shutil
        from .package_release import _file_digest
        path = Path(path)
        if media_type in {"application/json", "application/schema+json", "application/x-ndjson"} and path.stat().st_size > MAX_JSON_BYTES:
            raise ValueError(f"JSON_FILE_TOO_LARGE: {path}")
        digest, size = _file_digest(path)
        name = "blobs/" + digest.removeprefix("sha256:")
        (root / "blobs").mkdir(exist_ok=True)
        target = root / name
        if not target.exists():
            shutil.copyfile(path, target)
        ref = {"uri": "uenv-hub-file://" + digest, "digest": digest, "size_bytes": size, "media_type": media_type}
        uploaded[(ref["digest"], ref["size_bytes"])] = ref
        return ref

    for path in artifact_files:
        upload(path)
    if normalized:

        def rows():
            for path in paths:
                with Path(path).open(encoding="utf-8") as stream:
                    for line in stream:
                        if line.strip():
                            yield json.loads(line)

        samples = rows()
    else:

        def rows():
            for path in paths:
                yield from package["adapter"].read_rows(path)

        # One Adapter instance and one validation/deduplication scope across files.
        samples = normalize_rows(
            package,
            dataset,
            rows(),
            registry=registry,
            upload_file=upload,
        )
    references, seen, entries = {}, set(), []
    outputs = [root / "samples.jsonl"]
    with ExitStack() as stack:
        stream = stack.enter_context(outputs[0].open("wb"))
        size = 0
        for sample in samples:
            sample = validate_sample(sample, registry)
            if "runtime" not in sample["task"] and "runtime" in manifest:
                sample["task"]["runtime"] = manifest["runtime"]
            entries.append(sample_entry(sample))
            if sample["task"]["dataset"] != dataset:
                raise ValueError("Sample must match the published data revision")
            validate_package_sample(
                sample,
                task_schemas=[manifest["task_schema"]],
                private_schemas=[manifest["private_schema"]]
                if "private_schema" in manifest
                else [],
            )
            sample_id = sample["task"]["sample_id"]
            if sample_id in seen:
                raise ValueError(
                    "Duplicate sample_id in the selected data revision"
                )
            seen.add(sample_id)
            for ref in artifact_references(sample):
                if (ref["digest"], ref["size_bytes"]) not in uploaded:
                    raise ValueError(
                        "Provide the local file for every sample attachment"
                    )
                # Keep the original reference (including media type and URI).
                # Hub authorizes the uploaded bytes and records this exact ref.
                references[canonical_bytes(ref)] = ref
            line = canonical_bytes(sample) + b"\n"
            if len(line) > MAX_SAMPLE_BYTES:
                raise ValueError(f"SAMPLE_TOO_LARGE: {sample_id}; use attachment references for large contents")
            if size and size + len(line) > SHARD_BYTES:
                stream.close()
                outputs.append(root / f"samples-{len(outputs):05d}.jsonl")
                stream = stack.enter_context(outputs[-1].open("wb"))
                size = 0
            stream.write(line)
            size += len(line)
    if not seen:
        raise ValueError("Cannot publish an empty data revision")
    index = {"samples": entries}
    index_path = root / "execution-index.json"
    index_path.write_bytes(canonical_bytes(index))
    data = {
        "release_format": "dataset.v1", "dataset": dataset, "dataset_package": component,
        "files": [upload(output, media_type="application/x-ndjson") for output in outputs],
        "schemas": [upload(p, media_type="application/schema+json") for p in schemas],
        "artifacts": list(references.values()),
        "execution_index": upload(index_path, media_type="application/json"),
    }
    if image_engine is not None:
        from .runtime_resources import export_image
        images = sorted({entry["runtime"]["image"] for entry in entries if "runtime" in entry})
        with tempfile.TemporaryDirectory(prefix=".images-", dir=root) as temporary:
            data["images"] = []
            for image in images:
                archive = Path(temporary) / "image.tar"
                image_id = export_image(image_engine, image, archive)
                ref = upload(archive, media_type="application/x-tar")
                archive.unlink()
                data["images"].append({"image": image, "archive": ref, "image_id": image_id})
                references[canonical_bytes(ref)] = ref
        data["artifacts"] = list(references.values())
    registry.validate("HubDataManifest", data)
    snapshot = {"manifest":data, "execution_index":index}
    (root / "dataset-release.json").write_bytes(canonical_bytes(snapshot))
    return snapshot


def publish_dataset(hub, directory, dataset, source, **options):
    with tempfile.TemporaryDirectory(prefix="uenv-publish-") as temporary:
        root = Path(temporary) / "dataset"
        build_dataset_release(directory, dataset, source, root, **options)
        return publish_dataset_release(hub, root)


def publish_dataset_release(hub, directory):
    """Validate and publish an existing bundle without rebuilding code or data.

    All local validation finishes before the first Hub write. The caller must
    keep the bundle unchanged while publication is in progress.
    """
    root = Path(directory)
    release = dataset_catalog(root)["datasets"][0]
    return _publish_dataset_release(hub, root, release)


def _publish_dataset_release(hub, root, release):
    manifest = release["manifest"]
    component = manifest["dataset_package"]
    hub.publish_package(root / "release", component)
    references = manifest["files"] + manifest["schemas"] + manifest["artifacts"] + [manifest["execution_index"]]
    for ref in {canonical_bytes(ref): ref for ref in references}.values():
        # Attachments can retain an original URI; local storage is content addressed.
        path = root / "blobs" / ref["digest"].removeprefix("sha256:")
        uploaded = hub.upload(path, media_type=ref["media_type"])
        if any(uploaded[k] != ref[k] for k in ("digest", "size_bytes", "media_type")):
            raise ValueError("DATASET_UPLOAD_MISMATCH")
    data = hub.publish_data_manifest(manifest)
    return {"package":component, "data":data}


def dataset_catalog(directory):
    """Verify an offline bundle and export its administrator-owned catalog fragment."""
    from .package_release import package_catalog, _file_digest
    from .data_preparation import validate_dataset_releases
    root = Path(directory)
    snapshot = json.loads((root / "dataset-release.json").read_bytes())
    validate_dataset_releases([snapshot])
    manifest = snapshot["manifest"]
    metadata = package_catalog(root / "release", manifest["dataset_package"])
    package = next(c for c in metadata["components"] if "environment" in c["roles"])
    registry = SchemaRegistry.bundled()
    for schema in metadata["schemas"]:
        registry.register(schema)
    references = manifest["files"] + manifest["schemas"] + manifest["artifacts"] + [manifest["execution_index"]]
    for ref in references:
        if ref in manifest["schemas"] + [manifest["execution_index"]] and ref["size_bytes"] > MAX_JSON_BYTES:
            raise ValueError("JSON_FILE_TOO_LARGE")
        path = root / "blobs" / ref["digest"].removeprefix("sha256:")
        if _file_digest(path) != (ref["digest"], ref["size_bytes"]):
            raise ValueError("DATASET_FILE_INTEGRITY_MISMATCH")
    # Compare complete capabilities, including URI and media type, as the Hub does.
    declared = {canonical_bytes(ref) for ref in manifest["artifacts"]}
    entries = []
    for ref in manifest["files"]:
        with (root / "blobs" / ref["digest"].removeprefix("sha256:")).open("rb") as stream:
            while line := stream.readline(MAX_SAMPLE_BYTES + 1):
                if len(line) > MAX_SAMPLE_BYTES:
                    raise ValueError("SAMPLE_TOO_LARGE")
                sample = validate_sample(json.loads(line), registry)
                validate_package_sample(sample, task_schemas=package["task_schemas"], private_schemas=package["private_schemas"])
                if sample["task"]["dataset"] != manifest["dataset"]:
                    raise ValueError("DATASET_SAMPLE_MISMATCH")
                if any(canonical_bytes(attachment) not in declared for attachment in artifact_references(sample)):
                    raise ValueError("UNDECLARED_SAMPLE_ARTIFACT")
                entries.append(sample_entry(sample))
    if {"samples":entries} != snapshot["execution_index"]:
        raise ValueError("DATASET_INDEX_MISMATCH")
    metadata["datasets"] = [snapshot]
    return metadata
