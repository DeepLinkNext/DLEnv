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

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

sys.dont_write_bytecode = True
from deploy.installer.release_files import verify_checksums, file_digest, read_checksums, _editable_configuration
from deploy.runtime.prepare_runtime import offline_install_env


# These are the program-installation copy owners, excluding build-only records.
PROGRAM_REQUIRED_TREES = ("bin", "docs", "wheels", "scripts")
PROGRAM_OPTIONAL_TREES = ("role-wheels", "deploy", "examples", "training-config",
                          "packages", "defaults", "runtime", "controller-wheels")
PROGRAM_METADATA_FILES = ("deployment.json", "SHA256SUMS", "install.sh",
                          "build-environment.json", "BUILD_INFO", "platform.json")


def prepare_program_access(prefix, expected_identity, *, apply=True):
    """Bind public program access to verified installed bytes, never instance data.

    Restrictive caller umasks must not prevent service users from traversing the
    public release or importing its generated venv. Credential/configuration
    generations and unlisted trees are outside this installation owner.
    """
    import stat

    prefix = Path(prefix)
    if (not prefix.is_absolute() or prefix.is_symlink() or not prefix.is_dir()
            or prefix.resolve(strict=True) != prefix):
        raise ValueError("Invalid owned program prefix")
    marker = prefix / ".INSTALL_SOURCE"
    if (not marker.is_file() or marker.is_symlink()
            or marker.read_text() != expected_identity
            or file_digest(prefix / "SHA256SUMS") != expected_identity):
        raise ValueError("Installed program identity differs")
    manifest = read_checksums(prefix)
    trees = set(PROGRAM_REQUIRED_TREES + PROGRAM_OPTIONAL_TREES)
    installed = {name: digest for name, digest in manifest.items()
                 if Path(name).parts[0] in trees or name in PROGRAM_METADATA_FILES}
    directories, files = {prefix}, set()
    editable = set()
    for name in trees - {"training-config"}:
        directory = prefix / name
        if directory.is_symlink():
            raise ValueError("Installed program directory is a symlink")
        if directory.is_dir():
            directories.add(directory)
    for name, digest in installed.items():
        path = prefix / name
        if (path.is_symlink() or not path.is_file()
                or path.resolve(strict=True).is_relative_to(prefix) is False):
            raise ValueError("Installed program path differs")
        parents = []
        for parent in path.parents:
            if parent == prefix:
                break
            if parent.is_symlink():
                raise ValueError("Installed program directory is a symlink")
            parents.append(parent)
        if _editable_configuration(name):
            editable.add(path)
            continue  # Preserve editable input bytes and private access modes.
        directories.update(parents)
        if file_digest(path) != digest:
            raise ValueError("Installed program bytes differ")
        files.add(path)
    # The installer creates this public environment; it contains no role secrets.
    environment = prefix / "venv"
    if environment.is_symlink():
        raise ValueError("Installed program environment is a symlink")
    if environment.exists():
        directories.add(environment)
        for path in environment.rglob("*"):
            if path.is_symlink():
                continue  # Never chmod a symlink target, including system Python.
            if path.is_dir():
                directories.add(path)
            elif path.is_file():
                files.add(path)
            else:
                raise ValueError("Unsupported installed environment path")
    directory_changes = sum(stat.S_IMODE(path.stat().st_mode) != 0o755
                            for path in directories)
    file_modes = {}
    for path in files:
        mode = stat.S_IMODE(path.stat().st_mode)
        # Preserve owner writability/read-only files and existing special bits.
        file_modes[path] = (mode & 0o7700) | (0o055 if mode & 0o100 else 0o044)
    file_changes = sum(stat.S_IMODE(path.stat().st_mode) != mode
                       for path, mode in file_modes.items())
    if apply:
        for path in directories:
            path.chmod(0o755)
        for path, mode in file_modes.items():
            path.chmod(mode)
    return {"identity": expected_identity, "verified_program_files": len(installed) - len(editable),
            "editable_configuration_files_preserved": len(editable),
            "build_only_manifest_files": len(manifest) - len(installed),
            "directory_mode_changes": directory_changes,
            "file_mode_changes": file_changes, "applied": apply}


def validate_release(source):
    """Read-only validation shared by program-only and full deployment entrypoints."""
    verify_checksums(source, allow_config_edits=True)
    expected = json.loads((source / "platform.json").read_text(encoding="utf-8"))
    actual = {"system": platform.system(), "machine": platform.machine(),
              "python": list(sys.version_info[:2]), "implementation": sys.implementation.name}
    if expected != actual:
        raise ValueError("Release platform/Python version does not match this interpreter")
    for name in ("uenv-server", "uenv-worker", "uenv-hub"):
        if not (source / "bin" / name).is_file():
            raise ValueError("Incomplete platform binary set")
    if (source / "deployment.json").is_file():
        requirements = json.loads((source / "deployment.json").read_text())
        system = platform.freedesktop_os_release()
        if (system.get("ID"), system.get("VERSION_ID")) != (requirements["os_id"], requirements["os_version"]):
            raise ValueError("Deployment release requires the declared OS distribution/version")
        libc, version = platform.libc_ver()
        required_libc, required_version = requirements["libc_minimum"]
        if libc != required_libc or tuple(map(int, version.split('.'))) < tuple(map(int, required_version.split('.'))):
            raise ValueError("System libc is older than this deployment release")
        if tuple(map(int, platform.release().split('.')[:2])) < tuple(requirements["kernel_minimum"]):
            raise ValueError("Kernel is older than this deployment release")
    return platform_wheels(source / "wheels")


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
    parser.add_argument("--resume", action="store_true", help="Resume only a prefix bearing this exact release's installation marker")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or sys.version_info < (3, 11, 8):
        parser.error("Installation requires Linux and Python >= 3.11.8")
    prefix = args.prefix.resolve()
    if prefix.exists() and not args.resume:
        parser.error(
            "Installation prefix already exists; choose a new versioned directory"
        )
    with release_directory(args.bundle) as source:
        requirements = validate_release(source)
        identity = file_digest(source / "SHA256SUMS")
        marker = prefix / ".INSTALL_SOURCE"
        if prefix.exists():
            if not marker.is_file() or marker.is_symlink() or marker.read_text() != identity:
                raise ValueError("Resume prefix does not belong to this exact release")
        else:
            prefix.mkdir(mode=0o755)
            marker.write_text(identity)

        def copy_tree(name):
            for original in (source / name).rglob("*"):
                destination = prefix / original.relative_to(source)
                if destination.is_symlink():
                    raise ValueError("Installation path was replaced by a symlink")
                if original.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                elif destination.exists():
                    if file_digest(original) != file_digest(destination):
                        raise ValueError(f"Modified installation file: {destination}")
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original, destination)
            (prefix / name).mkdir(exist_ok=True)
        # A failure leaves this newly-created prefix for inspection; no old
        # installation, configuration, service or symlink is replaced.
        for name in PROGRAM_REQUIRED_TREES:
            copy_tree(name)
        for name in PROGRAM_OPTIONAL_TREES:
            if (source / name).is_dir():
                copy_tree(name)
        for name in PROGRAM_METADATA_FILES:
            if (source / name).is_file():
                if (prefix / name).is_symlink() or ((prefix / name).exists() and file_digest(source / name) != file_digest(prefix / name)):
                    raise ValueError(f"Modified installation file: {prefix / name}")
                shutil.copy2(source / name, prefix / name)
        bundled_python = prefix / "runtime/python/bin/python3"
        if bundled_python.is_file():
            # Bind the venv to the installed copy, never the downloaded package.
            subprocess.run([str(bundled_python), "-I", "-B", "-m", "venv", str(prefix / "venv")], check=True)
        else:
            venv.EnvBuilder(with_pip=True).create(prefix / "venv")
        python = prefix / "venv/bin/python"
        subprocess.run(
            [
                str(python),
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                str(prefix / "wheels"),
                *requirements,
            ],
            env=offline_install_env(),
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                "from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); from uenv.bridge import UEnvClient; import uenv.worker.task_host",
            ],
            check=True,
        )
        for name in ("uenv", "uenv-bridge", "uenv-evaluate", "uenv-web"):
            link = prefix / "bin" / name
            target = "../venv/bin/" + name
            if link.is_symlink() and str(link.readlink()) == target:
                continue
            link.symlink_to(target)
        prepare_program_access(prefix, identity)
        (prefix / "INSTALLATION_COMPLETE").write_text(
            "Verified platform installation\n", encoding="utf-8"
        )
    print(prefix)


if __name__ == "__main__":
    main()
