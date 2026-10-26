"""Apply/check native AgentLoop, tail-batch and checkpoint fixes for VeRL 0.9.0.

Only exact known source files are accepted. No import-time monkeypatches or
silent adaptation to another VeRL version. Run before starting Ray workers.
"""
import argparse
from importlib.resources import files
import json
from pathlib import Path


def configure(source, *, check=False):
    from ..native_compat import configure as apply_compatibility
    spec = json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
    return apply_compatibility(source, spec, framework="VeRL", check=check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="VeRL source root containing verl/")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    count = configure(args.source, check=args.check)
    print(f"VeRL 0.9.0 native UEnv integration ready ({count} files updated)")


if __name__ == "__main__":
    main()
