"""Native slime runtime bindings used by shared local and Ray lifecycle owners."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from copy import deepcopy
from contextlib import contextmanager
from .configuration import load_template, validate_config


def resolve_user_paths(run, trainer, run_base, trainer_base):
    """The fixed native recipe consumes a local Hugging Face checkpoint directory."""
    native = trainer.get("slime", {})
    if isinstance(native.get("hf_checkpoint"), str) and native["hf_checkpoint"].strip() and native["hf_checkpoint"] != "???":
        native["hf_checkpoint"] = str((trainer_base / Path(native["hf_checkpoint"]).expanduser()).resolve())
    for authored, base in ((run, run_base), (trainer.get("uenv", {}).get("validation_run"), trainer_base)):
        if isinstance(authored, dict) and isinstance(authored.get("model", {}).get("model_id"), str):
            authored["model"]["model_id"] = str((base / Path(authored["model"]["model_id"]).expanduser()).resolve())


def template(settings, mode):
    return load_template(mode)


prepared_files = ("uenv-native.yaml", "train/slime-input.jsonl", "validation/slime-input.jsonl")


def configure_recipe(cfg, root, prepared, validation, client_config, identifier):
    from ...training_jobs import _write
    from .dataset import project
    cfg = deepcopy(cfg)
    for partition, path in (("train", prepared), ("validation", validation)):
        target = path / "slime-input.jsonl"
        if target.exists():
            target.unlink()
        project(path / "samples.jsonl", target, partition=partition)
    cfg["uenv"].update(run_spec_path=str(prepared / "train.yaml"),
        validation_run_spec_path=str(validation / "train.yaml"),
        client_config=str(client_config), output_dir=str(root / "runs"), training_id=identifier,
        prompt_length=cfg["slime"]["rollout_max_prompt_len"])
    _write(root / "uenv-native.yaml", {"uenv": cfg["uenv"]}, as_yaml=True)
    # Native train/eval data locations remain the same for local and managed execution.
    cfg["uenv"].update(train_projection=str(prepared / "slime-input.jsonl"),
                       validation_projection=str(validation / "slime-input.jsonl"))
    _write(root / "train.yaml", cfg, as_yaml=True)
    return cfg


def environment(root):
    return {"TENSORBOARD_DIR": str(root / "events"), "PYTHONUNBUFFERED": "1"}


def native_command(root, cfg, mode):
    load_template(mode)
    from .configuration import native_command
    return native_command(root, cfg)


def total_steps(trainer):
    return trainer.get("slime", {}).get("num_rollout")


def metric_summary(row):
    # Native train steps are zero-based; a pre-training rollout at step n means
    # n updates completed. The optimizer's gradient metric confirms update n+1.
    summary = {"step": row["step"] + int("train/grad_norm" in row["data"])}
    # Megatron's rewards may be normalized for GRPO; raw_reward is task scoring.
    for names, target in ((("rollout/raw_reward",), "mean_reward"),
                           (("train/pg_loss", "train/actor/pg_loss"), "loss")):
        for name in names:
            value = row["data"].get(name)
            if type(value) in (int, float) and math.isfinite(value):
                summary[target] = value
                break
    return summary


def preflight():
    import subprocess
    from .configuration import native_repository
    native_repository()
    subprocess.run([sys.executable, "-c", 'import torch, slime, sglang, megatron.core, ray; assert torch.cuda.is_available(), "CUDA_REQUIRED"'], check=True)


def cleanup_command(root):
    return [sys.executable, "-m", "uenv.bridge.integrations.slime.cleanup", "--directory", str(root)]


@contextmanager
def local_runtime(root):
    """Keep an exclusively owned Ray cluster alive through native actor disposal."""
    import ray
    if ray.is_initialized():
        raise ValueError('LOCAL_TRAINING_REQUIRES_OWN_RAY_RUNTIME')
    settings = environment(Path(root))
    previous = {key: os.environ.get(key) for key in settings}
    try:
        # Ray workers inherit the head's environment. Set native output bindings
        # before creating the head, as the managed Ray runtime already does.
        os.environ.update(settings)
        context = ray.init(address='local', include_dashboard=False)
        yield {'RAY_ADDRESS': context.address_info['address']}
    finally:
        try:
            ray.shutdown()
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def cleanup_local(root):
    import subprocess
    import ray
    if ray.is_initialized():
        subprocess.run(cleanup_command(root), check=True, timeout=180,
            env=dict(os.environ, RAY_ADDRESS=ray.get_runtime_context().gcs_address))


def checkpoints(root):
    directory = Path(root) / 'checkpoints'
    tracker = directory / 'latest_checkpointed_iteration.txt'
    if not tracker.exists():
        return {'checkpoints': []}
    if tracker.is_symlink() or tracker.stat().st_size > 32:
        raise ValueError('INVALID_CHECKPOINT_TRACKER')
    latest = int(tracker.read_text().strip())
    result = []
    for path in directory.glob('iter_*'):
        match = re.fullmatch(r'iter_(\d+)', path.name)
        if match and int(match[1]) <= latest and path.is_dir() and not path.is_symlink() and (path / '.metadata').is_file():
            result.append({'step': int(match[1]), 'path': str(path)})
    return {'checkpoints': sorted(result, key=lambda row: row['step'], reverse=True)}


def refresh_metrics(root):
    """Materialize append-only metric revisions from native TensorBoard events.

    Re-reading events is deliberate: a writer may append more tags for a step or
    restart into another event file. Content hashes suppress identical revisions;
    the shared byte cursor continues to describe one append-only JSONL stream.
    """
    from tensorboard.backend.event_processing.event_file_loader import EventFileLoader
    from ...training_jobs import _job_lock, _read, _write
    with _job_lock(root):
        rows = {}
        for path in sorted((root / 'events').glob('events.out.tfevents.*')):
            if path.is_symlink():
                raise ValueError('INVALID_TRAINING_FILE')
            for event in EventFileLoader(str(path)).Load():
                values = rows.setdefault(event.step, {})
                for value in event.summary.value:
                    if value.HasField('simple_value'):
                        number = value.simple_value
                    elif value.HasField('tensor') and value.tensor.float_val:
                        number = value.tensor.float_val[0]
                    else:
                        continue
                    if math.isfinite(number):
                        values[value.tag] = float(number)
        state_path = root / 'metrics-state.json'
        state = _read(state_path) if state_path.exists() else {}
        with (root / 'metrics.jsonl').open('a', encoding='utf-8') as stream:
            os.chmod(root / 'metrics.jsonl', 0o600)
            for step, data in sorted(rows.items()):
                if not data:
                    continue
                row = {'step': step, 'data': data}
                digest = hashlib.sha256(json.dumps(row, sort_keys=True, allow_nan=False).encode()).hexdigest()
                if state.get(str(step)) != digest:
                    stream.write(json.dumps(row, allow_nan=False) + '\n')
                    state[str(step)] = digest
        _write(state_path, state)
