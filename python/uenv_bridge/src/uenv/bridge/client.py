"""One preparation/submission path for YAML and Python callers."""

from copy import deepcopy
import time
from urllib.parse import urlparse
from uuid import uuid4

import grpc
from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import expand_run, load_package
from uenv.sdk.data_preparation import (
    normalize_rows,
    validate_sample,
    validate_package_sample,
)
from pathlib import Path
from uenv.v1 import execution_pb2 as pb, common_pb2, services_pb2, services_pb2_grpc
from .wire import encode, decode


class UEnvClient:
    def __init__(
        self,
        endpoint=None,
        *,
        token=None,
        registry=None,
        index=None,
        channel=None,
        rpc_timeout=30,
    ):
        self.registry = registry or SchemaRegistry.bundled()
        self.index = deepcopy(index)
        self._dataset_contracts = {}
        for schema in (index or {}).get("schemas", []):
            self.registry.register(schema)
        if rpc_timeout <= 0:
            raise ValueError("rpc_timeout must be positive")
        self.rpc_timeout = rpc_timeout
        self.metadata = (("authorization", "Bearer " + token),) if token else ()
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
            if parsed.scheme == "http" and parsed.hostname not in {
                "127.0.0.1",
                "localhost",
                "::1",
            }:
                raise ValueError("Remote connections require HTTPS")
            channel = (
                grpc.secure_channel(parsed.netloc, grpc.ssl_channel_credentials())
                if parsed.scheme == "https"
                else grpc.insecure_channel(parsed.netloc)
            )
        self.channel = channel
        self.stub = services_pb2_grpc.EpisodeServiceStub(channel)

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

        def chunks():
            yield services_pb2.InputFileChunk(
                artifact_ref=encode(expected, common_pb2.ArtifactRef, self.registry)
            )
            with path.open("rb") as source:
                while chunk := source.read(256 * 1024):
                    yield services_pb2.InputFileChunk(data=chunk)

        actual = decode(
            self.stub.UploadInputFile(
                chunks(), metadata=self.metadata, timeout=self.rpc_timeout
            ),
            self.registry,
        )
        if actual != expected:
            raise ValueError("Input upload identity mismatch")
        return actual

    def prepare_hub(
        self, run, *, hub, dataset, sample_ids=None, offset=None, limit=1000, **options
    ):
        """Fetch authorized immutable rows before the same prepare/submit boundary."""
        run = self._prepare_run(run)
        manifest, component = hub.package(run["dataset_package"])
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
        samples = hub.samples(
            dataset,
            sample_ids=sample_ids,
            offset=offset,
            limit=limit,
            registry=self.registry,
        )
        prepared = self.prepare(run, samples, **options)
        # Collection mode already removed private_data, so it never downloads
        # hidden tests. No Hub credential crosses the submission boundary.
        import tempfile
        from uenv.sdk.data_preparation import artifact_references

        references = {}
        for episode in prepared["episodes"]:
            for root in (episode["task"]["input"], episode.get("private_data")):
                for reference in artifact_references(root):
                    references[tuple(sorted(reference.items()))] = reference
        with tempfile.TemporaryDirectory(prefix="uenv-input-files-") as temp:
            for index, reference in enumerate(references.values()):
                path = Path(temp) / str(index)
                hub.download_data_file(dataset, reference, path)
                self.upload_file(path, reference=reference)
        return prepared

    def prepare_raw(self, run, rows, *, package_directory, dataset, **options):
        """Normalize with the dataset package, then use the ordinary batch path."""
        package = load_package(Path(package_directory).resolve())
        selected = run.get("dataset_package", {})
        declaration = package["declaration"]
        if any(selected.get(key) != declaration[key] for key in ("id", "version")):
            raise ValueError("Raw adapter package must match RunSpec.dataset_package")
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
        run = deepcopy(run)
        run.setdefault("run_id", str(uuid4()))
        if "schema_version" in run:
            run = self.registry.apply_defaults("RunSpec", run)
            self.registry.validate("RunSpec", run)
        else:
            if self.index is None:
                raise ValueError(
                    "Public run configuration requires an installed package index"
                )
            run = expand_run(run, self.index, self.registry)
        return run

    def prepare(self, run, samples, *, seed=0, batch_id=None):
        """samples are standardized {task, private_data?} records from prepare.

        DatasetAdapter normalizes raw samples before this boundary. No adapter,
        dataset name, or purpose can select a different submission transport.
        """
        run = self._prepare_run(run)
        batch_id = batch_id or str(uuid4())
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
            episode = dict(
                sample,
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

    def submit(self, run, samples, **options):
        return self.submit_prepared(self.prepare(run, samples, **options))

    def evaluate_prepared(self, prepared, **options):
        """Evaluate/export through the same submission and result methods."""
        from .evaluation import evaluate_prepared

        return evaluate_prepared(self, prepared, **options)

    def submit_prepared(self, prepared):
        request = encode(deepcopy(prepared), pb.BatchRequest, self.registry)
        return decode(
            self.stub.SubmitBatch(
                request, metadata=self.metadata, timeout=self.rpc_timeout
            ),
            self.registry,
        )

    def results(self, run_id, *, after_sequence=0, episode_id=None, limit=100):
        query = {"run_id": run_id, "after_sequence": after_sequence, "limit": limit}
        if episode_id is not None:
            query["episode_id"] = episode_id
        response = self.stub.ReadResults(
            encode(query, pb.CursorRequest, self.registry),
            metadata=self.metadata,
            timeout=self.rpc_timeout,
        )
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
        for chunk in self.stub.ReadResultFile(
            request, metadata=self.metadata, timeout=self.rpc_timeout
        ):
            if (
                not chunk.HasField("data")
                or len(data) + len(chunk.data) > reference["size_bytes"]
            ):
                raise ValueError("Invalid result file stream")
            data.extend(chunk.data)
        if (
            len(data) != reference["size_bytes"]
            or "sha256:" + hashlib.sha256(data).hexdigest() != reference["digest"]
        ):
            raise ValueError("Trajectory artifact integrity mismatch")
        return bytes(data)

    def load_trajectory(self, result):
        """Return the existing manifest and verified events, including partial traces."""
        from uenv.sdk.trajectory import load_trajectory

        return load_trajectory(
            result["trajectory_ref"],
            lambda reference: self.read_result_file(result, reference),
            self.registry,
            identity=result,
        )

    def list_runs(self, *, limit=50, offset=0):
        """List this caller's runs using the same authoritative RunStatus."""
        return decode(
            self.stub.ListRuns(
                encode(
                    {"limit": limit, "offset": offset},
                    services_pb2.RunListRequest,
                    self.registry,
                ),
                metadata=self.metadata,
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def run_status(self, run_id):
        """Return authoritative state counts without downloading trajectories."""
        return decode(
            self.stub.GetRunStatus(
                encode({"run_id": run_id}, services_pb2.RunQuery, self.registry),
                metadata=self.metadata,
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def cancel_run(self, run_id):
        """Record cancellation for the run; active attempts clean up normally."""
        return decode(
            self.stub.CancelRun(
                encode({"run_id": run_id}, services_pb2.RunQuery, self.registry),
                metadata=self.metadata,
                timeout=self.rpc_timeout,
            ),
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
                metadata=self.metadata,
                timeout=self.rpc_timeout,
            ),
            self.registry,
        )

    def iter_results(self, prepared, *, timeout=600, poll_interval=0.2):
        """Yield durable terminal results as ready; closing this iterator does not cancel."""
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("wait limits must be positive")
        request = deepcopy(prepared)
        self.registry.validate("BatchRequest", request)
        pending = {e["episode_id"]: e for e in request["episodes"]}
        deadline = time.monotonic() + timeout
        cursor = 0
        while pending:
            if time.monotonic() >= deadline:
                raise TimeoutError("Result wait timed out; execution was not cancelled")
            for event in self.results(
                request["run_spec"]["run_id"], after_sequence=cursor
            ):
                cursor = event["sequence"]
                result = event["result"]
                episode = pending.get(result["episode_id"])
                if episode is not None:
                    if (
                        result["run_id"] != request["run_spec"]["run_id"]
                        or result["task_id"] != episode["task"]["task_id"]
                    ):
                        raise ValueError(
                            "Result identity does not match submitted episode"
                        )
                    del pending[result["episode_id"]]
                    yield result
            if pending:
                time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))

    def wait(self, prepared, *, timeout=600, poll_interval=0.2):
        """Use the same result reader, returning the complete batch in input order."""
        results = {
            result["episode_id"]: result
            for result in self.iter_results(
                prepared, timeout=timeout, poll_interval=poll_interval
            )
        }
        return [results[e["episode_id"]] for e in prepared["episodes"]]

    def training_results(
        self,
        prepared,
        *,
        current_parameter_version,
        tokenizer,
        timeout=600,
        poll_interval=0.2,
    ):
        """Yield (EpisodeResult, list[GenerationEvent]) without a new wire protocol.

        current_parameter_version is a Trainer callback evaluated for each result.
        sync waits for the batch; other modes consume ready episodes. The Trainer
        controls when it submits the next batch and updates its model parameters.
        """
        from .training import TrainingSampleBuilder

        run_spec = prepared["run_spec"]
        if run_spec["purpose"] != "training" or not callable(current_parameter_version):
            raise ValueError("Training RunSpec and Trainer version callback required")
        source = (
            self.wait
            if run_spec["training"]["parallel_mode"] == "sync"
            else self.iter_results
        )
        builder = TrainingSampleBuilder(self.registry)
        for result in source(prepared, timeout=timeout, poll_interval=poll_interval):
            manifest, events = self.load_trajectory(result)
            generations = builder.build(
                run_spec,
                result,
                manifest,
                events,
                current_parameter_version=current_parameter_version(),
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
