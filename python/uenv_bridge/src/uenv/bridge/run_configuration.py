"""Create editable run directories using the existing Hub resolution contract."""
from copy import deepcopy
from pathlib import Path
import yaml
from uenv.sdk.package_loader import load_yaml
from uenv.sdk.runtime_resources import validate_runtime

def configure_directory(example, output, *, model_endpoint, model_id,
                        training_endpoint="http://127.0.0.1:9001/v1", credential_ref="",
                        training_credential_ref="", backend="process", image=None, config=None):
    example, output = Path(example), Path(output)
    if output.exists():
        raise FileExistsError("Choose a new experiment directory")
    dataset = load_yaml(example / "dataset-ref.json")
    if not isinstance(dataset, dict):
        raise ValueError("dataset-ref.json must declare a dataset object")
    if backend != "process":
        validate_runtime({"image": image})
    generated = {}
    for name in ("evaluation", "collection", "train"):
        run = load_yaml(example / (name + ".yaml"))
        if "dataset_package" in run:
            raise ValueError(
                f"{name}.yaml must use dataset instead of dataset_package"
            )
        if "dataset" in run and run["dataset"] != dataset:
            raise ValueError(f"{name}.yaml dataset must match dataset-ref.json")
        run["dataset"] = deepcopy(dataset)
        run["model"].update(endpoint=training_endpoint if name == "train" else model_endpoint,
                            model_id=model_id,
                            credential_ref=training_credential_ref if name == "train" else credential_ref)
        run["backend"]["implementation"]["id"] = "backends/" + backend
        if backend == "process":
            run.pop("runtime", None)
        else:
            run["runtime"] = {"image": image}
        # The SDK owns schema expansion and immutable component/data identities.
        from uenv.bridge.client import resolve_hub_run
        from uenv.sdk.hub import HubClient
        from uenv.bridge.client_settings import load_client_settings
        connection = load_client_settings(config)
        resolve_hub_run(run, HubClient(connection.hub))
        generated[name] = run
    output.mkdir(parents=True, mode=0o700)
    config = output / "config"
    config.mkdir(mode=0o700)
    for name, value in generated.items():
        (config / (name + ".yaml")).write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (output/"results").mkdir(mode=0o700)
    return output
