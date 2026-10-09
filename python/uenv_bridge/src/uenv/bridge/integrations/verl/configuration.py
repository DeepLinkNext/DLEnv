"""Installed VeRL recipes shared by managed jobs and native configuration export."""
import argparse
from importlib.resources import files
from pathlib import Path
import yaml

def load_template(mode):
    if mode not in {"sync", "async"}:
        raise ValueError("INVALID_TRAINING_MODE")
    return yaml.safe_load(files(__package__).joinpath("recipes", f"verl_{mode}.yaml").read_text())

def agent_loop():
    return yaml.safe_load(files(__package__).joinpath("recipes", "agent-loop.yaml").read_text())

def export_templates(destination):
    destination = Path(destination).absolute()
    destination.mkdir(parents=True, exist_ok=False)
    loop = destination / "agent-loop.yaml"
    loop.write_text(yaml.safe_dump(agent_loop(), sort_keys=False), encoding="utf-8")
    for mode in ("sync", "async"):
        cfg = load_template(mode)
        cfg["actor_rollout_ref"]["rollout"]["agent"]["agent_loop_config_path"] = str(loop)
        (destination / f"verl_{mode}.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return destination

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    print(export_templates(parser.parse_args().output))

if __name__ == "__main__":
    main()
