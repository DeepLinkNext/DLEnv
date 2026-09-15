"""Build the unified Linux platform distribution; dataset packages use Hub."""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from release_files import file_digest, verify_checksums, write_checksums

ROOT = Path(__file__).resolve().parents[1]


def run(*command):
    subprocess.run(command, cwd=ROOT, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--profile", choices=("release", "dev"), default="release")
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Package already-built binaries from the selected profile",
    )
    parser.add_argument(
        "--with-openhands",
        action="store_true",
        help="Include the pinned optional OpenHands/MCP wheelhouse",
    )
    args = parser.parse_args(argv)
    if platform.system() != "Linux" or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9.+_-]*", args.version
    ):
        parser.error("A Linux build and a safe explicit release version are required")
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12):
        parser.error("The validated platform wheelhouse requires CPython 3.12")
    machine = platform.machine()
    if machine not in {"x86_64", "aarch64"}:
        parser.error("Unsupported release architecture")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    name = f"uenv-{args.version}-linux-{machine}-{args.profile}"
    archive = output / (name + ".tar.gz")
    checksum = output / (archive.name + ".sha256")
    if archive.exists() or checksum.exists():
        parser.error("Release output already exists")
    flags = ["--release"] if args.profile == "release" else []
    if not args.skip_build:
        run(
            "cargo",
            "build",
            "--locked",
            *flags,
            "-p",
            "uenv-server",
            "-p",
            "uenv-worker",
            "-p",
            "uenv-hub",
        )
    metadata = json.loads(
        subprocess.check_output(
            ["cargo", "metadata", "--no-deps", "--format-version", "1"],
            cwd=ROOT,
            text=True,
        )
    )
    target_directory = Path(metadata["target_directory"])
    profile = "release" if args.profile == "release" else "debug"
    with tempfile.TemporaryDirectory(prefix=".uenv-release-", dir=output) as temp:
        stage = Path(temp) / name
        # Build from clean source snapshots. setuptools does not remove deleted
        # modules from an existing build/lib directory on incremental builds.
        projects = {}
        for project in (
            "python/uenv_sdk",
            "python/uenv_worker",
            "python/uenv_bridge",
            "packages/agents/openhands",
        ):
            destination = Path(temp) / "sources" / Path(project).name
            shutil.copytree(
                ROOT / project,
                destination,
                ignore=shutil.ignore_patterns(
                    "build", "dist", "*.egg-info", "__pycache__"
                ),
            )
            projects[project] = str(destination)
        (stage / "bin").mkdir(parents=True)
        for binary in (
            "uenv-server",
            "uenv-worker",
            "uenv-deploy-agent",
            "uenv-hub",
        ):
            source = target_directory / profile / binary
            if not source.is_file() or not os.access(source, os.X_OK):
                raise ValueError(f"Missing platform binary: {source}")
            shutil.copy2(source, stage / "bin" / binary)
        (stage / "wheels").mkdir()
        run(
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-build-isolation",
            "--constraint",
            str(ROOT / "scripts/requirements-runtime.txt"),
            "--wheel-dir",
            str(stage / "wheels"),
            projects["python/uenv_sdk"] + "[build]",
            projects["python/uenv_worker"],
            projects["python/uenv_bridge"] + "[training,web]",
        )
        if args.with_openhands:
            # Agent processes do not use Bridge gRPC. Resolve their dependencies
            # independently, including LiteLLM's own gRPC version requirement.
            (stage / "role-wheels").mkdir()
            run(
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-build-isolation",
                "--constraint",
                str(ROOT / "scripts/requirements-openhands.txt"),
                "--wheel-dir",
                str(stage / "role-wheels"),
                projects["python/uenv_sdk"],
                projects["python/uenv_worker"] + "[mcp]",
                projects["packages/agents/openhands"],
            )
        (stage / "scripts").mkdir()
        for filename in (
            "install_release.py",
            "release_files.py",
            "prepare_runtime.py",
        ):
            shutil.copy2(ROOT / "scripts" / filename, stage / "scripts" / filename)
        shutil.copy2(ROOT / "install.sh", stage / "install.sh")
        (stage / "docs").mkdir()
        shutil.copy2(
            ROOT / "docs/development/unified_migration.md",
            stage / "docs/unified_migration.md",
        )
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        dirty = bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)
        )
        (stage / "platform.json").write_text(
            json.dumps(
                {
                    "system": platform.system(),
                    "machine": machine,
                    "python": list(sys.version_info[:2]),
                    "implementation": sys.implementation.name,
                }
            ),
            encoding="utf-8",
        )
        (stage / "BUILD_INFO").write_text(
            f"Version: {args.version}\nSource revision: {revision}\nUncommitted changes: {dirty}\nBuild profile: {args.profile}\nArchitecture: {machine}\n",
            encoding="utf-8",
        )
        write_checksums(stage)
        verify_checksums(stage)
        temporary_archive = Path(temp) / archive.name
        with tarfile.open(temporary_archive, "w:gz") as target:
            target.add(stage, arcname=name)
        # Exclusive publication prevents replacing a different release.
        os.link(temporary_archive, archive)
        with checksum.open("x", encoding="utf-8") as target:
            target.write(f"{file_digest(archive)}  {archive.name}\n")
    print(archive)


if __name__ == "__main__":
    main()
