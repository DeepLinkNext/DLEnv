"""Install a verified local release into a new versioned prefix; start no services."""

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from contextlib import contextmanager
from email import message_from_bytes
from pathlib import Path, PurePosixPath

from release_files import verify_checksums


@contextmanager
def release_directory(bundle):
    bundle = bundle.resolve(strict=True)
    if bundle.is_dir():
        yield bundle
        return
    with tempfile.TemporaryDirectory(prefix="uenv-install-") as temp:
        with tarfile.open(bundle, "r:*") as archive:
            members, seen = [], set()
            size = 0
            for member in archive:
                if len(members) >= 100000 or member.name in seen:
                    raise ValueError(
                        "Release archive has too many or duplicate entries"
                    )
                seen.add(member.name)
                members.append(member)
                path = PurePosixPath(member.name)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError(
                        "Release archive contains an unsafe path or special file"
                    )
                size += member.size
                if size > 8 * 1024**3 or len(members) > 100000:
                    raise ValueError("Release archive exceeds installation limits")
            archive.extractall(temp, members=members, filter="data")
        roots = list(Path(temp).iterdir())
        if len(roots) != 1 or not roots[0].is_dir():
            raise ValueError("Release archive requires one root directory")
        yield roots[0]


def platform_wheels(directory):
    selected = {}
    for path in directory.glob("*.whl"):
        with zipfile.ZipFile(path) as wheel:
            metadata = [
                n
                for n in wheel.namelist()
                if n.endswith(".dist-info/METADATA")
                and len(PurePosixPath(n).parts) == 2
            ]
            if len(metadata) != 1:
                raise ValueError("Invalid wheel metadata")
            message = message_from_bytes(wheel.read(metadata[0]))
            name = message["Name"].lower().replace("_", "-")
            if name in {"uenv-sdk", "uenv-worker-python", "uenv-bridge"}:
                if name in selected:
                    raise ValueError("Duplicate platform wheel")
                selected[name] = message["Version"]
    if selected.keys() != {"uenv-sdk", "uenv-worker-python", "uenv-bridge"}:
        raise ValueError("Missing unified platform wheel")
    return [
        f"{name + '[grpc,build]' if name == 'uenv-sdk' else name + '[training,web]' if name == 'uenv-bridge' else name}=={version}"
        for name, version in sorted(selected.items())
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument(
        "--prefix",
        type=Path,
        required=True,
        help="New installation directory; existing directories are never overwritten",
    )
    args = parser.parse_args(argv)
    if sys.platform != "linux" or sys.version_info < (3, 11, 8):
        parser.error("Installation requires Linux and Python >= 3.11.8")
    prefix = args.prefix.resolve()
    if prefix.exists():
        parser.error(
            "Installation prefix already exists; choose a new versioned directory"
        )
    with release_directory(args.bundle) as source:
        verify_checksums(source)
        expected = json.loads((source / "platform.json").read_text(encoding="utf-8"))
        actual = {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": list(sys.version_info[:2]),
            "implementation": sys.implementation.name,
        }
        if expected != actual:
            raise ValueError(
                "Release platform/Python version does not match this interpreter"
            )
        for name in (
            "uenv-server",
            "uenv-worker",
            "uenv-deploy-agent",
            "uenv-hub",
        ):
            if not (source / "bin" / name).is_file():
                raise ValueError("Incomplete platform binary set")
        requirements = platform_wheels(source / "wheels")
        prefix.mkdir(mode=0o755)
        # A failure leaves this newly-created prefix for inspection; no old
        # installation, configuration, service or symlink is replaced.
        for name in ("bin", "docs", "wheels", "scripts"):
            shutil.copytree(source / name, prefix / name)
        if (source / "role-wheels").is_dir():
            shutil.copytree(source / "role-wheels", prefix / "role-wheels")
        shutil.copy2(source / "BUILD_INFO", prefix / "BUILD_INFO")
        shutil.copy2(source / "platform.json", prefix / "platform.json")
        venv.EnvBuilder(with_pip=True).create(prefix / "venv")
        python = prefix / "venv/bin/python"
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                str(prefix / "wheels"),
                *requirements,
            ],
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-c",
                "from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); from uenv.bridge import UEnvClient; import uenv.worker.component_host",
            ],
            check=True,
        )
        for name in ("uenv", "uenv-bridge", "uenv-evaluate", "uenv-web"):
            (prefix / "bin" / name).symlink_to("../venv/bin/" + name)
        (prefix / "INSTALLATION_COMPLETE").write_text(
            "Verified platform installation\n", encoding="utf-8"
        )
    print(prefix)


if __name__ == "__main__":
    main()
