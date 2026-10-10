"""Prepare one versioned Python role runtime offline; do not modify task images."""

import argparse
import hashlib
import itertools
import json
import os
import re
import shutil
import stat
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


def compile_runtime_bytecode(runtime):
    """Build relocatable, source-checked caches using the bundled interpreter."""
    subprocess.run(
        [str(runtime / "bin/python3"), "-I", "-B", "-m", "compileall",
         "-q", "-f", "--invalidation-mode", "checked-hash", "-s", str(runtime),
         str(runtime / "lib")],
        env=offline_install_env(), check=True, timeout=300,
    )


def make_role_runtime_readable(rootfs, runtime, library):
    """Publish trusted role code for the unprivileged task identity, independent of umask."""
    for directory in (rootfs / "opt", rootfs / "opt/uenv"):
        directory.chmod((stat.S_IMODE(directory.stat().st_mode) | 0o555) & ~0o022)
    for tree in (runtime, library):
        for path in itertools.chain((tree,), tree.rglob("*")):
            if path.is_symlink():
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
            if path.is_dir():
                path.chmod((mode | 0o555) & ~0o022)
            elif path.is_file():
                path.chmod((mode | 0o444) & ~0o022)


def _rooted_library(rootfs, path):
    """Resolve image symlinks inside the administrator's rootfs, never the host."""
    pending = list(PurePosixPath(path).parts)
    resolved = rootfs
    links = 0
    while pending:
        part = pending.pop(0)
        if part in ("/", "."):
            continue
        if part == "..":
            resolved = resolved.parent
            if not resolved.is_relative_to(rootfs):
                raise ValueError("System library escapes platform rootfs")
            continue
        resolved /= part
        if resolved.is_symlink():
            links += 1
            if links > 40:
                raise ValueError("System library symlink loop")
            target = PurePosixPath(os.readlink(resolved))
            resolved = rootfs if target.is_absolute() else resolved.parent
            pending = list(target.parts) + pending
    if not resolved.is_file():
        raise ValueError("System library missing from platform rootfs: " + str(path))
    return resolved


def bundle_system_runtime(rootfs, runtime, library):
    """Keep the role interpreter and native dependencies independent of task libc.

    Only administrator-prepared platform libraries are copied. The loader's
    search path applies to this Python process, not to task shell commands.
    --argv0 keeps sys.executable on the launcher for nested Python invocations.
    """
    python = runtime / "bin/python3"
    executable = python.resolve(strict=True)
    headers = subprocess.check_output(["readelf", "-l", str(executable)], text=True)
    match = re.search(r"Requesting program interpreter: ([^\]]+)\]", headers)
    if not match:
        raise ValueError("Role Python requires a supported ELF dynamic interpreter")
    interpreter = match[1]
    system = runtime / "lib/uenv-system"
    system.mkdir()
    shutil.copy2(_rooted_library(rootfs, interpreter), system / "loader")
    directories = [rootfs / "lib", rootfs / "lib64", rootfs / "usr/lib", rootfs / "usr/lib64"]
    directories += [p for d in directories[:1] + directories[2:3] if d.is_dir()
                    for p in d.glob("*-linux-gnu") if p.is_dir()]
    # Wheels retain their bundled dependency libraries and RPATHs. Resolve only
    # missing SONAMEs against the selected platform, including their closure.
    binaries = [executable, *runtime.glob("lib/**/*.so*"), *library.glob("**/*.so*")]
    bundled = {p.name for p in binaries if p.is_file()}
    copied = {}
    inspected = set()
    while binaries:
        binary = binaries.pop()
        if not binary.is_file() or binary in inspected:
            continue
        inspected.add(binary)
        with binary.open("rb") as source:
            if source.read(4) != b"\x7fELF":
                continue
        dynamic = subprocess.check_output(["readelf", "-d", str(binary)], text=True)
        for name in re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", dynamic):
            if name.startswith("$ORIGIN/"):
                dependency = (binary.parent / name[len("$ORIGIN/"):]).resolve(strict=True)
                if not dependency.is_file() or not any(dependency.is_relative_to(p) for p in (runtime, library)):
                    raise ValueError("Runtime-relative library escapes its bundle")
                continue
            if "/" in name or name in (".", ".."):
                raise ValueError("Unsupported system library SONAME")
            if name in bundled or name in copied:
                continue
            candidates = [d / name for d in directories if (d / name).exists() or (d / name).is_symlink()]
            if not candidates:
                raise ValueError("Platform runtime dependency missing: " + name)
            relative = "/" + str(candidates[0].relative_to(rootfs))
            source = _rooted_library(rootfs, relative)
            target = system / name
            shutil.copy2(source, target)
            copied[name] = hashlib.sha256(target.read_bytes()).hexdigest()
            binaries.append(target)
    # Validate loader support before publishing any runtime files.
    subprocess.run([str(system / "loader"), "--argv0", str(python),
                    "--library-path", str(system) + ":" + str(runtime / "lib"),
                    str(executable), "-I", "-c", "import sys; assert sys.executable == sys.argv[1]", str(python)],
                   env=offline_install_env(), check=True, timeout=30)
    real = executable.with_name(executable.name + ".elf")
    executable.rename(real)
    executable.write_text(
        '#!/bin/sh\nrole_runtime=${0%/*}/..\n'
        'exec "$role_runtime/lib/uenv-system/loader" --argv0 "$0" '
        '--library-path "$role_runtime/lib/uenv-system:$role_runtime/lib" '
        '"$role_runtime/bin/' + real.name + '" "$@"\n'
    )
    executable.chmod(0o755)
    copied["loader"] = hashlib.sha256((system / "loader").read_bytes()).hexdigest()
    return copied


def locked_requirements(path, openhands=False):
    """Accept a complete platform-specific pip lock, never another package source."""
    content = path.read_bytes()
    text = content.decode("utf-8").replace("\\\r\n", "").replace("\\\n", "")
    names = set()
    entry = re.compile(
        r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9_,.-]+\])?"
        r"==[A-Za-z0-9][A-Za-z0-9.!+_-]*"
        r"(?:\s+--hash=sha256:[0-9a-f]{64})+"
    )
    for number, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        match = entry.fullmatch(line)
        if not match:
            raise ValueError(f"Invalid runtime lock entry {number}: require name==version and SHA-256 hashes")
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in names:
            raise ValueError(f"Duplicate runtime lock dependency: {name}")
        names.add(name)
    required = {"uenv-worker-python"}
    if openhands:
        required.add("uenv-agent-openhands")
    if not required <= names:
        raise ValueError(f"Runtime lock must include: {', '.join(sorted(required - names))}")
    return content


def prepare(rootfs, archive, digest, wheelhouse, openhands=False, *, requirements_lock=None,
            probe_imports=(), prepare_system_libraries=None):
    lock = locked_requirements(requirements_lock, openhands) if requirements_lock else None
    if any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name) for name in probe_imports):
        raise ValueError("Probe imports must be dotted Python module names")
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
        requirements = ["uenv-worker-python", *(["uenv-agent-openhands"] if openhands else [])]
        if lock is not None:
            lock_path = temporary / "requirements.lock"
            lock_path.write_bytes(lock)
            requirements = ["--require-hashes", "-r", str(lock_path)]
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
                *requirements,
            ],
            env=env,
            check=True,
            timeout=300,
        )
        # The release assembler owns its new rootfs and supplies build-host
        # libraries after the native wheels exist, before isolation is sealed.
        # The standalone CLI still requires administrator-prepared libraries.
        if prepare_system_libraries is not None:
            prepare_system_libraries(rootfs, runtime, library)
        imports = (
            "from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); "
            "import mcp, uvicorn; import uenv.worker.task_host"
        )
        if openhands:
            imports += "; import uenv_openhands_agent.tools; import openhands.sdk, openhands.tools, mcp"
        imports = "import sys,importlib; sys.path.insert(0,sys.argv[1]); " + imports
        imports += "; [importlib.import_module(name) for name in sys.argv[2:]]"
        subprocess.run(
            [str(python), "-I", "-S", "-c", imports, str(library), *probe_imports],
            env=env,
            check=True,
            timeout=60,
        )
        compile_runtime_bytecode(runtime)
        system_libraries = bundle_system_runtime(rootfs, runtime, library)
        subprocess.run(
            [str(python), "-I", "-S", "-c", imports, str(library), *probe_imports],
            env=env, check=True, timeout=60,
        )
        make_role_runtime_readable(rootfs, runtime, library)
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
                    "requirements_sha256": hashlib.sha256(lock).hexdigest() if lock is not None else None,
                    "probe_imports": list(probe_imports),
                    "system_libraries": system_libraries,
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
    parser.add_argument("--requirements-lock", type=Path,
                        help="Complete platform-specific name==version/SHA256 pip lock, including Worker and all transitive dependencies")
    parser.add_argument("--probe-import", action="append", default=[], dest="probe_imports",
                        help="Additional module to import before publishing the runtime; repeat as needed")
    parser.add_argument(
        "--openhands",
        action="store_true",
        help="Also require the pinned OpenHands Agent dependencies offline",
    )
    args = parser.parse_args(argv)
    if sys.platform != "linux" or sys.version_info < (3, 12):
        parser.error("Runtime preparation requires Linux and Python 3.12+")
    prepare(
        args.rootfs, args.python_archive, args.sha256, args.wheelhouse, args.openhands,
        requirements_lock=args.requirements_lock, probe_imports=args.probe_imports,
    )
    print("Set Worker runtime.role_python to /opt/uenv/runtime/bin/python3")


if __name__ == "__main__":
    main()
