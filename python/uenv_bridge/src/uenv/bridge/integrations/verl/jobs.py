"""VeRL native recipe, command and output bindings; shared modules own lifecycle."""
from copy import deepcopy
from pathlib import Path
import json
import math
import os
import re
import sys
import yaml
from .configuration import load_template, launch_request
from ...training_configuration import merge_recipe, _validation_run, _sample_identities

_MODES = {"sync": "verl.trainer.main_ppo", "async": "verl.experimental.fully_async_policy.fully_async_main"}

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

    cfg = merge_recipe(expected, supplied, fixed_paths=("/actor_rollout_ref/rollout/agent/agent_loop_config_path",))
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
    # VeRL 0.9.0 constructs a nonempty validation dataloader even when validation
    # execution is disabled. Require genuine held-out input rather than train reuse.
    if _validation_run(body) is None:
        _validation_input(settings, cfg, run)
    return cfg

def configure_recipe(cfg, root, prepared, validation, client_config, identifier):
    """One native VeRL recipe binding shared by Ray and local process owners."""
    from ...training_jobs import _write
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

def native_command(root, cfg, mode):
    return [sys.executable, "-m", _MODES[mode], "--config-path", str(root), "--config-name", "train"]


def environment(root):
    return {"VERL_FILE_LOGGER_PATH": str(root / "metrics.jsonl")}


def total_steps(trainer):
    return trainer.get("trainer", {}).get("total_training_steps")


def metric_summary(row):
    summary = {"step": row["step"]}
    for source, target in (("critic/rewards/mean", "mean_reward"), ("actor/pg_loss", "loss")):
        value = row["data"].get(source)
        if type(value) in (int, float) and math.isfinite(value):
            summary[target] = value
    return summary


def preflight():
    import subprocess
    subprocess.run([sys.executable, "-c", 'import torch, verl, vllm, ray; assert torch.cuda.is_available(), "CUDA_REQUIRED"'], check=True)


def resume_config(cfg, checkpoint):
    cfg["trainer"].update(resume_mode="resume_path", resume_from_path=checkpoint, del_local_ckpt_after_load=False)


# Existing Python/CLI callers share the same migrated lifecycle implementation.
from ...training_jobs import (create, status, stop, read_output, run_indices, configuration,
                              driver, main, _write, _read, _root, _client)

if __name__ == "__main__":
    raise SystemExit(main())
