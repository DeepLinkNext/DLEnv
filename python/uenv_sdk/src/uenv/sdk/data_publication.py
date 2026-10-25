"""Author-side dataset publication; all dataset rules remain in its Adapter."""

from pathlib import Path
from contextlib import ExitStack
from dataclasses import dataclass
import json
import sys
import tempfile

from .data_preparation import (
    artifact_references,
    normalize_rows,
    validate_sample,
    validate_package_sample,
    sample_entry,
)
from .package_loader import load_package
from .package_release import build_release, load_release
from .schema_registry import SchemaRegistry, canonical_bytes

# Keep individual JSON documents bounded; binary resources use streamed files.
MAX_JSON_BYTES = 512 * 1024 * 1024
MAX_SAMPLE_BYTES = 8 * 1024 * 1024
SHARD_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class DataPartition:
    split: str
    subset: str
    files: tuple[Path, ...]
    count: int | None = None


def _data_file_paths(root, files):
    if not isinstance(files, list) or any(not isinstance(p, str) or not p for p in files):
        raise ValueError("Data files must be a list of relative paths")
    paths = []
    for name in files:
        path = (root / name).resolve(strict=True)
        if Path(name).is_absolute() or not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Data source files must be inside the data directory")
        if path in paths:
            raise ValueError("Duplicate source file in declaration")
        paths.append(path)
    return tuple(paths)


def _read_dataset_directory(directory):
    """Read a data declaration; dataset algorithms belong exclusively to the Adapter."""
    from .package_loader import load_yaml
    root = Path(directory).resolve(strict=True)
    declaration = load_yaml(root / "dataset.yaml")
    if (not isinstance(declaration, dict) or not {"id", "splits"} <= set(declaration)
            or set(declaration) - {"id", "splits", "artifacts"}):
        raise ValueError("dataset.yaml requires id and splits; artifacts is optional")
    artifacts = _data_file_paths(root, declaration.get("artifacts", []))
    entries = declaration["splits"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("dataset.yaml splits must be a nonempty list")
    registry, partitions, seen = SchemaRegistry.bundled(), [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"split", "subset", "files", "count"} or not {"split", "files"} <= set(entry):
            raise ValueError("Each partition requires split and files; subset and count are optional")
        identity = {"id": declaration["id"], "revision": "sha256:" + "0" * 64,
                    "split": entry["split"], "subset": entry.get("subset", "")}
        registry.validate("DatasetRef", identity)
        key = (identity["split"], identity["subset"])
        if key in seen:
            raise ValueError("Duplicate split/subset in dataset.yaml")
        seen.add(key)
        files = entry["files"]
        if not files:
            raise ValueError("Partition files must be a nonempty list of relative paths")
        paths = _data_file_paths(root, files)
        count = entry.get("count")
        if count is not None and (type(count) is not int or count <= 0):
            raise ValueError("Partition count must be a positive integer")
        partitions.append(DataPartition(*key, paths, count))
    return declaration["id"], partitions, artifacts


def read_dataset_directory(directory):
    """Read and validate a declaration, preserving the public partition contract."""
    identity, partitions, _ = _read_dataset_directory(directory)
    return identity, partitions


def build_dataset_directory(directory, implementation_release, destination, declaration_digest=None, dataset_id=None):
    """Build every declared partition with the same verified implementation."""
    from .package_release import _digest, _file_digest
    root = Path(directory).resolve(strict=True)
    before = _file_digest(root / "dataset.yaml")[0]
    if declaration_digest is not None and before != declaration_digest:
        raise ValueError("Data declaration changed during publication")
    identity, partitions, artifacts = _read_dataset_directory(root)
    if dataset_id is not None:
        identity = dataset_id
    manifest = json.loads((Path(implementation_release) / "manifest.json").read_bytes())
    # Include attachments and code in the data revision. Hash files incrementally.
    inventory = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Data directory must not contain symlinks")
        if path.is_file():
            inventory.append([path.relative_to(root).as_posix(), list(_file_digest(path))])
    if _file_digest(root / "dataset.yaml")[0] != before:
        raise ValueError("Data declaration changed during publication")
    revision_inputs = {"files": inventory, "implementation": _digest(canonical_bytes(manifest))}
    # Preserve existing offline revisions; scoped author IDs are part of new revisions.
    if dataset_id is not None:
        revision_inputs["id"] = identity
    revision = _digest(canonical_bytes(revision_inputs))
    output = Path(destination)
    output.mkdir(parents=True, exist_ok=False)
    for index, partition in enumerate(partitions):
        dataset = {"id": identity, "revision": revision, "split": partition.split, "subset": partition.subset}
        snapshot = build_dataset_release(None, dataset, partition.files, output / str(index),
            implementation_release=implementation_release, artifact_root=root,
            artifact_files=artifacts)
        if partition.count is not None and len(snapshot["execution_index"]["samples"]) != partition.count:
            raise ValueError(f"Incomplete partition {partition.split}/{partition.subset}: expected {partition.count} samples")
    # Detect accidental concurrent edits; never publish data under a stale revision.
    after = [[p.relative_to(root).as_posix(), list(_file_digest(p))] for p in sorted(root.rglob("*")) if p.is_file()]
    if after != inventory:
        raise ValueError("Data directory changed during publication")


def prepare_dataset_directory(hub, directory, component, destination, *, environment=None):
    """Build fixed partitions once; retain bytes for upload retries without rerunning an Adapter."""
    import subprocess
    from .package_release import publication_python, verify_release, _file_digest, _commit_directory
    SchemaRegistry.bundled().validate("ResolvedComponent", component)
    declaration = Path(directory).resolve() / "dataset.yaml"
    declaration_digest = _file_digest(declaration)[0]
    identity, partitions = read_dataset_directory(directory)
    qualified = hub.publication_id(identity)
    dataset_id = qualified if qualified != identity else None
    if _file_digest(declaration)[0] != declaration_digest:
        raise ValueError("Data declaration changed during publication")
    destination = Path(destination).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(prefix=".uenv-data-", dir=destination.parent) as temporary:
        root = Path(temporary)
        implementation, resolved = hub.install_package(component, root / "packages")
        if resolved != component:
            raise ValueError("Publication requires an exact published component reference")
        _, _, wheel, _ = verify_release(implementation, component)
        requirements = [str(wheel)]
        if any(p.suffix.lower() == ".parquet" for partition in partitions for p in partition.files):
            requirements.append("uenv-sdk[parquet]")
        with publication_python(requirements, environment=environment) as (python, env):
            subprocess.run([str(python), "-c",
                "import json,sys; from uenv.sdk.data_publication import build_dataset_directory; "
                "build_dataset_directory(*sys.argv[1:5],dataset_id=json.loads(sys.argv[5]))", str(Path(directory).resolve()),
                str(implementation), str(root / "data"), declaration_digest, json.dumps(dataset_id)],
                env=env, check=True, stdout=sys.stderr, timeout=3600)
        for i in range(len(partitions)):
            release = dataset_catalog(root / "data" / str(i))["datasets"][0]
            if release["manifest"]["dataset_package"] != component:
                raise ValueError("DATASET_PACKAGE_MISMATCH")
        if not _commit_directory(root / "data", destination):
            raise FileExistsError(destination)
    return [str(i) for i in range(len(partitions))]


def publish_prepared_directory(hub, directory, component, *, image_concurrency=4):
    """Retry publication of complete immutable partition bundles, including partial success."""
    _validate_image_concurrency(image_concurrency)
    root = Path(directory)
    bundles = sorted(root.iterdir(), key=lambda p: int(p.name) if p.name.isdecimal() else -1)
    if not bundles or any(not p.name.isdecimal() or not p.is_dir() or p.is_symlink() for p in bundles):
        raise ValueError("Invalid prepared dataset directory")
    releases = [dataset_catalog(bundle)["datasets"][0] for bundle in bundles]
    if any(release["manifest"]["dataset_package"] != component for release in releases):
        raise ValueError("DATASET_PACKAGE_MISMATCH")
    hub.declare_data_publication(component, [release["manifest"]["dataset"] for release in releases])
    return [_publish_dataset_release(hub, bundle, release, publish_code=False, image_concurrency=image_concurrency)
            for bundle, release in zip(bundles, releases)]


def publish_dataset_directory(hub, directory, component, *, image_concurrency=4):
    """Publish data with existing Hub code, without requiring or rebuilding its source."""
    _validate_image_concurrency(image_concurrency)
    with tempfile.TemporaryDirectory(prefix="uenv-data-") as temporary:
        prepared = Path(temporary) / "data"
        prepare_dataset_directory(hub, directory, component, prepared)
        return publish_prepared_directory(hub, prepared, component, image_concurrency=image_concurrency)


def build_dataset_release(
    directory, dataset, source, destination, *, normalized=False, artifact_files=(), implementation_release=None, artifact_root=None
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
    if directory is None:
        if implementation_release is None:
            raise ValueError("A source package or verified implementation release is required")
        from .package_release import _digest
        supplied = Path(implementation_release)
        manifest = json.loads((supplied / "manifest.json").read_bytes())
        component = {"id": manifest["id"], "version": manifest["version"], "digest": _digest(canonical_bytes(manifest))}
        package = load_release(supplied, component)
    else:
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
        if artifact_root is not None and not path.is_absolute():
            path = Path(artifact_root) / path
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


def _validate_image_concurrency(value):
    if type(value) is not int or not 1 <= value <= 16:
        raise ValueError("image_concurrency must be in 1..16")


def _prepare_images(hub, required, mirrored, concurrency):
    """Bound work at the public Hub boundary; Hub owns durable mirror identity.

    No local mirror journal or automatic retry: a failed publication is retried
    from its immutable bundle, and Hub reuses already verified mappings.
    """
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    _validate_image_concurrency(concurrency)
    pending = iter(image for image in required if image not in mirrored)
    def prepare(image):
        print(f"Preparing image at Hub: {image}", file=sys.stderr)
        resource = hub.import_image(image)
        SchemaRegistry.bundled().validate("DatasetImage", resource)
        if resource["image"] != image:
            raise ValueError("HUB_IMAGE_IDENTITY_MISMATCH")
        return resource
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        active = {}
        def advance():
            image = next(pending, None)
            if image is not None:
                active[pool.submit(prepare, image)] = image
        for _ in range(concurrency):
            advance()
        try:
            while active:
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                # Resolve all completed calls before scheduling any new work.
                completed = [(future, future.result()) for future in done]
                for future, resource in completed:
                    mirrored[active.pop(future)] = resource
                for _ in completed:
                    advance()
        except BaseException:
            for future in active:
                future.cancel()
            raise


def _publish_dataset_release(hub, root, release, *, publish_code=True, image_concurrency=4):
    _validate_image_concurrency(image_concurrency)
    manifest = release["manifest"]
    component = manifest["dataset_package"]
    if publish_code:
        hub.publish_package(root / "release", component)
    references = manifest["files"] + manifest["schemas"] + manifest["artifacts"] + [manifest["execution_index"]]
    for ref in {canonical_bytes(ref): ref for ref in references}.values():
        # Attachments can retain an original URI; local storage is content addressed.
        path = root / "blobs" / ref["digest"].removeprefix("sha256:")
        uploaded = hub.upload(path, media_type=ref["media_type"])
        if any(uploaded[k] != ref[k] for k in ("digest", "size_bytes", "media_type")):
            raise ValueError("DATASET_UPLOAD_MISMATCH")
    from copy import deepcopy
    manifest = deepcopy(manifest)
    required = sorted({entry["runtime"]["image"] for entry in release["execution_index"]["samples"] if "runtime" in entry})
    mirrored = {entry["image"]: entry for entry in manifest.get("images", [])}
    _prepare_images(hub, required, mirrored, image_concurrency)
    if required:
        if set(mirrored) != set(required):
            raise ValueError("DATASET_IMAGE_COVERAGE_MISMATCH")
        manifest["images"] = [mirrored[image] for image in required]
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
