"""Manage native framework jobs through the shared Ray lifecycle.

Management actions run in the prepared control environment; the driver runs in
the selected framework environment. Ray owns execution, each framework owns native outputs, and the
UEnv callback registers sampling Runs. Shared files must be accessible at
identical paths to this process and every training node.
"""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import tempfile

import yaml

from .training_data import prepare_training
from .result_export import training_run_ids


_TERMINAL = {"SUCCEEDED", "FAILED", "STOPPED"}
_MODES = {"sync", "async"}


def _write(path, value, *, as_yaml=False):
    """Atomic private metadata; a complete file is the only preparation marker."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    data = yaml.safe_dump(value, allow_unicode=True, sort_keys=False) if as_yaml else json.dumps(value, ensure_ascii=False, allow_nan=False)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _read(path, maximum=1024 * 1024):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        raise ValueError("INVALID_TRAINING_FILE")
    return json.loads(path.read_text(encoding="utf-8"))


def _root(settings, identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", identifier):
        raise ValueError("INVALID_TRAINING_ID")
    parent = Path(settings["shared_directory"]).expanduser().absolute()
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or parent.resolve() != parent or parent.stat().st_mode & 0o077:
        raise ValueError("TRAINING_DIRECTORY_MUST_BE_PRIVATE")
    root = parent / identifier
    root.mkdir(exist_ok=True, mode=0o700)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError("TRAINING_DIRECTORY_MUST_BE_PRIVATE")
    return root


@contextmanager
def _job_lock(root):
    fd = os.open(root / ".control.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


from .integrations import get_framework
from .training_configuration import launch_request, _validation_run, _sample_identities


def template(settings, mode, framework="verl"):
    return get_framework(framework).template(settings, mode)


def validate_config(settings, body):
    return get_framework(body.get("framework", "verl")).validate_config(settings, {k:v for k,v in body.items() if k != "framework"})


def _client(settings):
    from ray.job_submission import JobSubmissionClient
    return JobSubmissionClient(settings["ray_endpoint"], create_cluster_if_needed=False)

def _info(client, identifier, fingerprint):
    info = client.get_job_info(identifier)
    if info.submission_id != identifier or (info.metadata or {}).get("uenv_fingerprint") != fingerprint:
        raise ValueError("TRAINING_JOB_IDENTITY_MISMATCH")
    state = str(info.status)
    # JobStatus subclasses str, although alternate versions may stringify as an enum.
    state = getattr(info.status, "value", state)
    if state not in {"PENDING", "RUNNING", *_TERMINAL}:
        raise ValueError("INVALID_RAY_JOB_STATUS")
    return {"submission_id": identifier, "state": state,
            "start_time_ms": info.start_time, "end_time_ms": info.end_time}

def create(settings, identifier, fingerprint, body, *, client_factory=_client, prepare=prepare_training):
    body = {**body, **launch_request(body["run"], body["trainer"], mode=body["mode"],
                                    validation_run=body.get("validation_run"))}
    cfg = validate_config(settings, body)
    framework = body.get("framework", "verl")
    adapter = get_framework(framework)
    root = _root(settings, identifier)
    with _job_lock(root):
        client = client_factory(settings)
        marker = root / "submission-intent.json"
        if marker.exists():
            if _read(marker) != {"fingerprint": fingerprint}:
                raise ValueError("TRAINING_REQUEST_CONFLICT")
            # Even a missing Ray record is ambiguous after a cluster restart. Never
            # resubmit an old intent; the caller must reconcile it, not create GPU work.
            return _info(client, identifier, fingerprint)
        prepared = root / "input"
        if not prepared.exists():
            with tempfile.TemporaryDirectory(prefix="prepare-", dir=root) as stage:
                stage = Path(stage)
                _write(stage / "run.yaml", body["run"], as_yaml=True)
                _write(stage / "client.yaml", {"server": settings["server"], "hub": settings["hub"]}, as_yaml=True)
                prepare(stage / "run.yaml", stage / "input", config=stage / "client.yaml")
                (stage / "input").rename(prepared)
        validation = root / "validation"
        if not validation.exists():
            validation_run = _validation_run(body)
            with tempfile.TemporaryDirectory(prefix="validation-", dir=root) as stage:
                stage = Path(stage)
                if validation_run is None:
                    source = adapter._validation_input(settings, cfg, body["run"])
                    staged = stage / "input"
                    staged.mkdir(mode=0o700)
                    shutil.copyfile(source, staged / "samples.jsonl")
                    shutil.copyfile(source.parent / "train.yaml", staged / "train.yaml")
                    provenance = {"source": str(source)}
                else:
                    _write(stage / "run.yaml", validation_run, as_yaml=True)
                    _write(stage / "client.yaml", {"server": settings["server"], "hub": settings["hub"]}, as_yaml=True)
                    staged = stage / "input"
                    prepare(stage / "run.yaml", staged, config=stage / "client.yaml")
                    provenance = {"dataset": validation_run["dataset"]}
                for path in staged.iterdir():
                    if path.is_file():
                        path.chmod(0o600)
                train_ids = _sample_identities(prepared / "samples.jsonl")
                val_ids = _sample_identities(staged / "samples.jsonl")
                if train_ids & val_ids:
                    raise ValueError("TRAIN_VALIDATION_OVERLAP")
                _write(staged / "partition-audit.json", {"training_samples": len(train_ids),
                    "validation_samples": len(val_ids), "overlap": 0, **provenance})
                staged.rename(validation)
        _write(root / "client.yaml", {"server": settings["server"], "hub": settings["hub"]}, as_yaml=True)
        adapter.configure_recipe(cfg,root,prepared,validation,root / 'client.yaml',identifier)
        # The driver handles the same stdout/stderr stream as the Ray job and keeps
        # a bounded-reader-friendly shared log. No arbitrary shell is accepted.
        command = shlex.join([settings["python"], "-m", "uenv.bridge.training_jobs",
                              "driver", "--directory", str(root), "--mode", body["mode"], "--framework", framework])
        _write(root / "execution-binding.json", {"framework": framework, "environment": settings})
        _write(marker, {"fingerprint": fingerprint})
        client.submit_job(submission_id=identifier, entrypoint=command,
                          metadata={"uenv_fingerprint": fingerprint},
                          runtime_env={"py_executable": shlex.quote(settings["python"]),
                                       "env_vars": {**adapter.environment(root),
                                           # The selected interpreter owns its packages. A Ray
                                           # node's inherited path can shadow them with old SDKs.
                                           "PYTHONPATH": "",
                                           **{key: os.environ[key] for key in
                                              ("UENV_SERVICE_AUTH_FILE", "UENV_CA_CERT", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
                                              if key in os.environ}}})
        return _info(client, identifier, fingerprint)

def run_indices(root, *, offset=0, limit=100):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("INVALID_TRAINING_CURSOR")
    from itertools import islice
    # The CLI export and the browser share the AgentLoop index validation.
    values = list(islice(training_run_ids(Path(root) / "runs"), offset, offset + limit + 1))
    return {"run_ids": values[:limit], **({"next_offset": offset + limit} if len(values) > limit else {})}

def status(settings, identifier, fingerprint, *, client_factory=_client):
    root = _root(settings, identifier)
    binding = root / "execution-binding.json"
    if binding.exists():
        settings = _read(binding)["environment"]
    ray_client = client_factory(settings)
    info = _info(ray_client, identifier, fingerprint)
    framework = _read(binding)["framework"] if binding.exists() else "verl"
    adapter = get_framework(framework)
    if hasattr(adapter, "cleanup_command"):
        info["resources_released"] = info["state"] == "SUCCEEDED" or (root / "stop-settled.json").exists()
    stop = root / "stop-request.json"
    info["stop_requested"] = stop.exists()
    if stop.exists() and info["state"] not in _TERMINAL:
        # Retry a lost stop acknowledgement against this exact job, never launch.
        ray_client.stop_job(identifier)
    cancelled = root / "sampling-cancelled.json"
    info["sampling_cancelled"] = cancelled.exists()
    if stop.exists() and _read(stop).get("cancel_sampling") and not cancelled.exists() and info["state"] in _TERMINAL:
        # Read the indices after the trainer stops producing new batches. This
        # reconciliation is repeatable and cancellation itself is idempotent.
        from .client import UEnvClient
        with UEnvClient(settings["server"]) as client:
            offset = 0
            while True:
                page = client.management.catalog(training_id=identifier, offset=offset, limit=100)
                for item in page["items"]:
                    run_id = item["record"]["target"]["id"]
                    try:
                        client.management.stop("run", run_id)
                    except Exception as error:
                        import grpc
                        if not isinstance(error, grpc.RpcError) or error.code() != grpc.StatusCode.NOT_FOUND:
                            raise
                if "next_offset" not in page:
                    break
                offset = page["next_offset"]
        _write(root / "sampling-cancelled.json", {"complete": True})
        info["sampling_cancelled"] = True
    if stop.exists() and info["state"] in _TERMINAL:
        if hasattr(adapter, "cleanup_command"):
            cleanup_id = identifier + "-cleanup"
            marker = root / "cleanup-intent.json"
            if not marker.exists():
                command = adapter.cleanup_command(root)
                command[0] = settings["python"]
                _write(marker, {"fingerprint": fingerprint})
                ray_client.submit_job(submission_id=cleanup_id, entrypoint=shlex.join(command),
                    metadata={"uenv_fingerprint": fingerprint},
                    runtime_env={"py_executable": shlex.quote(settings["python"]), "env_vars": {
                        "PYTHONPATH": "", **{key: os.environ[key] for key in
                        ("UENV_SERVICE_AUTH_FILE", "UENV_CA_CERT", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE") if key in os.environ}}})
            cleanup = _info(ray_client, cleanup_id, fingerprint)
            info["resources_released"] = cleanup["state"] == "SUCCEEDED"
            if cleanup["state"] != "SUCCEEDED":
                if cleanup["state"] in _TERMINAL:
                    raise RuntimeError("TRAINING_RESOURCE_CLEANUP_FAILED")
                return info
        _write(root / "stop-settled.json", {"complete": True})
    return info

def stop(settings, identifier, fingerprint, *, cancel_sampling=False, client_factory=_client):
    root = _root(settings, identifier)
    binding = root / "execution-binding.json"
    if binding.exists():
        settings = _read(binding)["environment"]
    with _job_lock(root):
        client = client_factory(settings)
        info = _info(client, identifier, fingerprint)
        previous = _read(root / "stop-request.json") if (root / "stop-request.json").exists() else {}
        _write(root / "stop-request.json", {"cancel_sampling": bool(cancel_sampling or previous.get("cancel_sampling"))})
        (root / "stop-settled.json").unlink(missing_ok=True)
        return status(settings, identifier, fingerprint, client_factory=client_factory)

def read_output(root, name, *, offset=0, limit=100):
    """Read bounded bytes; an incomplete JSONL row is retried at its old cursor."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("INVALID_TRAINING_CURSOR")
    path = Path(root) / name
    if not path.exists():
        return {"records": [], "next_offset": 0, "reset": offset != 0, "has_more": False}
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("INVALID_TRAINING_OUTPUT")
    reset = offset > path.stat().st_size
    if reset:
        offset = 0
    records = []
    incomplete = False
    with path.open("rb") as stream:
        stream.seek(offset)
        used = 0
        while len(records) < limit and used < 1024 * 1024:
            begin = stream.tell()
            line = stream.readline(64 * 1024 + 1)
            if not line:
                break
            if len(line) > 64 * 1024:
                raise ValueError("TRAINING_OUTPUT_LINE_TOO_LARGE")
            if not line.endswith(b"\n"):
                incomplete = True
                stream.seek(begin)
                break
            if name == "metrics.jsonl":
                row = json.loads(line)
                if not isinstance(row, dict) or type(row.get("step")) is not int or not isinstance(row.get("data"), dict):
                    raise ValueError("INVALID_VERL_METRIC")
                records.append(row)
            else:
                records.append(line.decode("utf-8", errors="replace"))
            used += len(line)
        # A short page can hit the byte budget. An incomplete row must wait for
        # a later poll rather than causing a busy pagination loop.
        limited = len(records) >= limit or used >= 1024 * 1024
        return {"records": records, "next_offset": stream.tell(), "reset": reset, "incomplete": incomplete,
                "has_more": limited and stream.tell() < path.stat().st_size}

def configuration(root):
    """Read the saved launch recipe, never reconstruct history from today's defaults.

    This is the recipe passed to Hydra, not a claim to contain every composed
    third-party framework default.
    """
    root = Path(root)
    path = root / "train.yaml"
    if not path.exists():
        return {"execution_config": None}
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("INVALID_TRAINING_FILE")
    trainer = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(trainer, dict):
        raise ValueError("INVALID_TRAINING_CONFIG")
    return {"execution_config": {"source": "saved_launch_recipe", "trainer": trainer}}

def checkpoints(root, framework="verl"):
    return get_framework(framework).checkpoints(root)


def driver(directory, mode, framework="verl"):
    """Relay the fixed trainer process; Ray remains the process-tree owner."""
    import subprocess
    root = Path(directory).absolute()
    if mode not in _MODES or root.is_symlink():
        raise ValueError("INVALID_TRAINING_DRIVER")
    os.umask(0o077)
    adapter = get_framework(framework)
    environment = dict(os.environ, **adapter.environment(root))
    cfg = yaml.safe_load((root / "train.yaml").read_text())
    command = adapter.native_command(root, cfg, mode)
    with (root / "driver.log").open("xb") as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment)
        try:
            while chunk := process.stdout.read1(64 * 1024):
                log.write(chunk)
                log.flush()
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            return process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "status", "configuration", "stop", "metrics", "logs", "checkpoints", "runs", "driver"])
    parser.add_argument("--directory")
    parser.add_argument("--mode", choices=list(_MODES))
    parser.add_argument("--framework", choices=["verl", "slime"], default="verl")
    args = parser.parse_args(argv)
    if args.action == "driver":
        return driver(args.directory, args.mode, args.framework)
    try:
        body = json.load(sys.stdin)
        settings, identifier = body["settings"], body["id"]
        if args.action == "create":
            result = create(settings, identifier, body["fingerprint"], body["request"])
        elif args.action == "status":
            result = status(settings, identifier, body["fingerprint"])
        elif args.action == "configuration":
            result = configuration(_root(settings, identifier))
        elif args.action == "stop":
            result = stop(settings, identifier, body["fingerprint"], cancel_sampling=body.get("cancel_sampling", False))
        elif args.action == "checkpoints":
            result = checkpoints(_root(settings, identifier), body.get("request", {}).get("framework", "verl"))
        elif args.action == "runs":
            result = run_indices(_root(settings, identifier), offset=body.get("offset", 0), limit=body.get("limit", 100))
        else:
            name = "metrics.jsonl" if args.action == "metrics" else "driver.log"
            root = _root(settings, identifier)
            adapter = get_framework(body.get("request", {}).get("framework", "verl"))
            if args.action == "metrics" and hasattr(adapter, "refresh_metrics"):
                adapter.refresh_metrics(root)
            result = read_output(root, name, offset=body.get("offset", 0), limit=body.get("limit", 100))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as error:
        # Upstream exception strings can include URLs, credentials and node paths.
        code = str(error) if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", str(error)) else type(error).__name__
        print(json.dumps({"error": code}))
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
