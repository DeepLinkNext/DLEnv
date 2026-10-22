"""Build, verify and load immutable Python component releases.

Author input is package.yaml, agent.yaml or tools.yaml. Runtime input is manifest.json and its pinned
wheel; the author tree is never a fallback. Model bindings are generated wheel
metadata, not a second author-maintained execution configuration.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from contextlib import contextmanager
import base64
import csv
import hashlib
import errno
import inspect
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import re
import zipfile



from . import UEnvModel, bind_schema, model_json_schema
from .package_loader import (
    MODEL_ROLES,
    build_manifest,
    load_package,
    load_symbol,
    package_schema_id,
    validate_author_package,
    package_role,
)
from .schema_registry import SchemaRegistry, canonical_bytes

WHEEL_MEDIA_TYPE = "application/vnd.python.wheel"
BINDINGS_NAME = "uenv_models.json"
SOURCE_MEDIA_TYPE = "application/vnd.uenv.source+zip"
_SOURCE_EXCLUDES = {".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist", ".pytest_cache"}


def _source_file(path):
    return not (any(part in _SOURCE_EXCLUDES or part.endswith((".egg-info", ".dist-info")) for part in path.parts)
                or path.name == ".env" or path.name.startswith(".env.")
                or path.suffix in {".pyc", ".pyo", ".pem", ".key"})


def write_source_archive(directory, destination):
    """Snapshot selected author files, excluding local caches and credential files."""
    root = Path(directory)
    size = 0
    count = 0
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if not _source_file(relative):
                continue
            if path.is_symlink():
                raise ValueError("SOURCE_SYMLINK_NOT_ALLOWED")
            if not path.is_file():
                continue
            size += path.stat().st_size
            count += 1
            if size > 16 * 1024 * 1024 or count > 1024:
                raise ValueError("PACKAGE_SOURCE_TOO_LARGE")
            info = zipfile.ZipInfo(relative.as_posix())
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes())


def read_source_archive(path):
    """Decode bounded textual source for the editor, never extract remote paths."""
    output, total, seen = {}, 0, set()
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > 1024:
            raise ValueError("PACKAGE_SOURCE_TOO_LARGE")
        for entry in entries:
            name = entry.filename
            relative = PurePosixPath(name)
            if (entry.is_dir() or relative.is_absolute() or ".." in relative.parts
                    or "\\" in name or relative.as_posix() != name
                    or stat.S_ISLNK(entry.external_attr >> 16) or name in seen):
                raise ValueError("INVALID_SOURCE_ARCHIVE")
            seen.add(name)
            total += entry.file_size
            if total > 16 * 1024 * 1024:
                raise ValueError("PACKAGE_SOURCE_TOO_LARGE")
            try:
                output[name] = archive.read(entry).decode("utf-8")
            except UnicodeDecodeError:
                # Source archives may contain legitimate non-text package data.
                # The editor does not pretend such bytes are editable source.
                continue
    return output


@contextmanager
def publication_python(requirements, *, environment=None):
    """Prepare dependencies for trusted author code without modifying the caller's environment."""
    import venv
    with tempfile.TemporaryDirectory(prefix="uenv-author-") as temporary:
        root = Path(temporary)
        venv.EnvBuilder(with_pip=True, system_site_packages=True).create(root / "venv")
        python = root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        env = dict(os.environ if environment is None else environment)
        # The publication process uses this exact SDK, including in source checkouts.
        import site
        local_site = root / "venv" / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        env["PYTHONPATH"] = os.pathsep.join([str(local_site), str(Path(__file__).resolve().parents[2]), *site.getsitepackages()])
        if requirements:
            command = [str(python), "-m", "pip", "install", "--disable-pip-version-check"]
            from importlib.metadata import version
            constraint = root / "sdk-constraint.txt"
            constraint.write_text("uenv-sdk==" + version("uenv-sdk") + "\n", encoding="utf-8")
            command += ["--constraint", str(constraint)]
            wheels = Path(sys.prefix).parent / "wheels"
            if wheels.is_dir():
                command += ["--find-links", str(wheels)]
            subprocess.run(command + list(requirements), env=env, stdout=sys.stderr, check=True)
        yield python, env


def build_source_release(directory, destination, *, environment=None, package_id=None):
    """Build author source with its declared dependencies in a temporary environment."""
    import tomllib
    source = Path(directory).resolve()
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    if "dependencies" in project.get("project", {}).get("dynamic", []):
        raise ValueError("Publication requires explicit project.dependencies in pyproject.toml")
    requirements = project.get("build-system", {}).get("requires", []) + project.get("project", {}).get("dependencies", [])
    with publication_python(requirements, environment=environment) as (python, env):
        with tempfile.TemporaryDirectory(prefix="uenv-build-result-") as temporary:
            result = Path(temporary) / "component.json"
            subprocess.run([str(python), "-c",
                "import json,sys; from pathlib import Path; from uenv.sdk.package_release import build_release; "
                "Path(sys.argv[3]).write_text(json.dumps(build_release(sys.argv[1],sys.argv[2],package_id=json.loads(sys.argv[4]))))",
                str(source), str(Path(destination).resolve()), str(result), json.dumps(package_id)], env=env, check=True, stdout=sys.stderr)
            return json.loads(result.read_bytes())


def _digest(content):
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _relative(value):
    path = PurePosixPath(value)
    if (
        not value
        or "\\" in value
        or path.is_absolute()
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise ValueError("INVALID_PACKAGE_ARTIFACT_PATH")
    return Path(*path.parts)


def _file_digest(path):
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            hasher.update(chunk)
    return "sha256:" + hasher.hexdigest(), size


def _artifact(path, root, media_type):
    digest, size = _file_digest(path)
    return {
        "uri": path.relative_to(root).as_posix(),
        "digest": digest,
        "size_bytes": size,
        "media_type": media_type,
    }


def _sync_tree(root):
    for path in root.rglob("*"):
        if path.is_file():
            # Windows _commit/fsync requires a writable file descriptor. This
            # is the private staging tree, never an already published bundle.
            mode = path.stat().st_mode
            try:
                if os.name == "nt":
                    path.chmod(mode | stat.S_IWRITE)
                with path.open("r+b" if os.name == "nt" else "rb") as stream:
                    os.fsync(stream.fileno())
            finally:
                if os.name == "nt":
                    path.chmod(mode)
    # Persist child directory entries before making the root visible.
    if os.name == "posix":
        for path in sorted(
            [root, *(p for p in root.rglob("*") if p.is_dir())],
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def _commit_directory(stage, destination):
    _sync_tree(stage)
    try:
        os.rename(stage, destination)
    except OSError as error:
        if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
            raise
        return False
    if os.name == "posix":
        descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return True


def _wheel_contents(path):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len({item.filename for item in entries}) != len(entries):
            raise ValueError("DUPLICATE_WHEEL_MEMBER")
        contents = {}
        total = 0
        for item in entries:
            _relative(item.filename.rstrip("/"))
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError("WHEEL_SYMLINK_NOT_ALLOWED")
            if item.is_dir():
                continue
            total += item.file_size
            if total > 256 * 1024 * 1024:
                raise ValueError("CODE_WHEEL_TOO_LARGE")
            contents[item.filename] = archive.read(item)
    metadata = [name for name in contents if name.endswith(".dist-info/WHEEL")]
    if len(metadata) != 1 or b"Root-Is-Purelib: true" not in contents[metadata[0]]:
        raise ValueError("CODE_WHEEL_MUST_BE_PURE_PYTHON")
    # Dataset code is Python. Platform/native dependencies are installed by the
    # administrator in the role runtime, not executed by this loader.
    if any(
        ".data/" in name or name.endswith((".pth", ".so", ".pyd")) for name in contents
    ):
        raise ValueError("WHEEL_REQUIRES_PLATFORM_INSTALLATION")
    return metadata[0].rsplit("/", 1)[0], contents


def _add_model_bindings(wheel, models):
    info, contents = _wheel_contents(wheel)
    contents[info + "/" + BINDINGS_NAME] = canonical_bytes(models)
    record = info + "/RECORD"
    contents.pop(record, None)
    rows = [
        [
            name,
            "sha256="
            + base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            .decode()
            .rstrip("="),
            str(len(data)),
        ]
        for name, data in sorted(contents.items())
    ]
    rows.append([record, "", ""])
    buffer = io.StringIO(newline="")
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    contents[record] = buffer.getvalue().encode()
    # Fixed archive metadata avoids changing the digest merely due to build time.
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(contents.items()):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)


def build_release(package_directory, output, *, package_id=None):
    """Build one new local publication bundle; never overwrite a version."""
    source, output = Path(package_directory).resolve(), Path(output).absolute()
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".uenv-build-", dir=output.parent
    ) as temporary, tempfile.TemporaryDirectory(prefix=".uenv-source-") as frozen:
        stage = Path(temporary)
        source_archive = stage / "source.zip"
        write_source_archive(source, source_archive)
        # Build and inspect one frozen input, not a changing author checkout.
        # This archive was generated above: paths and links were checked there.
        with zipfile.ZipFile(source_archive) as archive:
            archive.extractall(frozen)
        result = subprocess.run(
            [sys.executable, "-c",
             "import json,sys; from uenv.sdk.package_release import _build_frozen_release; "
             "_build_frozen_release(sys.argv[1],sys.argv[2],package_id=json.loads(sys.argv[3]))", frozen, str(stage), json.dumps(package_id)],
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode:
            raise ValueError("PACKAGE_BUILD_FAILED: " + result.stderr[-4000:])
        manifest = json.loads((stage / "manifest.json").read_bytes())
        component = {
            "id": manifest["id"],
            "version": manifest["version"],
            "digest": _digest(canonical_bytes(manifest)),
        }
        verify_release(stage, component)
        # Same-filesystem rename commits only a fully verified publication.
        if not _commit_directory(stage, output):
            raise FileExistsError(output)
    return component



def _build_frozen_release(source, stage, *, package_id=None):
    """Inspect frozen author modules in a fresh process, preserving loader checks."""
    source, stage = Path(source), Path(stage)
    source_archive = stage / "source.zip"
    package = load_package(source, package_id=package_id)  # Trusted author-side operation.
    code = stage / "code"
    code.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--disable-pip-version-check",
            "--wheel-dir",
            str(code),
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        raise ValueError("WHEEL_BUILD_FAILED: " + result.stderr[-4000:])
    wheels = list(code.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("EXPECTED_ONE_CODE_WHEEL")
    _add_model_bindings(wheels[0], package["declaration"].get("models", {}))
    manifest = build_manifest(package, stage)
    manifest["artifacts"] = [_artifact(wheels[0], stage, WHEEL_MEDIA_TYPE),
                             _artifact(source_archive, stage, SOURCE_MEDIA_TYPE)]
    (stage / "manifest.json").write_bytes(canonical_bytes(manifest))

def verify_release(directory, component):
    """Verify all bytes and schemas without importing dataset code."""
    directory = Path(directory).resolve(strict=True)
    manifest_path = directory / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("PACKAGE_SYMLINK_NOT_ALLOWED")
    manifest = json.loads(manifest_path.read_bytes())
    registry = SchemaRegistry.bundled()
    registry.validate("PackageManifest", manifest)
    if (
        any(manifest[key] != component[key] for key in ("id", "version"))
        or _digest(canonical_bytes(manifest)) != component["digest"]
    ):
        raise ValueError("INSTALLED_PACKAGE_IDENTITY_MISMATCH")
    paths = {}
    for ref in manifest["artifacts"] + manifest["schemas"]:
        relative = _relative(ref["uri"])
        path = directory / relative
        if any(
            parent.is_symlink()
            for parent in [path, *path.parents]
            if parent != directory
        ):
            raise ValueError("PACKAGE_SYMLINK_NOT_ALLOWED")
        if not path.resolve(strict=True).is_relative_to(directory):
            raise ValueError("PACKAGE_ARTIFACT_ESCAPE")
        if ref["uri"] in paths and paths[ref["uri"]][0] != ref:
            raise ValueError("CONFLICTING_PACKAGE_ARTIFACT")
        actual_digest, actual_size = _file_digest(path)
        if actual_size != ref["size_bytes"] or actual_digest != ref["digest"]:
            raise ValueError("PACKAGE_ARTIFACT_INTEGRITY_MISMATCH")
        paths[ref["uri"]] = (ref, path)
    for ref in manifest["schemas"]:
        registry.register_artifact(ref, paths[ref["uri"]][1].read_bytes())
    wheels = [
        path for ref, path in paths.values() if ref["media_type"] == WHEEL_MEDIA_TYPE
    ]
    if len(wheels) != 1:
        raise ValueError("EXPECTED_ONE_CODE_WHEEL")
    info, contents = _wheel_contents(wheels[0])
    models = json.loads(contents[info + "/" + BINDINGS_NAME])
    if (
        not isinstance(models, dict)
        or set(models) - MODEL_ROLES
        or any(
            not isinstance(value, str) or len(value.split(":")) != 2
            for value in models.values()
        )
    ):
        raise ValueError("INVALID_PUBLISHED_MODEL_BINDINGS")
    if package_role(manifest) == "dataset" and "input" not in models:
        raise ValueError("PUBLISHED_INPUT_MODEL_MISSING")
    seen_tools = set()
    for tool in manifest["provided_tools"]:
        implementation = tool["implementation"]
        name = tool["entrypoint"].split(":")[-1]
        if (
            implementation
            != {"id": manifest["id"] + "/tools/" + name, "version": manifest["version"]}
            or name in seen_tools
            or (tool.get("native") and package_role(manifest) != "agent")
        ):
            raise ValueError("INVALID_PUBLISHED_TOOL_IDENTITY")
        seen_tools.add(name)
        reference = tool["input_schema"]
        if reference["uri"] not in paths or paths[reference["uri"]][0] != reference:
            raise ValueError("UNDECLARED_TOOL_SCHEMA")
    return manifest, registry, wheels[0], models


def _runtime_permissions(directory):
    # Only published code/schema files are in this tree. Private sample material
    # is never installed here. Both Process and container role users can read it.
    for path in directory.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    directory.chmod(0o555)


@contextmanager
def package_cache_lock(cache, digest, *, blocking=True):
    """Coordinate one digest across metadata subprocesses; process exit releases it."""
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("INVALID_PACKAGE_DIGEST")
    directory = Path(cache) / ".locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / digest.removeprefix("sha256:")).open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if not blocking or error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def clear_download_staging(cache, digest):
    """Caller owns the digest lock; only this installer's staging is reclaimed."""
    removed = 0
    prefix = ".hub-download-" + digest.removeprefix("sha256:") + "-"
    for path in Path(cache).glob(prefix + "*"):
        if path.is_dir() and not path.is_symlink():
            # A kill can occur after verification made the private copy readonly.
            # Only locked staging is made writable, never a committed package.
            for directory, _, files in os.walk(path, followlinks=False):
                Path(directory).chmod(0o700)
                if os.name == "nt":
                    for name in files:
                        child = Path(directory) / name
                        if not child.is_symlink():
                            child.chmod(0o600)
            shutil.rmtree(path)
            removed += 1
    return removed


def reclaim_downloads(cache):
    """Recover killed installers without waiting for or deleting active installs."""
    cache = Path(cache)
    digests = set()
    for path in cache.glob(".hub-download-*"):
        match = re.fullmatch(r"\.hub-download-([0-9a-f]{64})-.+", path.name)
        if match:
            digests.add("sha256:" + match[1])
    removed = 0
    for digest in sorted(digests):
        try:
            with package_cache_lock(cache, digest, blocking=False):
                removed += clear_download_staging(cache, digest)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
    return removed


def install_release(source, cache, component):
    """Atomically cache a verified bundle by digest; reuse only verified bytes."""
    source, cache = Path(source).resolve(strict=True), Path(cache).resolve()
    manifest, _, _, _ = verify_release(source, component)
    destination = cache / component["digest"].removeprefix("sha256:")
    cache.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        verify_release(destination, component)
        _runtime_permissions(destination)
        return destination
    # Keep downloaded-copy staging under the digest-locked Hub stage so an
    # interrupted subprocess is reclaimed on the next same-content installation.
    temporary_parent = source if source.parent == cache and source.name.startswith(
        ".hub-download-" + component["digest"].removeprefix("sha256:") + "-"
    ) else cache
    with tempfile.TemporaryDirectory(prefix=".uenv-install-", dir=temporary_parent) as temporary:
        stage = Path(temporary)
        for relative in [
            "manifest.json",
            *{ref["uri"] for ref in manifest["artifacts"] + manifest["schemas"]},
        ]:
            target = stage / _relative(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target)
        verify_release(stage, component)
        _runtime_permissions(stage)
        if not _commit_directory(stage, destination):
            verify_release(destination, component)
    return destination


def load_release(directory, component):
    """Load classes from the verified wheel in an isolated role process."""
    manifest, registry, wheel, bindings = verify_release(directory, component)
    declaration = {
        "id": manifest["id"],
        "version": manifest["version"],
        "entrypoints": manifest["entrypoints"],
        "models": bindings,
    }
    for key in ("required_tool_names", "runtime", "internet_access", "scoring_internet_access", "required_capabilities"):
        if key in manifest:
            declaration[key] = deepcopy(manifest[key])
    # Zip import avoids running setup hooks or .pth files at Worker startup.
    sys.path.insert(0, str(wheel))

    def symbol(reference):
        value = load_symbol(reference)
        filename = inspect.getfile(value)
        if not Path(filename).is_relative_to(wheel):
            # Shared SDK models are allowed; component classes must be in wheel.
            if not (
                isinstance(value, type)
                and issubclass(value, UEnvModel)
                and (value.__dict__.get("__schema_id__") or "").startswith(
                    "uenv://schemas/vnext/"
                )
            ):
                raise ValueError("PACKAGE_MODULE_ORIGIN_MISMATCH")
        return value

    package = {"directory": Path(directory), "declaration": declaration, "tools": {}}
    for entry, role in [
        ("dataset_adapter", "adapter"),
        ("environment", "environment"),
        ("scorer", "scorer"),
        ("evaluation", "evaluation"),
        ("agent", "agent"),
    ]:
        if entry in manifest["entrypoints"]:
            cls = symbol(manifest["entrypoints"][entry])
            if f"{cls.__module__}:{cls.__name__}" != manifest["entrypoints"][entry]:
                raise ValueError("PACKAGE_ENTRYPOINT_ALIAS")
            package[role] = cls
    for role, reference in bindings.items():
        if reference.startswith("uenv://schemas/vnext/"):
            if not role.endswith("_config") or reference not in registry.extensions:
                raise ValueError("INVALID_SHARED_CONFIG_SCHEMA")
            continue
        model = symbol(reference)
        identifier = package_schema_id(declaration, model)
        bind_schema(model, identifier)
        actual = model_json_schema(model, identifier)
        if registry.extensions.get(identifier) != actual:
            raise ValueError("PUBLISHED_MODEL_SCHEMA_MISMATCH")
        package[role + "_model"] = model
    expected = {
        role + "_config": identifier
        for role, identifier in manifest["config_schemas"].items()
    }
    if "task_schema" in manifest:
        expected["input"] = manifest["task_schema"]
    if "private_schema" in manifest:
        expected["private_data"] = manifest["private_schema"]
    for role, identifier in expected.items():
        model = package.get(role + "_model")
        if (
            model.__schema_id__
            if model
            else bindings.get(role, "uenv://schemas/vnext/EmptyConfig")
        ) != identifier:
            raise ValueError("PUBLISHED_MODEL_ROLE_MISMATCH")
    validate_author_package(package)
    from .tools import ToolDefinition

    for tool in manifest["provided_tools"]:
        definition = load_symbol(tool["entrypoint"])
        if tool.get("native"):
            if package_role(manifest) != "agent" or definition.native_factory is None:
                raise ValueError("INVALID_NATIVE_TOOL_EXPORT")
            definition = replace(definition, entrypoint=tool["entrypoint"])
        elif definition.native_factory is not None:
            raise ValueError("UNDECLARED_NATIVE_TOOL")
        module = sys.modules[tool["entrypoint"].split(":")[0]]
        if not Path(module.__file__).is_relative_to(wheel):
            raise ValueError("PACKAGE_TOOL_ORIGIN_MISMATCH")
        if (
            not isinstance(definition, ToolDefinition)
            or definition.entrypoint != tool["entrypoint"]
            or definition.execution_scope != tool["execution_scope"]
            or definition.description != tool["description"]
            or definition.companion != tool.get("companion")
            or definition.side_effect != tool["side_effect"]
            or list(definition.required_capabilities) != tool["required_capabilities"]
        ):
            raise ValueError("PUBLISHED_TOOL_MISMATCH")
        advertised = json.loads(
            (Path(directory) / _relative(tool["input_schema"]["uri"])).read_bytes()
        )
        advertised.pop("$id", None)
        actual_input = dict(definition.input_schema)
        actual_input.pop("$id", None)
        if advertised != actual_input:
            raise ValueError("PUBLISHED_TOOL_SCHEMA_MISMATCH")
        if definition.config_model is None:
            if tool["config_schema"] != "uenv://schemas/vnext/EmptyConfig":
                raise ValueError("PUBLISHED_TOOL_CONFIG_MISMATCH")
        else:
            identifier = package_schema_id(declaration, definition.config_model)
            if identifier != tool["config_schema"] or registry.extensions.get(
                identifier
            ) != model_json_schema(definition.config_model, identifier):
                raise ValueError("PUBLISHED_TOOL_CONFIG_MISMATCH")
        package["tools"][tool["entrypoint"].split(":")[1]] = definition
    return package


def package_catalog(directory, component):
    """Generate catalog metadata from verified files without importing code."""
    directory = Path(directory)
    manifest, _, _, _ = verify_release(directory, component)
    schemas = [
        json.loads((directory / _relative(r["uri"])).read_bytes())
        for r in manifest["schemas"]
    ]
    return manifest_catalog(manifest, component, schemas)


def manifest_catalog(manifest, component, schemas):
    """Describe a verified publication without importing its executable code."""
    roles = [r for r in ("environment", "scorer", "agent") if r in manifest["entrypoints"]]

    def entry(identity, roles, configs, capabilities):
        return {
            "component": deepcopy(identity),
            "roles": roles,
            "role_config_schemas": deepcopy(configs),
            "required_capabilities": capabilities,
            "task_schemas": [],
            "private_schemas": [],
            "tool": None,
            "requires_internet_access": False,
            "supports_internet_access": False,
        }

    components = []
    if roles:
        metadata = entry(
            component,
            roles,
            manifest["config_schemas"],
            manifest["required_capabilities"],
        )
        if "environment" in roles:
            metadata.update(
                task_schemas=[manifest["task_schema"]],
                private_schemas=[manifest["private_schema"]]
                if "private_schema" in manifest
                else [],
                requires_internet_access=manifest["internet_access"],
            )
            if "resource_prior" in manifest:
                metadata["resource_prior"] = deepcopy(manifest["resource_prior"])
        if "scoring_internet_access" in manifest:
            metadata["requires_scoring_internet_access"] = manifest["scoring_internet_access"]
        components.append(metadata)
    for tool in manifest["provided_tools"]:
        metadata = entry(
            {**tool["implementation"], "digest": component["digest"]},
            ["tool"],
            {"tool": tool["config_schema"]},
            tool["required_capabilities"],
        )
        metadata["tool"] = {
            "native_agent": deepcopy(component) if tool.get("native") else None,
            "execution_scope": tool["execution_scope"],
            "required_capabilities": tool["required_capabilities"],
        }
        components.append(metadata)
    profiles = (
        [
            {
                "agent": deepcopy(component),
                "required_names": manifest["required_tool_names"],
            }
        ]
        if "agent" in roles
        else []
    )
    return {"components": components, "schemas": schemas, "agent_profiles": profiles}


def merge_catalogs(*catalogs):
    """Merge installation fragments, rejecting conflicting immutable identities.

    Ordered identity maps keep lookup linear in the number of entries. They are
    only assembly indexes; returned metadata retains the existing catalog shape.
    """
    from .data_preparation import validate_dataset_releases
    maps = {key: {} for key in ("components", "schemas", "agent_profiles", "datasets")}
    for catalog in catalogs:
        if set(catalog) - maps.keys():
            raise ValueError("Unknown catalog section")
        for section, values in catalog.items():
            for value in values:
                if section == "schemas":
                    key = value["$id"]
                elif section == "datasets":
                    key = canonical_bytes(value["manifest"]["dataset"])
                else:
                    identity = value["component" if section == "components" else "agent"]
                    key = (identity["id"], identity["version"])
                prior = maps[section].get(key)
                if prior is not None:
                    if prior != value:
                        raise ValueError(f"Conflicting catalog identity: {section} {key}")
                    # The first occurrence is already an owned copy. Recopying
                    # the same immutable publication only discards that copy.
                    continue
                maps[section][key] = deepcopy(value)
    result = {key: list(values.values()) for key, values in maps.items()}
    registry = SchemaRegistry.bundled()
    for schema in result["schemas"]:
        registry.register(schema)
    for component in result["components"]:
        registry.validate("ResolvedComponent", component["component"])
    validate_dataset_releases(result["datasets"])
    return result
