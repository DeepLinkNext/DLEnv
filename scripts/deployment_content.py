"""Deployment content operations executed by the installed platform interpreter.

Package identities, loading, data normalization and authorization remain owned
by the SDK/Hub. This script only assembles their existing outputs.
"""

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def assemble(release, rootfs, additions=(), optional_components=()):
    from uenv.sdk.package_release import install_release, package_installation, package_catalog, merge_catalogs
    from uenv.sdk.data_publication import dataset_catalog
    defaults = read(release / "defaults/manifest.json")
    catalog = read(release / "defaults/catalog.json")
    locations, status = [], []
    entries = [(release / item["directory"], item["component"], item["name"] == "gsm8k") for item in defaults["packages"]]
    for name in optional_components:
        matches = [item for item in defaults.get("optional_packages", []) if item["name"] == name]
        if len(matches) != 1:
            raise ValueError(f"This release lacks the optional {name} component/runtime; obtain the matching complete release")
        item = matches[0]
        directory = release / item["directory"]
        catalog = merge_catalogs(catalog, package_catalog(directory, item["component"]))
        entries.append((directory, item["component"], False))
    for addition in additions:
        directory = Path(addition)
        if (directory / "dataset-release.json").is_file():
            extra = dataset_catalog(directory)
            component = extra["datasets"][0]["manifest"]["dataset_package"]
            directory = directory / "release"
        else:
            from uenv.sdk.schema_registry import canonical_bytes
            import hashlib
            manifest = read(directory / "manifest.json")
            component = {"id": manifest["id"], "version": manifest["version"],
                         "digest": "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()}
            extra = package_catalog(directory, component)
        catalog = merge_catalogs(catalog, extra)
        entries.append((directory, component, False))
    seen = set()
    for directory, component, tutorial in entries:
        if component["digest"] in seen:
            continue
        seen.add(component["digest"])
        installed = install_release(directory, rootfs / "packages", component)
        runtime_path = "/" + installed.relative_to(rootfs).as_posix()
        locations.append(package_installation(installed, component, runtime_directory=runtime_path,
                                             native_profiles=["tutorial"] if tutorial else []))
        # Independent processes prevent module caches from concealing imports
        # of a different package version. The real role environment is probed by Worker.
        environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
        environment["PYTHONPATH"] = str(rootfs / "opt/uenv/python")
        subprocess.run([str(rootfs / "opt/uenv/runtime/bin/python3"), "-S", "-c",
            "import json,sys; from uenv.sdk.package_release import load_release; load_release(sys.argv[1],json.loads(sys.argv[2]))",
            str(installed), json.dumps(component)], check=True, capture_output=True, text=True, env=environment)
        status.append({"component": component, "package_installed": True,
                       "role_load_checked": True, "task_combination": "pending"})
    return {"catalog": catalog, "locations": locations, "components": status}


def initialize_hub(release, endpoint, admin_token, reader_token, *, publish):
    from uenv.sdk.hub import HubClient
    from uenv.sdk.data_publication import dataset_catalog
    defaults = read(release / "defaults/manifest.json")
    snapshot = dataset_catalog(release / "defaults/gsm8k")["datasets"][0]
    if publish:
        hub = HubClient(endpoint, token=admin_token)
        for item in defaults["packages"]:
            hub.publish_package(release / item["directory"], item["component"])
        manifest = snapshot["manifest"]
        for ref in manifest["files"] + manifest["schemas"] + manifest["artifacts"] + [manifest["execution_index"]]:
            source = release / "defaults/gsm8k/blobs" / ref["digest"].removeprefix("sha256:")
            result = hub.upload(source, media_type=ref["media_type"])
            if any(result[k] != ref[k] for k in ("digest", "size_bytes", "media_type")):
                raise ValueError("Default dataset upload changed identity")
        hub.publish_data_manifest(manifest)
        namespaces = sorted({item["component"]["id"].split('/')[0] for item in defaults["packages"]}
                            | {defaults["dataset"]["id"].split('/')[0]})
        hub.ensure_reader_token(name="local-tutorial-reader", secret=reader_token, namespaces=namespaces)
    reader = HubClient(endpoint, token=reader_token)
    for item in defaults["packages"]:
        reader.package(item["component"])
    if reader.dataset_release(defaults["dataset"]) != snapshot:
        raise ValueError("Hub demo identity conflicts with this release")
    # Exercise authorized reading of the actual JSONL/private scoring material.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="uenv-demo-check-") as temporary:
        for index, ref in enumerate(snapshot["manifest"]["files"]):
            path = Path(temporary) / str(index)
            reader.download_data_file(defaults["dataset"], ref, path)
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            if not rows or not all("private_data" in row for row in rows):
                raise ValueError("Default scoring materials are incomplete")
    return {"hub_content": "passed", "reader_permissions": "passed"}


def drain(config, timeout):
    import grpc
    from urllib.parse import urlsplit
    from uenv.v1 import services_pb2 as pb, services_pb2_grpc as rpc
    endpoint = urlsplit(config["endpoint"])
    if endpoint.scheme not in {"http", "https"} or (endpoint.scheme == "http" and endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError("Remote Worker maintenance requires TLS")
    token = Path(config["token_file"]).read_text().strip()
    channel = grpc.secure_channel(endpoint.netloc, grpc.ssl_channel_credentials()) if endpoint.scheme == "https" else grpc.insecure_channel(endpoint.netloc)
    with channel:
        worker = rpc.WorkerServiceStub(channel)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ack = worker.DrainWorker(pb.WorkerDrainRequest(worker_id=config["worker_id"]),
                metadata=(("authorization", "Bearer " + token),), timeout=5)
            if ack.accepted and ack.code == "DRAINED":
                return {"drain": "passed"}
            time.sleep(1)
    raise TimeoutError("Worker drain not confirmed; services and data retained")


def examples(release, catalog):
    import yaml
    from uenv.bridge.client import bind_installed_dataset
    from uenv.sdk.run_config import prepare_run
    run = yaml.safe_load((release / "deploy/local/run.yaml").read_text())
    defaults = read(release / "defaults/manifest.json")
    by_name = {item["name"]: item["component"] for item in defaults["packages"]}
    if "dataset_package" in run:
        raise ValueError("deploy/local/run.yaml must use dataset instead of dataset_package")
    if run.get("dataset") != defaults["dataset"]:
        raise ValueError("deploy/local/run.yaml dataset must match the release default")
    run["agent"]["implementation"] = by_name["plain"]
    run["backend"]["implementation"] = {key: defaults["backend"][key] for key in ("id", "version")}
    # The Bridge resolves dataset -> package from Hub. Validate the remaining
    # public RunSpec here with the same component identity fixed by this release.
    def validate(value):
        expanded, _, _ = bind_installed_dataset(value, catalog)
        prepare_run(expanded, catalog)

    validate(run)
    collection = deepcopy(run)
    collection["purpose"] = "trajectory_collection"
    collection["scoring"] = {"enabled": False}
    training = deepcopy(run)
    training["purpose"] = "training"
    training["training"] = {"parallel_mode": "sync", "require_token_trace": True,
        "version_policy": "per_generation", "requested_policy_version": "", "max_policy_lag": 0}
    for variant in (collection, training):
        validate(variant)
    return {"run": run, "collect": collection, "train": training}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("assemble", "hub", "examples", "drain", "user-files"))
    args = parser.parse_args()
    request = json.load(sys.stdin)
    if args.operation == "assemble":
        result = assemble(Path(request["release"]), Path(request["rootfs"]), request.get("additions", []), request.get("optional_components", []))
    elif args.operation == "hub":
        result = initialize_hub(Path(request["release"]), request["endpoint"],
            Path(request["admin_token_file"]).read_text().strip() if request.get("publish") else None,
            Path(request["reader_token_file"]).read_text().strip(), publish=request.get("publish", False))
    elif args.operation == "drain":
        result = drain(read(request["config"]), request.get("timeout", 120))
    elif args.operation == "user-files":
        result = write_user_files(request)
    else:
        result = examples(Path(request["release"]), read(request["catalog"]))
    print(json.dumps(result, ensure_ascii=False))


def write_user_files(request):
    """Runs as the chosen client uid, never as the privileged service installer."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from deploy_local import atomic, write_json
    directory, home = Path(request["directory"]), Path(request["home"])
    for name in ("config", "results", "secrets"):
        path = directory / name
        if path.is_symlink():
            raise ValueError("User directory was replaced by a symlink; retained")
        path.mkdir(mode=0o700, exist_ok=True)
    for name in ("run", "collect", "train"):
        path = directory / "config" / (name + ".yaml")
        if path.exists() or path.is_symlink():
            path = directory / "config" / (name + ".generated.yaml")
        write_json(path, request["generated"][name])
    write_json(directory / "config/catalog.json", request["catalog"])
    import shlex
    values = {"UENV_HOME": str(directory),
        "UENV_ENDPOINT": request["server"], "UENV_HUB_URL": request["hub"], "UENV_HUB_ENDPOINT": request["hub"]}
    env = 'export PATH=' + shlex.quote(str(home / "current/bin")) + ':"$PATH"\n'
    env += ''.join(f'export {key}={shlex.quote(value)}\n' for key, value in values.items())
    env += f"export UENV_TOKEN=\"$(cat '{home}/credentials/client/server.token')\"\n"
    env += f"export UENV_HUB_TOKEN=\"$(cat '{home}/credentials/client/hub.token')\"\n"
    for name, data in (("env.sh", env), ("evaluate.py", request["evaluate"])):
        path = directory / name
        if not path.exists() and not path.is_symlink():
            atomic(path, data)
    for name, target in (("client.token", "server.token"), ("hub-reader.token", "hub.token")):
        path = directory / "secrets" / name
        expected = home / "credentials/client" / target
        if not path.exists() and not path.is_symlink():
            path.symlink_to(expected)
        elif not path.is_symlink() or path.readlink() != expected:
            raise ValueError("User credential link was modified; retained")
    return {"user_files": "written", "existing_run_settings": "preserved"}


if __name__ == "__main__":
    main()
