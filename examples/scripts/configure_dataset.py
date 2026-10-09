"""Example: configure a directory through the public Bridge API."""
import argparse
from pathlib import Path
from uenv.bridge.run_configuration import configure_directory

def configure(args):
    return configure_directory(**vars(args))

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
    p.add_argument("--image", help="Already prepared immutable task image")
    p.add_argument("--config", type=Path, help="Client connection YAML")
    print(configure(p.parse_args()))


if __name__ == "__main__":
    main()
