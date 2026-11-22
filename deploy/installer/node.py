"""Plan, install and maintain an owned single-host UEnv deployment.

Run without --yes to review/confirm changes; --plan never modifies the host.
Service installation requires --cluster; program-only installation is explicit.
"""

from contextlib import contextmanager, ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

sys.dont_write_bytecode = True
from deploy.installer.state import read, atomic, write_json, safe_home, deployment_lock
from deploy.installer.configuration import configuration_changes, migrate_worker_configuration
from deploy.installer.release import release_directory, validate_release, main as install_program
from deploy.installer.release_files import file_digest, payload_files
from deploy.installer.topology import systemd_slice, registry_auth, service_auth

ROOT = Path(__file__).resolve().parents[2]
UNIT_DIRECTORY = Path("/etc/systemd/system")
COMMAND_DIRECTORY = Path("/usr/local/bin")


def run(command, **kwargs):
    return subprocess.run([str(arg) for arg in command], check=kwargs.pop("check", True), timeout=kwargs.pop("timeout", 300), **kwargs)


def roles_for(settings):
    if "roles" in settings:
        return settings["roles"]
    return ["worker"] if settings.get("mode") == "worker" else (["server", "worker"] if settings.get("hub_endpoint") else ["hub", "server", "worker"])


def unit_names(name, *, roles):
    return {role: f"uenv-{name}-{role}.service" for role in roles}


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode == 0


def check_unit_origin(unit):
    result = subprocess.run(["systemctl", "show", unit, "--property=FragmentPath,DropInPaths"],
                            capture_output=True, text=True, timeout=15)
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if properties.get("DropInPaths") or properties.get("FragmentPath") not in {None, "", str(UNIT_DIRECTORY / unit)}:
        raise ValueError(f"Service has an external unit or override: {unit}; retained")


def deployment_paths(source, home, settings):
    identity = file_digest(source / "SHA256SUMS")
    release = home / "releases" / identity[:20]
    extra = hashlib.sha256(json.dumps({"config_hashes": settings.get("config_hashes", {})}, sort_keys=True).encode()).hexdigest()[:12]
    generation = home / "generations" / (identity[:20] + "-" + extra)
    return identity, release, generation


def completed_install(release, settings, state, action):
    """Share install identity checks between planning and execution."""
    previous = state.get("active")
    if action != "install" or not previous:
        return False
    if previous["release"] != str(release) or previous.get("settings", state["settings"]) != settings:
        raise ValueError("Existing deployment differs; use an explicit upgrade/maintenance action")
    return state.get("current_step") == "complete"


def preflight(source, home, settings, state=None, action="install"):
    validate_release(source)
    if settings.get("client") and settings.get("publish_client_command", True):
        check_client_command(home)
    spec = read(source / "deployment.json")
    if spec.get("format") != 1 or spec.get("default_backend") != "process":
        raise ValueError("Unsupported deployment resource format")
    if not Path("/run/systemd/system").is_dir():
        raise ValueError("Full deployment requires systemd as the host service manager")
    if settings.get("systemd_slice") is not None:
        selected_slice = systemd_slice(settings["systemd_slice"])
        result = run(["systemctl", "show", selected_slice, "--property=LoadState", "--value"], capture_output=True, text=True)
        if result.stdout.strip() != "loaded":
            raise ValueError(f"Configured systemd slice is not installed: {selected_slice}")
    worker_enabled = "worker" in roles_for(settings)
    for auth in service_auth(settings.get("service_auth",{})).values():
        path=Path(auth)
        if not path.is_file() or path.is_symlink() or path.stat().st_mode & 0o077: raise ValueError("Service authentication file must exist and have private permissions")
    if worker_enabled:
        for key, path in registry_auth(settings.get("registry_auth", {})).items():
            if not (Path(path).is_dir() if key == "docker_config" else Path(path).is_file()):
                raise ValueError(f"Configured registry_auth.{key} path does not exist on this host")
        controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
        if not {"cpu", "memory", "pids"}.issubset(controllers):
            raise ValueError("cgroup v2 cpu,memory,pids controllers are required")
        launcher = Path(settings["bubblewrap"])
        if launcher.is_relative_to(home / "current"):
            launcher = source / launcher.relative_to(home / "current")
        if not launcher.is_file() or not os.access(launcher, os.X_OK):
            raise ValueError("Process launcher is missing or not executable; use the complete deployment release or check worker.yaml")
        run([launcher, "--version"], capture_output=True)
    if len(set(settings["ports"].values())) != len(settings["ports"]):
        raise ValueError("Deployment ports must be distinct")
    for role, port in settings["ports"].items():
        if not 1024 <= port <= 65535:
            raise ValueError("Use unprivileged ports in 1024..65535")
        if state and state.get("active") and (role == "metrics" or role in state["units"]):
            continue  # Existing owned listeners are verified by the report below.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
    for role, unit in unit_names(settings["name"], roles=roles_for(settings)).items():
        check_unit_origin(unit)
        path = UNIT_DIRECTORY / unit
        if path.exists() or path.is_symlink():
            expected = (state or {}).get("unit_hashes", {}).get(unit)
            if path.is_symlink() or not expected or file_digest(path) != expected:
                raise ValueError(f"Service name belongs to an existing or modified unit: {unit}")
    if settings.get("resource_capacity", {"cpu_cores": 1})["cpu_cores"] > (os.cpu_count() or 1):
        raise ValueError("Requested CPU exceeds host capacity")
    _, release, _ = deployment_paths(source, home, settings)
    if completed_install(release, settings, state or {}, action):
        # No new program, runtime or task allocation is created on this path.
        # Existing immutable configuration and service health still apply.
        check_configuration(state)
    else:
        memory = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                          if line.startswith("MemAvailable:"))) * 1024
        control = control_resources(source, settings) if worker_enabled else {"memory_bytes": 1073741824}
        if memory < settings.get("resource_capacity", {}).get("memory_bytes", 0) + control["memory_bytes"]:
            raise ValueError(f"Available memory cannot cover Worker capacity plus {control['memory_bytes'] / 2**30:.1f} GiB for control services; free memory or reduce worker.yaml capacity/resource_capacity.memory_bytes")
        target = home
        while not target.exists():
            target = target.parent
        rootfs_bytes = 0
        if worker_enabled:
            with tarfile.open(source / "runtime/rootfs.tar.gz") as archive:
                rootfs_bytes = sum(member.size for member in archive if member.isfile())
        payload_bytes = sum(path.stat().st_size for path in payload_files(source).values())
        # Account for program installation, venv wheels, temporary/extracted rootfs
        # and the declared task disk allocation on the target filesystem.
        required_disk = payload_bytes * 2 + rootfs_bytes * 2 + settings.get("resource_capacity", {}).get("disk_bytes", 0)
        if shutil.disk_usage(target).free < required_disk:
            raise ValueError(f"Insufficient free space at {target}: need at least {required_disk / 2**30:.1f} GiB for installation and configured task capacity")
    if worker_enabled and file_digest(source / "runtime/rootfs.tar.gz") != spec["rootfs_sha256"]:
        raise ValueError("Default runtime digest mismatch")
    return spec


def check_component_sources(components, home, settings):
    # External publication paths are immutable inputs, just like release bytes.
    for entries in components.values():
        for entry in entries:
            source = entry.get("source")
            if not source or (not Path(source).is_absolute() and Path(source).parts[0] == "current"):
                continue
            directory = str((home / source).resolve(strict=True))
            files = payload_files(directory)
            if not files:
                raise ValueError("Component publication directory is empty or missing")
            fingerprint = hashlib.sha256(json.dumps({name: file_digest(path) for name, path in sorted(files.items())}, sort_keys=True).encode()).hexdigest()
            saved = settings.setdefault("component_source_digests", {})
            if directory in saved and saved[directory] != fingerprint:
                raise ValueError("Previously installed component publication changed; use a new immutable directory")
            saved[directory] = fingerprint


def ensure_identity(name):
    import pwd
    try:
        entry = pwd.getpwnam(name)
        if entry.pw_uid == 0 or entry.pw_shell not in {"/usr/sbin/nologin", "/bin/false"}:
            raise ValueError(f"Existing account is not a dedicated service identity: {name}")
    except KeyError:
        run(["useradd", "--system", "--user-group", "--no-create-home", "--shell", "/usr/sbin/nologin", name])
        entry = pwd.getpwnam(name)
    return entry.pw_uid, entry.pw_gid


def own(path, identity, mode):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Refuse ownership change through a symlink")
    os.chown(path, *identity)
    path.chmod(mode)


def content_entry(release):
    """Resolve content operations in the release being maintained, including rollback targets."""
    current = release / "deploy/installer/content.py"
    legacy = release / "scripts/deployment_content.py"
    # Existing releases are immutable. Keep their entry usable during upgrade,
    # rollback and uninstall; new releases only ship the deployment package.
    return legacy if not current.is_file() and legacy.is_file() else current


def content(release, operation, request, *, env=None):
    python = release / "venv/bin/python"
    completed = run([python if python.is_file() else sys.executable, "-I", "-B", content_entry(release), operation],
                    input=json.dumps(request), capture_output=True, text=True, timeout=600, env=env)
    return json.loads(completed.stdout)


def configuration_directory(release, settings):
    return Path(settings["config_dir"]) if settings.get("config_dir") else release / "deploy/config"


def configuration_tls_directory(release, settings):
    directory = configuration_directory(release, settings)
    if not (directory / "tls").exists() and directory.name == "config" and directory.resolve().parent.parent.name == "generations":
        return directory.resolve().parent / "tls"
    return directory / "tls"


def load_configurations(release, settings):
    directory = configuration_directory(release, settings)
    roles = roles_for(settings)
    values = content(release, "configurations", {"directory": str(directory), "roles": roles})
    hashes = {role + ".yaml": file_digest(directory / (role + ".yaml")) for role in roles}
    if settings.get("cluster"):
        for path in sorted(configuration_tls_directory(release, settings).rglob("*")):
            if path.is_file(): hashes["tls/" + path.relative_to(configuration_tls_directory(release, settings)).as_posix()] = file_digest(path)
    if settings.get("config_hashes") and settings["config_hashes"] != hashes:
        raise ValueError("YAML changed after deployment planning; repeat the command to review it")
    return values, hashes


def configuration_settings(release, home, settings):
    values, hashes = load_configurations(release, {**settings, "config_hashes": {}})
    roles = roles_for(settings)
    ports = {}
    settings["config_hashes"] = hashes
    if "worker" in roles:
        worker = values["worker"]
        check_component_sources(worker["components"], home, settings)
        capacity = worker["resource_capacity"]
        for key in ("cpu_cores", "memory_bytes", "process_limit"):
            value = capacity[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0 or (key != "cpu_cores" and type(value) is not int):
                raise ValueError(f"Invalid worker.yaml resource_capacity.{key}")
        if "components" not in worker or any(key in worker for key in ("catalog",)):
            raise ValueError("worker.yaml must declare components, not an installation index")
        runtime = worker["runtime"]
        preparation_ms = runtime.get("preparation", {}).get("total_timeout_ms", 21_600_000)
        if type(preparation_ms) is not int or preparation_ms <= 0:
            raise ValueError("Invalid worker.yaml runtime.preparation.total_timeout_ms")
        settings["worker_preparation_timeout_ms"] = preparation_ms
        profile_id = runtime.get("default_process_profile")
        profile = runtime["process_profiles"].get(profile_id)
        if runtime["process_profiles"] or profile_id is not None:
            if profile is None:
                raise ValueError("worker.yaml must select an installed default_process_profile")
        else:
            # Container backends also declare the launcher for isolated role
            # processes; they do not require a native task environment.
            profile = runtime.get("docker") or runtime.get("podman")
            if profile is None:
                raise ValueError("worker.yaml must configure an execution backend")
        # Discard old command-line-derived journal fields during maintenance.
        for key in ("cpu", "memory_gib", "disk_gib", "process_limit"):
            settings.pop(key, None)
        settings.update(resource_capacity=dict(capacity), worker_capacity=worker["capacity"],
                        bubblewrap=str(home / profile["bubblewrap"]), config_hashes=hashes)
        ports["worker"] = int(worker["listen"].rsplit(":", 1)[1])
    if "server" in roles:
        server = values["server"]
        ports["server"] = int(server["listen"].rsplit(":", 1)[1])
        if server.get("metrics"):
            ports["metrics"] = int(server["metrics"]["listen"].rsplit(":", 1)[1])
        if settings.get("hub_endpoint") and server["metadata"]["hub"]["endpoint"].rstrip("/") != settings["hub_endpoint"].rstrip("/"):
            raise ValueError("server.yaml metadata.hub.endpoint must match the selected Hub")
    if "hub" in roles:
        hub = values["hub"]
        if not hub["database"]["url"].startswith("sqlite://") or "?" in hub["database"]["url"]:
            raise ValueError("Managed Hub requires a sqlite:// file URL without query parameters")
        ports["hub"] = hub["server"]["port"]
    if "worker" in roles and "server" in roles and values["worker"]["epoch"] != values["server"]["epoch"]:
        raise ValueError("Worker epoch must match Server epoch")
    if "roles" not in settings and settings.get("mode") != "worker":
        server, worker, hub = values["server"], values["worker"], values.get("hub")
        expected = settings.get("hub_endpoint") or f"http://127.0.0.1:{hub['server']['port']}"
        if server["metadata"]["hub"]["endpoint"].rstrip("/") != expected.rstrip("/"):
            raise ValueError("server.yaml metadata.hub.endpoint must match the selected Hub")
        if worker["server_endpoint"] != f"http://127.0.0.1:{ports['server']}" or worker["endpoint"] != f"http://127.0.0.1:{ports['worker']}":
            raise ValueError("Local deployment endpoints must match loopback listeners")
        if server["listen"] != f"127.0.0.1:{ports['server']}" or worker["listen"] != f"127.0.0.1:{ports['worker']}" or (hub and hub["server"]["host"] != "127.0.0.1"):
            raise ValueError("The automatic local profile uses loopback listeners")
    settings["ports"] = ports
    return values


def owned_path(home, value, directory):
    path = home / value
    base = home / directory
    if path.resolve() != path or base.resolve() != base or not path.is_relative_to(base) or path == base:
        raise ValueError(f"Automatic deployment can only prepare files under {directory}")
    return path


def copy_secret(source, destination):
    if destination.is_symlink():
        raise ValueError("Credential path is a symlink")
    if destination.exists():
        if destination.read_bytes() != source or destination.stat().st_mode & 0o077:
            raise ValueError("Existing credential differs or is not private; retained")
    else:
        atomic(destination, source)


def register_model_credential(home, reference, secret):
    """Update only the installed credential store; preserve keys and ownership."""
    if (not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", reference)
            or not isinstance(secret, str) or not 1 <= len(secret) <= 16384
            or any(c in secret for c in "\r\n\0")):
        raise ValueError("INVALID_MODEL_CREDENTIAL")
    with deployment_lock(home):
        state = read(home / "deployment-state.json")
        check_units(state)
        check_configuration(state)
        release = Path(state["active"]["release"])
        values = content(release, "configurations", {"directory": str(home / "config"), "roles": ["worker"]})
        configured = values["worker"]["runtime"].get("model_credentials_file")
        if not configured:
            raise ValueError("MODEL_CREDENTIALS_NOT_CONFIGURED")
        path = owned_path(home, configured, "credentials")
        info = path.stat()
        if not path.is_file() or info.st_size > 1024 * 1024 or info.st_mode & 0o077:
            raise ValueError("MODEL_CREDENTIAL_STORE_NOT_PRIVATE")
        values = read(path)
        if not isinstance(values, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in values.items()):
            raise ValueError("INVALID_MODEL_CREDENTIAL_STORE")
        if reference in values and values[reference] != secret:
            raise ValueError("CREDENTIAL_REFERENCE_CONFLICT")
        if reference not in values:
            values[reference] = secret
            write_json(path, values)
            own(path, (info.st_uid, info.st_gid), 0o600)
        return {"credential_ref": reference, "present": True}


def prepare_model_credentials(home, worker, identity):
    value = worker["runtime"].get("model_credentials_file")
    if not value:
        return
    path = home / value
    # Only installer-owned storage is initialized. Explicit external files stay
    # under administrator control, as before.
    if not path.is_relative_to(home / "credentials"):
        return
    path = owned_path(home, value, "credentials")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    own(path.parent, identity, 0o700)
    if path.exists():
        if not path.is_file():
            raise ValueError("Model credentials must be a regular file")
    else:
        atomic(path, "{}\n")
    # Never replace existing keys during retry, upgrade or configuration refresh.
    own(path, identity, 0o600)


def prepare_generation_access(home, generation, expected_configuration_hashes, *, apply=True):
    """Allow role traversal of verified shared ancestors, never private contents."""
    import stat

    home, generation = Path(home), Path(generation)
    if (not home.is_absolute() or home.is_symlink() or home.resolve(strict=True) != home
            or generation.is_symlink() or generation.resolve(strict=True) != generation
            or generation.parent != home / "generations"):
        raise ValueError("Invalid owned configuration generation")
    ancestors = [home, home / "releases", home / "generations", generation,
                 generation / "config", generation / "tls"]
    for path in ancestors:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Configuration ancestor differs")
    for directory in (generation / "config", generation / "tls"):
        for path in directory.rglob("*"):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError("Configuration generation has an unsafe path")
    if (not expected_configuration_hashes
            or configuration_hashes(generation) != expected_configuration_hashes):
        raise ValueError("Configuration generation bytes differ")
    paths = [path for path in ancestors if path.exists()]
    changes = sum(stat.S_IMODE(path.stat().st_mode) & 0o011 != 0o011 for path in paths)
    if apply:
        for path in paths:
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o011)
    return {"generation": str(generation), "verified_configuration_files": len(expected_configuration_hashes),
            "ancestor_mode_changes": changes, "private_files_unchanged": True, "applied": apply}


def build_configuration(home, release, generation, settings, identities):
    configs, hashes = load_configurations(release, settings)
    cfg = generation / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    # Install the selected files byte-for-byte, preserving comments and values.
    for role in configs:
        source = configuration_directory(release, settings) / (role + ".yaml")
        payload = source.read_bytes()
        if hashlib.sha256(payload).hexdigest() != hashes[role + ".yaml"]:
            raise ValueError("YAML changed during installation")
        if role == "worker":
            migrated = migrate_worker_configuration(configs[role])
            if migrated != configs[role]:
                from deploy.installer.content import yaml
                # Original input remains untouched and the new generation keeps
                # a private recovery copy beside its converted configuration.
                atomic(cfg / (source.name + ".before-preparation-migration"), payload)
                own(cfg / (source.name + ".before-preparation-migration"), identities.get(role, (0, 0)), 0o600)
                payload = yaml.safe_dump(migrated, sort_keys=False).encode("utf-8")
                configs[role] = migrated
        atomic(cfg / source.name, payload)
        own(cfg / source.name, identities.get(role, (0, 0)), 0o600)
    connection = settings.get("client")
    if connection is not None:
        # This is a deployment-owned projection, covered by configuration hashes.
        # User-authored remote profiles are separate files and are never rewritten.
        if not isinstance(connection, dict) or set(connection) != {"server", "hub"}:
            raise ValueError("Deployment client settings require server and hub")
        from deploy.installer.content import yaml
        atomic(cfg / "client.yaml", yaml.safe_dump(connection, sort_keys=False), 0o644)
        pointer = release / "venv/uenv-client.yaml"
        target = home / "config/client.yaml"
        if pointer.is_symlink() and pointer.readlink() == target:
            pass
        elif pointer.exists() or pointer.is_symlink():
            raise ValueError("Existing client configuration pointer retained")
        else:
            pointer.symlink_to(target)
    worker = configs.get("worker")
    if worker:
        prepare_model_credentials(home, worker, identities.get("worker", (0, 0)))
    if worker and settings.get("mode") == "worker" and worker.get("tls"):
        credentials = home / "credentials"
        if credentials.resolve() != credentials:
            raise ValueError("Credential directory has a symlink ancestor")
        credentials.mkdir(mode=0o711, exist_ok=True)
        directory = credentials / "worker"
        if directory.resolve() != directory:
            raise ValueError("Credential directory is a symlink")
        directory.mkdir(mode=0o700, exist_ok=True)
        tls_files = settings.get("tls_files", {})
        for key in ("certificate", "private_key"):
            destination = owned_path(home, worker["tls"][key], "credentials/worker")
            copy_secret(Path(tls_files[key]).read_bytes(), destination)
            tls_files[key] = str(destination)
    if "server" in configs:
        metadata = configs["server"]["metadata"]
        cache = owned_path(home, metadata["hub"]["cache"], "state/server")
        cache.mkdir(parents=True, exist_ok=True)
        own(cache, identities["server"], 0o700)
    if settings.get("cluster"):
        for role in configs:
            for name in ("ca.crt", "certificate.pem", "private-key.pem"):
                source = configuration_tls_directory(release, settings) / role / name
                if source.is_file():
                    target = generation / "tls" / role / name
                    atomic(target, source.read_bytes())
                    own(target.parent, identities.get(role, (0, 0)), 0o700)
                    own(target, identities.get(role, (0, 0)), 0o600)
        # Installed Bridge and SDK clients use the same public trust root.
        ca = configuration_tls_directory(release, settings) / next(iter(configs)) / 'ca.crt'
        if ca.is_file():
            atomic(release / 'venv/uenv-ca.crt', ca.read_bytes(), 0o644)
    for role, config in configs.items():
        paths = [config["database"], config["files"]] if role != "hub" else [config["database"]["url"].removeprefix("sqlite://"), config["packages"]["artifact_dir"]]
        for value in paths:
            path = owned_path(home, value, "state/" + role)
            directory = path.parent if value == paths[0] else path
            directory.mkdir(parents=True, exist_ok=True)
            own(directory, identities.get(role, (0, 0)), 0o700)
    prepare_generation_access(home, generation, configuration_hashes(generation))


def probe_configuration(home, release, generation, settings):
    config = migrate_worker_configuration(load_configurations(release, settings)[0]["worker"])
    def candidate(value):
        # Probe the staged generation before moving the active installation links.
        path = Path(value)
        if not path.is_absolute() and path.parts[0] in {"current", "config"}:
            base = release if path.parts[0] == "current" else generation / "config"
            return str(base.joinpath(*path.parts[1:]))
        return str(home / path)
    from deploy.installer.content import selected_components
    config["components"] = selected_components(release, config["components"], home)
    runtime = config["runtime"]
    for key in ("python", "platform_rootfs"):
        if runtime.get(key): runtime[key] = candidate(runtime[key])
    for profile in runtime.get("process_profiles", {}).values():
        profile["rootfs"] = candidate(profile["rootfs"])
        profile["bubblewrap"] = candidate(profile["bubblewrap"])
    for name in ("docker", "podman"):
        if runtime.get(name):
            runtime[name]["bubblewrap"] = candidate(runtime[name]["bubblewrap"])
    return json.dumps(config)


def control_resources_command(release, settings):
    return [str(Path(release) / "bin/uenv-worker"), "--control-resources",
            str(settings["worker_capacity"]), str(settings["resource_capacity"]["disk_bytes"])]


def control_resources(release, settings, *, remote=None):
    # The Worker owns this rule; preflight asks the exact binary being installed.
    argv = control_resources_command(release, settings)
    output = remote.run(argv, timeout=10) if remote else run(
        argv, text=True, capture_output=True, timeout=10).stdout
    value = json.loads(output)
    import math
    for field in ("cpu_cores", "memory_bytes", "process_limit"):
        number = value.get(field)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or number <= 0:
            raise ValueError("Invalid Worker control resource budget: " + field)
        if field != "cpu_cores" and not isinstance(number, int):
            raise ValueError("Non-integer Worker control resource budget: " + field)
    return value


def registry_environment(settings):
    """Use the same explicit Engine client paths in units, probes and checks."""
    names = {"docker_config": "DOCKER_CONFIG", "podman_auth_file": "REGISTRY_AUTH_FILE"}
    return {names[key]: path for key, path in registry_auth(settings.get("registry_auth", {})).items()}


def systemd_environment(name, value):
    # Environment= uses systemd quoting (no shell); %% preserves literal path
    # specifiers. JSON's string escaping covers quotes and backslashes here.
    return "Environment=" + json.dumps(name + "=" + value.replace("%", "%%"), ensure_ascii=False)


def render_units(home, release, generation, settings, identities):
    units = {}
    for role, name in unit_names(settings["name"], roles=roles_for(settings)).items():
        text = (release / "deploy/systemd" / f"uenv-{role}.service").read_text()
        text = re.sub(r"(?m)^StateDirectory=.*\n", "", text)
        text = re.sub(r"(?m)^EnvironmentFile=.*\n", "", text)
        text = text.replace("/opt/uenv/current", str(home / "current"))
        text = text.replace("/etc/uenv", str(home / "config"))
        text = text.replace(f"/var/lib/uenv/{role}", str(home / "state" / role))
        if role != "worker":
            user = f"uenv-{settings['name']}-{role}"
            text = text.replace("User=uenv", "User=" + user).replace("Group=uenv", "Group=" + user)
        else:
            # Preserve the budget argument in units so rollback can start older
            # Workers; current Workers derive their live quota from worker.yaml.
            text = text.replace("--config " + str(home / "config/worker.yaml"),
                "--config " + str(home / "config/worker.yaml") + " --delegate-cgroup '" + json.dumps(control_resources(release, settings), separators=(',', ':')) + "'")
            text = text.replace("[Service]", "[Service]\nDelegate=cpu memory pids io")
            for key, value in registry_environment(settings).items():
                text = text.replace("[Service]", "[Service]\n" + systemd_environment(key, value))
        if settings.get("systemd_slice") is not None:
            text = text.replace("[Service]", "[Service]\nSlice=" + systemd_slice(settings["systemd_slice"]))
        text = text.replace("[Service]", "[Service]\nEnvironment=UENV_INSTALL_ROOT=" + str(home))
        if settings.get("cluster") and (generation / "tls" / role / "ca.crt").is_file():
            text = text.replace("[Service]", "[Service]\nEnvironment=UENV_CA_CERT=" + str(generation / "tls" / role / "ca.crt"))
        auth=service_auth(settings.get("service_auth",{})).get(role)
        if auth:
            text=text.replace("[Service]","[Service]\n"+systemd_environment("UENV_SERVICE_AUTH_FILE",auth))
        units[name] = text
    return units


def switch_link(path, target):
    if path.exists() and not path.is_symlink():
        raise ValueError(f"Refuse replacing a real directory: {path}")
    temporary = path.parent / (".link-" + secrets.token_hex(8))
    temporary.symlink_to(target)
    os.replace(temporary, path)


def wait_for(check, timeout=90):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            last = type(error).__name__
        time.sleep(1)
    raise TimeoutError(f"Deployment health check timed out ({last}); inspect owned service logs")


def worker_config_path(home):
    return home / "config/worker.yaml"


def check_services(home, state):
    if state.get("configuration_update"):
        raise ValueError("Configuration update is incomplete; inspect its recorded backup")
    check_configuration(state)
    report = check_roles(home, state)
    if {"server", "worker"}.issubset(state["units"]):
        release = Path(state["active"]["release"])
        server = content(release, "configurations", {"directory": str(home / "config"), "roles": ["server"]})["server"]
        verified = report["verified_worker"]
        content(release, "workers", {"metrics": server["metrics"]["listen"],
                "expected": {verified["worker_id"]: verified}}, env=role_environment(home, state, "server"))
    return report


def reconcile_local_hub(home, state):
    """Publish this node's selections only when it owns both Hub and Worker."""
    if not {"hub", "worker"}.issubset(state["units"]):
        return
    release = Path(state["active"]["release"])
    configs = content(release, "configurations", {"directory": str(home / "config"), "roles": ["worker", "hub"]})
    endpoint = state["settings"].get("hub_endpoint") or f"http://127.0.0.1:{configs['hub']['server']['port']}"
    wait_for(lambda: check_roles(home, state, ["hub"]))
    content(release, "hub", {"release": str(release), "endpoint": endpoint,
        "publish": True, "components": configs["worker"]["components"], "installation_root": str(home)},
        env=role_environment(home, state, "hub"))


def check_units(state):
    for unit, digest in state["unit_hashes"].items():
        check_unit_origin(unit)
        path = UNIT_DIRECTORY / unit
        if path.is_symlink() or file_digest(path) != digest:
            raise ValueError(f"Owned service was modified: {unit}; preserve and reconcile it first")


def legacy_configuration_digest(path):
    from deploy.installer.content import yaml
    value = yaml.safe_load(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("Worker configuration must be a mapping")
    value.pop("components", None)
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def check_configuration(state):
    for filename, digest in state.get("configuration_hashes", {}).items():
        path = Path(filename)
        if path.is_symlink() or not path.is_file() or (file_digest(path) != digest and not (path.name == "worker.yaml" and legacy_configuration_digest(path) == digest)):
            raise ValueError(f"User-modified configuration retained: {filename}. Reconcile it before automated maintenance.")


def configuration_hashes(generation):
    return {str(p): file_digest(p) for directory in ('config', 'tls')
            for p in (generation / directory).rglob('*') if p.is_file()}


def quiesce(home, state, selected=None):
    """Wait for Worker shutdown before stopping its control services."""
    check_units(state)
    selected = set(state["units"] if selected is None else selected)
    for role in ("worker", "server", "hub"):
        if role in selected and role in state["units"] and state["units"][role] in state["unit_hashes"]:
            # The Worker owns drain, task completion and acknowledged result
            # delivery. Its systemd unit never kills tasks on a stop timeout.
            run(["systemctl", "stop", state["units"][role]], timeout=None if role == "worker" else 300)


def backup_state(home, state):
    destination = home / "backups" / (time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4))
    destination.mkdir(parents=True, mode=0o700)
    write_json(destination / "deployment.json", state)
    shutil.copytree(home / "config", destination / "config")
    release = Path(state["active"]["release"]) if state.get("active") else ROOT
    configs = content(release, "configurations", {"directory": str(home / "config"), "roles": list(state["units"])})
    for role, config in configs.items():
        value = config["database"]["url"].removeprefix("sqlite://").split("?", 1)[0] if role == "hub" else config["database"]
        source = home / value
        if source.exists():
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as db, sqlite3.connect(destination / (role + ".db")) as output:
                db.backup(output)
                if output.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Database backup failed integrity check")
    return str(destination)


def remove_owned_programs(home, state, *, inspect_only=False):
    """Remove only journaled programs/runtime caches after confirmed service drain.

    Configurations, credentials, database/files storage and experiments are never
    inside these targets. Mounts and active process references block removal.
    """
    targets = [Path(p) for p in state.get("owned_releases", [])]
    targets += [Path(p) / "rootfs" for p in state.get("owned_generations", [])]
    targets = [p for p in targets if p.exists()]
    for target in targets:
        if target.is_symlink() or target.resolve() != target or not (
                target.parent == home / "releases" or target.parent.parent == home / "generations"):
            raise ValueError("Uninstall target is outside owned deployment programs")

    def inside(value):
        value = value.removesuffix(" (deleted)")
        return any(value == str(p) or value.startswith(str(p) + '/') for p in targets)

    namespaces = set()
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            for link in [process / 'exe', process / 'cwd', *list((process / 'fd').iterdir())]:
                try:
                    if inside(os.readlink(link)):
                        raise ValueError("Program/runtime still used by a process; retained")
                except FileNotFoundError:
                    pass
            for line in (process / 'maps').read_text().splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6 and inside(fields[5]):
                    raise ValueError("Program/runtime is mapped by a process; retained")
            namespace = os.readlink(process / 'ns/mnt')
            if namespace not in namespaces:
                namespaces.add(namespace)
                for line in (process / 'mountinfo').read_text().splitlines():
                    fields = line.split()
                    if inside(fields[3]) or inside(fields[4]):
                        raise ValueError("Program/runtime has live mounts; retained")
        except (FileNotFoundError, ProcessLookupError):
            pass
    if inspect_only:
        return
    for target in targets:
        shutil.rmtree(target)
    remove_client_command(home)
    current = home / 'current'
    if current.is_symlink() and str(current.readlink()) in state.get('owned_releases', []):
        current.unlink()


def start_services(state):
    run(["systemctl", "daemon-reload"])
    for role in ("hub", "server", "worker"):
        if role in state["units"]:
            run(["systemctl", "enable", "--now", state["units"][role]])


def worker_startup_timeout(settings):
    # Worker startup includes SDK archive transfer/integrity verification before
    # its backend probe/prewarm. Respect the declared preparation budget, with
    # the existing four-minute allowance for bounded isolation/import probes.
    # The default matches Worker PreparationSettings::default (six hours).
    milliseconds = settings.get("worker_preparation_timeout_ms", 21_600_000)
    if type(milliseconds) is not int or milliseconds <= 0:
        raise ValueError("Invalid Worker preparation timeout")
    return (milliseconds + 999) // 1000 + 240


def prepare_worker(home, release, generation, settings):
    worker_settings = load_configurations(release, settings)[0]["worker"]
    owned_path(home, worker_settings["runtime"]["session_directory"], "state/worker").mkdir(mode=0o700, parents=True, exist_ok=True)
    probe_unit = f"uenv-{settings['name']}-probe-{secrets.token_hex(4)}"
    slice_arguments = []
    if settings.get("systemd_slice") is not None:
        slice_arguments = ["--slice", systemd_slice(settings["systemd_slice"])]
    role_env = role_environment(home, {"settings": settings, "active": {"generation": str(generation)}}, "worker")
    probe_names = {*registry_environment(settings), "UENV_CA_CERT", "UENV_SERVICE_AUTH_FILE"}
    auth_arguments = ["--setenv=" + key + "=" + role_env[key] for key in sorted(probe_names) if key in role_env]
    try:
        probe = run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit", probe_unit,
            *slice_arguments, *auth_arguments,
            "--property=Delegate=cpu memory pids io", "--setenv=UENV_INSTALL_ROOT=" + str(home), release / "bin/uenv-worker", "--config", "-",
            "--delegate-cgroup", json.dumps(control_resources(release, settings)), "--probe-runtime"], input=probe_configuration(home, release, generation, settings), text=True, capture_output=True, timeout=worker_startup_timeout(settings))
    except BaseException as error:
        # Killing systemd-run does not stop the service and its descendants.
        # Stop only this invocation's unit; --collect may already have removed it.
        run(["systemctl", "stop", probe_unit], check=False, capture_output=True, timeout=30)
        atomic(generation / "probe.stderr", getattr(error, "stderr", None) or b"")
        raise
    probe_report = json.loads(probe.stdout)
    write_json(generation / "probe.json", probe_report, 0o644)
    return probe_report


def deploy(source, home, settings, state, action, *, prepare_only=False):
    deferred_worker = prepare_only or settings.get('cluster', False)
    identity, release, generation = deployment_paths(source, home, settings)
    previous = json.loads(json.dumps(state.get("active")))
    if previous:
        previous.setdefault("settings", json.loads(json.dumps(state["settings"])))
    if previous:
        check_configuration(state)
    state_path = home / "deployment-state.json"

    if prepare_only and state.get("current_step") in {"prepared", "complete"} and (state.get("active") or {}).get("release") == str(release):
        if state["active"]["settings"] != settings:
            raise ValueError("Prepared node configuration changed; explicit maintenance required")
        check_configuration(state)
        check_units(state)
        return
    if completed_install(release, settings, state, action):
        report = read(home / "report.json") if (home / "report.json").is_file() else {}
        report.update(check_services(home, state))
        write_json(home / "report.json", report, 0o644)
        state["current_step"] = "complete"
        write_json(state_path, state)
        return

    def step(name, function):
        state["current_step"] = name
        write_json(state_path, state)
        print("STEP", name, flush=True)
        result = function()
        state.setdefault("completed", {})[name] = True
        write_json(state_path, state)
        return result

    def programs():
        if not (release / "INSTALLATION_COMPLETE").is_file():
            release.parent.mkdir(parents=True, exist_ok=True)
            install_program(["--bundle", str(source), "--prefix", str(release), *(["--resume"] if release.exists() else [])])
        if (release / ".INSTALL_SOURCE").read_text() != identity:
            raise ValueError("Installed release fingerprint differs")
    step("programs", programs)
    state["owned_releases"] = sorted(set(state.get("owned_releases", [])) | {str(release)})
    state["owned_generations"] = sorted(set(state.get("owned_generations", [])) | {str(generation)})
    write_json(state_path, state)
    identities = {role: ensure_identity(f"uenv-{settings['name']}-{role}") for role in roles_for(settings) if role != "worker"}
    generation.mkdir(parents=True, exist_ok=True)
    def runtime():
        if not (generation / "rootfs").exists():
            with release_directory(release / "runtime/rootfs.tar.gz") as rootfs:
                # Atomic publication of a fully extracted runtime. No mounts are involved.
                temporary = generation / (".rootfs-" + secrets.token_hex(8))
                shutil.copytree(rootfs, temporary)
                os.rename(temporary, generation / "rootfs")
    if "worker" in roles_for(settings):
        step("runtime", runtime)
    step("configuration", lambda: build_configuration(home, release, generation, settings, identities))
    worker_settings = load_configurations(release, settings)[0].get("worker")
    probe_report = {}
    if "server" in roles_for(settings):
        run([release / "bin/uenv-server", "--config", generation / "config/server.yaml", "--check-config"], env={**os.environ, "UENV_INSTALL_ROOT": str(home)})
    if worker_settings and not deferred_worker:
        probe_report = prepare_worker(home, release, generation, settings)
    write_json(generation / "probe.json", probe_report, 0o644)
    if previous:
        old_spec = read(Path(previous["release"]) / "deployment.json")
        new_spec = read(release / "deployment.json")
        if old_spec["data_schema"] not in new_spec["compatible_data_schemas"]:
            raise ValueError("Upgrade data schema compatibility is not declared; services unchanged")
    old_units = dict(state.get("units", {}))
    old_hashes = dict(state.get("unit_hashes", {}))
    old_previous = state.get("previous")
    old_unit_files = {unit: (UNIT_DIRECTORY / unit).read_bytes() for unit in old_hashes}
    attempted_units = {}
    new_services_started = False
    try:
        if previous:
            step("drain", lambda: quiesce(home, state))
            state["last_backup"] = step("backup", lambda: backup_state(home, state))
        units = render_units(home, release, generation, settings, identities)
        state["units"] = unit_names(settings["name"], roles=roles_for(settings))
        for unit, text in units.items():
            path = UNIT_DIRECTORY / unit
            if path.exists() and file_digest(path) != state.get("unit_hashes", {}).get(unit):
                raise ValueError("Service unit changed since preflight")
            attempted_units[unit] = text.encode()
            atomic(path, text, 0o644)
            state.setdefault("unit_hashes", {})[unit] = file_digest(path)
            write_json(state_path, state)
        switch_link(home / "current", release)
        switch_link(home / "config", generation / "config")
        state["settings"] = settings
        state["previous"] = previous
        state["active"] = {"release": str(release), "generation": str(generation),
                           "settings": json.loads(json.dumps(settings))}
        state["configuration_hashes"] = configuration_hashes(generation)
        write_json(state_path, state)
        if prepare_only:
            run(["systemctl", "daemon-reload"])
            # Preparation belongs to this generation, including after uninstall.
            state["worker_prepared"] = False
            state.pop("uninstalled", None)
            state.pop("failure", None)
            state["current_step"] = "prepared"
            write_json(state_path, state)
            return
        new_services_started = True
        state["worker_prepared"] = bool(worker_settings and not deferred_worker)
        run(["systemctl", "daemon-reload"])
        for role in ("hub", "server", "worker"):
            if role in state["units"]:
                activate_role(home, state, role)
                if role == "hub":
                    reconcile_local_hub(home, state)
        activate_role(home, state, "complete")
        state.pop("failure", None)
        state.pop("uninstalled", None)
        write_json(state_path, state)
    except BaseException:
        if previous:
            if new_services_started:
                quiesce(home, state)
                # Startup can migrate persisted data before a later health check fails.
                # Never start an older binary against a schema it cannot read.
                if new_spec["data_schema"] not in old_spec["compatible_data_schemas"]:
                    write_json(state_path, state)
                    raise RuntimeError(
                        "Upgrade requires recovery: services stopped; keep the new release "
                        "and retry after fixing the failure, or explicitly restore database "
                        "backup " + str(state.get("last_backup")) + " before restoring old programs"
                    )
            # Restore unit contents as well as links: units contain release paths.
            for unit, payload in old_unit_files.items():
                current = (UNIT_DIRECTORY / unit).read_bytes()
                if current != payload:
                    if current != attempted_units.get(unit):
                        raise ValueError(f"Service unit modified during maintenance; retained: {unit}")
                    atomic(UNIT_DIRECTORY / unit, payload, 0o644)
            for unit in set(state.get("unit_hashes", {})) - set(old_hashes):
                path = UNIT_DIRECTORY / unit
                if path.exists() and path.read_bytes() != attempted_units.get(unit):
                    raise ValueError(f"Service unit modified during maintenance; retained: {unit}")
                path.unlink(missing_ok=True)
            state["units"], state["unit_hashes"] = old_units, old_hashes
            for link, target in ((home / "current", Path(previous["release"])),
                                 (home / "config", Path(previous["generation"]) / "config")):
                if not link.is_symlink() or link.resolve() != target.resolve():
                    switch_link(link, target)
            state["active"] = previous
            if old_previous is None:
                state.pop("previous", None)
            else:
                state["previous"] = old_previous
            state["settings"] = previous["settings"]
            state["configuration_hashes"] = configuration_hashes(Path(previous["generation"]))
            start_services(state)
            if new_services_started:
                reconcile_local_hub(home, state)
            write_json(state_path, state)
        raise


def relocate_uninstaller(home, config_dir=None):
    """Leave owned program paths before applying the existing in-use guard."""
    if not Path(sys.executable).resolve().is_relative_to(home / "releases"):
        return
    # Uninstall reads the active deployment journal. Carry only its maintenance
    # inputs, resolved before chdir; raw argv can contain relative paths.
    argv = ["--action", "uninstall", "--prefix", str(home), "--yes"]
    if config_dir is not None:
        argv += ["--config-dir", str(config_dir.resolve(strict=True))]
    # TMPDIR may point into the owned release, even the interpreter being
    # copied. Use Linux /tmp only after checking its real external location.
    temporary_root = Path("/tmp").resolve(strict=True)
    if (temporary_root.is_relative_to(home.resolve())
            or temporary_root.is_relative_to(Path(sys.base_prefix).resolve())):
        raise ValueError("No safe external temporary directory for uninstall")
    temporary = Path(tempfile.mkdtemp(prefix="uenv-uninstall-", dir=temporary_root))
    try:
        shutil.copytree(Path(sys.base_prefix), temporary / "python", symlinks=False)
        deployment = temporary / "deploy"
        deployment.mkdir()
        shutil.copy2(ROOT / "deploy/__init__.py", deployment / "__init__.py")
        # The installer reuses runtime preparation helpers while importing its
        # release module. Preserve that dependency after leaving the release.
        for module in ("installer", "runtime"):
            shutil.copytree(ROOT / "deploy" / module, deployment / module,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        from deploy.installer.content import pyyaml_wheel
        wheels = temporary / "wheels"
        wheels.mkdir()
        shutil.copy2(pyyaml_wheel(ROOT), wheels)
        # Replace this process so it no longer maps the owned interpreter. The
        # shell cleans the temporary interpreter only after its child exits.
        os.chdir(temporary.parent)
        os.execv("/bin/sh", ["sh", "-c",
            'runtime=$1; shift; trap \'rm -rf -- "$runtime"\' EXIT; '
            '"$runtime/python/bin/python3" -E -s -B "$runtime/deploy/installer/cli.py" "$@"',
            "uenv-uninstall", str(temporary), *argv])
    except BaseException:
        shutil.rmtree(temporary)
        raise


def role_environment(home, state, role):
    env = {**os.environ, "UENV_INSTALL_ROOT": str(home)}
    if role == "worker":
        env.update(registry_environment(state.get("settings", {})))
    ca = Path(state["active"]["generation"]) / "tls" / role / "ca.crt"
    if ca.exists():
        env["UENV_CA_CERT"] = str(ca)
    auth=service_auth(state.get("settings",{}).get("service_auth",{})).get(role)
    if auth: env["UENV_SERVICE_AUTH_FILE"]=auth
    else: env.pop("UENV_SERVICE_AUTH_FILE",None)
    return env


def check_roles(home, state, selected=None):
    roles = selected or list(state["units"])
    release = Path(state["active"]["release"])
    configs = content(release, "configurations", {"directory": str(home / "config"), "roles": roles})
    for role in roles:
        if not active(state["units"][role]):
            raise ValueError(f"Service is not active: {role}")
        env = role_environment(home, state, role)
        if role == "worker":
            run([release / "bin/uenv-worker", "--config", worker_config_path(home), "--check-health"], capture_output=True, env=env)
        else:
            # SDK helper owns protocol-specific probes, including CA verification.
            request = {"role": role, "config": {**configs[role], "health_endpoint": state["settings"].get("endpoints", {}).get(role)}}
            result = run([release / "venv/bin/python", "-I", "-B", content_entry(release), "health"], input=json.dumps(request), capture_output=True, text=True, env=env)
            json.loads(result.stdout)
    report = {"services": "passed", "roles": roles}
    if 'worker' in roles:
        report['worker_registration'] = 'passed'
        metadata = content(release, "platform", {"config": configs["worker"], "installation_root": str(home)})
        report["verified_worker"] = {"worker_id": configs["worker"]["worker_id"],
            "endpoint": configs["worker"]["endpoint"], "components": [item["component"] for item in metadata["components"]]}
    return report


def worker_maintenance(home, *, resume=False):
    """Stop accepting work and finish tasks via the Worker's existing shutdown."""
    with deployment_lock(home):
        state = read(home / "deployment-state.json")
        check_units(state)
        check_configuration(state)
        unit = state["units"]["worker"]
        if resume:
            run(["systemctl", "start", unit])
            return wait_for(lambda: check_roles(home, state, ["worker"]), timeout=worker_startup_timeout(state["settings"]))
        if not active(unit):
            raise ValueError("Refuse maintenance of an inactive Worker")
        # TimeoutStopSec=infinity and KillMode=mixed: only the main process gets
        # SIGTERM; its shutdown waits for accepted tasks and acknowledged results.
        quiesce(home, state, ["worker"])
        return {"worker": "stopped"}


def recover_configuration(home, state):
    """Restore an interrupted update; caller holds the node deployment lock."""
    journal = state["configuration_update"]
    backup = Path(journal["backup"])
    if not backup.is_relative_to(home / "backups") or backup.resolve() != backup:
        raise ValueError("Configuration backup is outside the owned installation")
    previous = read(backup / "deployment.json")
    if previous.get("home") != state.get("home") or previous["units"] != state["units"]:
        raise ValueError("Configuration backup identity differs")
    check_units(state)
    for role, record in journal["files"].items():
        path, saved = home / "config" / (role + ".yaml"), backup / (role + ".yaml")
        if path.is_symlink() or saved.is_symlink() or file_digest(saved) != record["old"] or file_digest(path) not in {record["old"], record["new"]}:
            raise ValueError("Configuration changed outside maintenance; retained: " + role)
    quiesce(home, state, journal["restart"])
    for role, record in journal["files"].items():
        path = home / "config" / (role + ".yaml")
        atomic(path, (backup / path.name).read_bytes(), record["mode"])
        own(path, (record["uid"], record["gid"]), record["mode"])
    previous["configuration_hashes"] = configuration_hashes(Path(previous["active"]["generation"]))
    for role in ("hub", "server", "worker"):
        if role in journal["restart"]:
            run(["systemctl", "start", previous["units"][role]])
            wait_for(lambda: check_roles(home, previous, [role]), timeout=worker_startup_timeout(previous["settings"]) if role == "worker" else 90)
    write_json(home / "deployment-state.json", previous)
    return previous


def update_configuration(home, expected, desired, *, check_only=False, worker_paused=False, additive_process_profile=False):
    """Apply both component and service settings with one owned-node transaction."""
    from copy import deepcopy
    from deploy.installer.content import yaml
    with deployment_lock(home):
        state_path = home / "deployment-state.json"
        state = read(state_path)
        check_units(state)
        if state.get("configuration_update"):
            raise ValueError("Interrupted configuration update; recover the recorded backup before retrying: "
                             + state["configuration_update"]["backup"])
        check_configuration(state)
        release = Path(state["active"]["release"])
        current = content(release, "configurations", {"directory": str(home / "config"), "roles": list(state["units"])})
        if json.dumps(current, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("Installed configuration changed during planning; repeat the command")
        if additive_process_profile and not worker_paused:
            raise ValueError("ADDITIVE_PROFILE_REQUIRES_PAUSED_WORKER")
        if additive_process_profile:
            # The caller drains through existing Worker maintenance. A claimed
            # paused flag never substitutes for actual owned unit state.
            observation=subprocess.run(['systemctl','show',state['units']['worker'],'--property=ActiveState,MainPID'],capture_output=True,text=True,timeout=15,check=True)
            status=dict(line.split('=',1) for line in observation.stdout.splitlines() if '=' in line)
            if status.get('ActiveState')!='inactive' or status.get('MainPID')!='0':
                raise ValueError('ADDITIVE_PROFILE_REQUIRES_INACTIVE_WORKER')
            old=current['worker']['runtime']['process_profiles'];new=desired['worker']['runtime']['process_profiles']
            additions=set(new)-set(old)
            if len(additions)!=1:raise ValueError('EXACTLY_ONE_NEW_PROCESS_PROFILE_REQUIRED')
            candidate=Path(new[next(iter(additions))]['rootfs']).resolve(strict=True)
            if not candidate.is_dir():raise ValueError('PROCESS_PROFILE_ROOTFS_DIRECTORY_REQUIRED')
            for profile in old.values():
                previous=Path(profile['rootfs']);previous=previous if previous.is_absolute() else home/previous
                if candidate.samefile(previous.resolve(strict=True)):
                    raise ValueError('INDEPENDENT_PROFILE_ROOTFS_REQUIRED')
        changed = configuration_changes(current, desired, additive_process_profile=additive_process_profile)
        if not changed:
            return {"changed": []}
        # Use the same installer checks and the services' own parsers. No DB,
        # component installation or service is started by --check-config.
        with tempfile.TemporaryDirectory(prefix="uenv-config-check-") as temp:
            directory = Path(temp)
            for role, config in desired.items():
                atomic(directory / (role + ".yaml"), yaml.safe_dump(config, sort_keys=False))
            settings = deepcopy(state["settings"])
            settings.update(config_dir=str(directory), config_hashes={})
            configuration_settings(release, home, settings)
            for role in changed:
                run([release / "bin" / ("uenv-" + role), "--config", directory / (role + ".yaml"), "--check-config"],
                    capture_output=True, env=role_environment(home, state, role))
        if check_only:
            return {"changed": changed}
        if "server" in changed and "worker" in state["units"] and not worker_paused:
            raise ValueError("Server updates must be coordinated with all Workers")
        restart = [role for role in changed if not (role == "worker" and worker_paused)]
        for role in restart:
            if not active(state["units"][role]):
                raise ValueError(f"Refuse restarting inactive service: {role}")
        backup = home / "backups" / ("config-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4))
        backup.mkdir(parents=True, mode=0o700)
        old_state = deepcopy(state)
        write_json(backup / "deployment.json", old_state)
        originals = {}
        for role in changed:
            path = home / "config" / (role + ".yaml")
            originals[role] = (path.read_bytes(), path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777)
            atomic(backup / path.name, originals[role][0])
        state["configuration_update"] = {"backup": str(backup), "roles": changed, "restart": restart,
            "files": {role: {"old": hashlib.sha256(payload).hexdigest(),
                "new": hashlib.sha256(yaml.safe_dump(desired[role], sort_keys=False).encode()).hexdigest(),
                "uid": uid, "gid": gid, "mode": mode} for role, (payload, uid, gid, mode) in originals.items()}}
        write_json(state_path, state)
        try:
            quiesce(home, state, restart)
            if "worker" in changed:
                prepare_model_credentials(home, desired["worker"], (0, 0))
            for role in changed:
                path = home / "config" / (role + ".yaml")
                _, uid, gid, mode = originals[role]
                atomic(path, yaml.safe_dump(desired[role], sort_keys=False), mode)
                own(path, (uid, gid), mode)
            state["configuration_hashes"] = configuration_hashes(Path(state["active"]["generation"]))
            state["settings"].update(config_dir=str((home / "config").resolve()), config_hashes={})
            if "worker" in changed:
                state["settings"]["worker_preparation_timeout_ms"] = settings["worker_preparation_timeout_ms"]
            state["active"]["settings"] = deepcopy(state["settings"])
            write_json(state_path, state)
            for role in ("hub", "server", "worker"):
                if role in restart:
                    run(["systemctl", "start", state["units"][role]])
                    wait_for(lambda: check_roles(home, state, [role]), timeout=worker_startup_timeout(state["settings"]) if role == "worker" else 90)
            state.pop("configuration_update")
            write_json(state_path, state)
            return {"changed": changed}
        except BaseException:
            recover_configuration(home, state)
            raise


def installed_client_homes():
    """Find other clients from owned systemd units and existing deployment journals."""
    homes = set()
    for unit in UNIT_DIRECTORY.glob("uenv-*.service"):
        if unit.is_symlink() or not unit.is_file():
            continue
        try:
            text = unit.read_text()
            match = re.search(r"(?m)^Environment=UENV_INSTALL_ROOT=(/.+)$", text)
            if match is None:
                continue
            home = Path(match[1])
            state = read(home / "deployment-state.json")
            release = Path(state["active"]["release"])
            if (not state.get("uninstalled") and state["settings"].get("client")
                    and state["settings"].get("publish_client_command", True)
                    and unit.name in state["units"].values()
                    and state["unit_hashes"].get(unit.name) == file_digest(unit)
                    and (home / "current").is_symlink()
                    and (home / "current").resolve() == release
                    and (release / "bin/uenv").is_file()
                    and (release / "venv/uenv-client.yaml").is_file()):
                homes.add(home)
        except (OSError, ValueError, KeyError, TypeError):
            # Incomplete/uninstalled or externally changed deployments cannot
            # supply the shared command. No services are started by discovery.
            continue
    return sorted(homes)


@contextmanager
def client_command_lock():
    import fcntl
    COMMAND_DIRECTORY.mkdir(parents=True, exist_ok=True)
    fd = os.open(COMMAND_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def check_client_command(home):
    entry = COMMAND_DIRECTORY / "uenv"
    if not (entry.exists() or entry.is_symlink()):
        return
    if entry.is_symlink():
        target = entry.readlink()
        if target == home / "current/bin/uenv":
            return
        if any(target == other / "current/bin/uenv" for other in installed_client_homes()):
            return
    raise ValueError(f"Existing command retained: {entry}; resolve the installation conflict first")


def publish_client_command(home):
    with client_command_lock():
        check_client_command(home)
        entry = COMMAND_DIRECTORY / "uenv"
        if not entry.is_symlink():
            entry.symlink_to(home / "current/bin/uenv")


def remove_client_command(home):
    if not COMMAND_DIRECTORY.exists():
        return
    with client_command_lock():
        entry = COMMAND_DIRECTORY / "uenv"
        if not entry.is_symlink() or entry.readlink() != home / "current/bin/uenv":
            return
        remaining = [other for other in installed_client_homes() if other != home]
        if remaining:
            switch_link(entry, remaining[0] / "current/bin/uenv")
        else:
            entry.unlink()


def activate_role(home, state, role):
    check_units(state)
    check_configuration(state)
    if state.get("current_step") == "complete":
        # A retry must never reactivate a service deliberately stopped by its owner.
        return check_services(home, state) if role == "complete" else check_roles(home, state, [role])
    if role == "complete":
        report = check_services(home, state)
        if 'worker' in state['units']:
            report.update(read(Path(state['active']['generation']) / 'probe.json'))
        if state["settings"].get("client") and state["settings"].get("publish_client_command", True):
            publish_client_command(home)
        state["current_step"] = "complete"
        write_json(home / "report.json", report, 0o644)
    else:
        if role not in state["units"]:
            raise ValueError("Role does not belong to this node")
        if role == "worker" and not state.get("worker_prepared"):
            release = Path(state["active"]["release"])
            generation = Path(state["active"]["generation"])
            prepare_worker(home,release,generation,state["settings"])
            state["worker_prepared"] = True
            write_json(home / "deployment-state.json", state)
        if role == "worker":
            release = Path(state["active"]["release"])
            cfg = content(release, "configurations", {"directory": str(home / "config"), "roles": ["worker"]})["worker"]
            endpoint = state["settings"].get("hub_endpoint") or f"http://127.0.0.1:{state['settings']['ports']['hub']}"
            content(release, "hub", {"release": str(release), "endpoint": endpoint, "publish": False,
                    "components": cfg["components"], "installation_root": str(home)}, env=role_environment(home, state, "worker"))
        run(["systemctl", "enable", "--now", state["units"][role]])
        wait_for(lambda: check_roles(home, state, [role]), timeout=worker_startup_timeout(state["settings"]) if role == "worker" else 90)
    write_json(home / "deployment-state.json", state)
    if role == "complete":
        return report


class RequestError(ValueError):
    """Invalid installation command, rendered by the CLI as a usage error."""


def execute(args):
    """Apply a parsed installation or maintenance request to one owned node."""
    mode = args.mode or "local"
    source_bundle = args.bundle or ROOT
    if mode == "program-only":
        if args.action != "install":
            raise RequestError("Program-only mode only supports installation")
        if not args.prefix:
            raise RequestError("Program-only mode requires --prefix")
        if args.plan:
            with release_directory(source_bundle) as source:
                validate_release(source)
            print(json.dumps({"mode": mode, "prefix": str(args.prefix), "services": "unchanged"}))
        else:
            install_program(["--bundle", str(source_bundle), "--prefix", str(args.prefix)])
        return
    if sys.platform != "linux":
        raise RequestError("Full deployment requires Linux")
    home = safe_home(args.prefix or "/opt/uenv")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", args.name):
        raise RequestError("Use a short lowercase deployment name")
    state_path = home / "deployment-state.json"
    state = read(state_path) if state_path.exists() else {}
    if state and (state.get("format") != 1 or state.get("home") != str(home)):
        raise ValueError("Deployment journal identity/version does not match this prefix")
    if state.get("adoption") and args.action != "check":
        raise RequestError("Adopted program-only installations support existing configuration, credential and Worker maintenance operations; full program upgrade/removal requires an explicit generation migration")
    if home.exists() and not state and any(home.iterdir()):
        raise ValueError("Prefix is nonempty and is not an owned deployment")
    settings = state.get("settings") or {"name": args.name, "mode": mode,
        "hub_endpoint": args.hub_endpoint,
        "config_dir": None}
    settings = json.loads(json.dumps(settings))
    if args.roles and not args.cluster_node:
        raise RequestError("Role selection is managed by --cluster")
    if args.roles:
        roles = args.roles.split(",")
        if not roles or len(set(roles)) != len(roles) or set(roles) - {"server", "worker", "hub"}:
            raise RequestError("Invalid deployment roles")
        if state and roles_for(settings) != roles:
            raise RequestError("Changing installed roles requires explicit migration")
        settings["roles"] = roles
    if args.cluster_node:
        settings["cluster"] = True
    if settings.get('cluster') and not args.cluster_node and args.action in {'upgrade', 'rollback'}:
        if set(roles_for(settings)) != {'server', 'hub', 'worker'} or Path(state['active']['generation'], 'tls').exists():
            raise RequestError('Cluster-wide maintenance is not supported; this node has shared dependencies')
    if args.phase and not args.cluster_node:
        raise RequestError("Deployment phases belong to the cluster coordinator")
    if args.phase and args.phase != "prepare":
        if not state.get("active"):
            raise ValueError("Node has not been prepared")
        with deployment_lock(home):
            report = activate_role(home, state, args.phase)
            if report is not None:
                print(json.dumps(report))
        return
    if args.config_dir:
        settings["config_dir"] = str(args.config_dir.resolve(strict=True))
        if args.cluster_node:
            node_info = read(args.config_dir / "node.json")
            settings["endpoints"] = node_info["endpoints"]
            settings["client"] = node_info["client"]
            settings["publish_client_command"] = node_info.get("publish_client_command", True)
            if "systemd_slice" in node_info:
                settings["systemd_slice"] = systemd_slice(node_info["systemd_slice"])
            settings["service_auth"]=service_auth(node_info.get("service_auth",{}))
            selected_auth = registry_auth(node_info.get("registry_auth", {}))
            if selected_auth:
                settings["registry_auth"] = selected_auth
            else:
                settings.pop("registry_auth", None)
            if type(settings["publish_client_command"]) is not bool:
                raise ValueError("publish_client_command must be a boolean")
    if "hub" not in roles_for(settings) and not settings["hub_endpoint"]:
        raise RequestError("Worker-only installation requires --hub-endpoint")
    if args.tls_config:
        settings["tls_path"] = str(args.tls_config.resolve(strict=True))
    if settings["hub_endpoint"]:
        from urllib.parse import urlsplit
        endpoint = urlsplit(settings["hub_endpoint"])
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
            raise ValueError("Hub endpoint must be an HTTP(S) origin")
    if args.action in {"check", "rollback", "uninstall"}:
        if args.action == "uninstall" and state.get("uninstalled"):
            print("Already uninstalled; retained configuration, credentials and data were not changed")
            return
        if not state.get("active"):
            raise ValueError("No active owned deployment")
        source_bundle = Path(state["active"]["release"])
    if args.action == "check":
        report = check_services(home, state)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("UEnv 部署检查通过")
            if 'server' in state['units']:
                print("Server：正常")
            print("Hub：正常" if "hub" in state["units"] else "Hub：使用共享服务")
            if 'worker' in state['units']:
                print("Worker：就绪，已注册并完成资源准备")
            print("Bridge：已安装，可通过 uenv run 提交任务")
            if 'worker' in state['units']:
                print("执行环境：安装时已通过隔离、组件加载与资源检查")
        return
    if args.action in {"rollback", "uninstall"}:
        check_units(state)
        print(json.dumps({"action": args.action, "owned_services": state["units"],
            "remove_programs": state.get("owned_releases", []) if args.action == "uninstall" else [],
            "retain": ["data", "credentials", "experiments", "config", "database backups"]}, indent=2))
        if args.plan:
            return
        if not args.yes and input("Confirm this maintenance window [y/N]: ").lower() != "y":
            return
        if os.geteuid() != 0:
            raise PermissionError("Service maintenance requires root")
        if args.action == "uninstall":
            relocate_uninstaller(home, args.config_dir)
        with deployment_lock(home):
            if args.action == "rollback":
                previous = state.get("previous")
                if not previous:
                    raise ValueError("No previous deployment recorded")
                current_spec = read(Path(state["active"]["release"]) / "deployment.json")
                previous_spec = read(Path(previous["release"]) / "deployment.json")
                if current_spec["data_schema"] not in previous_spec["compatible_data_schemas"]:
                    raise ValueError("Rollback needs an explicit database restore plan; refusing to lose results")
                if "worker" in state["units"]:
                    probe_path = Path(previous["generation"]) / "probe.json"
                    probe = read(probe_path) if probe_path.is_file() else None
                    if (not isinstance(probe, dict)
                            or probe.get("backend_isolation") != "passed"
                            or probe.get("role_imports") != "passed"
                            or not isinstance(probe.get("components"), list)):
                        raise ValueError("Rollback target has no completed Worker runtime probe; "
                                         "complete its preparation before switching generations")
            quiesce(home, state)
            state["last_backup"] = backup_state(home, state)
            if args.action == "uninstall":
                remove_owned_programs(home, state, inspect_only=True)
                for unit in state["units"].values():
                    if unit not in state["unit_hashes"]:
                        continue
                    run(["systemctl", "disable", unit])
                    (UNIT_DIRECTORY / unit).unlink()
                    state["unit_hashes"].pop(unit)
                    write_json(state_path, state)
                run(["systemctl", "daemon-reload"])
                remove_owned_programs(home, state)
                state["uninstalled"] = True
                state["active"] = None
                state["unit_hashes"] = {}
            else:
                state["active"], state["previous"] = state["previous"], state["active"]
                state["settings"] = state["active"].get("settings", state["settings"])
                state["configuration_hashes"] = configuration_hashes(Path(state["active"]["generation"]))
                # Progress belongs to the selected generation, not the interrupted
                # upgrade. Only advertise completion after its services pass.
                state["completed"] = {"programs": True, "configuration": True,
                                      "drain": True, "backup": True}
                state["worker_prepared"] = "worker" in state["units"]
                if state["worker_prepared"]:
                    state["completed"]["runtime"] = True
                state["current_step"] = "rollback"
                switch_link(home / "current", Path(state["active"]["release"]))
                switch_link(home / "config", Path(state["active"]["generation"]) / "config")
                write_json(state_path, state)
                start_services(state)
                reconcile_local_hub(home, state)
                report = wait_for(lambda: activate_role(home, state, "complete"))
                report.update({"maintenance": "rollback", "backend_isolation": "not rechecked after rollback"})
                state.pop("failure", None)
                write_json(home / "report.json", report, 0o644)
            write_json(state_path, state)
        return
    with ExitStack() as stack:
        source = stack.enter_context(release_directory(source_bundle))
        # Installed releases carry generated venv/entrypoint files; reconstruct
        # the original checksummed payload for validation without accepting extras.
        if (source / "INSTALLATION_COMPLETE").is_file():
            temporary = stack.enter_context(tempfile.TemporaryDirectory(prefix="uenv-owned-release-"))
            original = Path(temporary)
            for line in (source / "SHA256SUMS").read_text().splitlines():
                _, relative = line.split("  ", 1)
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    raise ValueError("Invalid installed checksum manifest")
                target = original / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / relative, target)
            shutil.copy2(source / "SHA256SUMS", original / "SHA256SUMS")
            source = original
        validate_release(source)
        values = configuration_settings(source, home, settings)
        if settings.get('cluster') and not args.cluster_node:
            settings['endpoints'] = {'server': f"http://127.0.0.1:{settings['ports']['server']}",
                                     'hub': f"http://127.0.0.1:{settings['ports']['hub']}"}
        if settings.get("mode") == "worker":
            if "tls_path" in settings:
                settings["tls_files"] = content(source, "read-yaml", {"path": settings.pop("tls_path")})
            tls_files, worker = settings.get("tls_files", {}), values["worker"]
            if not isinstance(tls_files, dict) or (tls_files and set(tls_files) != {"certificate", "private_key"}):
                raise ValueError("TLS input requires certificate and private_key source files")
            from urllib.parse import urlsplit
            for key in ("server_endpoint", "endpoint"):
                endpoint = urlsplit(worker[key])
                if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
                    raise ValueError("Worker endpoints must be HTTP(S) origins")
            if urlsplit(worker["endpoint"]).scheme == "https" and (not worker.get("tls") or not tls_files):
                raise ValueError("HTTPS Worker requires TLS paths in YAML and TLS input files")
        preflight(source, home, settings, state, args.action)
        print(json.dumps({"mode": settings["mode"], "action": args.action, "prefix": str(home), "settings": settings,
            "services": unit_names(settings["name"], roles=roles_for(settings)),
            "changes": ["install verified programs and default runtime", "create service identities",
                        "synchronize local Hub content", "install and start owned systemd units"],
            "model_task": "not executed by the installer"}, indent=2))
        if args.plan:
            return
        if not args.yes and input("Apply this deployment plan [y/N]: ").lower() != "y":
            return
        if os.geteuid() != 0:
            raise PermissionError("Full deployment requires root; use --plan to inspect it first")
        home.mkdir(mode=0o755, parents=True, exist_ok=True)
        with deployment_lock(home):
            if not state:
                state = {"format": 1, "home": str(home), "settings": settings, "completed": {}, "unit_hashes": {}}
                write_json(state_path, state)
            try:
                deploy(source, home, settings, state, args.action, **({"prepare_only": True} if args.phase == "prepare" else {}))
            except BaseException as error:
                # Never include subprocess output/request bodies: they may contain secrets.
                state["failure"] = {"step": state.get("current_step"), "type": type(error).__name__,
                    "recovery": "Inspect the owned service logs, fix the reported prerequisite, then repeat the same command. Configuration, credentials and data are retained."}
                write_json(state_path, state)
                print(json.dumps(state["failure"]), file=sys.stderr)
                raise
    print("UEnv 部署完成。")


def inspect_installed(home):
    """Describe one installed node without activating services."""
    release = (home / "current").resolve()
    state = read(home / "deployment-state.json")
    if state.get("configuration_update"):
        return {"configuration_update": state["configuration_update"]}
    check_units(state)
    check_configuration(state)
    result = {"step": state.get("current_step"), "release": file_digest(release / "SHA256SUMS"),
              "publish_client_command": state["settings"].get("publish_client_command", True),
              "systemd_slice": state["settings"].get("systemd_slice"),
              "registry_auth": state["settings"].get("registry_auth", {}),
              "service_auth":state["settings"].get("service_auth",{}),
              "configs": content(release, "configurations", {"directory": str(home / "config"),
                                                           "roles": list(state["units"])})}
    if result["step"] == "complete":
        try:
            result["report"] = check_services(home, state)
        except Exception as error:
            result["health_error"] = str(error)
    return result


def adopt_worker(home, *, unit, expected, check_only=False):
    """Import a running program-only Worker into the existing maintenance journal.

    No service, configuration, runtime or credential is changed. External program
    and runtime directories are deliberately not claimed for garbage collection.
    """
    import shlex
    from deploy.installer.release_files import read_checksums
    required = {"unit_sha256", "config_sha256", "release_sha256", "worker_id"}
    if (not isinstance(expected, dict) or set(expected) != required or type(check_only) is not bool
            or not isinstance(unit, str) or not re.fullmatch(r"uenv-([a-z][a-z0-9-]{0,15})-worker\.service", unit)):
        raise ValueError("INVALID_ADOPTION_REQUEST")
    with deployment_lock(home):
        if (home / "deployment-state.json").exists():
            raise ValueError("Deployment already has an owner journal; use existing maintenance")
        release = (home / "current").resolve(strict=True)
        if not (home / "current").is_symlink() or not (release / "INSTALLATION_COMPLETE").is_file():
            raise ValueError("Adoption requires an installed program-only release")
        digest = file_digest(release / "SHA256SUMS")
        if digest != expected["release_sha256"] or (release / ".INSTALL_SOURCE").read_text() != digest:
            raise ValueError("Installed release changed since adoption review")
        for name, checksum in read_checksums(release).items():
            path = release / name
            if path.is_symlink() or not path.is_file() or file_digest(path) != checksum:
                raise ValueError("Installed release integrity mismatch: " + name)
        config = home / "config/worker.yaml"
        unit_path = UNIT_DIRECTORY / unit
        check_unit_origin(unit)
        if (unit_path.is_symlink() or config.is_symlink()
                or file_digest(unit_path) != expected["unit_sha256"]
                or file_digest(config) != expected["config_sha256"]):
            raise ValueError("Worker unit/configuration changed since adoption review")
        directives = {}
        for line in unit_path.read_text().splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.split('=', 1)
                directives.setdefault(key, []).append(value)
        if (directives.get('KillMode') != ['mixed'] or directives.get('TimeoutStopSec') != ['infinity']
                or directives.get('User', ['root']) != ['root'] or len(directives.get('ExecStart', [])) != 1):
            raise ValueError("Worker unit does not preserve the managed shutdown contract")
        command = shlex.split(directives['ExecStart'][0])
        if (len(command) != 5 or Path(command[0]).resolve() != release / 'bin/uenv-worker'
                or command[1:3] != ['--config', str(config)] or command[3] != '--delegate-cgroup'):
            raise ValueError("Worker execution does not match the selected installation")
        environment = {}
        for value in directives.get('Environment', []):
            for item in shlex.split(value):
                key, value = item.split('=', 1)
                if key in environment and environment[key] != value:
                    raise ValueError("Conflicting Worker environment")
                environment[key] = value
        environment_hashes = {}
        for value in directives.get('EnvironmentFile', []):
            for filename in shlex.split(value):
                path = Path(filename.removeprefix('-'))
                if not path.is_absolute():
                    raise ValueError("Adoption requires absolute environment file paths")
                path = owned_path(home, str(path.relative_to(home)), 'credentials')
                info = path.stat()
                if not path.is_file() or info.st_uid != home.stat().st_uid or info.st_mode & 0o077:
                    raise ValueError("Worker environment file must be private and owned by the installation owner")
                environment_hashes[str(path)] = file_digest(path)
                for line in path.read_text().splitlines():
                    if not line.strip() or line.lstrip().startswith(('#', ';')):
                        continue
                    fields = shlex.split(line)
                    if len(fields) != 1 or '=' not in fields[0]:
                        raise ValueError("Adoption requires single-line environment assignments; quote spaces")
                    key, entry = fields[0].split('=', 1)
                    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                        raise ValueError("Invalid Worker environment file assignment")
                    environment[key] = entry
        if environment.get('UENV_INSTALL_ROOT') != str(home):
            raise ValueError("Worker installation root differs")
        def process():
            if not active(unit):
                raise ValueError("Only a healthy running Worker can be adopted")
            pid = int(run(['systemctl', 'show', unit, '--property=MainPID', '--value'], capture_output=True, text=True).stdout.strip())
            proc = Path('/proc') / str(pid)
            actual = (proc / 'cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
            if pid <= 0 or (proc / 'exe').resolve() != release / 'bin/uenv-worker' or actual != command:
                raise ValueError("Running Worker differs from the reviewed unit")
            live = dict(item.decode().split('=', 1) for item in (proc / 'environ').read_bytes().split(b'\0') if b'=' in item)
            if any(live.get(k) != v for k, v in environment.items()):
                raise ValueError("Worker has not loaded the reviewed environment")
            return pid
        pid = process()
        settings = {'name': unit[5:-15], 'mode': 'worker', 'roles': ['worker'], 'cluster': True,
                    'config_dir': str(home / 'config'), 'publish_client_command': False,
                    'service_auth': {'worker': environment['UENV_SERVICE_AUTH_FILE']} if environment.get('UENV_SERVICE_AUTH_FILE') else {},
                    'registry_auth': {key: environment[name] for key, name in
                        [('docker_config', 'DOCKER_CONFIG'), ('podman_auth_file', 'REGISTRY_AUTH_FILE')] if name in environment}}
        values = content(release, 'configurations', {'directory': str(home / 'config'), 'roles': ['worker']})['worker']
        if values['worker_id'] != expected['worker_id']:
            raise ValueError("Worker identity differs")
        settings['hub_endpoint'] = values['hub']['endpoint']
        configuration_settings(release, home, settings)
        state = {'format': 1, 'home': str(home), 'settings': settings, 'units': {'worker': unit},
                 'unit_hashes': {unit: expected['unit_sha256']}, 'configuration_hashes': {**configuration_hashes(home), **environment_hashes},
                 'active': {'release': str(release), 'generation': str(home), 'settings': settings},
                 'owned_releases': [], 'owned_generations': [], 'current_step': 'complete',
                 'worker_prepared': True, 'adoption': {'at': time.time(), 'pid': pid, 'release_sha256': digest}}
        env = role_environment(home, state, 'worker')
        if environment.get('UENV_CA_CERT') != env.get('UENV_CA_CERT'):
            raise ValueError("Worker CA must use the installed role TLS location")
        run([release / 'bin/uenv-worker', '--config', config, '--check-config'], env=env, capture_output=True)
        run([release / 'bin/uenv-worker', '--config', config, '--check-health'], env=env, capture_output=True)
        # Never approve a journal if an experiment or another operator changed
        # the unit/configuration/process while checks were running.
        check_units(state)
        check_configuration(state)
        if process() != pid or (home / 'current').resolve() != release:
            raise ValueError("Worker changed during adoption")
        if not check_only:
            write_json(home / 'deployment-state.json', state)
        return {'adopted': not check_only, 'worker_id': values['worker_id'], 'pid': pid,
                'service_restarted': False, 'release': str(release)}


def recover_installed_configuration(home):
    """Recover an interrupted update while holding the existing node lock."""
    with deployment_lock(home):
        state = read(home / "deployment-state.json")
        if state.get("configuration_update"):
            recover_configuration(home, state)
