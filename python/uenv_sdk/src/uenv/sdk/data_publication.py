"""Author-side dataset publication; all dataset rules remain in its Adapter."""

from pathlib import Path
import json
import tempfile

from .data_preparation import (
    artifact_references,
    normalize_rows,
    validate_sample,
    validate_package_sample,
)
from .package_loader import load_package
from .package_release import build_release
from .schema_registry import SchemaRegistry, canonical_bytes


def publish_dataset(
    hub, directory, dataset, source, *, normalized=False, artifact_files=()
):
    """Build/publish code and a fixed data revision through existing Hub APIs.

    One path or a non-empty list/tuple of paths is accepted in either mode.
    Raw source loading is owned by DatasetAdapter.read_rows. Standardized input
    is JSONL. File paths must be supplied explicitly, never guessed from a URI.
    No Agent/Backend/model configuration is needed or inferred for publication.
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
    with tempfile.TemporaryDirectory(prefix="uenv-publish-") as temporary:
        root = Path(temporary)
        release = root / "release"
        component = build_release(directory, release)
        manifest = json.loads((release / "manifest.json").read_bytes())
        schemas = [release / reference["uri"] for reference in manifest["schemas"]]
        for path in schemas:
            registry.register(json.loads(path.read_bytes()))
        uploaded = {}

        def upload(path, *, media_type="application/octet-stream"):
            ref = hub.upload(path, media_type=media_type)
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
        references, seen = {}, set()
        output = root / "samples.jsonl"
        with output.open("wb") as stream:
            for sample in samples:
                sample = validate_sample(sample, registry)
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
                stream.write(canonical_bytes(sample) + b"\n")
        if not seen:
            raise ValueError("Cannot publish an empty data revision")
        # A rejected data revision never becomes visible. The independently
        # immutable code release can remain available if data publication fails.
        hub.publish_package(release, component)
        data = hub.publish_data(
            dataset, [output], schemas=schemas, artifacts=list(references.values())
        )
        return {"package": component, "data": data}
