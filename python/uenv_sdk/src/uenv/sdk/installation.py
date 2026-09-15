"""Trusted Worker startup preparation. No component code is imported."""

import argparse
import json
from pathlib import Path, PurePosixPath
import sys
from .hub import HubClient
from .package_release import verify_release
from .schema_registry import SchemaRegistry


def prepare_packages(platform_rootfs, locations, hub):
    root = Path(platform_rootfs).resolve(strict=True)
    if not isinstance(locations, list) or len(locations) > 1000:
        raise ValueError("Invalid package installation list")
    for installed in locations:
        if not {"component", "directory"} <= set(installed) or set(installed) - {"component", "directory", "native_profiles"}:
            raise ValueError("Installation contains component, directory and optional native_profiles")
        profiles = installed.get("native_profiles", [])
        if (not isinstance(profiles, list)
                or any(not isinstance(p, str) or not p or p != p.strip() for p in profiles)
                or len(set(profiles)) != len(profiles)):
            raise ValueError("Invalid native profiles")
        identity = installed["component"]
        SchemaRegistry.bundled().validate("ResolvedComponent", identity)
        value = installed["directory"]
        relative = PurePosixPath(value)
        if (
            not value.startswith("/")
            or any(p in {"", ".", ".."} for p in value[1:].split("/"))
            or "\\" in value
            or "," in value
            or relative.name != identity["digest"].removeprefix("sha256:")
        ):
            raise ValueError("Package path must end in its exact digest")
        path = root
        for part in relative.parts[1:]:
            path = path / part
            if path.is_symlink():
                raise ValueError("Package cache cannot contain symlinks")
        if not path.resolve().is_relative_to(root):
            raise ValueError("Package cache escapes platform rootfs")
        if path.exists():
            verify_release(path, identity)
        else:
            installed_path, resolved = hub.install_package(identity, path.parent)
            if installed_path != path or resolved != identity:
                raise ValueError("Package installation identity changed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rootfs", required=True)
    parser.add_argument("--hub", required=True)
    parser.add_argument("--token-file", required=True)
    args = parser.parse_args()
    raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Installation request too large")
    token = Path(args.token_file).read_text().strip()
    prepare_packages(args.rootfs, json.loads(raw), HubClient(args.hub, token=token))


if __name__ == "__main__":
    main()
