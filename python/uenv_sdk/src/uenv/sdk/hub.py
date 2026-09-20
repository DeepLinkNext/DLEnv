"""Authenticated Hub preparation. Runtime execution still uses one BatchRequest."""

from copy import deepcopy
from contextlib import contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import os
import shutil
from urllib.parse import quote, urlsplit

from . import SchemaRegistry
from .data_preparation import validate_sample
from .package_release import verify_release, install_release, _relative, _file_digest
# Compatibility for the former offline metadata import paths.
from .package_release import package_catalog as package_catalog, package_installation as package_installation
from .schema_registry import canonical_bytes


def _refs(manifest):
    refs = manifest["artifacts"] + manifest["schemas"]
    for tool in manifest["provided_tools"]:
        refs += [tool["input_schema"]]
        if "output_schema" in tool:
            refs += [tool["output_schema"]]
    return list({r["uri"]: r for r in refs}.values())


class _SampleResponseTooLarge(ValueError):
    """A bounded sample read can be retried with smaller, disjoint queries."""


class HubClient:
    def __init__(self, endpoint, *, token, timeout=60, publication_timeout=600, cache=None):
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
        if not token or timeout <= 0 or publication_timeout <= 0:
            raise ValueError("Hub token and positive timeouts required")
        self.origin, self.token, self.timeout = parsed, token, timeout
        # Committing a dataset validates all shards and builds its sample index.
        # Keep ordinary reads bounded independently of this full-publication work.
        self.publication_timeout = publication_timeout
        # Cache bytes, not credentials or authorization decisions. Every new
        # dataset read still resolves the manifest using the current token.
        self.cache = Path(cache) if cache is not None else None

    def _open(self, method, path, body=None, headers=None, *, timeout=None):
        cls = (
            http.client.HTTPSConnection
            if self.origin.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = cls(self.origin.hostname, self.origin.port, timeout=self.timeout if timeout is None else timeout)
        try:
            conn.request(
                method,
                "/api/v1" + path,
                body=body,
                headers={"Authorization": "Bearer " + self.token, **(headers or {})},
            )
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                if path == "/data/samples" and response.status == 422:
                    raw = response.read(8193)
                    try:
                        error = json.loads(raw).get("error", {}) if len(raw) <= 8192 else {}
                    except (ValueError, AttributeError):
                        error = {}
                    if isinstance(error, dict) and error.get("message") == "SAMPLE_RESPONSE_TOO_LARGE":
                        raise _SampleResponseTooLarge("HUB_HTTP_422: SAMPLE_RESPONSE_TOO_LARGE")
                raise ValueError(f"HUB_HTTP_{response.status}")
            return conn, response
        except BaseException:
            conn.close()
            raise

    def _json(self, path, value, *, timeout=None):
        conn, response = self._open(
            "POST", path, canonical_bytes(value), {"Content-Type": "application/json"}, timeout=timeout
        )
        try:
            raw = response.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                if path == "/data/samples":
                    raise _SampleResponseTooLarge("Hub response too large")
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

    def ensure_reader_token(self, *, name, secret, namespaces):
        """Admin-only, resumable provisioning; never upgrades an existing token."""
        return self._json("/admin/tokens", {
            "name": name, "role": "reader", "secret": secret,
            "namespaces": list(namespaces),
        })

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

    def register_package_schemas(self, manifest, component, registry):
        """Load the selected package's schema contents, not merely their names."""
        with tempfile.TemporaryDirectory(prefix="uenv-package-schemas-") as temporary:
            for index, reference in enumerate(manifest["schemas"]):
                path = Path(temporary) / str(index)
                self._download({"package": component, "artifact": reference}, path)
                registry.register(json.loads(path.read_bytes()))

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

    def publish_data(self, dataset, files, *, dataset_package, execution_index, schemas=(), artifacts=()):
        """Files are already normalized JSONL; DatasetAdapter runs before this call."""
        manifest = {
            "release_format": "dataset.v1",
            "dataset_package": deepcopy(dataset_package),
            "execution_index": self.upload(execution_index, media_type="application/json"),
            "dataset": deepcopy(dataset),
            "files": [self.upload(p, media_type="application/x-ndjson") for p in files],
            "schemas": [
                self.upload(p, media_type="application/schema+json") for p in schemas
            ],
            "artifacts": [deepcopy(reference) for reference in artifacts],
        }
        return self.publish_data_manifest(manifest)

    def publish_data_manifest(self, manifest):
        SchemaRegistry.bundled().validate("HubDataManifest", manifest)
        result = self._json("/data/publish", manifest, timeout=self.publication_timeout)
        if result != manifest:
            raise ValueError("Hub data identity mismatch")
        return result

    def download_data_file(self, dataset, reference, destination):
        """Read an explicitly declared attachment under the dataset's ACL."""
        manifest = self.data(dataset)
        with self._cached_data_file(manifest, reference) as path:
            with Path(destination).open("xb") as output, path.open("rb") as source:
                shutil.copyfileobj(source, output)

    def publish_dataset(self, directory, dataset, source, **options):
        from .data_publication import publish_dataset

        return publish_dataset(self, directory, dataset, source, **options)

    def data(self, dataset):
        """Resolve an authorized immutable data manifest, without running code."""
        SchemaRegistry.bundled().validate("DatasetRef", dataset)
        manifest = self._json("/data/resolve", dataset)
        SchemaRegistry.bundled().validate("HubDataManifest", manifest)
        if manifest["dataset"] != dataset:
            raise ValueError("Hub data revision mismatch")
        return manifest

    def dataset_release(self, dataset):
        """Authorized, digest-verified installation snapshot; no component code runs."""
        from .data_preparation import validate_dataset_releases
        manifest = self.data(dataset)
        with self._cached_data_file(manifest, manifest["execution_index"]) as path:
            index = json.loads(path.read_bytes())
        release = {"manifest":manifest, "execution_index":index}
        validate_dataset_releases([release])
        return release

    def list_datasets(self, *, id=None, search="", offset=0, limit=100):
        """Browse authorized data versions and indexed counts without downloads."""
        query = dict(search=search, offset=offset, limit=limit)
        if id is not None:
            query["id"] = id
        registry = SchemaRegistry.bundled()
        registry.validate("HubDatasetQuery", query)
        page = self._json("/data/list", query)
        registry.validate("HubDatasetPage", page)
        if len(page["datasets"]) > limit:
            raise ValueError("Invalid Hub dataset page")
        if id is not None and any(
            row["dataset"]["id"] != id for row in page["datasets"]
        ):
            raise ValueError("Hub dataset identity mismatch")
        if "next_offset" in page and page["next_offset"] != offset + len(
            page["datasets"]
        ):
            raise ValueError("Invalid Hub dataset cursor")
        return page

    def list_releases(self, kind, id, *, offset=0, limit=100):
        query = dict(kind=kind, id=id, offset=offset, limit=limit)
        registry = SchemaRegistry.bundled()
        registry.validate("HubReleaseQuery", query)
        page = self._json("/releases/list", query)
        registry.validate("HubReleasePage", page)
        if len(page["releases"]) > limit:
            raise ValueError("Invalid Hub release page")
        for release in page["releases"]:
            registry.validate(
                "PackageManifest" if kind == "package" else "HubDataManifest", release
            )
            actual = release["id"] if kind == "package" else release["dataset"]["id"]
            if actual != id:
                raise ValueError("Hub release identity mismatch")
        if "next_offset" in page and page["next_offset"] != offset + len(
            page["releases"]
        ):
            raise ValueError("Invalid Hub release cursor")
        return page

    def describe_dataset(self, id, *, package_id, offset=0, limit=100):
        """Browse code and data releases; each dataset.v1 manifest owns its binding."""
        return {
            "packages": self.list_releases(
                "package", package_id, offset=offset, limit=limit
            ),
            "data": self.list_releases("data", id, offset=offset, limit=limit),
        }

    @contextmanager
    def _cached_data_file(self, manifest, reference):
        """Only an authorized manifest can grant access to cached bytes."""
        allowed = [
            r
            for key in ("files", "schemas", "artifacts")
            for r in manifest.get(key, [])
        ]
        allowed.append(manifest["execution_index"])
        if reference not in allowed:
            raise ValueError("File is not declared by the selected data revision")
        query = {"dataset": manifest["dataset"], "artifact": reference}
        if self.cache is None:
            with tempfile.TemporaryDirectory(prefix="uenv-hub-file-") as temporary:
                path = Path(temporary) / "data"
                self._download(query, path)
                yield path
            return
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.cache / reference["digest"].removeprefix("sha256:")
        if path.is_file():
            hasher, size = _file_digest(path)
            if (hasher, size) == (reference["digest"], reference["size_bytes"]):
                yield path
                return
        # Unique staging directories permit simultaneous readers. Publication
        # is atomic; an interrupted download never appears as a complete file.
        with tempfile.TemporaryDirectory(
            prefix=".download-", dir=self.cache
        ) as temporary:
            stage = Path(temporary) / "data"
            self._download(query, stage)
            stage.chmod(0o600)
            os.replace(stage, path)
        yield path

    def _register_data_schemas(self, manifest, registry):
        for reference in manifest["schemas"]:
            with self._cached_data_file(manifest, reference) as path:
                registry.register(json.loads(path.read_bytes()))

    def iter_samples(self, dataset, *, registry=None):
        """Read a fixed revision in file order with bounded memory and a cache.

        Call once per training pass, outside rollout submission. Only data
        loading happens here; the training framework owns shuffle and batching.
        Attachments stay as references and are not eagerly downloaded.
        """
        registry = registry or SchemaRegistry.bundled()
        manifest = self.data(dataset)
        self._register_data_schemas(manifest, registry)
        for reference in manifest["files"]:
            with (
                self._cached_data_file(manifest, reference) as path,
                path.open("rb") as stream,
            ):
                while line := stream.readline(8 * 1024 * 1024 + 1):
                    if len(line) > 8 * 1024 * 1024:
                        raise ValueError("SAMPLE_TOO_LARGE")
                    row = validate_sample(json.loads(line), registry)
                    if row["task"]["dataset"] != dataset:
                        raise ValueError("Hub sample identity mismatch")
                    yield row

    def prefetch_data(self, dataset, *, attachments=False):
        """Explicitly cache a revision before training; no background daemon."""
        if self.cache is None:
            raise ValueError("prefetch_data requires an explicit cache directory")
        manifest = self.data(dataset)
        keys = (
            ("files", "schemas", "artifacts") if attachments else ("files", "schemas")
        )
        for key in keys:
            for reference in manifest.get(key, []):
                with self._cached_data_file(manifest, reference):
                    pass
        return manifest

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
        manifest = self.data(dataset)
        self._register_data_schemas(manifest, registry)
        def fetch(page):
            try:
                result = self._json("/data/samples", page)
            except _SampleResponseTooLarge:
                count = len(page["sample_ids"]) if "sample_ids" in page else page["limit"]
                if count <= 1:
                    raise
                half = count // 2
                left, right = deepcopy(page), deepcopy(page)
                if "sample_ids" in page:
                    left["sample_ids"], right["sample_ids"] = page["sample_ids"][:half], page["sample_ids"][half:]
                else:
                    right["offset"] = page.get("offset", 0) + half
                left["limit"], right["limit"] = half, count - half
                return fetch(left) + fetch(right)
            if not isinstance(result, list) or len(result) > page["limit"]:
                raise ValueError("Invalid Hub sample response")
            if "sample_ids" in page and [r["task"]["sample_id"] for r in result] != page["sample_ids"]:
                raise ValueError("Hub sample selection mismatch")
            return result

        rows = fetch(query)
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
