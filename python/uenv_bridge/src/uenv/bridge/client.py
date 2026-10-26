"""One preparation/submission path for YAML and Python callers."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import random
import math
import time
from urllib.parse import urlparse
from uuid import uuid4

import grpc
from uenv.sdk import SchemaRegistry
from uenv.sdk.tls import grpc_roots
from uenv.sdk.package_loader import load_package
from uenv.sdk.run_config import prepare_run
from uenv.sdk.data_preparation import (
    normalize_rows,
    validate_sample,
    validate_package_sample,
    validate_dataset_releases,
    validate_bound_sample,
)
from pathlib import Path
from uenv.v1 import execution_pb2 as pb, common_pb2, services_pb2, services_pb2_grpc
from .wire import encode, decode


_DATASET_IDENTITY_FIELDS = ("id", "revision", "split", "subset")
_HUB_PAGE_SIZE = 1000
_DEFAULT_HUB_LIMIT = object()


def _rpc_timeout(configured, override):
    """A caller may shorten this operation without mutating client settings."""
    if override is None:
        return configured
    if type(override) not in (int, float) or not math.isfinite(override) or override <= 0:
        raise ValueError("RPC timeout override must be positive and finite")
    return min(configured, override)


def _remaining_rpc_timeout(budget, deadline):
    if deadline is None:
        return budget
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("RPC timeout override exhausted before dispatch")
    return remaining


def _retry_capacity(operation, capacity_code, timeout, *, may_retry=None):
    """Retry explicit pre-operation refusal within one original RPC deadline."""
    deadline = time.monotonic() + timeout
    remaining, delay = timeout, 0.05
    while True:
        try:
            return operation(remaining)
        except grpc.RpcError as error:
            if (error.code() != grpc.StatusCode.RESOURCE_EXHAUSTED
                    or error.details() != capacity_code
                    or (may_retry is not None and not may_retry())):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(random.uniform(delay / 2, delay), remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            delay = min(delay * 2, 1.0)


def _validated_sample_ids(dataset, sample_ids, registry, *, field="sample_ids"):
    if not isinstance(sample_ids, (list, tuple)) or not sample_ids:
        raise ValueError(f"{field} must be a non-empty list")
    sample_ids = list(sample_ids)
    # Validate element types before using a set, so malformed nested values
    # produce a configuration error rather than leaking a Python TypeError.
    if any(not isinstance(value, str) or not value for value in sample_ids):
        raise ValueError(f"{field} entries must be non-empty strings")
    for start in range(0, len(sample_ids), _HUB_PAGE_SIZE):
        chunk = sample_ids[start : start + _HUB_PAGE_SIZE]
        registry.validate(
            "HubSampleQuery",
            {"dataset": dataset, "sample_ids": chunk, "limit": len(chunk)},
        )
    if len(set(sample_ids)) != len(sample_ids):
        raise ValueError(f"{field} must be unique")
    return sample_ids


def _inline_dataset(run, registry):
    """Remove the user-facing dataset selection from a public run config."""
    if not isinstance(run, dict):
        raise ValueError("Run configuration must be an object")
    run = deepcopy(run)
    selection = run.pop("dataset", None)
    if selection is None:
        return run, None, None
    if not isinstance(selection, dict):
        raise ValueError("dataset must be an object")
    unexpected = set(selection) - {*_DATASET_IDENTITY_FIELDS, "sample_ids"}
    if unexpected:
        raise ValueError(
            "dataset accepts id, revision, split, subset and sample_ids only"
        )
    dataset = {key: selection[key] for key in _DATASET_IDENTITY_FIELDS if key in selection}
    registry.validate("DatasetRef", dataset)
    sample_ids = selection.get("sample_ids")
    if sample_ids is not None:
        # HubSampleQuery remains the protocol authority. Validation is chunked
        # because one Hub request is bounded while one run may select more IDs.
        sample_ids = _validated_sample_ids(
            dataset, sample_ids, registry, field="dataset.sample_ids"
        )
    return run, dataset, sample_ids


def _bind_dataset_package(run, component):
    """Bind a published/local dataset implementation without silently overriding it."""
    run = deepcopy(run)
    selected = run.get("dataset_package", {})
    if not isinstance(selected, dict):
        raise ValueError("dataset_package must be an object")
    if any(
        key in component and component[key] != value
        for key, value in selected.items()
    ):
        raise ValueError("DATASET_PACKAGE_MISMATCH")
    run["dataset_package"] = {**deepcopy(selected), **deepcopy(component)}
    return run


def resolve_hub_run(run, hub, registry=None):
    """Resolve metadata and validate settings without downloading task samples."""
    from uenv.sdk.component_registry import Publications, run_catalog
    registry = registry or SchemaRegistry.bundled()
    run, dataset, _ = _inline_dataset(run, registry)
    metadata = run_catalog(Publications(hub), run, [dataset] if dataset else [], {})
    if dataset:
        run = _bind_dataset_package(run, metadata["datasets"][0]["manifest"]["dataset_package"])
    return prepare_run(run, metadata, registry), metadata


class UEnvClient:
    def __init__(
        self,
        endpoint=None,
        *,
        registry=None,
        index=None,
        hub=None,
        channel=None,
        rpc_timeout=30,
    ):
        self.registry = registry or SchemaRegistry.bundled()
        self._provided_index = index is not None
        self.index = deepcopy(index)
        self.hub = hub
        self._trajectory_schema_datasets = set()
        self._dataset_contracts = {}
        self._dataset_releases = validate_dataset_releases((index or {}).get("datasets", []))
        for schema in (index or {}).get("schemas", []):
            self.registry.register(schema)
        if rpc_timeout <= 0:
            raise ValueError("rpc_timeout must be positive")
        self.rpc_timeout = rpc_timeout
        self._owns_channel = channel is None
        if channel is None:
            parsed = urlparse(endpoint or "")
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or parsed.username
            ):
                raise ValueError("endpoint must be an http(s) origin")
            channel = (
                grpc.secure_channel(parsed.netloc, grpc.ssl_channel_credentials(root_certificates=grpc_roots()))
                if parsed.scheme == "https"
                else grpc.insecure_channel(parsed.netloc)
            )
        if self._owns_channel:
            from uenv.sdk.service_auth import authenticated_channel
            channel = authenticated_channel(channel, endpoint)
        self.channel = channel
        self.stub = services_pb2_grpc.EpisodeServiceStub(channel)

    @property
    def management(self):
        from .management_client import RunManagementClient
        return RunManagementClient(self)

    def _input_file_present(self, reference):
        """The existing upload stage confirms registered, verified Server bytes."""
        header = services_pb2.InputFileChunk(
            artifact_ref=encode(reference, common_pb2.ArtifactRef, self.registry),
            check_existing=True,
        )
        try:
            result = _retry_capacity(
                lambda timeout: self.stub.UploadInputFile(iter([header]), timeout=timeout),
                "INPUT_UPLOAD_CAPACITY", self.rpc_timeout,
            )
        except grpc.RpcError as error:
            if ((error.code() == grpc.StatusCode.NOT_FOUND
                 and error.details() == "INPUT_FILE_NOT_FOUND")
                    or (error.code() == grpc.StatusCode.FAILED_PRECONDITION
                        and error.details() == "ARTIFACT_INTEGRITY_MISMATCH")):
                # Older Servers ignore the optional check flag and reject the
                # empty upload. Fall back to their unchanged byte upload path.
                # Current Server corruption uses INPUT_FILE_INTEGRITY_MISMATCH.
                return False
            raise
        if decode(result, self.registry) != reference:
            raise ValueError("Input upload identity mismatch")
        return True

    def upload_file(
        self, path, *, media_type="application/octet-stream", reference=None
    ):
        """Upload bytes once under the caller identity; reuse the returned ArtifactRef."""
        import hashlib

        path = Path(path)
        hasher, size = hashlib.sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(256 * 1024):
                hasher.update(chunk)
                size += len(chunk)
        digest = "sha256:" + hasher.hexdigest()
        expected = (
            deepcopy(reference)
            if reference is not None
            else {
                "uri": "uenv-file://" + digest,
                "digest": digest,
                "size_bytes": size,
                "media_type": media_type,
            }
        )
        self.registry.validate("ArtifactRef", expected)
        if expected["digest"] != digest or expected["size_bytes"] != size:
            raise ValueError("Input file integrity mismatch")
        if self._input_file_present(expected):
            return expected

        def chunks():
            yield services_pb2.InputFileChunk(
                artifact_ref=encode(expected, common_pb2.ArtifactRef, self.registry)
            )
            with path.open("rb") as source:
                while chunk := source.read(256 * 1024):
                    yield services_pb2.InputFileChunk(data=chunk)

        actual = decode(
            _retry_capacity(
                lambda timeout: self.stub.UploadInputFile(chunks(), timeout=timeout),
                "INPUT_UPLOAD_CAPACITY", self.rpc_timeout,
            ),
            self.registry,
        )
        if actual != expected:
            raise ValueError("Input upload identity mismatch")
        return actual

    def prepare_hub(
        self,
        run,
        *,
        hub,
        dataset=None,
        sample_ids=None,
        offset=None,
        limit=_DEFAULT_HUB_LIMIT,
        **options,
    ):
        """Fetch immutable rows before the same prepare/submit boundary."""
        run, inline_dataset, inline_sample_ids = _inline_dataset(run, self.registry)
        has_inline_dataset = inline_dataset is not None
        if has_inline_dataset:
            if (
                any(value is not None for value in (dataset, sample_ids, offset))
                or limit is not _DEFAULT_HUB_LIMIT
            ):
                raise ValueError(
                    "Inline dataset cannot be combined with legacy Hub selection arguments"
                )
            dataset, sample_ids = inline_dataset, inline_sample_ids
            limit = None
        elif dataset is None:
            raise ValueError("run.dataset is required for Hub preparation")
        elif limit is _DEFAULT_HUB_LIMIT:
            # Preserve the former Python API default for callers that still
            # provide dataset separately. Inline dataset selection owns the
            # new full-revision behavior.
            limit = _HUB_PAGE_SIZE
        release = hub.dataset_release(dataset)
        component = release["manifest"]["dataset_package"]
        run = _bind_dataset_package(run, component)
        self._dataset_releases = validate_dataset_releases([*self._dataset_releases.values(), release])
        from uenv.sdk.component_registry import Publications, run_catalog
        from uenv.sdk.package_release import merge_catalogs
        metadata = ({"datasets": [release], "schemas": []} if self._provided_index
                    else run_catalog(Publications(hub), run, [dataset], {}))
        self.index = merge_catalogs(self.index or {}, metadata)
        for extension in metadata["schemas"]:
            self.registry.register(extension)
        run = self._prepare_run(run)
        manifest, component = hub.package(component)
        if "environment" not in manifest["entrypoints"]:
            raise ValueError("Selected package does not provide an Environment")
        if run["scoring"]["enabled"] and "scorer" not in manifest["entrypoints"]:
            raise ValueError("Selected dataset package does not provide a Scorer")
        hub.register_package_schemas(manifest, component, self.registry)
        from uenv.sdk.schema_registry import canonical_bytes

        self._dataset_contracts[canonical_bytes(run["dataset_package"])] = {
            "task_schemas": [manifest["task_schema"]],
            "private_schemas": [manifest["private_schema"]]
            if "private_schema" in manifest
            else [],
        }
        if sample_ids is not None:
            if offset is not None:
                raise ValueError("sample_ids cannot be combined with offset")
            selected = (
                sample_ids
                if has_inline_dataset
                else _validated_sample_ids(dataset, sample_ids, self.registry)
            )
            samples = []
            if not has_inline_dataset:
                # Compatibility path for the former HubSampleQuery file.
                samples.extend(
                    hub.samples(
                        dataset,
                        sample_ids=selected,
                        limit=limit,
                        registry=self.registry,
                    )
                )
            else:
                position = 0
                while position < len(selected):
                    size = min(_HUB_PAGE_SIZE, len(selected) - position)
                    chunk = selected[position : position + size]
                    page = hub.samples(
                        dataset,
                        sample_ids=chunk,
                        limit=size,
                        registry=self.registry,
                    )
                    samples.extend(page)
                    position += size
        elif not has_inline_dataset:
            samples = hub.samples(
                dataset,
                offset=offset,
                limit=limit,
                registry=self.registry,
            )
        else:
            samples, position = [], 0
            while True:
                page = hub.samples(
                    dataset,
                    offset=position,
                    limit=_HUB_PAGE_SIZE,
                    registry=self.registry,
                )
                samples.extend(page)
                if len(page) < _HUB_PAGE_SIZE:
                    break
                position += len(page)
        prepared = self.prepare(run, samples, **options)
        # Collection mode already removed private_data, so it never downloads
        # hidden tests. No Hub credential crosses the submission boundary.
        from uenv.sdk.data_preparation import artifact_references

        references = {}
        for episode in prepared["episodes"]:
            for root in (episode["task"]["input"], episode.get("private_data")):
                for reference in artifact_references(root):
                    references[tuple(sorted(reference.items()))] = reference
        def upload(reference):
            hub._data_file_query(release["manifest"], reference)
            if self._input_file_present(reference):
                return
            with hub.cached_data_file(release["manifest"], reference) as path:
                self.upload_file(path, reference=reference)
        # Bound submitted work as well as threads. All dataset attachments use
        # this same stage; failures are observed before preparation can return.
        with ThreadPoolExecutor(max_workers=4) as pool:
            pending = []
            for reference in references.values():
                pending.append(pool.submit(upload, reference))
                if len(pending) == 4:
                    for future in pending:
                        future.result()
                    pending.clear()
            for future in pending:
                future.result()
        return prepared

    def prepare_raw(
        self, run, rows, *, package_directory, dataset=None, **options
    ):
        """Normalize with the dataset package, then use the ordinary batch path."""
        run, inline_dataset, sample_ids = _inline_dataset(run, self.registry)
        if inline_dataset is not None:
            if dataset is not None:
                raise ValueError(
                    "Inline dataset cannot be combined with the legacy dataset argument"
                )
            if sample_ids is not None:
                raise ValueError(
                    "dataset.sample_ids is not valid for raw rows; select rows in the input"
                )
            dataset = inline_dataset
        elif dataset is None:
            raise ValueError("run.dataset is required for raw preparation")
        package = load_package(Path(package_directory).resolve())
        declaration = package["declaration"]
        run = _bind_dataset_package(
            run, {key: declaration[key] for key in ("id", "version")}
        )
        if self.hub is not None:
            self._load_metadata(run, [dataset])
        # Adapter 与后续提交使用同一份已展开配置，不能各自解释 run.yaml。
        run = self._prepare_run(run)
        if isinstance(rows, (str, Path)):
            rows = package["adapter"].read_rows(rows)
        samples = normalize_rows(
            package,
            dataset,
            rows,
            registry=self.registry,
            upload_file=self.upload_file,
            run_spec=run,
        )
        return self.prepare(run, samples, **options)

    def _prepare_run(self, run):
        """Resolve public settings once; validate already expanded RunSpec values."""
        return prepare_run(run, self.index, self.registry)

    def _load_metadata(self, run, datasets):
        from uenv.sdk.component_registry import Publications, run_catalog
        # run_catalog already merges and validates all fragments. Include the
        # current catalog there instead of copying/validating the release twice.
        metadata = run_catalog(Publications(self.hub), run, datasets, self.index or {})
        self.index = metadata
        self._dataset_releases = validate_dataset_releases([*self._dataset_releases.values(), *metadata["datasets"]])
        for extension in metadata["schemas"]:
            self.registry.register(extension)

    def prepare(self, run, samples=(), *, seed=0, batch_id=None):
        """samples are standardized {task, private_data?} records from prepare.

        DatasetAdapter normalizes raw samples before this boundary. No adapter,
        dataset name, or purpose can select a different submission transport.
        """
        from uenv.sdk.schema_registry import canonical_bytes
        if self.hub is not None:
            samples = list(samples)
            datasets = {canonical_bytes(row["task"]["dataset"]): row["task"]["dataset"] for row in samples}
            self._load_metadata(run, list(datasets.values()))
        run = self._prepare_run(run)
        batch_id = batch_id or str(uuid4())
        if run.get("execution_kind", "agent_episode") == "instance_interaction":
            samples = list(samples)
            if samples:
                raise ValueError("instance_interaction does not accept dataset samples")
            episode = {
                "request_id": str(uuid4()),
                "episode_id": str(uuid4()),
                "batch_id": batch_id,
                "sample_index": 0,
                "seed": seed,
            }
            request = {"run_spec": run, "batch_id": batch_id, "episodes": [episode]}
            self.registry.validate("BatchRequest", request)
            return request
        from uenv.sdk.schema_registry import canonical_bytes

        metadata = self._dataset_contracts.get(canonical_bytes(run["dataset_package"]))
        if self.index and self.index.get("components"):
            reference = run["dataset_package"]
            matches = [
                entry
                for entry in self.index["components"]
                if "environment" in entry["roles"]
                and all(
                    reference.get(k) == entry["component"][k] for k in ("id", "version")
                )
                and (
                    "digest" not in reference
                    or reference["digest"] == entry["component"]["digest"]
                )
            ]
            if len(matches) != 1:
                raise ValueError("Expected one installed environment component")
            metadata = matches[0]
        if (
            metadata is not None
            and not {"task_schemas", "private_schemas"} <= metadata.keys()
        ):
            raise ValueError(
                "Dataset catalog must declare task_schemas and private_schemas"
            )
        episodes = []
        for index, sample in enumerate(samples):
            sample = deepcopy(sample)
            if not run["scoring"]["enabled"] and isinstance(sample, dict):
                sample.pop("private_data", None)
            sample = validate_sample(sample, self.registry)
            if metadata is not None:
                validate_package_sample(
                    sample,
                    task_schemas=metadata["task_schemas"],
                    private_schemas=metadata["private_schemas"],
                )
            resolved_dataset = validate_bound_sample(sample, run["dataset_package"], self._dataset_releases, run.get("runtime"), scoring=run["scoring"]["enabled"])
            episode = dict(
                sample,
                resolved_dataset=resolved_dataset,
                request_id=str(uuid4()),
                episode_id=str(uuid4()),
                batch_id=batch_id,
                sample_index=index,
                seed=seed,
            )
            from uenv.sdk.runtime_resources import preparation_hint

            key = preparation_hint(run, sample["task"], self.index)
            if key is not None:
                episode["preparation_key"] = key
            episodes.append(episode)
        request = {"run_spec": run, "batch_id": batch_id, "episodes": episodes}
        self.registry.validate("BatchRequest", request)
        return request

    def submit(self, run, samples=(), **options):
        return self.submit_prepared(self.prepare(run, samples, **options))

    def evaluate_prepared(self, prepared, **options):
        """Evaluate/export through the same submission and result methods."""
        from .evaluation import evaluate_prepared

        return evaluate_prepared(self, prepared, **options)

    def submit_prepared(self, prepared, *, timeout=None):
        """Submit using the existing capacity retry within an optional shorter RPC budget."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode(deepcopy(prepared), pb.BatchRequest, self.registry)
        receipt = _retry_capacity(
            lambda remaining: self.stub.SubmitBatch(request, timeout=remaining),
            "SUBMISSION_CAPACITY", _remaining_rpc_timeout(budget, deadline),
        )
        return decode(receipt, self.registry)

    def results(self, run_id, *, after_sequence=0, episode_id=None, limit=100, timeout=None):
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        query = {"run_id": run_id, "after_sequence": after_sequence, "limit": limit}
        if episode_id is not None:
            query["episode_id"] = episode_id
        request = encode(query, pb.CursorRequest, self.registry)
        response = self.stub.ReadResults(request, timeout=_remaining_rpc_timeout(budget, deadline))
        return [decode(event, self.registry) for event in response]

    def read_result_file(self, result, reference):
        """Read output/evidence/trajectory files in this stored result; URI is not authority."""
        import hashlib

        query = {
            "episode_id": result["episode_id"],
            "attempt_id": result["attempt_id"],
            "artifact_ref": reference,
        }
        request = encode(query, services_pb2.ResultFileRequest, self.registry)
        data = bytearray()
        def read(remaining):
            stream = self.stub.ReadResultFile(request, timeout=remaining)
            try:
                for chunk in stream:
                    if (not chunk.HasField("data")
                            or len(data) + len(chunk.data) > reference["size_bytes"]):
                        raise ValueError("Invalid result file stream")
                    data.extend(chunk.data)
            finally:
                stream.cancel()

        _retry_capacity(read, "RESULT_DOWNLOAD_CAPACITY", self.rpc_timeout,
                        may_retry=lambda: not data)
        if (
            len(data) != reference["size_bytes"]
            or "sha256:" + hashlib.sha256(data).hexdigest() != reference["digest"]
        ):
            raise ValueError("Trajectory artifact integrity mismatch")
        return bytes(data)

    def load_trajectory(self, result):
        """Return the existing manifest and verified events, including partial traces."""
        from uenv.sdk.trajectory import load_trajectory
        from uenv.sdk.schema_registry import canonical_bytes

        # Saved results can be read by a fresh client that never prepared a run.
        # Resolve only the immutable dataset contract, without executing its code.
        self.registry.validate("EpisodeResult", result)
        if self.hub is not None:
            key = canonical_bytes(result["dataset"])
            if key not in self._trajectory_schema_datasets:
                data = self.hub.data(result["dataset"])
                manifest, component = self.hub.package(data["dataset_package"])
                self.hub.register_package_schemas(manifest, component, self.registry)
                self._trajectory_schema_datasets.add(key)

        return load_trajectory(
            result["trajectory_ref"],
            lambda reference: self.read_result_file(result, reference),
            self.registry,
            identity=result,
        )

    def list_runs(self, *, limit=50, offset=0):
        """List runs using the persisted RunStatus."""
        return decode(
            self.stub.ListRuns(
                encode(
                    {"limit": limit, "offset": offset},
                    services_pb2.RunListRequest,
                    self.registry,
                ),
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def run_spec(self, run_id):
        """Read Server's immutable configuration, also for runs from other clients."""
        message = self.stub.GetRunSpec(
            encode({"run_id": run_id}, services_pb2.RunQuery, self.registry),
            timeout=self.rpc_timeout,
        )
        if self.hub is not None:
            # Resolve only schema-bearing identities before decoding TypedConfig.
            # No task data is fetched and no configuration is re-expanded.
            selection = {
                "dataset_package": decode(message.dataset_package, self.registry),
                "agent": {"implementation": decode(message.agent.implementation, self.registry)},
                "tools": [{"implementation": decode(tool.implementation, self.registry)} for tool in message.tools],
            }
            self._load_metadata(selection, [])
        value = decode(message, self.registry)
        if value["run_id"] != run_id:
            raise ValueError("Run configuration identity mismatch")
        return value

    def run_status(self, run_id):
        """Return authoritative state counts without downloading trajectories."""
        return decode(
            self.stub.GetRunStatus(
                encode({"run_id": run_id}, services_pb2.RunQuery, self.registry),
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def cancel_run(self, run_id, *, timeout=None):
        """Record cancellation for the run; active attempts clean up normally."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode({"run_id": run_id}, services_pb2.RunQuery, self.registry)
        return decode(
            self.stub.CancelRun(request, timeout=_remaining_rpc_timeout(budget, deadline)),
            self.registry,
        )

    def cancel(self, episode_id, reason="Cancelled by caller"):
        request = {
            "request_id": str(uuid4()),
            "episode_id": episode_id,
            "reason": reason,
        }
        return decode(
            self.stub.CancelEpisode(
                encode(request, pb.CancelRequest, self.registry),
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def pause(self, episode_id, reason="Paused by caller"):
        """Ask the Worker to stop at the next safe boundary and commit a
        checkpoint. The episode parks in `paused` (not terminal) once the
        Worker reports the committed checkpoint."""
        request = {
            "request_id": str(uuid4()),
            "episode_id": episode_id,
            "reason": reason,
        }
        return decode(
            self.stub.PauseEpisode(
                encode(request, pb.CancelRequest, self.registry),
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def resume(self, episode_id, reason="Resumed by caller"):
        """Requeue a paused episode; the next attempt resumes from the
        committed checkpoint instead of starting over."""
        request = {
            "request_id": str(uuid4()),
            "episode_id": episode_id,
            "reason": reason,
        }
        return decode(
            self.stub.ResumeEpisode(
                encode(request, pb.CancelRequest, self.registry),
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def instance_state(self, episode_id, *, timeout=None):
        """Read the Worker-owned instance state through the authenticated Server."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode({"episode_id": episode_id}, pb.InstanceQuery, self.registry)
        return decode(
            self.stub.GetInstanceState(
                request, timeout=_remaining_rpc_timeout(budget, deadline)
            ),
            self.registry,
        )

    def instance_operation(self, episode_id, operation_id, *, timeout=None):
        """Read a durable instance operation result for replay or diagnosis."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode(
            {"episode_id": episode_id, "operation_id": operation_id},
            pb.InstanceOperationQuery,
            self.registry,
        )
        return decode(
            self.stub.GetInstanceOperation(
                request, timeout=_remaining_rpc_timeout(budget, deadline)
            ),
            self.registry,
        )

    def instance_interaction(self, episode_id, operation_id, kind, payload, *, timeout=None):
        """Execute one authenticated instance operation via the Server router."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode(
            {
                "episode_id": episode_id,
                "operation_id": operation_id,
                "kind": kind,
                "payload": payload,
            },
            pb.InstanceInteractionQuery,
            self.registry,
        )
        return decode(
            self.stub.InstanceInteraction(
                request, timeout=_remaining_rpc_timeout(budget, deadline)
            ),
            self.registry,
        )

    def close_instance(self, episode_id, *, timeout=None):
        """Request normal session close; cleanup remains Worker-owned and asynchronous."""
        budget = _rpc_timeout(self.rpc_timeout, timeout)
        deadline = None if timeout is None else time.monotonic() + budget
        request = encode({"episode_id": episode_id}, pb.InstanceCloseQuery, self.registry)
        return decode(
            self.stub.CloseInstance(
                request, timeout=_remaining_rpc_timeout(budget, deadline)
            ),
            self.registry,
        )

    def iter_results(self, prepared, *, timeout=600, poll_interval=0.2, stop_event=None):
        """Yield terminal results; timeout=None waits until completion or interruption.

        Closing this iterator does not cancel execution. Individual RPCs remain bounded.
        """
        from .result_reader import ResultReader

        reader = ResultReader(self, prepared, timeout=timeout,
                              poll_interval=poll_interval, stop_event=stop_event)
        reader.activate(reader.pending)
        yield from reader

    def wait(self, prepared, *, timeout=600, poll_interval=0.2, stop_event=None):
        """Use the same result reader, returning the complete batch in input order."""
        results = {
            result["episode_id"]: result
            for result in self.iter_results(
                prepared, timeout=timeout, poll_interval=poll_interval, stop_event=stop_event
            )
        }
        return [results[e["episode_id"]] for e in prepared["episodes"]]

    def training_results(
        self,
        prepared,
        *,
        tokenizer,
        timeout=600,
        poll_interval=0.2,
        stop_event=None,
    ):
        """Yield (EpisodeResult, list[GenerationEvent]) without a new wire protocol.

        Results stream as they complete. The Trainer owns batch assembly,
        sample consumption and parameter updates.
        """
        from .training import TrainingSampleBuilder

        run_spec = prepared["run_spec"]
        if run_spec["purpose"] != "training":
            raise ValueError("Training RunSpec required")
        builder = TrainingSampleBuilder(self.registry)
        options = {"stop_event": stop_event} if stop_event is not None else {}
        for result in self.iter_results(prepared, timeout=timeout, poll_interval=poll_interval, **options):
            manifest, events = self.load_trajectory(result)
            generations = builder.build(
                run_spec,
                result,
                manifest,
                events,
                tokenizer=tokenizer,
            )
            yield result, generations

    def close(self):
        if self._owns_channel:
            self.channel.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
