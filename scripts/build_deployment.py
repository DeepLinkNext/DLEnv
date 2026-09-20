"""Assemble default component publications and a traced offline Process runtime."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from prepare_runtime import prepare
from release_files import file_digest

DEFAULT_PACKAGES = {
    "plain": "packages/agents/plain_agent",
    "arithmetic": "packages/tools/arithmetic",
    "workspace": "packages/tools/workspace",
}
DATASET = {"id": "tutorial-gsm8k", "revision": "demo-v1", "split": "test", "subset": ""}


def copy_system_program(rootfs, program, provenance, *, libraries_only=False):
    """Copy a build-host program and its resolved shared libraries, never bind mount."""
    source = Path(program).resolve(strict=True)
    paths = [] if libraries_only else [(source, Path(program))]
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


def build_defaults(source, stage, python_archive, python_sha256, manual, openhands=False):
    from uenv.sdk.package_release import build_release, package_catalog, merge_catalogs
    from uenv.sdk.data_publication import build_dataset_release, dataset_catalog

    if not manual.is_dir() or not (manual / "README.md").is_file():
        raise ValueError("A complete user manual directory is required for deployment releases")
    shutil.copytree(manual, stage / "docs/user", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "build", "*.egg-info"))
    defaults = stage / "defaults"
    defaults.mkdir()
    entries, indexes = [], []
    for name, directory in DEFAULT_PACKAGES.items():
        output = defaults / name
        component = build_release(source / directory, output)
        indexes.append(package_catalog(output, component))
        entries.append({"name": name, "directory": "defaults/" + name, "component": component})
    snapshot = build_dataset_release(source / "packages/datasets/gsm8k", DATASET,
                                     source / "deploy/local/questions.jsonl", defaults / "gsm8k")
    entries.append({"name": "gsm8k", "directory": "defaults/gsm8k/release", "component": snapshot["manifest"]["dataset_package"]})
    indexes.append(dataset_catalog(defaults / "gsm8k"))
    backend = json.loads(subprocess.check_output([str(stage / "bin/uenv-worker"), "--backend-index", "process"], text=True))
    indexes.append(backend)
    catalog = merge_catalogs(*indexes)
    (defaults / "catalog.json").write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    optional = []
    if openhands:
        directory = defaults / "optional/openhands"
        component = build_release(source / "packages/agents/openhands", directory)
        optional.append({"name": "openhands", "directory": "defaults/optional/openhands", "component": component})
    (defaults / "manifest.json").write_text(json.dumps({"packages": entries, "optional_packages": optional, "dataset": DATASET,
        "profile": "tutorial", "backend": backend["components"][0]["component"]}, indent=2), encoding="utf-8")
    runtime = stage / "runtime"
    runtime.mkdir()
    with tempfile.TemporaryDirectory(prefix="uenv-rootfs-") as temporary:
        rootfs = Path(temporary) / "rootfs"
        for directory in ("etc", "tmp", "proc", "dev", "workspace", "packages", "opt/uenv", "usr/bin", "bin"):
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
        prepare(rootfs, python_archive, python_sha256, stage / ("role-wheels" if openhands else "wheels"), openhands)
        # Native wheel modules need system libraries too. Inspect the actual
        # resolved ELF inputs rather than assuming Python's dependencies suffice.
        # Tk is an optional GUI module in the upstream standalone archive;
        # it is outside this headless role runtime and has no supplied Tcl/Tk.
        omitted = []
        for module in (rootfs / "opt/uenv/runtime/lib").rglob("_tkinter*.so"):
            omitted.append(str(module.relative_to(rootfs)))
            module.unlink()
        libraries = [p for p in rootfs.rglob("*.so*") if p.is_file()]
        for binary in [rootfs / "opt/uenv/runtime/bin/python3", *libraries]:
            copy_system_program(rootfs, binary, provenance, libraries_only=True)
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
        "kernel_minimum": [5, 15], "requires": ["systemd", "cgroup-v2:cpu,memory,pids", "bubblewrap"],
        "data_schema": 1, "compatible_data_schemas": [1], "rootfs_sha256": file_digest(runtime / "rootfs.tar.gz")}, indent=2))
