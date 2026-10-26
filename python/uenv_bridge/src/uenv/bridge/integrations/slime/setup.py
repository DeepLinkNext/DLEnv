"""Install/check the pinned slime cross-job engine port reservation fix."""
import argparse
from importlib.resources import files
import json
from pathlib import Path


def configure(source, *, check=False):
    from ..native_compat import configure as apply_compatibility
    spec = json.loads(files(__package__).joinpath("compat.json").read_text())
    return apply_compatibility(source, spec, framework="slime", check=check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="slime source root containing slime/")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    count = configure(args.source, check=args.check)
    print(f"slime 0.4.0 native UEnv integration ready ({count} files updated)")


if __name__ == "__main__":
    main()
