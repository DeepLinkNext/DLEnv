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


def build_environment():
    """Record actual tools even for --skip-build; a channel name is not a version."""
    return {
        "rustc": subprocess.check_output(["rustc", "--version", "--verbose"], text=True).strip(),
        "cargo": subprocess.check_output(["cargo", "--version"], text=True).strip(),
        "python": sys.version,
        "libc": list(platform.libc_ver()),
        "kernel": platform.release(),
        "os_release": platform.freedesktop_os_release(),
    }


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
    parser.add_argument("--deployment", action="store_true", help="Include complete offline single-host deployment resources")
    parser.add_argument("--bubblewrap", type=Path, help="Build-host bubblewrap >= 0.13.0 executable to bundle with deployment releases")
    parser.add_argument("--python-archive", type=Path)
    parser.add_argument("--python-sha256")
    parser.add_argument("--user-manual", type=Path)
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
    if args.deployment:
        os_release = platform.freedesktop_os_release()
        if os_release.get("ID") != "ubuntu" or os_release.get("VERSION_ID") != "24.04":
            parser.error("The first deployment profile requires an Ubuntu 24.04 build host")
        if not all((args.python_archive, args.python_sha256, args.user_manual)):
            parser.error("--deployment requires --python-archive, --python-sha256 and --user-manual")
        if file_digest(args.python_archive) != args.python_sha256:
            parser.error("Trusted Python archive digest does not match")
    manual = args.user_manual or ROOT / "docs/user"
    if not manual.is_dir() or not (manual / "README.md").is_file():
        parser.error("A complete user manual directory is required for release documentation")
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
        if args.deployment:
            run(sys.executable, "-m", "pip", "wheel", "--wheel-dir", str(stage / "controller-wheels"),
                "-r", str(ROOT / "scripts/requirements-deployment.txt"))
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
            "deploy_local.py",
            "deployment_content.py",
            "deploy_cluster.py",
            "deployment_cluster_config.py",
            "deployment_ssh.py",
            "deployment_tls.py",
            "requirements-deployment.txt",
        ):
            shutil.copy2(ROOT / "scripts" / filename, stage / "scripts" / filename)
        shutil.copy2(ROOT / "install.sh", stage / "install.sh")
        (stage / "docs").mkdir()
        shutil.copytree(manual, stage / "docs/user",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "build", "*.egg-info"))
        shutil.copytree(ROOT / "deploy", stage / "deploy",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "examples", stage / "examples",
                        ignore=shutil.ignore_patterns("__pycache__"))
        # Dataset examples load these author packages relative to the release
        # root, both to build publications and to explain their implementation.
        for family in ("datasets", "tools"):
            shutil.copytree(
                ROOT / "packages" / family, stage / "packages" / family,
                ignore=shutil.ignore_patterns(
                    "build", "dist", "*.egg-info", "__pycache__", "*.pyc",
                    ".pytest_cache", ".venv",
                ),
            )
        shutil.copy2(
            ROOT / "docs/development/unified_migration.md",
            stage / "docs/unified_migration.md",
        )
        if args.deployment:
            from build_deployment import build_defaults
            build_defaults(ROOT, stage, args.python_archive, args.python_sha256,
                           args.with_openhands, args.bubblewrap)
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
        (stage / "build-environment.json").write_text(
            json.dumps(build_environment(), indent=2), encoding="utf-8"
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
    return archive


if __name__ == "__main__":
    main()
