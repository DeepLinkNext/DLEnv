"""Installed VeRL recipes shared by managed jobs and native configuration export."""
import argparse
from copy import deepcopy
from importlib.resources import files
from pathlib import Path
import yaml

def launch_request(run, trainer, *, mode="sync", validation_run=None):
    """Extract authored orchestration input; native VeRL receives only its recipe.

    This is shared by CLI and HTTP callers. Validation and preparation remain in
    jobs.validate_config/create, including held-out identity and overlap checks.
    """
    if not isinstance(run, dict) or not isinstance(trainer, dict):
        raise ValueError("EXPECTED_RUN_TRAINER_MODE")
    if mode not in {"sync", "async"}:
        raise ValueError("INVALID_TRAINING_MODE")
    recipe = deepcopy(trainer)
    extension = recipe.get("uenv", {})
    if not isinstance(extension, dict):
        raise ValueError("INVALID_TRAINING_SETTING_TYPE")
    validation = extension.pop("validation_run", None)
    if validation is not None and validation_run is not None and validation != validation_run:
        raise ValueError("VALIDATION_RUN_CONFLICT")
    if validation is None:
        validation = deepcopy(validation_run)
    body = {"run": deepcopy(run), "trainer": recipe, "mode": mode}
    if validation is not None:
        if not isinstance(validation, dict):
            raise ValueError("VALIDATION_RUN_MISMATCH")
        body["validation_run"] = validation
    return body

def load_template(mode):
    if mode not in {"sync", "async"}:
        raise ValueError("INVALID_TRAINING_MODE")
    recipes = files(__package__).joinpath("recipes")
    cfg = yaml.safe_load(recipes.joinpath(f"verl_{mode}.yaml").read_text())
    # Wheels are installed unpacked. VeRL consumes a filesystem path, so use
    # the installed resource rather than a caller-owned copy or working directory.
    cfg["actor_rollout_ref"]["rollout"]["agent"]["agent_loop_config_path"] = agent_loop_path()
    return cfg

def agent_loop_path():
    """Return the installed registration file for VeRL's native entrypoints."""
    return str(Path(str(files(__package__).joinpath("recipes", "agent-loop.yaml"))).resolve())

def export_templates(destination):
    destination = Path(destination).absolute()
    destination.mkdir(parents=True, exist_ok=False)
    for mode in ("sync", "async"):
        cfg = load_template(mode)
        (destination / f"verl_{mode}.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return destination

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path)
    action.add_argument("--agent-loop-path", action="store_true")
    args = parser.parse_args()
    print(agent_loop_path() if args.agent_loop_path else export_templates(args.output))

if __name__ == "__main__":
    main()
