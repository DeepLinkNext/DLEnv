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
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            for ref in manifest["schemas"]:
                path = stage / _relative(ref["uri"])
                path.parent.mkdir(parents=True, exist_ok=True)
                self.hub._download({"package": component, "artifact": ref}, path)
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
    available = {}
    for path in (rootfs / "packages").glob("*/manifest.json"):
        manifest = _read(path)
        component = identity(manifest)
        if path.parent.name != component["digest"].removeprefix("sha256:"):
            continue
        available.setdefault((component["id"], component["version"]), []).append((path.parent, component))
    fragments, locations, seen = [backend], [], set()

    def add(selected, role, profiles=()):
        candidates = [(directory, component) for directory, component in available.get((selected["id"], selected["version"]), []) if matches(component, selected)]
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


def prepare_components(components, rootfs, backend, hub=None, installation_root=None, *, resource_cache):
    """Worker startup reconciles its declaration against verified cached packages."""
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
    result.update(prepare_dataset_resources(selected, rootfs, result["metadata"], backend, hub,
                                            installation_root, resource_cache=resource_cache, required_images=[]))
    return result


def prepare_dataset_resources(components, rootfs, metadata, backend, hub, installation_root, *, resource_cache, required_images=None):
    """Cache archives in Worker storage, independently of its replaceable runtime.

    The old rootfs cache is only a verified migration source; new writes always
    target resource_cache. Rust owns engine inspection/import and requests only
    missing images. An empty required_images list resolves archive locations
    without touching their bytes; None prepares all archives for offline callers.
    Task attachments arrive with tasks.
    """
    import shutil
    import tempfile
    import errno
    import os
    from .hub import HubClient
    from .package_release import _file_digest
    cache = Path(resource_cache).resolve()
    legacy = Path(rootfs).resolve() / "resources"
    client = None
    images = {}

    def valid(path, ref):
        return (path.is_file() and not path.is_symlink()
                and _file_digest(path) == (ref["digest"], ref["size_bytes"]))

    def copy_verified(original, path, ref, *, migrate=False):
        with tempfile.TemporaryDirectory(prefix=".resource-", dir=cache) as temporary:
            staged = Path(temporary) / "data"
            if migrate:
                # Retain old immutable bytes without duplicating a multi-GB
                # archive. Every future preparation still verifies its content.
                try:
                    os.link(original, staged)
                except OSError as error:
                    if error.errno != errno.EXDEV:
                        raise
                    shutil.copyfile(original, staged)
            else:
                shutil.copyfile(original, staged)
            if not valid(staged, ref):
                raise ValueError("DATASET_FILE_INTEGRITY_MISMATCH")
            if not migrate:
                staged.chmod(0o600)
            staged.replace(path)
    # A publication set may share archives. Verify each exact reference once
    # per preparation; do not persist trust across calls or skip hash checks.
    paths = {}
    image_backends = [driver["component"]["id"] for driver in backend.get("components", [])
                      if driver["component"]["id"] in {"backends/docker", "backends/podman"}]
    required = None if required_images is None else set(required_images)
    published = {image["image"] for release in metadata.get("datasets", [])
                 for image in release["manifest"].get("images", [])}
    if required is not None and not required <= published:
        raise ValueError("DATASET_IMAGE_NOT_DECLARED")
    for release in metadata.get("datasets", []):
        manifest = release["manifest"]
        entry = next(e for e in components.get("datasets", []) if _dataset_ref(e) == manifest["dataset"])
        source = Path(entry["source"]) if entry.get("source") else None
        archives = {canonical_bytes(image["archive"]) for image in manifest.get("images", [])
                    if required is None or image["image"] in required}
        for ref in manifest.get("artifacts", []):
            key = canonical_bytes(ref)
            if key not in archives or not image_backends or key in paths:
                continue
            cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = cache / ref["digest"].removeprefix("sha256:")
            if not valid(path, ref):
                old = legacy / path.name
                if legacy != cache and valid(old, ref):
                    copy_verified(old, path, ref, migrate=True)
                elif source is not None:
                    if not source.is_absolute():
                        if not installation_root:
                            raise ValueError("Relative component source requires installation root")
                        source = Path(installation_root) / source
                    original = source / "blobs" / path.name
                    copy_verified(original, path, ref)
                elif hub is not None:
                    if client is None:
                        client = HubClient(hub["endpoint"], cache=cache)
                    with client.cached_data_file(manifest, ref) as downloaded:
                        path = downloaded
                else:
                    raise ValueError("Dataset resource missing; configure its Hub or offline source")
            paths[key] = path
        for image in manifest.get("images", []):
            for name in image_backends:
                prepared = {"backend_id": name, "image": image["image"], "archive": {
                    "path": str(cache / image["archive"]["digest"].removeprefix("sha256:")),
                    "digest": image["archive"]["digest"], "image_id": image["image_id"]}}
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
    if request["operation"] == "installed":
        import os
        result = prepare_components(request["components"], request["rootfs"], backend,
                                    request.get("hub"), os.environ.get("UENV_INSTALL_ROOT"),
                                    resource_cache=request["resource_cache"])
    elif request["operation"] == "resources":
        import os
        installed = installed_components(request["components"], request["rootfs"], backend)
        result = prepare_dataset_resources(request["components"], request["rootfs"],
            installed["metadata"], backend, request.get("hub"), os.environ.get("UENV_INSTALL_ROOT"),
            resource_cache=request["resource_cache"], required_images=request["required_images"])
        required = set(request["required_images"])
        result["images"] = [image for image in result["images"] if image["image"] in required]
    elif request["operation"] == "selection":
        result = selection_catalog(hub_publications(request["hub"]), request["components"], backend)
    else:
        result = run_catalog(hub_publications(request["hub"]), request["run"], request["datasets"], backend)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
