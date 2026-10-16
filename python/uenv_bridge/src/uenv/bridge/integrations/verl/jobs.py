"""Manage the existing VeRL entrypoints through Ray Jobs, never a second trainer.

This module runs in the operator's already prepared training environment. Web
owns only the request identity; Ray owns execution, VeRL owns outputs and the
existing AgentLoop owns sampling Run indices. Shared files must be accessible at
identical paths to this process and every training node.
"""
import argparse
from contextlib import contextmanager
import fcntl
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import tempfile

import yaml

from ...training_data import prepare_training
from ...result_export import training_run_ids
from .sampling import validate_chat_template_kwargs
from .configuration import load_template, launch_request


_TERMINAL = {"SUCCEEDED", "FAILED", "STOPPED"}
_MODES = {"sync": "verl.trainer.main_ppo", "async": "verl.experimental.fully_async_policy.fully_async_main"}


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


def template(settings, mode):
    if mode not in _MODES:
        raise ValueError("INVALID_TRAINING_MODE")
    value = load_template(mode)
    if not isinstance(value, dict):
        raise ValueError("INVALID_TRAINING_TEMPLATE")
    return value


def _validation_input(settings, cfg, run):
    """Accept an operator-prepared held-out input, never arbitrary data paths."""
    if "shared_directory" not in settings:
        raise ValueError("HELD_OUT_VALIDATION_INPUT_REQUIRED")
    files = cfg["data"].get("val_files")
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], str):
        raise ValueError("HELD_OUT_VALIDATION_INPUT_REQUIRED")
    parent = Path(settings["shared_directory"]).absolute()
    sample = Path(files[0])
    if not sample.is_absolute() or sample.name != "samples.jsonl":
        raise ValueError("INVALID_VALIDATION_INPUT")
    try:
        sample.relative_to(parent)
    except ValueError:
        raise ValueError("INVALID_VALIDATION_INPUT") from None
    if sample.resolve() != sample or parent.resolve() != parent:
        raise ValueError("INVALID_VALIDATION_INPUT")
    for directory in (parent, *sample.parent.parents):
        if directory == parent or parent in directory.parents:
            info = directory.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("VALIDATION_INPUT_MUST_BE_PRIVATE")
    for path in (sample.parent, sample, sample.parent / "train.yaml"):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("VALIDATION_INPUT_MUST_BE_PRIVATE")
    if not sample.is_file():
        raise ValueError("INVALID_VALIDATION_INPUT")
    document = sample.parent / "train.yaml"
    if not document.is_file() or document.stat().st_size > 1024 * 1024:
        raise ValueError("INVALID_VALIDATION_INPUT")
    prepared_run = yaml.safe_load(document.read_text(encoding="utf-8"))
    if (not isinstance(prepared_run, dict) or prepared_run.get("purpose") != "training"
            or not isinstance(prepared_run.get("model"), dict)
            or prepared_run.get("model", {}).get("model_id") != run["model"]["model_id"]):
        raise ValueError("VALIDATION_RUN_MISMATCH")
    return sample


def _sample_identities(path):
    identities = set()
    with Path(path).open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            task = row.get("task") if isinstance(row, dict) else None
            if (not isinstance(task, dict) or not isinstance(task.get("dataset"), dict)
                    or not isinstance(task.get("sample_id"), str) or not task["sample_id"]):
                raise ValueError("INVALID_PREPARED_SAMPLE_IDENTITY")
            identity = (json.dumps(task["dataset"], sort_keys=True, allow_nan=False), task["sample_id"])
            if identity in identities:
                raise ValueError("DUPLICATE_PREPARED_SAMPLE")
            identities.add(identity)
    if not identities:
        raise ValueError("EMPTY_PREPARED_SAMPLES")
    return identities


def _validation_run(body):
    """A Hub partition with the same execution settings, not a browser file path."""
    value = body.get("validation_run")
    if value is None:
        return None
    run = body["run"]
    if not isinstance(value, dict) or not isinstance(value.get("dataset"), dict) or not value["dataset"]:
        raise ValueError("HELD_OUT_VALIDATION_INPUT_REQUIRED")
    if value.get("purpose") != "training":
        raise ValueError("VALIDATION_RUN_MISMATCH")
    ignored = {"dataset", "dataset_package"}
    if {k: v for k, v in run.items() if k not in ignored} != {k: v for k, v in value.items() if k not in ignored}:
        raise ValueError("VALIDATION_RUN_MISMATCH")
    if value["dataset"] == run.get("dataset"):
        raise ValueError("TRAIN_VALIDATION_OVERLAP")
    return value


def validate_config(settings, body):
    """Allow edits to existing recipe values, not arbitrary Hydra import hooks."""
    if not isinstance(body, dict) or not {"run", "trainer", "mode"} <= set(body) or set(body) - {"run", "trainer", "mode", "validation_run"}:
        raise ValueError("EXPECTED_RUN_TRAINER_MODE")
    mode, run, supplied = body["mode"], body["run"], body["trainer"]
    authored = launch_request(run, supplied, mode=mode, validation_run=body.get("validation_run"))
    supplied = authored["trainer"]
    body = {**body, **authored}
    expected = template(settings, mode)
    if not isinstance(run, dict) or run.get("purpose") != "training":
        raise ValueError("TRAINING_RUN_REQUIRED")

    def merge(base, change, path=""):
        if path == "/actor_rollout_ref/rollout/agent/agent_loop_config_path":
            # A submitted recipe can come from another Python installation.
            # This executable hook belongs to the operator's Bridge package;
            # never open or execute the submitted path.
            return deepcopy(base)
        if path == "/data/apply_chat_template_kwargs":
            return validate_chat_template_kwargs(change)
        if isinstance(base, dict):
            if not isinstance(change, dict) or set(change) - set(base):
                raise ValueError("UNKNOWN_TRAINING_SETTING")
            return {key: merge(value, change.get(key, value), path + "/" + key) for key, value in base.items()}
        if isinstance(change, str) and ("${" in change or "\x00" in change):
            raise ValueError("DYNAMIC_TRAINING_CONFIG_NOT_ALLOWED")
        if isinstance(change, (dict, list)) and not isinstance(base, type(change)):
            raise ValueError("INVALID_TRAINING_SETTING_TYPE")
        if isinstance(change, list):
            if any(isinstance(v, (dict, list)) or (isinstance(v, str) and "${" in v) for v in change):
                raise ValueError("DYNAMIC_TRAINING_CONFIG_NOT_ALLOWED")
        if type(base) is float:
            # JSON has one number type. Browser JSON.stringify writes 1.0 as 1,
            # while YAML recipe defaults retain float; preserve their semantics.
            if type(change) not in (int, float):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE")
            try:
                value = float(change)
            except (OverflowError, ValueError):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE") from None
            if not math.isfinite(value):
                raise ValueError("INVALID_TRAINING_SETTING_TYPE")
            return value
        if base is not None and isinstance(base, (bool, int)) and type(change) is not type(base):
            raise ValueError("INVALID_TRAINING_SETTING_TYPE")
        return deepcopy(change)

    supplied = deepcopy(supplied)
    tls = supplied.get("uenv", {}).get("tls") if isinstance(supplied, dict) else None
    if tls is not None:
        if (not isinstance(tls, dict) or set(tls) != {"cert", "key"}
                or any(not isinstance(v, str) or not Path(v).is_absolute() or "${" in v or "\x00" in v for v in tls.values())):
            raise ValueError("INVALID_TRAINING_TLS")
        # TLS is the documented nullable recipe field, not an executable hook.
        supplied["uenv"]["tls"] = None
    cfg = merge(expected, supplied)
    if tls is not None:
        cfg["uenv"]["tls"] = tls
    actor_fsdp = cfg["actor_rollout_ref"]["actor"].get("fsdp_config", {})
    actor_dtype = actor_fsdp.get("model_dtype")
    if "model_dtype" in actor_fsdp and (type(actor_dtype) is not str or actor_dtype not in {"float32", "float16", "bfloat16"}):
        raise ValueError("INVALID_TRAINING_MODEL_DTYPE")
    load_format = cfg["actor_rollout_ref"]["rollout"].get("load_format")
    if "load_format" in cfg["actor_rollout_ref"]["rollout"] and (type(load_format) is not str or load_format not in {"auto", "pt", "safetensors"}):
        raise ValueError("INVALID_TRAINING_LOAD_FORMAT")
    # These paths select executable code, data readers or framework composition.
    # The release recipe is the authority; input paths are replaced below.
    for key in ("defaults", "hydra"):
        if cfg.get(key) != expected.get(key):
            raise ValueError("TRAINING_ENTRYPOINT_IS_FIXED")
    if cfg["data"].get("custom_cls") != expected["data"].get("custom_cls"):
        raise ValueError("TRAINING_DATA_READER_IS_FIXED")
    agent = cfg["actor_rollout_ref"]["rollout"]["agent"]
    original = expected["actor_rollout_ref"]["rollout"]["agent"]
    if any(agent.get(key) != original.get(key) for key in ("default_agent_loop", "agent_loop_config_path")):
        raise ValueError("TRAINING_AGENT_LOOP_IS_FIXED")
    model = cfg["actor_rollout_ref"]["model"]["path"]
    if not isinstance(model, str) or not model.strip() or model == "???" or "${" in model:
        raise ValueError("TRAINING_MODEL_REQUIRED")
    if not isinstance(run.get("model"), dict) or run["model"].get("model_id") != model:
        raise ValueError("TRAINING_MODEL_MISMATCH")
    for key in ("nnodes", "n_gpus_per_node", "total_epochs"):
        if type(cfg["trainer"].get(key)) is not int or cfg["trainer"][key] < 1:
            raise ValueError("INVALID_TRAINING_RESOURCES")
    # Validation cannot silently reuse the selected training partition.
    if cfg["trainer"].get("test_freq", -1) != -1 or cfg["trainer"].get("val_before_train", False):
        raise ValueError("HELD_OUT_VALIDATION_INPUT_REQUIRED")
    # VeRL 0.7.1 constructs a nonempty validation dataloader even when validation
    # execution is disabled. Require genuine held-out input rather than train reuse.
    if _validation_run(body) is None:
        _validation_input(settings, cfg, run)
    return cfg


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


def configure_recipe(cfg, root, prepared, validation, client_config, identifier):
    """One native VeRL recipe binding shared by Ray and local process owners."""
    cfg = deepcopy(cfg)
    cfg['data']['train_files'] = [str(prepared / 'samples.jsonl')]
    cfg['data']['val_files'] = [str(validation / 'samples.jsonl')]
    cfg['trainer']['default_local_dir'] = str(root / 'checkpoints')
    cfg['trainer']['logger'] = ['console','file']
    cfg['trainer']['experiment_name'] = identifier
    cfg['uenv'].update(run_spec_path=str(prepared / 'train.yaml'),client_config=str(client_config),
                       output_dir=str(root / 'runs'),training_id=identifier)
    _write(root / 'train.yaml',cfg,as_yaml=True)
    return cfg


def create(settings, identifier, fingerprint, body, *, client_factory=_client, prepare=prepare_training):
    body = {**body, **launch_request(body["run"], body["trainer"], mode=body["mode"],
                                    validation_run=body.get("validation_run"))}
    cfg = validate_config(settings, body)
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
                    source = _validation_input(settings, cfg, body["run"])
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
        configure_recipe(cfg,root,prepared,validation,root / 'client.yaml',identifier)
        # The driver handles the same stdout/stderr stream as the Ray job and keeps
        # a bounded-reader-friendly shared log. No arbitrary shell is accepted.
        command = shlex.join([settings["python"], "-m", "uenv.bridge.integrations.verl.jobs",
                              "driver", "--directory", str(root), "--mode", body["mode"]])
        _write(marker, {"fingerprint": fingerprint})
        client.submit_job(submission_id=identifier, entrypoint=command,
                          metadata={"uenv_fingerprint": fingerprint},
                          runtime_env={"py_executable": shlex.quote(settings["python"]),
                                       "env_vars": {"VERL_FILE_LOGGER_PATH": str(root / "metrics.jsonl"),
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
    ray_client = client_factory(settings)
    info = _info(ray_client, identifier, fingerprint)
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
        from ...client import UEnvClient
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
        _write(root / "stop-settled.json", {"complete": True})
    return info


def stop(settings, identifier, fingerprint, *, cancel_sampling=False, client_factory=_client):
    root = _root(settings, identifier)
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


def checkpoints(root):
    """VeRL's tracker is written after all checkpoint shards finish saving."""
    directory = Path(root) / "checkpoints"
    tracker = directory / "latest_checkpointed_iteration.txt"
    if not tracker.exists():
        return {"checkpoints": []}
    if directory.is_symlink() or tracker.is_symlink() or tracker.stat().st_size > 32:
        raise ValueError("INVALID_CHECKPOINT_TRACKER")
    latest = int(tracker.read_text().strip())
    items = []
    for path in sorted(directory.glob("global_step_*")):
        match = re.fullmatch(r"global_step_(\d+)", path.name)
        if match and int(match[1]) <= latest and path.is_dir() and not path.is_symlink():
            items.append({"step": int(match[1]), "path": str(path)})
    return {"checkpoints": sorted(items, key=lambda item: item["step"], reverse=True)}


def driver(directory, mode):
    """Relay the fixed trainer process; Ray remains the process-tree owner."""
    import subprocess
    root = Path(directory).absolute()
    if mode not in _MODES or root.is_symlink():
        raise ValueError("INVALID_TRAINING_DRIVER")
    os.umask(0o077)
    environment = dict(os.environ, VERL_FILE_LOGGER_PATH=str(root / "metrics.jsonl"))
    command = [sys.executable, "-m", _MODES[mode], "--config-path", str(root), "--config-name", "train"]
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
    args = parser.parse_args(argv)
    if args.action == "driver":
        return driver(args.directory, args.mode)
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
            result = checkpoints(_root(settings, identifier))
        elif args.action == "runs":
            result = run_indices(_root(settings, identifier), offset=body.get("offset", 0), limit=body.get("limit", 100))
        else:
            name = "metrics.jsonl" if args.action == "metrics" else "driver.log"
            result = read_output(_root(settings, identifier), name, offset=body.get("offset", 0), limit=body.get("limit", 100))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as error:
        # Upstream exception strings can include URLs, credentials and node paths.
        code = str(error) if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", str(error)) else type(error).__name__
        print(json.dumps({"error": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
