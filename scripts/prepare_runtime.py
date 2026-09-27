"""Prepare one versioned Python role runtime offline; do not modify task images."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def offline_install_env():
    """Keep the declared wheelhouse authoritative over caller pip configuration."""
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PIP_") and key not in ("PYTHONPATH", "PYTHONHOME")}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
               PYTHONDONTWRITEBYTECODE="1")
    return env


def checked_archive(archive, digest, destination):
    """Extract a verified python-build-standalone install_only archive."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Expected a SHA-256 hex digest from the trusted publisher")
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != digest:
            raise ValueError("Python archive integrity mismatch")
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:*") as bundle:
            members, names, size = [], set(), 0
            for member in bundle:
                path = PurePosixPath(member.name)
                if (
                    len(members) >= 30000
                    or member.name in names
                    or path.is_absolute()
                    or ".." in path.parts
                    or not path.parts
                    or path.parts[0] != "python"
                    or not (member.isfile() or member.isdir() or member.issym())
                ):
                    raise ValueError("Unsafe or unsupported Python archive entry")
                if member.issym():
                    # Upstream relative interpreter/library symlinks are needed.
                    # Resolve before extraction; no link may leave python/.
                    target = (destination / member.name).parent / member.linkname
                    root = (destination / "python").resolve()
                    if not target.resolve().is_relative_to(root):
                        raise ValueError("Python archive symlink escapes its root")
                size += member.size
                if size > 2 * 1024**3:
                    raise ValueError("Python archive exceeds runtime size limit")
                names.add(member.name)
                members.append(member)
            bundle.extractall(destination, members=members, filter="data")
    python = destination / "python/bin/python3"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Archive has no runnable Python interpreter")
    return destination / "python"


def prepare(rootfs, archive, digest, wheelhouse, openhands=False):
    rootfs = rootfs.resolve(strict=True)
    wheelhouse = wheelhouse.resolve(strict=True)
    base = rootfs / "opt/uenv"
    base.mkdir(parents=True, exist_ok=True)
    if not base.resolve().is_relative_to(rootfs):
        raise ValueError("Runtime path escapes platform rootfs")
    if any(
        (base / name).exists() or (base / name).is_symlink()
        for name in ("runtime", "python", "runtime.json")
    ):
        raise ValueError("Use a new platform rootfs; runtime files already exist")
    with tempfile.TemporaryDirectory(prefix=".runtime-", dir=base) as temporary:
        temporary = Path(temporary)
        runtime = checked_archive(archive.resolve(strict=True), digest, temporary)
        python = runtime / "bin/python3"
        env = offline_install_env()
        version = json.loads(
            subprocess.check_output(
                [
                    str(python),
                    "-I",
                    "-c",
                    "import json,sys; print(json.dumps(list(sys.version_info[:2])))",
                ],
                env=env,
                text=True,
                timeout=30,
            )
        )
        if version != [3, 12]:
            raise ValueError("Validated role runtime requires CPython 3.12")
        library = temporary / "library"
        subprocess.run(
            [
                str(python),
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--only-binary=:all:",
                "--find-links",
                str(wheelhouse),
                "--target",
                str(library),
                "uenv-worker-python",
                *(["uenv-agent-openhands"] if openhands else []),
            ],
            env=env,
            check=True,
            timeout=300,
        )
        imports = (
            "from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); "
            "import mcp, uvicorn; import uenv.worker.task_host"
        )
        if openhands:
            imports += "; import uenv_openhands_agent.tools; import openhands.sdk, openhands.tools, mcp"
        subprocess.run(
            [str(python), "-S", "-c", imports],
            env={**env, "PYTHONPATH": str(library)},
            check=True,
            timeout=60,
        )
        # Only publish after all offline dependency/import checks pass.
        runtime.rename(base / "runtime")
        library.rename(base / "python")
        (base / "runtime.json").write_text(
            json.dumps(
                {
                    "python": version,
                    "archive_sha256": digest,
                    "role_python": "/opt/uenv/runtime/bin/python3",
                    "openhands": openhands,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rootfs",
        type=Path,
        required=True,
        help="Administrator-prepared platform rootfs with no existing UEnv runtime",
    )
    parser.add_argument("--python-archive", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument(
        "--openhands",
        action="store_true",
        help="Also require the pinned OpenHands Agent dependencies offline",
    )
    args = parser.parse_args(argv)
    if sys.platform != "linux" or sys.version_info < (3, 12):
        parser.error("Runtime preparation requires Linux and Python 3.12+")
    prepare(
        args.rootfs, args.python_archive, args.sha256, args.wheelhouse, args.openhands
    )
    print("Set Worker runtime.role_python to /opt/uenv/runtime/bin/python3")


if __name__ == "__main__":
    main()
