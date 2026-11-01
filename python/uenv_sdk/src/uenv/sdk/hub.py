"""Hub preparation. Runtime execution still uses one BatchRequest."""

from copy import deepcopy
from contextlib import contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import os
import shutil
import weakref
from urllib.parse import quote, urlsplit

from . import SchemaRegistry
from .service_auth import authorization
from .data_preparation import validate_sample
from .package_release import verify_release, install_release, package_cache_lock, clear_download_staging, _relative, _file_digest
# Compatibility for the former offline metadata import paths.
from .package_release import package_catalog as package_catalog
from .schema_registry import canonical_bytes


def _refs(manifest):
    refs = manifest["artifacts"] + manifest["schemas"]
    for tool in manifest["provided_tools"]:
        refs += [tool["input_schema"]]
        if "output_schema" in tool:
            refs += [tool["output_schema"]]
    return list({r["uri"]: r for r in refs}.values())


def _check_scope(scope, page):
    if scope is not None:
        expected = "sha256:" + hashlib.sha256(canonical_bytes(scope)).hexdigest()
        if not isinstance(page, dict) or page.get("scope_digest") != expected:
            raise ValueError("HUB_SCOPE_NOT_SUPPORTED")


class ImageStorageQuotaExceeded(ValueError):
    """The Hub rejected an image before reserving or copying its contents."""


class _SampleResponseTooLarge(ValueError):
    """A bounded sample read can be retried with smaller, disjoint queries."""


class HubClient:
    def publication_id(self, identity):
        """Standalone Hub names are already complete; platform clients may qualify author IDs."""
        return identity

    def __init__(self, endpoint, *, timeout=60, publication_timeout=600, cache=None):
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
        if timeout <= 0 or publication_timeout <= 0:
            raise ValueError("Positive timeouts required")
        self.origin, self.timeout = parsed, timeout
        # Committing a dataset validates all shards and builds its sample index.
        # Keep ordinary reads bounded independently of this full-publication work.
        self.publication_timeout = publication_timeout
        # Cache immutable bytes; each dataset read resolves its manifest.
        self.cache = Path(cache) if cache is not None else None
        self._temporary_cache = tempfile.TemporaryDirectory(prefix="uenv-hub-cache-") if cache is None else None
        if self._temporary_cache is not None:
            weakref.finalize(self, self._temporary_cache.cleanup)
        # Trust configuration is owned by this client, not rebuilt per file.
        from .tls import context
        self._tls_context = context() if parsed.scheme == "https" else None
        # Wire contracts belong to this client; per-dataset schemas stay separate.
        self._registry = SchemaRegistry.bundled()

    def _open(self, method, path, body=None, headers=None, *, timeout=None):
        cls = (
            http.client.HTTPSConnection
            if self.origin.scheme == "https"
            else http.client.HTTPConnection
        )
        options = {"context": self._tls_context} if self.origin.scheme == "https" else {}
        conn = cls(self.origin.hostname, self.origin.port, timeout=self.timeout if timeout is None else timeout, **options)
        try:
            conn.request(
                method,
                "/api/v1" + path,
                body=body,
                headers={**(headers or {}), **authorization(self.origin.geturl())},
            )
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raw = response.read(8193)
                try:
                    payload = json.loads(raw) if len(raw) <= 8192 else {}
                    error = payload.get("error", {}) if isinstance(payload, dict) else {}
                except ValueError:
                    error = {}
                message = error.get("message", "") if isinstance(error, dict) else ""
                if path == "/data/samples" and response.status == 422 and message == "SAMPLE_RESPONSE_TOO_LARGE":
                    raise _SampleResponseTooLarge("HUB_HTTP_422: SAMPLE_RESPONSE_TOO_LARGE")
                if path == "/images/import" and response.status == 422 and message == "WORKSPACE_IMAGE_STORAGE_QUOTA":
                    raise ImageStorageQuotaExceeded(message)
                detail = ": " + message if isinstance(message, str) and message else ""
                raise ValueError(f"HUB_HTTP_{response.status}{detail}")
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
        self._registry.validate("ArtifactRef", result)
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
        self._registry.validate("PackageManifest", manifest)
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
        for reference in manifest["schemas"]:
            with self._cached_file({"package": component, "artifact": reference}) as path:
                registry.register(json.loads(path.read_bytes()))

    def _download(self, query, destination):
        self._registry.validate("HubFileQuery", query)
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
        cache = Path(cache).resolve()
        cache.mkdir(parents=True, exist_ok=True)
        with package_cache_lock(cache, component["digest"]):
            destination = cache / component["digest"].removeprefix("sha256:")
            # Same-digest lock proves no live installer owns these abandoned stages.
            prefix = ".hub-download-" + component["digest"].removeprefix("sha256:") + "-"
            clear_download_staging(cache, component["digest"])
            if destination.exists():
                verify_release(destination, component)
                return destination, component
            with tempfile.TemporaryDirectory(prefix=prefix, dir=cache) as temp:
                stage = Path(temp)
                (stage / "manifest.json").write_bytes(canonical_bytes(manifest))
                for ref in _refs(manifest):
                    path = stage / _relative(ref["uri"])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    self._download({"package": component, "artifact": ref}, path)
                installed = install_release(stage, cache, component)
            return installed, component


    def publish_data(self, dataset, files, *, dataset_package, execution_index, schemas=(), artifacts=(), images=()):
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
        if images:
            manifest["images"] = deepcopy(list(images))
        return self.publish_data_manifest(manifest)

    def image_storage(self, workspace_id):
        request = {"workspace_id": workspace_id}
        self._registry.validate("HubImageStorageQuery", request)
        result = self._json("/images/storage", request)
        self._registry.validate("HubImageStorageSnapshot", result)
        if result["workspace_id"] != workspace_id:
            raise ValueError("HUB_WORKSPACE_IDENTITY_MISMATCH")
        return result

    def import_image(self, image, *, storage=None):
        request = {"image": image}
        if storage is not None:
            request["storage"] = deepcopy(storage)
        self._registry.validate("HubImageImport", request)
        result = self._json("/images/import", request, timeout=max(self.publication_timeout, 3700))
        self._registry.validate("DatasetImage", result)
        if result["image"] != image:
            raise ValueError("Hub image identity mismatch")
        return result

    def ensure_image(self, ref, *, platform=None, storage=None):
        """Match or import an image by floating tag or pinned digest; return DatasetImage."""
        request = {"ref": ref}
        if platform is not None:
            request["platform"] = platform
        if storage is not None:
            request["storage"] = deepcopy(storage)
        self._registry.validate("HubImageEnsure", request)
        result = self._json("/images/ensure", request, timeout=max(self.publication_timeout, 3700))
        self._registry.validate("DatasetImage", result)
        return result

    def resolve_image(self, image, *, platform="linux/amd64"):
        """Read-only DatasetImage lookup (pinned key or unique same-repo floating match)."""
        request = {"image": image, "platform": platform}
        result = self._json("/images/resolve", request)
        self._registry.validate("DatasetImage", result)
        return result

    def publish_data_manifest(self, manifest):
        self._registry.validate("HubDataManifest", manifest)
        result = self._json("/data/publish", manifest, timeout=self.publication_timeout)
        if result != manifest:
            raise ValueError("Hub data identity mismatch")
        return result

    def download_data_file(self, dataset, reference, destination):
        """Read an explicitly declared attachment declared in the dataset manifest."""
        manifest = self.data(dataset)
        with self.cached_data_file(manifest, reference) as path:
            with Path(destination).open("xb") as output, path.open("rb") as source:
                shutil.copyfileobj(source, output)

    def publish_dataset(self, directory, dataset, source, **options):
        from .data_publication import publish_dataset

        return publish_dataset(self, directory, dataset, source, **options)

    def data(self, dataset):
        """Resolve an immutable data manifest, without running code."""
        self._registry.validate("DatasetRef", dataset)
        manifest = self._json("/data/resolve", dataset)
        self._registry.validate("HubDataManifest", manifest)
        if manifest["dataset"] != dataset:
            raise ValueError("Hub data revision mismatch")
        return manifest

    def dataset_release(self, dataset):
        """Digest-verified installation snapshot; no component code runs."""
        from .data_preparation import validate_dataset_releases
        manifest = self.data(dataset)
        with self.cached_data_file(manifest, manifest["execution_index"]) as path:
            index = json.loads(path.read_bytes())
        release = {"manifest":manifest, "execution_index":index}
        validate_dataset_releases([release])
        return release

    def archive_data_publication(self, id, revision, *, reason):
        """Remove a data version from selection; retain exact historical reads."""
        request = {"id": id, "revision": revision, "reason": reason}
        self._registry.validate("HubDataArchive", request)
        result = self._json("/data/archive", request)
        self._registry.validate("HubDataArchive", result)
        if result != request:
            raise ValueError("ARCHIVE_IDENTITY_MISMATCH")
        return result

    def declare_data_publication(self, component, partitions):
        declaration = {"dataset_package": component, "partitions": partitions}
        self._registry.validate("HubDataPublication", declaration)
        result = self._json("/data/publications", declaration)
        self._registry.validate("HubDataPublication", result)
        if result != declaration:
            raise ValueError("Hub publication identity mismatch")
        return result

    def dataset_directory(self, *, id=None, search="", offset=0, limit=20, scope=None):
        query = dict(search=search, offset=offset, limit=limit)
        if id is not None:
            query["id"] = id
        if scope is not None:
            query["scope"] = scope
        self._registry.validate("HubDatasetQuery", query)
        result = self._json("/data/versions" if id is not None else "/data/catalog", query)
        _check_scope(scope, result)
        self._registry.validate("HubDatasetVersionPage" if id is not None else "HubDatasetCatalogPage", result)
        rows = result["versions" if id is not None else "datasets"]
        keys = [row["revision"] if id is not None else row["id"] for row in rows]
        if len(rows) > limit or len(set(keys)) != len(keys) or ("next_offset" in result and (
                not rows or result["next_offset"] != offset + len(rows))):
            raise ValueError("Invalid Hub dataset directory page")
        if id is not None:
            for row in rows:
                partitions = row["partitions"]
                if row["id"] != id or any(p["dataset"]["id"] != id or
                        p["dataset"]["revision"] != row["revision"] for p in partitions):
                    raise ValueError("Hub dataset identity mismatch")
                identities = [json.dumps(p["dataset"], sort_keys=True) for p in partitions]
                if len(set(identities)) != len(identities):
                    raise ValueError("Duplicate Hub partition")
                expected = row.get("expected_partitions")
                status = row["publication_status"]
                if (status == "legacy_unknown" and expected is not None) or (status != "legacy_unknown" and (
                        expected is None or (status == "complete" and len(partitions) != expected) or
                        (status == "publishing" and len(partitions) >= expected))):
                    raise ValueError("Invalid Hub publication completeness")
        return result

    def list_datasets(self, *, id=None, search="", offset=0, limit=100, scope=None):
        """Browse data versions and indexed counts without downloads."""
        query = dict(search=search, offset=offset, limit=limit)
        if id is not None:
            query["id"] = id
        registry = self._registry
        if scope is not None:
            query["scope"] = scope
        registry.validate("HubDatasetQuery", query)
        page = self._json("/data/list", query)
        _check_scope(scope, page)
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

    def archive_package(self, id, version, *, reason):
        """Retire a selectable code release while preserving exact historical reads."""
        request = dict(id=id, version=version, reason=reason)
        self._registry.validate("HubPackageArchive", request)
        result = self._json("/packages/archive", request)
        self._registry.validate("HubPackageArchive", result)
        if result != request:
            raise ValueError("Hub package archive identity mismatch")
        return result

    def package_catalog(self, *, role=None, search="", offset=0, limit=100, scope=None):
        """One row per package; no version is implicitly selected or enabled."""
        query = dict(search=search, offset=offset, limit=limit)
        if role is not None:
            query["role"] = role
        if scope is not None:
            query["scope"] = scope
        self._registry.validate("HubPackageListQuery", query)
        page = self._json("/packages/catalog", query)
        _check_scope(scope, page)
        self._registry.validate("HubPackageCatalogPage", page)
        rows = page["packages"]
        if len(rows) > limit or len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Invalid Hub package catalog")
        if "next_offset" in page and (not rows or page["next_offset"] != offset + len(rows)):
            raise ValueError("Invalid Hub package catalog cursor")
        return page

    def list_packages(self, *, role=None, search="", offset=0, limit=100, scope=None):
        """Discover immutable code releases using their declared role, not ID prefixes."""
        from .package_loader import package_role
        query = {"search": search, "offset": offset, "limit": limit}
        if role is not None:
            query["role"] = role
        if scope is not None:
            query["scope"] = scope
        self._registry.validate("HubPackageListQuery", query)
        page = self._json("/packages/list", query)
        _check_scope(scope, page)
        self._registry.validate("HubReleasePage", page)
        identities = set()
        for manifest in page["releases"]:
            self._registry.validate("PackageManifest", manifest)
            if role is not None and package_role(manifest) != role:
                raise ValueError("Hub package role mismatch")
            identity = manifest["id"], manifest["version"]
            if identity in identities:
                raise ValueError("Duplicate Hub package identity")
            identities.add(identity)
        if len(page["releases"]) > limit or ("next_offset" in page and (
                not page["releases"] or page["next_offset"] != offset + len(page["releases"]))):
            raise ValueError("Invalid Hub package cursor")
        return page

    def package_sources(self, component):
        """Read the fixed source artifact; old releases without it are explicit."""
        from .package_release import SOURCE_MEDIA_TYPE, read_source_archive
        manifest, resolved = self.package(component)
        references = [ref for ref in manifest["artifacts"] if ref["media_type"] == SOURCE_MEDIA_TYPE]
        if len(references) != 1:
            raise FileNotFoundError("PACKAGE_SOURCE_UNAVAILABLE")
        reference = references[0]
        if reference["size_bytes"] > 16 * 1024 * 1024:
            raise ValueError("PACKAGE_SOURCE_TOO_LARGE")
        with tempfile.TemporaryDirectory(prefix="uenv-source-read-") as temporary:
            path = Path(temporary) / "source.zip"
            self._download({"package": resolved, "artifact": reference}, path)
            return {"component": resolved, "files": read_source_archive(path)}

    def list_releases(self, kind, id, *, offset=0, limit=100, scope=None):
        query = dict(kind=kind, id=id, offset=offset, limit=limit)
        registry = self._registry
        if scope is not None:
            query["scope"] = scope
        registry.validate("HubReleaseQuery", query)
        page = self._json("/releases/list", query)
        _check_scope(scope, page)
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

    def _data_file_query(self, manifest, reference):
        """Keep manifest membership independent of whether bytes need transfer."""
        allowed = [
            r
            for key in ("files", "schemas", "artifacts")
            for r in manifest.get(key, [])
        ]
        allowed.append(manifest["execution_index"])
        if reference not in allowed:
            raise ValueError("File is not declared by the selected data revision")
        return {"dataset": manifest["dataset"], "artifact": reference}

    @contextmanager
    def cached_data_file(self, manifest, reference):
        """Cached bytes must belong to the selected manifest."""
        with self._cached_file(self._data_file_query(manifest, reference)) as path:
            yield path

    @contextmanager
    def _cached_file(self, query):
        # Package schemas and data files share the same verified-byte cache.
        # Validate even a cache hit, before deriving its filesystem name.
        self._registry.validate("HubFileQuery", query)
        reference = query['artifact']
        cache = self.cache if self.cache is not None else Path(self._temporary_cache.name)
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = cache / reference["digest"].removeprefix("sha256:")
        if path.is_file() and not path.is_symlink():
            hasher, size = _file_digest(path)
            if (hasher, size) == (reference["digest"], reference["size_bytes"]):
                yield path
                return
        # Unique staging directories permit simultaneous readers. Publication
        # is atomic; an interrupted download never appears as a complete file.
        with tempfile.TemporaryDirectory(
            prefix=".download-", dir=cache
        ) as temporary:
            stage = Path(temporary) / "data"
            self._download(query, stage)
            stage.chmod(0o600)
            os.replace(stage, path)
        yield path

    def _register_data_schemas(self, manifest, registry):
        for reference in manifest["schemas"]:
            with self.cached_data_file(manifest, reference) as path:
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
                self.cached_data_file(manifest, reference) as path,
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
                with self.cached_data_file(manifest, reference):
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
