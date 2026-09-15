"""Authenticated Hub preparation. Runtime execution still uses one BatchRequest."""

from copy import deepcopy
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
from urllib.parse import quote, urlsplit

from . import SchemaRegistry
from .data_preparation import validate_sample
from .package_release import verify_release, install_release, _relative, _file_digest
from .schema_registry import canonical_bytes


def _refs(manifest):
    refs = manifest["artifacts"] + manifest["schemas"]
    for tool in manifest["provided_tools"]:
        refs += [tool["input_schema"]]
        if "output_schema" in tool:
            refs += [tool["output_schema"]]
    return list({r["uri"]: r for r in refs}.values())


class HubClient:
    def __init__(self, endpoint, *, token, timeout=60):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Hub endpoint must be an HTTP(S) origin")
        if parsed.scheme == "http" and parsed.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError("Remote Hub connections require HTTPS")
        if not token or timeout <= 0:
            raise ValueError("Hub token and positive timeout required")
        self.origin, self.token, self.timeout = parsed, token, timeout

    def _open(self, method, path, body=None, headers=None):
        cls = (
            http.client.HTTPSConnection
            if self.origin.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = cls(self.origin.hostname, self.origin.port, timeout=self.timeout)
        try:
            conn.request(
                method,
                "/api/v1" + path,
                body=body,
                headers={"Authorization": "Bearer " + self.token, **(headers or {})},
            )
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise ValueError(f"HUB_HTTP_{response.status}")
            return conn, response
        except BaseException:
            conn.close()
            raise

    def _json(self, path, value):
        conn, response = self._open(
            "POST", path, canonical_bytes(value), {"Content-Type": "application/json"}
        )
        try:
            raw = response.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise ValueError("Hub response too large")
            return json.loads(raw)
        finally:
            conn.close()

    def upload(self, path, *, media_type="application/octet-stream"):
        path = Path(path)
        digest, size = _file_digest(path)
        with path.open("rb") as stream:
            conn, response = self._open(
                "PUT",
                "/files/" + quote(digest, safe=""),
                stream,
                {"Content-Type": media_type, "Content-Length": str(size)},
            )
            try:
                result = json.loads(response.read(8193))
            finally:
                conn.close()
        SchemaRegistry.bundled().validate("ArtifactRef", result)
        if (
            result["digest"] != digest
            or result["size_bytes"] != size
            or result["media_type"] != media_type
        ):
            raise ValueError("Hub upload identity mismatch")
        return result

    def publish_package(self, directory, component):
        directory = Path(directory)
        manifest, _, _, _ = verify_release(directory, component)
        for ref in _refs(manifest):
            actual = self.upload(
                directory / _relative(ref["uri"]), media_type=ref["media_type"]
            )
            if any(actual[k] != ref[k] for k in ("digest", "size_bytes", "media_type")):
                raise ValueError("Publication file changed")
        result = self._json("/packages/publish", manifest)
        if result != component:
            raise ValueError("Hub publication identity mismatch")
        return result

    def package(self, component):
        manifest = self._json(
            "/packages/resolve",
            {"implementation": {k: component[k] for k in ("id", "version")}},
        )
        SchemaRegistry.bundled().validate("PackageManifest", manifest)
        identity = {
            "id": manifest["id"],
            "version": manifest["version"],
            "digest": "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest(),
        }
        if any(identity[k] != component[k] for k in component):
            raise ValueError("Hub package identity mismatch")
        return manifest, identity

    def _download(self, query, destination):
        SchemaRegistry.bundled().validate("HubFileQuery", query)
        ref = query["artifact"]
        conn, response = self._open(
            "POST",
            "/files/read",
            canonical_bytes(query),
            {"Content-Type": "application/json"},
        )
        size, hasher = 0, hashlib.sha256()
        try:
            with Path(destination).open("xb") as output:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > ref["size_bytes"]:
                        raise ValueError("Hub file exceeds declared size")
                    hasher.update(chunk)
                    output.write(chunk)
            if (
                size != ref["size_bytes"]
                or "sha256:" + hasher.hexdigest() != ref["digest"]
            ):
                raise ValueError("Hub file integrity mismatch")
        finally:
            conn.close()

    def install_package(self, component, cache):
        manifest, component = self.package(component)
        cache = Path(cache)
        cache.mkdir(parents=True, exist_ok=True)
        destination = cache / component["digest"].removeprefix("sha256:")
        if destination.exists():
            verify_release(destination, component)
            return destination, component
        with tempfile.TemporaryDirectory(prefix=".hub-download-", dir=cache) as temp:
            stage = Path(temp)
            (stage / "manifest.json").write_bytes(canonical_bytes(manifest))
            for ref in _refs(manifest):
                path = stage / _relative(ref["uri"])
                path.parent.mkdir(parents=True, exist_ok=True)
                self._download({"package": component, "artifact": ref}, path)
            installed = install_release(stage, cache, component)
        return installed, component

    def publish_data(self, dataset, files, *, schemas=(), artifacts=()):
        """Files are already normalized JSONL; DatasetAdapter runs before this call."""
        manifest = {
            "dataset": deepcopy(dataset),
            "files": [self.upload(p, media_type="application/x-ndjson") for p in files],
            "schemas": [
                self.upload(p, media_type="application/schema+json") for p in schemas
            ],
            "artifacts": [deepcopy(reference) for reference in artifacts],
        }
        SchemaRegistry.bundled().validate("HubDataManifest", manifest)
        result = self._json("/data/publish", manifest)
        if result != manifest:
            raise ValueError("Hub data identity mismatch")
        return result

    def download_data_file(self, dataset, reference, destination):
        """Read an explicitly declared attachment under the dataset's ACL."""
        self._download({"dataset": dataset, "artifact": reference}, destination)

    def samples(
        self, dataset, *, sample_ids=None, offset=None, limit=1000, registry=None
    ):
        query = {"dataset": deepcopy(dataset), "limit": limit}
        if sample_ids is not None:
            query["sample_ids"] = list(sample_ids)
        if offset is not None:
            query["offset"] = offset
        registry = registry or SchemaRegistry.bundled()
        registry.validate("HubSampleQuery", query)
        manifest = self._json("/data/resolve", dataset)
        registry.validate("HubDataManifest", manifest)
        if manifest["dataset"] != dataset:
            raise ValueError("Hub data revision mismatch")
        with tempfile.TemporaryDirectory(prefix="uenv-hub-schemas-") as temp:
            for index, ref in enumerate(manifest["schemas"]):
                path = Path(temp) / str(index)
                self._download({"dataset": dataset, "artifact": ref}, path)
                registry.register(json.loads(path.read_bytes()))
        rows = self._json("/data/samples", query)
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError("Invalid Hub sample response")
        for row in rows:
            validate_sample(row, registry)
            if row["task"]["dataset"] != dataset:
                raise ValueError("Hub sample identity mismatch")
        if sample_ids is not None and [r["task"]["sample_id"] for r in rows] != list(
            sample_ids
        ):
            raise ValueError("Hub sample selection mismatch")
        return rows


def package_catalog(directory, component):
    """Generate catalog metadata from verified files without importing code."""
    directory = Path(directory)
    manifest, _, _, _ = verify_release(directory, component)
    roles = [
        r for r in ("environment", "scorer", "agent") if r in manifest["entrypoints"]
    ]
    schemas = [
        json.loads((directory / _relative(r["uri"])).read_bytes())
        for r in manifest["schemas"]
    ]

    def entry(identity, roles, configs, capabilities):
        return {
            "component": deepcopy(identity),
            "roles": roles,
            "role_config_schemas": deepcopy(configs),
            "required_capabilities": capabilities,
            "task_schemas": [],
            "private_schemas": [],

            "tool": None,

            "requires_internet_access": False,

            "supports_internet_access": False,
        }

    components = []
    if roles:
        metadata = entry(
            component,
            roles,
            manifest["config_schemas"],
            manifest["required_capabilities"],
        )
        if "environment" in roles:
            metadata.update(
                task_schemas=[manifest["task_schema"]],
                private_schemas=[manifest["private_schema"]]
                if "private_schema" in manifest
                else [],
                requires_internet_access=manifest["internet_access"],
            )
        components.append(metadata)
    for tool in manifest["provided_tools"]:
        metadata = entry(
            {**tool["implementation"], "digest": component["digest"]},
            ["tool"],
            {"tool": tool["config_schema"]},
            tool["required_capabilities"],
        )
        metadata["tool"] = {
            "native_agent": deepcopy(component) if tool.get("native") else None,
            "execution_scope": tool["execution_scope"],
            "required_capabilities": tool["required_capabilities"],
        }
        components.append(metadata)
    profiles = (
        [
            {
                "agent": deepcopy(component),
                "required_names": manifest["required_tool_names"],
            }
        ]
        if "agent" in roles
        else []
    )
    return {"components": components, "schemas": schemas, "agent_profiles": profiles}


def package_installation(directory, component, *, runtime_directory=None, native_profiles=()):
    """Generate Worker installation identity, path and verified native profiles.

    runtime_directory is its read-only path inside the platform rootfs; it does
    not select a component or override any RunSpec field.
    """
    directory = Path(directory)
    manifest, _, _, _ = verify_release(directory, component)
    if isinstance(native_profiles, (str, bytes)):
        raise ValueError("Native profiles must be a sequence of names")
    profiles = list(native_profiles)
    if (any(not isinstance(profile, str) or not profile or profile != profile.strip() for profile in profiles)
            or len(set(profiles)) != len(profiles)):
        raise ValueError("Native profiles must have unique nonempty names")
    if profiles and "environment" not in manifest["entrypoints"]:
        raise ValueError("Native profiles belong to a dataset installation")
    return {
        "component": deepcopy(component),
        "directory": str(runtime_directory or directory),
        **({"native_profiles": profiles} if profiles else {}),
    }
