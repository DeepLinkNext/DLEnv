"""Copy a dataset example into a new experiment and validate all three purposes."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import re
import yaml

from uenv.sdk.package_loader import load_yaml
from uenv.sdk.run_config import prepare_run


def configure(args):
    if args.output.exists():
        raise FileExistsError("Choose a new experiment directory")
    dataset = load_yaml(args.example / "dataset.yaml")
    if not isinstance(dataset, dict):
        raise ValueError("dataset.yaml must declare a dataset object")
    if args.backend != "process" and not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", args.image or ""):
        raise ValueError("Container examples require an actual repository@sha256 digest")
    generated = {}
    for name in ("run", "collect", "train"):
        run = load_yaml(args.example / (name + ".yaml"))
        if "dataset_package" in run:
            raise ValueError(
                f"{name}.yaml must use dataset instead of dataset_package"
            )
        if "dataset" in run and run["dataset"] != dataset:
            raise ValueError(f"{name}.yaml dataset must match dataset.yaml")
        run["dataset"] = deepcopy(dataset)
        run["model"].update(endpoint=args.training_endpoint if name == "train" else args.model_endpoint,
                            model_id=args.model_id,
                            credential_ref=args.training_credential_ref if name == "train" else args.credential_ref)
        run["backend"]["implementation"]["id"] = "backends/" + args.backend
        run["backend"]["config"] = {"runtime_profile": args.runtime_profile} if args.backend == "process" else {}
        if args.backend == "process":
            run.pop("runtime", None)
        else:
            run["runtime"] = {"image": args.image}
        # The SDK owns schema expansion and immutable component/data identities.
        from uenv.bridge.client import resolve_hub_run
        from uenv.sdk.hub import HubClient
        from uenv.bridge.client_settings import load_client_settings
        connection = load_client_settings(getattr(args, "config", None))
        resolve_hub_run(run, HubClient(connection.hub))
        generated[name] = run
    args.output.mkdir(parents=True, mode=0o700)
    config = args.output / "config"
    config.mkdir(mode=0o700)
    for name, value in generated.items():
        (config / (name + ".yaml")).write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (args.output/"results").mkdir(mode=0o700)
    return args.output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("example", "output"):
        p.add_argument("--"+name, required=True, type=Path)
    p.add_argument("--model-endpoint", required=True)
    p.add_argument("--model-id", required=True)
    p.add_argument("--credential-ref", default="")
    p.add_argument("--training-endpoint", default="http://127.0.0.1:9001/v1")
    p.add_argument("--training-credential-ref", default="")
    p.add_argument("--backend", choices=("process", "docker", "podman"), default="process")
    p.add_argument("--runtime-profile", default="tutorial", help="An administrator-verified Process profile for this dataset")
    p.add_argument("--image", help="Already prepared immutable task image")
    p.add_argument("--config", type=Path, help="Client connection YAML")
    print(configure(p.parse_args()))


if __name__ == "__main__":
    main()
