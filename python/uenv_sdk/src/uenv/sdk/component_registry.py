"""Resolve selected publications, not a separately maintained installation index.

Installers and Workers read package-owned manifests. Clients and Server resolve
the same immutable publications through Hub. The JSON on stdin/stdout is an
internal process boundary; no aggregate catalog or location file is persisted.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from importlib.resources import files

from .data_preparation import validate_dataset_releases
from .package_release import (install_release, manifest_catalog, merge_catalogs,
                              package_catalog, verify_release, _relative)
from .schema_registry import SchemaRegistry, canonical_bytes


class ComponentNotInstalled(ValueError):
    """A selected publication is absent; invalid cached content is not absence."""


def builtin_backends(names=None):
    """Describe versioned platform backends without an executable or connection.

    Descriptor digests identify the shared contract. Distribution checksums
    verify executable bytes; Worker startup verifies local driver readiness.
    None selects all platform backends; an empty selection enables none.
    """
    definitions = json.loads(files("uenv.sdk").joinpath("resources/backends.json").read_text(encoding="utf-8"))
    available = {entry["component"]["id"].removeprefix("backends/"): entry for entry in definitions}
    names = list(available) if names is None else names
    if (not isinstance(names, (list, tuple))
            or any(not isinstance(name, str) or name not in available for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("INVALID_BACKEND_SELECTION")
    components = []
    for name in names:
        metadata = available[name]
        metadata["component"]["digest"] = "sha256:" + hashlib.sha256(canonical_bytes(metadata)).hexdigest()
        components.append(metadata)
    return {"components": components, "schemas": [], "agent_profiles": [], "datasets": []}


def identity(manifest):
    return {"id": manifest["id"], "version": manifest["version"],
            "digest": "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()}


def matches(actual, selected):
    return all(actual.get(key) == selected[key] for key in ("id", "version", "digest") if key in selected)


def package_owner(selected):
    # PackageManifest publishing validates this exact provided-tool identity rule.
    value = {key: selected[key] for key in ("id", "version", "digest") if key in selected}
    if "/tools/" in value["id"]:
        value["id"] = value["id"].rsplit("/tools/", 1)[0]
    return value


def _read(path):
    return json.loads(Path(path).read_bytes())


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(canonical_bytes(value))
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Publications:
    """Hub metadata plus cached copies of immutable original records.

    Cache hits refer only to immutable exact versions at the same Hub. No installation paths or executable code are
    supplied by a submitted task.
    """

    def __init__(self, hub, cache=None):
        self.hub = hub
        if cache is None and getattr(hub, "cache", None) is not None:
            # Reuse the client's existing file cache across short-lived clients.
            # Metadata is scoped to its Hub; every hit still verifies identity and bytes.
            scope = hashlib.sha256(canonical_bytes(hub.origin.geturl())).hexdigest()
            cache = Path(hub.cache) / "metadata" / scope
        self.cache = Path(cache) if cache else None

    def package(self, selected):
        key = hashlib.sha256(canonical_bytes({k: selected[k] for k in ("id", "version")})).hexdigest()
        directory = self.cache / "packages" / key if self.cache else None
        if directory and (directory / "manifest.json").is_file():
            manifest = _read(directory / "manifest.json")
            component = identity(manifest)
            SchemaRegistry.bundled().validate("PackageManifest", manifest)
            if not matches(component, selected):
                raise ValueError("PACKAGE_IDENTITY_MISMATCH")
            schemas = []
            for ref in manifest["schemas"]:
                payload = (directory / _relative(ref["uri"])).read_bytes()
                if len(payload) != ref["size_bytes"] or "sha256:" + hashlib.sha256(payload).hexdigest() != ref["digest"]:
                    raise ValueError("PACKAGE_SCHEMA_INTEGRITY_MISMATCH")
                schemas.append(json.loads(payload))
            return manifest_catalog(manifest, component, schemas)
        manifest, component = self.hub.package(selected)
        schemas = []
        # Preserve original published bytes; canonical re-encoding may change a digest.
        for ref in manifest["schemas"]:
            with self.hub._cached_file({"package": component, "artifact": ref}) as path:
                schemas.append(_read(path))
                if directory:
                    target = directory / _relative(ref["uri"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                        staged = Path(stream.name)
                        stream.write(path.read_bytes())
                    staged.replace(target)
        if directory:
            _atomic(directory / "manifest.json", manifest)
        return manifest_catalog(manifest, component, schemas)

    def dataset(self, selected):
        key = hashlib.sha256(canonical_bytes(selected)).hexdigest()
        path = self.cache / "datasets" / key / "dataset-release.json" if self.cache else None
        release = _read(path) if path and path.is_file() else self.hub.dataset_release(selected)
        validate_dataset_releases([release])
        if release["manifest"]["dataset"] != selected:
            raise ValueError("DATASET_IDENTITY_MISMATCH")
        if path and not path.is_file():
            _atomic(path, release)
        return release


def hub_publications(settings):
    from .hub import HubClient
    hub = HubClient(settings["endpoint"])
    scope = hashlib.sha256(canonical_bytes(settings["endpoint"])).hexdigest()
    return Publications(hub, Path(settings["cache"]) / scope if settings.get("cache") else None)


def run_catalog(publications, run, datasets, backend):
    fragments = [backend]
    releases = [publications.dataset(dataset) for dataset in datasets]
    selected = [run["agent"]["implementation"], *[package_owner(t["implementation"]) for t in run.get("tools", [])]]
    selected.extend(release["manifest"]["dataset_package"] for release in releases)
    if run.get("dataset_package"):
        selected.append(run["dataset_package"])
    seen = set()
    for component in selected:
        key = canonical_bytes(component)
        if key not in seen:
            fragments.append(publications.package(component))
            seen.add(key)
    fragments.append({"datasets": releases})
    return merge_catalogs(*fragments)


def _dataset_ref(entry):
    return {key: entry[key] for key in ("id", "revision", "split", "subset")}


def installed_components(components, rootfs, backend):
    """Read only explicitly selected packages from the standard digest layout."""
    rootfs = Path(rootfs).resolve(strict=True)
    fragments, locations, seen = [backend], [], set()

    def add(selected, role, profiles=()):
        # Fixed task references address one digest directly. Legacy installer
        # selections without a digest resolve here once, before publication use.
        if selected.get("digest"):
            SchemaRegistry.bundled().validate("ResolvedComponent", {
                key: selected[key] for key in ("id", "version", "digest")})
            paths = [rootfs / "packages" / selected["digest"].removeprefix("sha256:") / "manifest.json"]
        else:
            paths = (rootfs / "packages").glob("*/manifest.json")
        candidates = []
        for path in paths:
            if not path.is_file():
                continue
            component = identity(_read(path))
            if path.parent.name == component["digest"].removeprefix("sha256:") and matches(component, selected):
                candidates.append((path.parent, component))
        if not candidates:
            if selected.get("digest") and (rootfs / "packages" / selected["digest"].removeprefix("sha256:")).exists():
                raise ValueError("PACKAGE_MANIFEST_MISSING_OR_CHANGED")
            raise ComponentNotInstalled(f"Expected one installed {role} package: {selected['id']}")
        if len(candidates) != 1:
            raise ValueError(f"Expected one installed {role} package: {selected['id']} {selected['version']}")
        directory, component = candidates[0]
        if directory.is_symlink() or not directory.resolve().is_relative_to(rootfs / "packages"):
            raise ValueError("PACKAGE_PATH_ESCAPE")
        metadata = package_catalog(directory, component)
        if not any(role in item["roles"] for item in metadata["components"]):
            raise ValueError("PACKAGE_ROLE_MISMATCH")
        fragments.append(metadata)
        if component["digest"] in seen:
            location = next(item for item in locations if item["component"] == component)
            location["native_profiles"] = sorted(set(location["native_profiles"]) | set(profiles))
            return
        seen.add(component["digest"])
        locations.append({"component": component, "directory": "/packages/" + directory.name,
                          "native_profiles": list(profiles)})

    for role, entries in (("agent", components.get("agents", [])), ("tool", components.get("tools", []))):
        for entry in entries:
            add(entry, role)
    for entry in components.get("datasets", []):
        dataset = _dataset_ref(entry)
        key = hashlib.sha256(canonical_bytes(dataset)).hexdigest()
        path = rootfs / "datasets" / key / "dataset-release.json"
        if not path.exists():
            raise ComponentNotInstalled("Dataset publication is not installed")
        release = _read(path)
        validate_dataset_releases([release])
        if release["manifest"]["dataset"] != dataset:
            raise ValueError("DATASET_IDENTITY_MISMATCH")
        add(release["manifest"]["dataset_package"], "environment", entry.get("process_profiles", []))
        fragments.append({"datasets": [release]})
    return {"metadata": merge_catalogs(*fragments), "packages": locations}


def selection_catalog(publications, components, backend):
    fragments = [backend]
    for role in ("agents", "tools"):
        for entry in components.get(role, []):
            fragments.append(publications.package({k: entry[k] for k in ("id", "version", "digest") if k in entry}))
    for entry in components.get("datasets", []):
        release = publications.dataset(_dataset_ref(entry))
        fragments.extend([publications.package(release["manifest"]["dataset_package"]), {"datasets": [release]}])
    return merge_catalogs(*fragments)


def install_components(components, rootfs, hub=None):
    """Install declared publications atomically using existing package verification."""
    from .data_publication import dataset_catalog
    rootfs = Path(rootfs).resolve()
    for role in ("agents", "tools", "datasets"):
        for entry in components.get(role, []):
            source = Path(entry["source"]) if entry.get("source") else None
            if role == "datasets":
                dataset = _dataset_ref(entry)
                if source:
                    release = dataset_catalog(source)["datasets"][0]
                    if release["manifest"]["dataset"] != dataset:
                        raise ValueError("DATASET_IDENTITY_MISMATCH")
                    selected = release["manifest"]["dataset_package"]
                    install_release(source / "release", rootfs / "packages", selected)
                else:
                    if hub is None:
                        raise ValueError("Component needs a source bundle or Hub")
                    release = hub.dataset_release(dataset)
                    hub.install_package(release["manifest"]["dataset_package"], rootfs / "packages")
                key = hashlib.sha256(canonical_bytes(dataset)).hexdigest()
                _atomic(rootfs / "datasets" / key / "dataset-release.json", release)
            elif source:
                selected = identity(_read(source / "manifest.json"))
                if not matches(selected, entry):
                    raise ValueError("PACKAGE_IDENTITY_MISMATCH")
                install_release(source, rootfs / "packages", selected)
            else:
                if hub is None:
                    raise ValueError("Component needs a source bundle or Hub")
                hub.install_package({k: entry[k] for k in ("id", "version", "digest") if k in entry}, rootfs / "packages")


def prepare_components(components, rootfs, backend, hub=None, installation_root=None):
    """Reconcile a fixed selection against the verified, content-addressed cache."""
    selected = deepcopy(components)
    try:
        result = installed_components(selected, rootfs, backend)
    except ComponentNotInstalled:
        result = None
    client = None
    if result is None:
        for role, entries in selected.items():
            for entry in entries:
                try:
                    installed_components({role: [entry]}, rootfs, {})
                    continue
                except ComponentNotInstalled:
                    pass
                if entry.get("source"):
                    path = Path(entry["source"])
                    if not path.is_absolute():
                        if not installation_root:
                            raise ValueError("Relative component source requires installation root")
                        path = Path(installation_root) / path
                    entry["source"] = str(path.resolve(strict=True))
                elif hub and client is None:
                    from .hub import HubClient
                    client = HubClient(hub["endpoint"])
                install_components({role: [entry]}, rootfs, client)
    # Resolve the complete selection together, including schema conflicts.
    result = result or installed_components(selected, rootfs, backend)
    result.update(dataset_images(result["metadata"], backend))
    return result


def prepare_selection(selection, rootfs, backend, hub=None, native_datasets=()):
    """Prepare exactly one locked task's publications, never the whole Hub.

    Native compatibility comes from node administration, not submitted content.
    Image mappings are validated for the full publication before narrowing the
    download set to the selected runtime. The original dataset index is retained.
    """
    SchemaRegistry.bundled().validate("ResourceSelection", selection)
    if not any(item["component"] == selection["backend"]
               for item in backend.get("components", [])):
        raise ValueError("BACKEND_ROLE_DRIVER_UNAVAILABLE")
    selected_backend = {**backend, "components": [item for item in backend["components"]
                                                if item["component"] == selection["backend"]]}
    datasets = []
    if "dataset" in selection:
        dataset = deepcopy(selection["dataset"]["dataset"])
        profiles = [item.get("process_profiles", []) for item in native_datasets
                    if _dataset_ref(item) == dataset]
        if len(profiles) > 1:
            raise ValueError("AMBIGUOUS_DATASET_PROCESS_PROFILE")
        dataset["process_profiles"] = profiles[0] if profiles else []
        datasets.append(dataset)
    tools = [package_owner(item) for item in selection["tools"]]
    tools = [item for item in tools if item != selection.get("agent")]
    components = {"agents": [selection["agent"]] if "agent" in selection else [],
                  "tools": tools, "datasets": datasets}
    result = prepare_components(components, rootfs, selected_backend, hub)
    if datasets:
        release, = result["metadata"]["datasets"]
        manifest = release["manifest"]
        if ("sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()
                != selection["dataset"]["manifest_digest"]):
            raise ValueError("DATASET_RELEASE_DIGEST_MISMATCH")
        if manifest["dataset_package"] != selection["dataset_package"]:
            raise ValueError("DATASET_PACKAGE_MISMATCH")
    available = [item["component"] for item in result["metadata"]["components"]]
    if any(item not in available for item in selection["tools"]):
        raise ValueError("TOOL_PACKAGE_NOT_INSTALLED")
    return result


def warmup_selections(metadata, components, backend):
    """Turn a trusted startup/admin declaration into fixed queue selections.

    Only metadata is resolved here. Worker preparation owns package installation,
    image pulling, role probing and readiness for every returned selection.
    """
    choices = []
    for role in ("agents", "tools", "datasets"):
        for entry in components.get(role, []):
            base = {"tools": []}
            runtimes = [None]
            if role == "datasets":
                release = next(item for item in metadata.get("datasets", [])
                               if item["manifest"]["dataset"] == _dataset_ref(entry))
                manifest = release["manifest"]
                package = manifest["dataset_package"]
                descriptor = next(item for item in metadata["components"] if item["component"] == package)
                base.update(dataset={"dataset": manifest["dataset"], "manifest_digest":
                            "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()},
                            dataset_package=package)
                runtimes = [item.get("runtime", descriptor.get("runtime"))
                            for item in release["execution_index"]["samples"]] or [descriptor.get("runtime")]
            elif role == "agents":
                base["agent"] = next(item["component"] for item in metadata["components"]
                                     if matches(item["component"], entry) and "agent" in item["roles"])
            else:
                base["tools"] = [item["component"] for item in metadata["components"]
                                 if "tool" in item["roles"] and matches(package_owner(item["component"]), package_owner(entry))]
                if not base["tools"]:
                    raise ValueError("TOOL_PACKAGE_NOT_INSTALLED")
            for item in backend["components"]:
                reference = item["component"]
                if reference["id"] not in {"backends/process", "backends/docker", "backends/podman"}:
                    continue
                if entry.get("process_profiles") and reference["id"] != "backends/process":
                    continue
                if reference["id"] == "backends/process":
                    if role == "datasets" and not entry.get("process_profiles"):
                        continue
                    selection = {**deepcopy(base), "backend": reference}
                    if role == "datasets":
                        selection["native_binding"] = {"profiles": sorted(entry["process_profiles"])}
                    choices.append(selection)
                else:
                    for runtime in runtimes:
                        choices.append({**deepcopy(base), "backend": reference,
                                        **({"runtime": runtime} if runtime else {})})
    choices = list({canonical_bytes(choice): choice for choice in choices}.values())
    for choice in choices:
        SchemaRegistry.bundled().validate("ResourceSelection", choice)
    return choices


def dataset_images(metadata, backend):
    """Resolve immutable Registry mappings. No image bytes enter SDK storage."""
    images = {}
    engines = [entry["component"]["id"] for entry in backend.get("components", [])
               if entry["component"]["id"] in {"backends/docker", "backends/podman"}]
    for release in metadata.get("datasets", []):
        declared = {entry["image"]: entry for entry in release["manifest"].get("images", [])}
        required = {entry["runtime"]["image"] for entry in release["execution_index"]["samples"] if "runtime" in entry}
        if engines and required != set(declared):
            raise ValueError("DATASET_IMAGE_COVERAGE_MISMATCH")
        for image in declared.values():
            SchemaRegistry.bundled().validate("DatasetImage", image)
            if image["image"].rsplit("@", 1)[1] != image["registry_image"].rsplit("@", 1)[1]:
                raise ValueError("DATASET_IMAGE_DIGEST_MISMATCH")
            for name in engines:
                prepared = {"backend_id": name, "image": image["image"], "registry_image": image["registry_image"]}
                key = (name, image["image"])
                if key in images and images[key] != prepared:
                    raise ValueError("CONFLICTING_DATASET_IMAGE")
                images[key] = prepared
    return {"images": list(images.values())}


def main():
    import sys
    request = json.load(sys.stdin)
    backend = request.get("backend")
    if backend is None:
        backend = builtin_backends(request.get("backends"))
    if request["operation"] == "reclaim_staging":
        from .package_release import reclaim_downloads
        result = {"removed": reclaim_downloads(Path(request["rootfs"]) / "packages")}
    elif request["operation"] == "installed":
        import os
        result = prepare_components(request["components"], request["rootfs"], backend,
                                    request.get("hub"), os.environ.get("UENV_INSTALL_ROOT"))
    elif request["operation"] == "prepare":
        result = prepare_selection(request["selection"], request["rootfs"], backend,
                                   request.get("hub"), request.get("native_datasets", []))
    elif request["operation"] == "warmup":
        try:
            metadata = installed_components(request["components"], request["rootfs"], backend)["metadata"]
        except ComponentNotInstalled:
            if not request.get("hub"):
                raise
            metadata = selection_catalog(hub_publications(request["hub"]), request["components"], backend)
        result = warmup_selections(metadata, request["components"], backend)
    elif request["operation"] == "selection":
        result = selection_catalog(hub_publications(request["hub"]), request["components"], backend)
    else:
        result = run_catalog(hub_publications(request["hub"]), request["run"], request["datasets"], backend)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        import re
        import sys
        # Metadata subprocesses return bounded codes, never a traceback carrying
        # source paths, task data or authentication headers across the boundary.
        code = str(error) if isinstance(error, ValueError) else "COMPONENT_METADATA_UNAVAILABLE"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code):
            code = "COMPONENT_METADATA_INVALID" if isinstance(error, ValueError) else "COMPONENT_METADATA_UNAVAILABLE"
        print(json.dumps({"error_code": code}))
        sys.exit(1)
