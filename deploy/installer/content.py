"""Deployment content operations executed by the installed platform interpreter.

Package identities, loading, data normalization and integrity checks remain owned
by the SDK/Hub. This script only assembles their existing outputs.
"""

import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

def pyyaml_wheel(release):
    """Locate the existing installer dependency for bootstrap and relocation."""
    wheels = list((release / "wheels").glob("[Pp]y[Yy][Aa][Mm][Ll]-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError("Release must contain exactly one PyYAML wheel")
    return wheels[0]


# Preflight runs before the platform venv exists. Reuse the verified release's
# PyYAML wheel; its pure-Python SafeLoader does not require an extension module.
try:
    import yaml
except ImportError:
    sys.path.insert(0, str(pyyaml_wheel(Path(__file__).resolve().parents[2])))
    import yaml


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def selected_components(release, components, installation_root=None):
    """Resolve installer source paths without changing the user's YAML."""
    result = deepcopy(components)
    for entries in result.values():
        for entry in entries:
            if entry.get("source"):
                path = Path(entry["source"])
                if not path.is_absolute():
                    if path.parts[0] == "current":
                        path = release.joinpath(*path.parts[1:])
                    elif installation_root is not None:
                        path = Path(installation_root) / path
                    else:
                        raise ValueError("Relative component source requires installation root")
                entry["source"] = str(path.resolve(strict=True))
    return result


def initialize_hub(release, endpoint, *, publish, components, installation_root=None):
    from uenv.sdk.hub import HubClient
    from uenv.sdk.component_registry import identity, Publications, selection_catalog
    from uenv.sdk.data_publication import publish_dataset_release
    selected = selected_components(release, components, installation_root)
    hub = HubClient(endpoint)
    if publish:
        for role, entries in selected.items():
            for entry in entries:
                if role == "datasets":
                    if entry.get("source"):
                        publish_dataset_release(hub, entry["source"])
                elif entry.get("source"):
                    source = Path(entry["source"])
                    hub.publish_package(source, identity(read(source / "manifest.json")))
    # External Hub access remains read-only, including data visibility checks.
    metadata = selection_catalog(Publications(hub), selected, {})
    for snapshot in metadata["datasets"]:
        hub.samples(snapshot["manifest"]["dataset"], limit=1)
    return {"hub_content": "passed", "selected_components": "passed"}


def drain(config, timeout):
    import grpc
    from uenv.sdk.tls import grpc_roots
    from uenv.sdk.service_auth import authenticated_channel
    from urllib.parse import urlsplit
    from uenv.v1 import services_pb2 as pb, services_pb2_grpc as rpc
    endpoint = urlsplit(config["endpoint"])
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment:
        raise ValueError("Worker endpoint must be an HTTP(S) origin")
    channel = grpc.secure_channel(endpoint.netloc, grpc.ssl_channel_credentials(root_certificates=grpc_roots())) if endpoint.scheme == "https" else grpc.insecure_channel(endpoint.netloc)
    with authenticated_channel(channel, config["endpoint"]) as channel:
        worker = rpc.WorkerServiceStub(channel)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ack = worker.DrainWorker(pb.WorkerDrainRequest(worker_id=config["worker_id"]),
                timeout=5)
            if ack.accepted and ack.code == "DRAINED":
                return {"drain": "passed"}
            time.sleep(1)
    raise TimeoutError("Worker drain not confirmed; services and data retained")


def health(role, config):
    from uenv.sdk.tls import context, grpc_roots
    from uenv.sdk.service_auth import authenticated_channel
    if role == "hub":
        import urllib.request
        # Match the certificate's advertised name, supplied by the coordinator.
        endpoint = config.get("health_endpoint") or ("https" if config.get("tls") else "http") + "://127.0.0.1:" + str(config["server"]["port"])
        with urllib.request.urlopen(endpoint + "/healthz", context=context(), timeout=10) as response:
            if json.load(response).get("status") != "ok": raise ValueError("Hub not ready")
    else:
        import grpc
        from uenv.v1 import services_pb2 as pb, services_pb2_grpc as rpc
        endpoint = config.get("health_endpoint") or ("https" if config.get("tls") else "http") + "://127.0.0.1:" + config["listen"].rsplit(":",1)[1]
        from urllib.parse import urlsplit
        parsed = urlsplit(endpoint)
        channel = grpc.secure_channel(parsed.netloc, grpc.ssl_channel_credentials(root_certificates=grpc_roots())) if parsed.scheme == "https" else grpc.insecure_channel(parsed.netloc)
        with authenticated_channel(channel, endpoint) as channel:
            grpc.channel_ready_future(channel).result(timeout=10)
            rpc.EpisodeServiceStub(channel).ListRuns(pb.RunListRequest(limit=1, offset=0), timeout=10)
        from uenv.sdk.hub import HubClient
        HubClient(config['metadata']['hub']['endpoint'], timeout=10).list_datasets(limit=1)
    return {"health": "passed"}

def verify_workers(metrics, expected):
    """Check verified installation identities against Server, then reach each Worker."""
    import urllib.request
    import grpc
    from urllib.parse import urlsplit
    from uenv.sdk.tls import grpc_roots

    if not metrics.startswith(("127.0.0.1:", "[::1]:")):
        raise ValueError("Worker verification requires loopback Server metrics")
    with urllib.request.urlopen("http://" + metrics + "/workers", timeout=10) as response:
        rows = json.load(response)
    ready = {row["registration"]["worker_id"]: row["registration"]
             for row in rows if row.get("ready") is True}
    for worker_id, verified in expected.items():
        if worker_id not in ready:
            raise ValueError("Server has no ready registration for Worker " + worker_id)
        registered = ready[worker_id]
        if registered["endpoint"] != verified["endpoint"]:
            raise ValueError("Registered Worker address differs from verified installation")
        actual = {json.dumps(item, sort_keys=True) for item in registered["components"]}
        wanted = {json.dumps(item, sort_keys=True) for item in verified["components"]}
        if actual != wanted:
            raise ValueError("Registered Worker component identities differ from verified installation")
        endpoint = urlsplit(registered["endpoint"])
        channel = (grpc.secure_channel(endpoint.netloc, grpc.ssl_channel_credentials(root_certificates=grpc_roots()))
                   if endpoint.scheme == "https" else grpc.insecure_channel(endpoint.netloc))
        with channel:
            grpc.channel_ready_future(channel).result(timeout=10)
    return {"expected": sorted(expected), "ready": sorted(ready)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("components", "platform", "hub", "drain", "configurations", "read-yaml", "health", "workers"))
    args = parser.parse_args()
    request = json.load(sys.stdin)
    if args.operation == "workers":
        result = verify_workers(request["metrics"], request["expected"])
    elif args.operation == "health":
        result = health(request["role"], request["config"])
    elif args.operation == "configurations":
        directory = Path(request["directory"])
        result = {}
        for role in request["roles"]:
            path = directory / (role + ".yaml")
            result[role] = yaml.safe_load(path.read_text(encoding="utf-8"))
        if any(not isinstance(value, dict) for value in result.values()):
            raise ValueError("Each service configuration must be a YAML mapping")
    elif args.operation == "read-yaml":
        result = yaml.safe_load(Path(request["path"]).read_text(encoding="utf-8"))
    elif args.operation in {"components", "platform"}:
        # Inspect the current declaration without downloads or stale probe reports.
        config = request["config"]
        runtime = config["runtime"]
        root = Path(request["installation_root"])
        names = (["process"] if runtime.get("process_profiles") else []) + [name for name in ("docker", "podman") if runtime.get(name)]
        from uenv.sdk.component_registry import builtin_backends, installed_components
        backend = builtin_backends(names)
        # Normal Worker registration advertises platform backends. Task packages
        # retain their complete integrity/probe checks in resource preparation.
        result = (backend if args.operation == "platform" else
                  installed_components(config["components"], root / runtime["platform_rootfs"], backend)["metadata"])
    elif args.operation == "hub":
        result = initialize_hub(Path(request["release"]), request["endpoint"],
            publish=request.get("publish", False), components=request["components"], installation_root=request.get("installation_root"))
    elif args.operation == "drain":
        config = yaml.safe_load(Path(request["config"]).read_text())
        result = drain(config, request.get("timeout", 120))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
