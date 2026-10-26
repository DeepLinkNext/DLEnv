"""Synthetic immutable publications for tests that do not exercise the Hub builder."""
from copy import deepcopy
from uenv.sdk.data_preparation import sample_entry, _digest
from uenv.sdk.schema_registry import canonical_bytes


def release_for(component, samples):
    component = {"digest": "sha256:" + "0" * 64, **component}
    samples = list(samples)
    index = {"samples": [sample_entry(s) for s in samples]}

    def reference(value):
        return {"uri": "fixture.json", "digest": _digest(value),
                "size_bytes": len(canonical_bytes(value)), "media_type": "application/json"}

    return {"manifest": {"release_format": "dataset.v1",
            "dataset": deepcopy(samples[0]["task"]["dataset"]),
            "dataset_package": deepcopy(component), "files": [reference(samples)],
            "schemas": [], "artifacts": [], "execution_index": reference(index)},
            "execution_index": index}


def install_samples(client, component, samples):
    from uenv.sdk.data_preparation import validate_dataset_releases
    client._dataset_releases = validate_dataset_releases([release_for(component, samples)])


from contextlib import contextmanager

@contextmanager
def publication_hub(directory, binary):
    """A real empty Hub for service tests publishing their own component versions."""
    import http.client
    import os
    import socket
    import subprocess
    import time
    import yaml
    from uenv.sdk.hub import HubClient
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = directory / "metadata-hub.yaml"
    config.write_text(yaml.safe_dump({"server":{"host":"127.0.0.1", "port":port},
        "database":{"url":f"sqlite://{directory}/metadata-hub.db"},
        "packages":{"artifact_dir":str(directory / "metadata-files")}, "rate_limit":{"enabled":False}, "images":{"registry":os.environ.get("UENV_TEST_IMAGE_REGISTRY","registry.example/uenv"),"platform":"linux/amd64"}}))
    with (directory / "metadata-hub.log").open("w+") as log:
        process = subprocess.Popen([str(binary), "--config", str(config)], stdout=log, stderr=log, env={k:v for k,v in os.environ.items() if not k.startswith("UENV_HUB_")})
        try:
            deadline = time.monotonic() + 20
            while True:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    conn.request("GET", "/healthz")
                    if conn.getresponse().status == 200:
                        break
                except OSError:
                    pass
                finally:
                    conn.close()
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError((directory / "metadata-hub.log").read_text())
                time.sleep(.05)
            yield HubClient(f"http://127.0.0.1:{port}")
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
