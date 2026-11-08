"""Assemble default component publications and a traced offline Process runtime."""

import json
import os
import sys
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import tarfile
import tempfile
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.runtime.prepare_runtime import prepare, checked_archive, offline_install_env, compile_runtime_bytecode
from deploy.installer.release_files import file_digest

DEFAULT_PACKAGES = {
    "plain": "packages/agents/plain_agent",
    "arithmetic": "packages/tools/arithmetic",
    "workspace": "packages/tools/workspace",
}



def dataset_runtime_requirements(source):
    """Resolve role dependencies from the dataset projects shipped in this release."""
    requirements = set()
    for project in sorted((source / "packages/datasets").glob("*/pyproject.toml")):
        requirements.update(tomllib.loads(project.read_text(encoding="utf-8"))["project"].get("dependencies", []))
    return sorted(requirements)


def write_runtime_lock(wheelhouse, destination):
    """Lock the complete resolved role wheel set for the existing offline installer."""
    from packaging.utils import parse_wheel_filename
    versions = {}
    for wheel in sorted(wheelhouse.glob("*.whl")):
        name, version, _, _ = parse_wheel_filename(wheel.name)
        prior = versions.setdefault(name, (version, []))
        if prior[0] != version:
            raise ValueError(f"Conflicting role runtime versions: {name}")
        prior[1].append(file_digest(wheel))
    if "uenv-worker-python" not in versions:
        raise ValueError("Role runtime wheels must include uenv-worker-python")
    destination.write_text("".join(
        f"{name}=={version} " + " ".join(f"--hash=sha256:{digest}" for digest in sorted(set(hashes))) + "\n"
        for name, (version, hashes) in sorted(versions.items())), encoding="utf-8")
    return destination


def copy_system_program(rootfs, program, provenance, *, libraries_only=False, destination=None):
    """Copy a build-host program and its resolved shared libraries, never bind mount."""
    source = Path(program).resolve(strict=True)
    paths = [] if libraries_only else [(source, Path(destination or program))]
    result = subprocess.run(["ldd", str(source)], capture_output=True, text=True)
    if "not found" in result.stdout:
        raise ValueError(f"Unresolved system dependency: {program}")
    if result.returncode and "not a dynamic executable" not in result.stderr + result.stdout:
        raise ValueError(f"Cannot inspect system dependencies: {program}")
    for line in result.stdout.splitlines():
        match = re.search(r"(?:=>\s+)?(/[\w/+.\-]+)\s+\(", line)
        if match:
            library = Path(match.group(1))
            if not library.resolve(strict=True).is_relative_to(rootfs):
                paths.append((library.resolve(strict=True), library))
    for src, destination in paths:
        target = rootfs / str(destination).lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        provenance[str(destination)] = {"source": str(src), "sha256": file_digest(src)}


def bundle_bubblewrap(runtime, bubblewrap):
    """Ship one verified launcher and its libraries through the existing release path."""
    result = subprocess.run([str(bubblewrap), "--version"], check=True,
                            capture_output=True, text=True, timeout=15)
    match = re.fullmatch(r"bubblewrap (\d+)\.(\d+)\.(\d+)", result.stdout.strip())
    if not match or tuple(map(int, match.groups())) < (0, 13, 0):
        raise ValueError("Deployment builds require bubblewrap >= 0.13.0 for efficient "
                         "isolated mounts; select a supported binary with --bubblewrap")
    version = ".".join(match.groups())
    provenance = {}
    dependencies = runtime / "bubblewrap"
    copy_system_program(dependencies, bubblewrap, provenance, destination="/usr/bin/bwrap")
    loaders = [name for name in provenance if Path(name).name.startswith("ld-linux")]
    if len(loaders) != 1:
        raise ValueError("Expected one glibc loader for the bundled bubblewrap")
    libraries = sorted({str(Path(name).parent) for name in provenance if name != "/usr/bin/bwrap"})
    # Invoke the bundled loader without changing LD_LIBRARY_PATH in task processes.
    launcher = runtime / "bin/bwrap"
    launcher.parent.mkdir()
    def relative(name):
        return '"$base"/' + shlex.quote(name.lstrip('/'))
    library_path = ':'.join(relative(name) for name in libraries)
    launcher.write_text('#!/bin/sh\nbase="$(CDPATH= cd -- "$(dirname -- "$0")/../bubblewrap" && pwd)"\n'
        + 'exec ' + relative(loaders[0]) + ' --library-path ' + library_path + ' '
        + relative("/usr/bin/bwrap") + ' "$@"\n')
    launcher.chmod(0o755)
    bundled = subprocess.run([str(launcher), "--version"], check=True,
                             capture_output=True, text=True, timeout=15)
    if bundled.stdout.strip() != result.stdout.strip():
        raise ValueError("Bundled bubblewrap version differs from the selected build input")
    return version, provenance


def build_host_runtime(stage, python_archive, python_sha256, bubblewrap):
    """Bundle installation Python and the Process launcher at release-build time."""
    runtime = stage / "runtime"
    runtime.mkdir(exist_ok=True)
    version, provenance = bundle_bubblewrap(runtime, bubblewrap)
    with tempfile.TemporaryDirectory(prefix="uenv-install-python-") as temporary:
        python = checked_archive(python_archive, python_sha256, Path(temporary))
        # Release payloads deliberately contain no links; the interpreter must
        # remain usable after the download directory is removed.
        # Discard upstream caches, then rebuild source-checked caches with
        # relocatable filenames before recording the immutable release manifest.
        shutil.copytree(python, runtime / "python", symlinks=False,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    compile_runtime_bytecode(runtime / "python")
    subprocess.run([str(runtime / "python/bin/python3"), "-I", "-B", "-m", "pip", "install", "--no-index", "--no-compile",
        "--find-links", str(stage / "controller-wheels"), "--target", str(runtime / "controller-deps"),
        "-r", str(stage / "deploy/installer/requirements-deployment.txt")], env=offline_install_env(), check=True)
    return {"python_archive_sha256": python_sha256, "bubblewrap": provenance,
            "bubblewrap_version": version}


def build_openhands_default(source, stage):
    """Inspect the optional component in its resolved role dependency environment."""
    from packaging.utils import parse_wheel_filename

    source, stage = Path(source).resolve(), Path(stage).resolve()
    # SDK[build] needs setuptools, which is a build-only platform dependency.
    # Do not expose the platform wheelhouse to the role resolver: its Bridge
    # gRPC version intentionally differs from OpenHands/LiteLLM's requirement.
    setuptools = [wheel for wheel in (stage / "wheels").glob("*.whl")
                  if parse_wheel_filename(wheel.name)[0] == "setuptools"]
    if len(setuptools) != 1:
        raise ValueError("OpenHands default build requires one bundled setuptools wheel")
    env = offline_install_env()
    with tempfile.TemporaryDirectory(prefix="uenv-role-build-") as temporary:
        python = Path(temporary) / "venv/bin/python"
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", str(python.parent.parent)],
                       env=env, cwd=temporary, check=True, timeout=120)
        subprocess.run([str(python), "-I", "-B", "-m", "pip", "install", "--no-index", "--no-compile",
                        "--only-binary=:all:", "--find-links", str(stage / "role-wheels"),
                        str(setuptools[0]), "uenv-sdk[build]", "uenv-worker-python", "uenv-agent-openhands"],
                       env=env, cwd=temporary, check=True, timeout=600)
        subprocess.run([str(python), "-I", "-B", "-c",
                        "import sys; from uenv.sdk.package_release import build_release; "
                        "build_release(sys.argv[1], sys.argv[2])",
                        str(source / "packages/agents/openhands"), str(stage / "defaults/optional/openhands")],
                       env=env, cwd=temporary, check=True, timeout=300)



def build_defaults(source, stage, python_archive, python_sha256, openhands=False, bubblewrap=None):
    from uenv.sdk.package_release import build_release, package_catalog, merge_catalogs
    from uenv.sdk.component_registry import builtin_backends

    defaults = stage / "defaults"
    defaults.mkdir()
    indexes = []
    for name, directory in DEFAULT_PACKAGES.items():
        output = defaults / name
        component = build_release(source / directory, output)
        indexes.append(package_catalog(output, component))
    indexes.append(builtin_backends(["process"]))
    merge_catalogs(*indexes)  # Verify publication conflicts during release construction.
    if openhands:
        build_openhands_default(source, stage)
    runtime = stage / "runtime"
    runtime.mkdir()
    bubblewrap = Path(bubblewrap or shutil.which("bwrap") or "/usr/bin/bwrap").absolute()
    host_runtime = build_host_runtime(stage, python_archive, python_sha256, bubblewrap)
    (runtime / "host-provenance.json").write_text(json.dumps(host_runtime, indent=2))
    with tempfile.TemporaryDirectory(prefix="uenv-rootfs-") as temporary:
        rootfs = Path(temporary) / "rootfs"
        for directory in ("etc", "tmp", "proc", "dev", "sys", "workspace", "packages", "opt/uenv", "usr/bin", "bin"):
            (rootfs / directory).mkdir(parents=True, exist_ok=True)
        (rootfs / "tmp").chmod(0o1777)
        (rootfs / "etc/resolv.conf").write_text("# Worker binds the host resolver here\n")
        (rootfs / "etc/hosts").write_text("127.0.0.1 localhost\n::1 localhost\n")
        provenance = {}
        for program in ("/bin/sh", "/bin/bash", "/bin/cat", "/usr/bin/env", "/usr/bin/cat", "/usr/bin/ls",
                        "/usr/bin/mkdir", "/usr/bin/rm", "/usr/bin/cp", "/usr/bin/timeout", "/usr/bin/sleep"):
            copy_system_program(rootfs, program, provenance)
        if Path("/etc/ssl/certs/ca-certificates.crt").is_file():
            (rootfs / "etc/ssl/certs").mkdir(parents=True)
            shutil.copy2("/etc/ssl/certs/ca-certificates.crt", rootfs / "etc/ssl/certs/ca-certificates.crt")
        # Native wheel modules need system libraries too. Inspect the actual
        # resolved ELF inputs rather than assuming Python's dependencies suffice.
        # Tk is an optional GUI module in the upstream standalone archive;
        # it is outside this headless role runtime and has no supplied Tcl/Tk.
        omitted = []
        def prepare_system_libraries(platform, python, library):
            for module in (python / "lib").rglob("_tkinter*.so"):
                omitted.append(str(Path("opt/uenv/runtime") / module.relative_to(python)))
                module.unlink()
            libraries = [p for root in (python, library) for p in root.rglob("*.so*") if p.is_file()]
            for binary in [python / "bin/python3", *libraries]:
                copy_system_program(platform, binary, provenance, libraries_only=True)
        wheelhouse = stage / ("role-wheels" if openhands else "wheels")
        lock = write_runtime_lock(wheelhouse, runtime / "requirements.lock")
        prepare(rootfs, python_archive, python_sha256, wheelhouse,
                openhands, requirements_lock=lock,
                prepare_system_libraries=prepare_system_libraries)
        for alias in ("python", "python3", "python3.12"):
            wrapper = rootfs / "usr/bin" / alias
            wrapper.write_text('#!/bin/sh\nexec /opt/uenv/runtime/bin/python3 "$@"\n')
            wrapper.chmod(0o755)
        # Dereference only links already confined by prepare_runtime. The output
        # has regular files/directories only and needs no privileged extraction.
        for p in rootfs.rglob("*"):
            if p.is_symlink() and not p.resolve(strict=True).is_relative_to(rootfs):
                raise ValueError("Runtime link escapes its root")
        archive = runtime / "rootfs.tar.gz"
        with tarfile.open(archive, "w:gz", dereference=True) as output:
            output.add(rootfs, arcname="rootfs")
        (runtime / "provenance.json").write_text(json.dumps({"python_archive_sha256": python_sha256,
            "programs": provenance, "omitted_optional_gui_modules": omitted,
            "rootfs_sha256": file_digest(archive), "openhands": openhands}, indent=2))
    (stage / "deployment.json").write_text(json.dumps({"format": 1, "default_backend": "process",
        "offline_scope": "platform-wheels-and-default-runtime", "python": [3, 12],
        "os_id": "ubuntu", "os_version": "24.04", "libc_minimum": list(__import__('platform').libc_ver()),
        "kernel_minimum": [5, 15], "requires": ["systemd", "cgroup-v2:cpu,memory,pids"], "bundled": ["cpython", "bubblewrap"],
        "data_schema": 2, "compatible_data_schemas": [1, 2], "rootfs_sha256": file_digest(runtime / "rootfs.tar.gz")}, indent=2))
