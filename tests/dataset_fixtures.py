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


def registry_transport_fixture(directory):
    """Create the existing deterministic Registry transport double.

    Callers put this directory on the isolated Hub's PATH. Hub HTTP, SQLite,
    manifest digests and publication checks stay real; Registry bytes are a
    synthetic empty manifest and cannot prove a runnable image was published.
    """
    import hashlib
    from pathlib import Path
    import sys

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    raw = b'{"schemaVersion":2,"layers":[]}'
    script = directory / "skopeo"
    script.write_text(f"#!{sys.executable}\nRAW={raw!r}\n" + r'''import sys,json
from pathlib import Path
r=Path(__file__).parent;a=sys.argv[1:]
with (r/'calls').open('a') as f:f.write(json.dumps(a)+'\n')
if (r/'fail').exists():sys.exit(1)
if a[0]=='copy':
 assert '--all' in a and '--preserve-digests' in a
 assert a[-2].startswith('docker://example/task@sha256:')
 (r/'present').touch()
elif 'inspect' in a:
 if not (r/'present').exists():sys.exit(1)
 if '--raw' in a:sys.stdout.buffer.write(b'bad' if (r/'bad-digest').exists() else RAW)
 else:print(json.dumps({'os':'linux','architecture':'arm64' if (r/'wrong-platform').exists() else 'amd64'}))
else:sys.exit(2)
''')
    script.chmod(0o755)
    return "example/task@sha256:" + hashlib.sha256(raw).hexdigest()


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
