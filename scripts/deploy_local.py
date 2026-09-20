"""Plan, install and maintain an owned single-host UEnv deployment.

Run without --yes to review/confirm changes; --plan never modifies the host.
Legacy --bundle/--prefix remains program-only unless --mode local is explicit.
"""

import argparse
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
import tempfile
import time
import urllib.request

sys.dont_write_bytecode = True
from install_release import release_directory, validate_release, main as install_program
from release_files import file_digest, payload_files

ROOT = Path(__file__).resolve().parents[1]
UNIT_DIRECTORY = Path("/etc/systemd/system")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic(path, data, mode=0o600):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"Refuse symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(data, bytes):
        data = data.encode()
    fd, temporary = tempfile.mkstemp(prefix=".uenv-write-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, value, mode=0o600):
    atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n", mode)


def run(command, **kwargs):
    return subprocess.run([str(arg) for arg in command], check=True, timeout=kwargs.pop("timeout", 300), **kwargs)


def safe_home(value):
    path = Path(value).absolute()
    # These paths enter systemd syntax, SQL URLs and generated shell examples.
    # Reject ambiguous syntax rather than partially quoting it in multiple layers.
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)) or '..' in path.parts:
        raise ValueError("Deployment prefix must be an absolute path without whitespace or shell/systemd metacharacters")
    if path.resolve() != path or len(path.parts) < 3:
        raise ValueError("Deployment prefix must be a dedicated directory without symlink ancestors")
    return path


@contextmanager
def deployment_lock(home):
    import fcntl
    lock = home / ".deployment.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def unit_names(name, external_hub=False, worker_only=False):
    roles = ["worker"] if worker_only else (["server", "worker"] if external_hub else ["hub", "server", "worker"])
    return {role: f"uenv-{name}-{role}.service" for role in roles}


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode == 0


def check_unit_origin(unit):
    result = subprocess.run(["systemctl", "show", unit, "--property=FragmentPath,DropInPaths"],
                            capture_output=True, text=True, timeout=15)
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if properties.get("DropInPaths") or properties.get("FragmentPath") not in {None, "", str(UNIT_DIRECTORY / unit)}:
        raise ValueError(f"Service has an external unit or override: {unit}; retained")


def preflight(source, home, settings, state=None):
    validate_release(source)
    spec = read(source / "deployment.json")
    if spec.get("format") != 1 or spec.get("default_backend") != "process":
        raise ValueError("Unsupported deployment resource format")
    if not Path("/run/systemd/system").is_dir():
        raise ValueError("Full deployment requires systemd as the host service manager")
    controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
    if not {"cpu", "memory", "pids"}.issubset(controllers):
        raise ValueError("cgroup v2 cpu,memory,pids controllers are required")
    if not Path(settings["bubblewrap"]).is_file():
        raise ValueError("Install bubblewrap or supply --bubblewrap; isolation is never disabled")
    if settings.get("mode") != "worker" and len(set(settings["ports"].values())) != len(settings["ports"]):
        raise ValueError("Deployment ports must be distinct")
    for role, port in settings["ports"].items():
        if settings.get("mode") == "worker" and role != "worker":
            continue
        if role == "hub" and settings["hub_endpoint"]:
            continue
        if not 1024 <= port <= 65535:
            raise ValueError("Use unprivileged ports in 1024..65535")
        if state and state.get("active") and (role == "metrics" or role in state["units"]):
            continue  # Existing owned listeners are verified by the report below.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
    for role, unit in unit_names(settings["name"], bool(settings["hub_endpoint"]), settings.get("mode") == "worker").items():
        check_unit_origin(unit)
        path = UNIT_DIRECTORY / unit
        if path.exists() or path.is_symlink():
            expected = (state or {}).get("unit_hashes", {}).get(unit)
            if path.is_symlink() or not expected or file_digest(path) != expected:
                raise ValueError(f"Service name belongs to an existing or modified unit: {unit}")
    for key in ("cpu", "memory_gib", "disk_gib", "process_limit"):
        if not math.isfinite(settings[key]) or settings[key] <= 0:
            raise ValueError(f"Resource must be positive: {key}")
    if settings["cpu"] > (os.cpu_count() or 1):
        raise ValueError("Requested CPU exceeds host capacity")
    if file_digest(source / "runtime/rootfs.tar.gz") != spec["rootfs_sha256"]:
        raise ValueError("Default runtime digest mismatch")
    check_additions(settings)
    return spec


def check_additions(settings):
    # A saved path denotes immutable publication bytes. Reusing a generation
    # after changing those bytes would modify the running Worker's rootfs.
    for directory in settings.get("additions", []):
        files = payload_files(directory)
        if not files:
            raise ValueError("Component publication directory is empty or missing")
        fingerprint = hashlib.sha256(json.dumps({name: file_digest(path) for name, path in sorted(files.items())}, sort_keys=True).encode()).hexdigest()
        saved = settings.setdefault("addition_digests", {})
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


def secret(path, size=32, binary=False):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Credential path is a symlink")
    if not path.exists():
        atomic(path, secrets.token_bytes(size) if binary else (secrets.token_hex(size) + "\n"))
    if path.stat().st_mode & 0o077:
        raise ValueError(f"Credential permissions must be 0600: {path}")
    data = path.read_bytes()
    if len(data) < size:
        raise ValueError("Existing credential is invalid; refusing automatic replacement")
    return data if binary else data.decode().strip()


def content(release, operation, request):
    completed = run([release / "venv/bin/python", "-I", release / "scripts/deployment_content.py", operation],
                    input=json.dumps(request), capture_output=True, text=True, timeout=600)
    return json.loads(completed.stdout)


def worker_configuration(home, release, generation, settings, locations):
    ports = settings["ports"]
    cfg = generation / "config"
    credentials = home / "credentials"
    worker_dispatch = credentials / "worker/dispatch.key"
    server_endpoint = f"http://127.0.0.1:{ports['server']}"
    return {"worker_id": "worker-1", "listen": f"127.0.0.1:{ports['worker']}",
        "endpoint": f"http://127.0.0.1:{ports['worker']}", "server_endpoint": server_endpoint,
        "database": str(home / "state/worker/worker.db"), "files": str(home / "state/worker/files"),
        "catalog": str(cfg / "catalog.json"), "token_file": str(credentials / "worker/worker.token"),
        "dispatch_key_file": str(worker_dispatch), "epoch": 1, "capacity": 1,
        "capabilities": ["internet_access.v1", "exec.v1", "filesystem.v1"],
        "resource_capacity": {"cpu_cores": settings["cpu"], "memory_bytes": int(settings["memory_gib"] * 2**30),
            "process_limit": settings["process_limit"], "disk_bytes": int(settings["disk_gib"] * 2**30)},
        "runtime": {"python": str(release / "venv/bin/python"), "role_python": "/opt/uenv/runtime/bin/python3",
            "platform_rootfs": str(generation / "rootfs"), "session_directory": str(home / "state/worker/sessions"),
            "process_profiles": {"tutorial": {"rootfs": str(generation / "rootfs"), "bubblewrap": settings["bubblewrap"],
                "cgroup_parent": "/sys/fs/cgroup/unused-until-delegated"}}, "component_packages": locations}, "tls": None}


def build_configuration(home, release, generation, settings, identities):
    if settings.get("mode") == "worker":
        return build_join_configuration(home, release, generation, settings)
    cfg = generation / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    ports = settings["ports"]
    server_endpoint = f"http://127.0.0.1:{ports['server']}"
    credentials = home / "credentials"
    credentials.mkdir(mode=0o711, exist_ok=True)
    for role in ("server", "worker", "hub", "client"):
        (credentials / role).mkdir(mode=0o700, exist_ok=True)
    client = secret(credentials / "server/client.token")
    worker_token = secret(credentials / "worker/worker.token")
    dispatch = secret(credentials / "server/dispatch.key", binary=True)
    worker_dispatch = credentials / "worker/dispatch.key"
    if not worker_dispatch.exists():
        atomic(worker_dispatch, dispatch)
    elif worker_dispatch.read_bytes() != dispatch:
        raise ValueError("Existing dispatch keys disagree")
    metrics = secret(credentials / "server/metrics.token")
    secret(credentials / "hub/admin.token")
    if settings["hub_endpoint"]:
        external_token = Path(settings["hub_token_file"]).read_bytes()
        target = credentials / "client/hub.token"
        if target.exists() and target.read_bytes() != external_token:
            raise ValueError("External Hub credential differs from the existing installation")
        if not target.exists():
            atomic(target, external_token)
        settings["hub_token_file"] = str(target)
    else:
        secret(credentials / "client/hub.token")
    user_token = credentials / "client/server.token"
    if not user_token.exists():
        atomic(user_token, client + "\n")
    elif user_token.read_text().strip() != client:
        raise ValueError("Existing client credential differs")
    for role in ("server", "hub"):
        for path in (credentials / role).iterdir():
            own(path, identities[role], 0o600)
        own(credentials / role, identities[role], 0o700)
    assembled = content(release, "assemble", {"release": str(release), "rootfs": str(generation / "rootfs"),
                                             "additions": settings.get("additions", []), "optional_components": settings.get("optional_components", [])})
    write_json(cfg / "catalog.json", assembled["catalog"], 0o644)
    write_json(cfg / "locations.json", assembled["locations"], 0o644)
    for role in ("server", "hub", "worker"):
        directory = home / "state" / role
        directory.mkdir(parents=True, exist_ok=True)
        own(directory, identities.get(role, (0, 0)), 0o700)
    server = {"listen": f"127.0.0.1:{ports['server']}", "database": str(home / "state/server/server.db"),
        "files": str(home / "state/server/files"), "catalog": str(cfg / "catalog.json"),
        "clients": {"local-user": client}, "workers": {"worker-1": worker_token},
        "dispatch_key_file": str(credentials / "server/dispatch.key"), "epoch": 1, "queue_capacity": 1000, "tls": None,
        "metrics": {"listen": f"127.0.0.1:{ports['metrics']}", "token_file": str(credentials / "server/metrics.token")}}
    worker = worker_configuration(home, release, generation, settings, assembled["locations"])
    for role, value in (("server", server), ("worker", worker)):
        write_json(cfg / (role + ".json"), value)
        own(cfg / (role + ".json"), identities.get(role, (0, 0)), 0o600)
    hub = f'''[server]
host = "127.0.0.1"
port = {ports['hub']}
[database]
url = "sqlite://{home}/state/hub/hub.db"
[auth]
require_token = true
bootstrap_admin_token_file = "{credentials}/hub/admin.token"
[packages]
artifact_dir = "{home}/state/hub/artifacts"
[rate_limit]
enabled = true
requests_per_second = 100
burst = 200
'''
    atomic(cfg / "hub.toml", hub)
    own(cfg / "hub.toml", identities["hub"], 0o600)
    return assembled["components"]


def build_join_configuration(home, release, generation, settings):
    """Only install the new Worker's identity/storage; never mutate its Server/Hub."""
    join = settings["join"]
    cfg = generation / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    credentials = home / "credentials/worker"
    credentials.mkdir(parents=True, mode=0o700, exist_ok=True)
    for key, name in (("token_file", "worker.token"), ("dispatch_key_file", "dispatch.key")):
        data = Path(join[key]).read_bytes()
        if (key == "dispatch_key_file" and len(data) != 32) or (key == "token_file" and len(data.strip()) < 32):
            raise ValueError("Join credentials must come from the existing Server administrator")
        destination = credentials / name
        if destination.exists() and destination.read_bytes() != data:
            raise ValueError("Existing Worker identity must not be replaced")
        if not destination.exists():
            atomic(destination, data)
        join[key] = str(destination)
    assembled = content(release, "assemble", {"release": str(release), "rootfs": str(generation / "rootfs"),
                                             "additions": settings.get("additions", []), "optional_components": settings.get("optional_components", [])})
    write_json(cfg / "catalog.json", assembled["catalog"], 0o644)
    write_json(cfg / "locations.json", assembled["locations"], 0o644)
    worker = worker_configuration(home, release, generation, settings, assembled["locations"])
    for key in ("worker_id", "server_endpoint", "listen", "endpoint", "tls"):
        worker[key] = join[key]
    worker["epoch"] = join.get("epoch", 1)
    if join["tls"]:
        worker["tls"] = {}
        for key in ("certificate", "private_key"):
            destination = credentials / key
            data = Path(join["tls"][key]).read_bytes()
            if destination.exists() and destination.read_bytes() != data:
                raise ValueError("TLS credentials changed; explicit rotation is required")
            if not destination.exists():
                atomic(destination, data)
            worker["tls"][key] = str(destination)
        join["tls"] = dict(worker["tls"])
    (home / "state/worker").mkdir(parents=True, mode=0o700, exist_ok=True)
    write_json(cfg / "worker.json", worker)
    # Hub package/data reads use the caller's existing scoped credential.
    (home / "credentials/client").mkdir(mode=0o700, exist_ok=True)
    target = home / "credentials/client/hub.token"
    data = Path(settings["hub_token_file"]).read_bytes()
    if target.exists() and target.read_bytes() != data:
        raise ValueError("Existing Hub credential differs")
    if not target.exists():
        atomic(target, data)
    settings["hub_token_file"] = str(target)
    return assembled["components"]


CONTROL = {"cpu_cores": 1, "memory_bytes": 1073741824, "process_limit": 256}


def render_units(home, release, generation, settings, identities):
    units = {}
    for role, name in unit_names(settings["name"], bool(settings["hub_endpoint"]), settings.get("mode") == "worker").items():
        text = (release / "deploy/systemd" / f"uenv-{role}.service").read_text()
        text = re.sub(r"(?m)^StateDirectory=.*\n", "", text)
        text = re.sub(r"(?m)^EnvironmentFile=.*\n", "", text)
        text = text.replace("/opt/uenv/current", str(home / "current"))
        text = text.replace("/etc/uenv", str(home / "configuration"))
        text = text.replace(f"/var/lib/uenv/{role}", str(home / "state" / role))
        if role != "worker":
            user = f"uenv-{settings['name']}-{role}"
            text = text.replace("User=uenv", "User=" + user).replace("Group=uenv", "Group=" + user)
        else:
            text = text.replace("--config " + str(home / "configuration/worker.json"),
                "--config " + str(home / "configuration/worker.json") + " --delegate-cgroup '" + json.dumps(CONTROL, separators=(',', ':')) + "'")
            text = text.replace("[Service]", "[Service]\nDelegate=cpu memory pids")
        units[name] = text
    return units


def switch_link(path, target):
    if path.exists() and not path.is_symlink():
        raise ValueError(f"Refuse replacing a real directory: {path}")
    temporary = path.parent / (".link-" + secrets.token_hex(8))
    temporary.symlink_to(target)
    os.replace(temporary, path)


def http_json(url, token=None):
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token} if token else {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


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


def check_services(home, state):
    settings = state["settings"]
    if settings.get("mode") == "worker":
        if not active(state["units"]["worker"]):
            raise ValueError("Owned Worker service is not active")
        release = Path(state["active"]["release"])
        run([release / "bin/uenv-worker", "--config", home / "configuration/worker.json", "--check-health"], capture_output=True)
        return {"services": "passed", "worker_registration": "passed"}
    token = (home / "credentials/server/metrics.token").read_text().strip()
    workers = wait_for(lambda: http_json(f"http://127.0.0.1:{settings['ports']['metrics']}/workers", token))
    matching = [row for row in workers if row["registration"]["worker_id"] == "worker-1"
                and row.get("heartbeat") and not row["draining"] and time.time()*1000 - row["seen_at_ms"] < 30000]
    if not matching or not all(active(unit) for unit in state["units"].values()):
        raise ValueError("Owned services or fresh Worker registration are not ready")
    expected = {json.dumps(row['component'], sort_keys=True) for row in read(home / "configuration/catalog.json")["components"]}
    actual = {json.dumps(row, sort_keys=True) for row in matching[0]["registration"]["components"]}
    if actual != expected:
        raise ValueError("Registered Worker component identities differ from the installed catalog")
    return {"services": "passed", "worker_registration": "passed"}


def check_units(state):
    for unit, digest in state["unit_hashes"].items():
        check_unit_origin(unit)
        path = UNIT_DIRECTORY / unit
        if path.is_symlink() or file_digest(path) != digest:
            raise ValueError(f"Owned service was modified: {unit}; preserve and reconcile it first")


def check_configuration(state):
    for filename, digest in state.get("configuration_hashes", {}).items():
        path = Path(filename)
        if path.is_symlink() or not path.is_file() or file_digest(path) != digest:
            raise ValueError(f"User-modified configuration retained: {filename}. Reconcile it before automated maintenance.")


def quiesce(home, state):
    check_units(state)
    worker = state["units"]["worker"]
    if active(worker):
        content(Path(state["active"]["release"]), "drain", {"config": str(home / "configuration/worker.json"), "timeout": 180})
    for role in ("worker", "server", "hub"):
        if role in state["units"] and state["units"][role] in state["unit_hashes"]:
            run(["systemctl", "stop", state["units"][role]])


def backup_state(home, state):
    destination = home / "backups" / (time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4))
    destination.mkdir(parents=True, mode=0o700)
    write_json(destination / "deployment.json", state)
    shutil.copytree(home / "configuration", destination / "config")
    for role in ("hub", "server", "worker"):
        source = home / "state" / role / (role + ".db")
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
    current = home / 'current'
    if current.is_symlink() and str(current.readlink()) in state.get('owned_releases', []):
        current.unlink()


def start_services(state):
    run(["systemctl", "daemon-reload"])
    for role in ("hub", "server", "worker"):
        if role in state["units"]:
            run(["systemctl", "enable", "--now", state["units"][role]])


def user_files(home, release, settings):
    import pwd
    user = pwd.getpwnam(settings["client_user"])
    experiments = home / "experiments"
    if experiments.is_symlink():
        raise ValueError("User experiment directory is a symlink; retained")
    experiments.mkdir(mode=0o700, exist_ok=True)
    own(experiments, (user.pw_uid, user.pw_gid), 0o700)
    for p in (home / "credentials/client").iterdir():
        own(p, (user.pw_uid, user.pw_gid), 0o600)
    own(home / "credentials/client", (user.pw_uid, user.pw_gid), 0o700)
    generated = content(release, "examples", {"release": str(release), "catalog": str(home / "configuration/catalog.json")})
    hub = settings["hub_endpoint"] or f"http://127.0.0.1:{settings['ports']['hub']}"
    request = {"directory": str(experiments), "home": str(home), "hub": hub,
        "server": f"http://127.0.0.1:{settings['ports']['server']}", "generated": generated,
        "catalog": read(home / "configuration/catalog.json"),
        "evaluate": (release / "deploy/local/evaluate.py").read_text()}
    # Never perform root writes through directories controlled by the client user.
    run([release / "venv/bin/python", "-I", release / "scripts/deployment_content.py", "user-files"],
        input=json.dumps(request), text=True, capture_output=True,
        user=user.pw_uid, group=user.pw_gid, extra_groups=[])


def deploy(source, home, settings, state, action):
    identity = file_digest(source / "SHA256SUMS")
    release = home / "releases" / identity[:20]
    extra = hashlib.sha256(json.dumps({"additions": settings.get("additions", []), "optional_components": settings.get("optional_components", [])}, sort_keys=True).encode()).hexdigest()[:12]
    generation = home / "generations" / (identity[:20] + "-" + extra)
    previous = json.loads(json.dumps(state.get("active")))
    if previous:
        previous.setdefault("settings", json.loads(json.dumps(state["settings"])))
    if previous:
        check_configuration(state)
    state_path = home / "deployment-state.json"

    if action == "install" and previous:
        if previous["release"] != str(release) or previous["settings"] != settings:
            raise ValueError("Existing deployment differs; use an explicit upgrade/maintenance action")
        if state.get("current_step") == "complete":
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
    identities = {} if settings.get("mode") == "worker" else {role: ensure_identity(f"uenv-{settings['name']}-{role}") for role in ("server", "hub")}
    generation.mkdir(parents=True, exist_ok=True)
    def runtime():
        if not (generation / "rootfs").exists():
            with release_directory(release / "runtime/rootfs.tar.gz") as rootfs:
                # Atomic publication of a fully extracted runtime. No mounts are involved.
                temporary = generation / (".rootfs-" + secrets.token_hex(8))
                shutil.copytree(rootfs, temporary)
                os.rename(temporary, generation / "rootfs")
    step("runtime", runtime)
    def configuration():
        marker = generation / "components.json"
        if marker.exists():
            content(release, "assemble", {"release": str(release), "rootfs": str(generation / "rootfs"),
                    "additions": settings.get("additions", []), "optional_components": settings.get("optional_components", [])})
            return read(marker)
        result = build_configuration(home, release, generation, settings, identities)
        write_json(marker, result, 0o644)
        return result
    components = step("configuration", configuration)
    (home / "state/worker/sessions").mkdir(mode=0o700, parents=True, exist_ok=True)
    if settings.get("mode") != "worker":
        run([release / "bin/uenv-server", "--config", generation / "config/server.json", "--check-config"])
    probe_unit = f"uenv-{settings['name']}-probe-{secrets.token_hex(4)}"
    step("runtime_probe", lambda: run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit", probe_unit,
        "--property=Delegate=cpu memory pids", release / "bin/uenv-worker", "--config", generation / "config/worker.json",
        "--delegate-cgroup", json.dumps(CONTROL), "--probe-runtime"], timeout=240))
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
        state["units"] = unit_names(settings["name"], bool(settings["hub_endpoint"]), settings.get("mode") == "worker")
        for unit, text in units.items():
            path = UNIT_DIRECTORY / unit
            if path.exists() and file_digest(path) != state.get("unit_hashes", {}).get(unit):
                raise ValueError("Service unit changed since preflight")
            attempted_units[unit] = text.encode()
            atomic(path, text, 0o644)
            state.setdefault("unit_hashes", {})[unit] = file_digest(path)
            write_json(state_path, state)
        switch_link(home / "current", release)
        switch_link(home / "configuration", generation / "config")
        state["settings"] = settings
        state["previous"] = previous
        state["active"] = {"release": str(release), "generation": str(generation),
                           "settings": json.loads(json.dumps(settings))}
        state["configuration_hashes"] = {str(p): file_digest(p) for p in (generation / "config").iterdir() if p.is_file()}
        write_json(state_path, state)
        new_services_started = True
        # Import only into this deployment's newly created local Hub. External Hub stays read-only.
        if "hub" in state["units"]:
            run(["systemctl", "daemon-reload"])
            run(["systemctl", "enable", "--now", state["units"]["hub"]])
            wait_for(lambda: http_json(f"http://127.0.0.1:{settings['ports']['hub']}/healthz"))
        hub = settings["hub_endpoint"] or f"http://127.0.0.1:{settings['ports']['hub']}"
        hub_report = step("hub_contents", lambda: content(release, "hub", {"release": str(release), "endpoint": hub,
            "admin_token_file": str(home / "credentials/hub/admin.token"), "reader_token_file": str(home / "credentials/client/hub.token"),
            "publish": not bool(settings["hub_endpoint"])}))
        step("services", lambda: start_services(state))
        report = step("registration", lambda: wait_for(lambda: check_services(home, state)))
        if settings.get("mode") != "worker":
            step("user_files", lambda: user_files(home, release, settings))
        report.update(hub_report)
        report.update({"programs": "passed", "backend_isolation": "passed", "role_imports": "passed", "network": "passed",
            "components": components, "model_task": "pending: configure model and explicitly run experiments/evaluate.py",
            "default_tools": "pending: representative task/tool acceptance is separate from package loading"})
        write_json(home / "report.json", report, 0o644)
        state["current_step"] = "complete"
        state.pop("failure", None)
        state.pop("uninstalled", None)
        write_json(state_path, state)
    except BaseException:
        if previous:
            if new_services_started:
                quiesce(home, state)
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
                                 (home / "configuration", Path(previous["generation"]) / "config")):
                if not link.is_symlink() or link.resolve() != target.resolve():
                    switch_link(link, target)
            state["active"] = previous
            if old_previous is None:
                state.pop("previous", None)
            else:
                state["previous"] = old_previous
            state["settings"] = previous["settings"]
            state["configuration_hashes"] = {str(p): file_digest(p) for p in (Path(previous["generation"]) / "config").iterdir() if p.is_file()}
            start_services(state)
            write_json(state_path, state)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--prefix", type=Path)
    parser.add_argument("--mode", choices=("program-only", "local", "worker"))
    parser.add_argument("--join-config", type=Path, help="Existing Server administrator's Worker identity, addresses and TLS files")
    parser.add_argument("--action", choices=("install", "check", "upgrade", "rollback", "add-components", "uninstall"), default="install")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--name", default="local")
    parser.add_argument("--cpu", type=float, default=2)
    parser.add_argument("--memory-gib", type=float, default=4)
    parser.add_argument("--disk-gib", type=float, default=4)
    parser.add_argument("--process-limit", type=int, default=256)
    parser.add_argument("--server-port", type=int, default=19100)
    parser.add_argument("--worker-port", type=int, default=19110)
    parser.add_argument("--hub-port", type=int, default=19120)
    parser.add_argument("--metrics-port", type=int, default=19130)
    parser.add_argument("--bubblewrap", default=shutil.which("bwrap") or "/usr/bin/bwrap")
    parser.add_argument("--client-user", default=os.environ.get("SUDO_USER", "root"))
    parser.add_argument("--hub-endpoint", default="")
    parser.add_argument("--hub-token-file", default="")
    parser.add_argument("--component-bundle", type=Path, action="append", default=[])
    parser.add_argument("--with-openhands", action="store_true", help="Enable the matching optional component and runtime shipped by this release")
    args = parser.parse_args(argv)
    mode = args.mode or ("program-only" if args.bundle and args.prefix and args.action == "install" else "local")
    source_bundle = args.bundle or ROOT
    if mode == "program-only":
        if args.action != "install":
            parser.error("Program-only mode only supports installation")
        if not args.prefix:
            parser.error("Program-only mode requires --prefix")
        if args.plan:
            with release_directory(source_bundle) as source:
                validate_release(source)
            print(json.dumps({"mode": mode, "prefix": str(args.prefix), "services": "unchanged"}))
        else:
            install_program(["--bundle", str(source_bundle), "--prefix", str(args.prefix)])
        return
    if sys.platform != "linux":
        parser.error("Full deployment requires Linux")
    home = safe_home(args.prefix or "/opt/uenv")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", args.name):
        parser.error("Use a short lowercase deployment name")
    state_path = home / "deployment-state.json"
    state = read(state_path) if state_path.exists() else {}
    if state and (state.get("format") != 1 or state.get("home") != str(home)):
        raise ValueError("Deployment journal identity/version does not match this prefix")
    if home.exists() and not state and any(home.iterdir()):
        raise ValueError("Prefix is nonempty and is not an owned deployment")
    settings = state.get("settings") or {"name": args.name, "cpu": args.cpu, "memory_gib": args.memory_gib,
        "disk_gib": args.disk_gib, "process_limit": args.process_limit, "bubblewrap": str(Path(args.bubblewrap).resolve()),
        "mode": mode, "client_user": args.client_user, "hub_endpoint": args.hub_endpoint, "hub_token_file": args.hub_token_file,
        "ports": {"server": args.server_port, "worker": args.worker_port, "hub": args.hub_port, "metrics": args.metrics_port}, "additions": []}
    settings = json.loads(json.dumps(settings))
    if args.with_openhands:
        settings["optional_components"] = ["openhands"]
    if settings.get("mode") == "worker" and "join" not in settings:
        if not args.join_config or not settings["hub_endpoint"]:
            parser.error("Worker-only installation requires --join-config, --hub-endpoint and --hub-token-file")
        join = read(args.join_config)
        required = {"worker_id", "server_endpoint", "listen", "endpoint", "token_file", "dispatch_key_file", "tls"}
        if not required.issubset(join) or set(join) - required - {"epoch"}:
            raise ValueError("Join configuration must contain only the documented Worker connection fields")
        if not isinstance(join["worker_id"], str) or not join["worker_id"] or type(join.get("epoch", 1)) is not int or join.get("epoch", 1) < 1:
            raise ValueError("Worker join requires a nonempty identity and positive Server epoch")
        from urllib.parse import urlsplit
        for key in ("server_endpoint", "endpoint"):
            endpoint = urlsplit(join[key])
            if endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
                raise ValueError("Join endpoints must be HTTP(S) origins")
            if endpoint.scheme == "http" and endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Remote Worker/Server connections require TLS")
        if urlsplit(join["endpoint"]).scheme == "https" and not join["tls"]:
            raise ValueError("HTTPS Worker endpoint requires certificate/private_key")
        settings["ports"]["worker"] = int(join["listen"].rsplit(':', 1)[1])
        settings["join"] = join
    if settings["hub_endpoint"]:
        from urllib.parse import urlsplit
        endpoint = urlsplit(settings["hub_endpoint"])
        local_http = endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
        if (endpoint.scheme != "https" and not local_http) or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment or endpoint.path not in {"", "/"}:
            raise ValueError("External Hub requires a plain HTTPS origin and a token file")
        if not Path(settings["hub_token_file"]).is_file():
            raise ValueError("External Hub reader credential file is required")
    if args.component_bundle:
        if args.action != "add-components":
            parser.error("--component-bundle requires --action add-components")
        settings["additions"] += [str(p.resolve(strict=True)) for p in args.component_bundle]
    if args.action in {"check", "rollback", "uninstall", "add-components"}:
        if args.action == "uninstall" and state.get("uninstalled"):
            print("Already uninstalled; retained configuration, credentials and data were not changed")
            return
        if not state.get("active"):
            raise ValueError("No active owned deployment")
        source_bundle = Path(state["active"]["release"])
    if args.action == "check":
        print(json.dumps(check_services(home, state), indent=2))
        return
    if args.action in {"rollback", "uninstall"}:
        check_units(state)
        print(json.dumps({"action": args.action, "owned_services": state["units"],
            "remove_programs": state.get("owned_releases", []) if args.action == "uninstall" else [],
            "retain": ["data", "credentials", "experiments", "configuration", "database backups"]}, indent=2))
        if args.plan:
            return
        if not args.yes and input("Confirm this maintenance window [y/N]: ").lower() != "y":
            return
        if os.geteuid() != 0:
            raise PermissionError("Service maintenance requires root")
        with deployment_lock(home):
            if args.action == "rollback":
                previous = state.get("previous")
                if not previous:
                    raise ValueError("No previous deployment recorded")
                current_spec = read(Path(state["active"]["release"]) / "deployment.json")
                previous_spec = read(Path(previous["release"]) / "deployment.json")
                if current_spec["data_schema"] not in previous_spec["compatible_data_schemas"]:
                    raise ValueError("Rollback needs an explicit database restore plan; refusing to lose results")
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
                state["configuration_hashes"] = {str(p): file_digest(p) for p in (Path(state["active"]["generation"]) / "config").iterdir() if p.is_file()}
                switch_link(home / "current", Path(state["active"]["release"]))
                switch_link(home / "configuration", Path(state["active"]["generation"]) / "config")
                write_json(state_path, state)
                start_services(state)
                report = wait_for(lambda: check_services(home, state))
                if state["settings"].get("mode") != "worker":
                    user_files(home, Path(state["active"]["release"]), state["settings"])
                report.update({"maintenance": "rollback", "components": read(Path(state["active"]["generation"]) / "components.json"),
                    "model_task": "pending: validate tasks after rollback", "backend_isolation": "not rechecked after rollback"})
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
        preflight(source, home, settings, state)
        print(json.dumps({"mode": settings["mode"], "action": args.action, "prefix": str(home), "settings": settings,
            "services": unit_names(settings["name"], bool(settings["hub_endpoint"]), settings.get("mode") == "worker"),
            "changes": ["install verified programs and default runtime", "create private credentials and service identities",
                        "initialize only the new local Hub", "install and start owned systemd units"],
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
                deploy(source, home, settings, state, args.action)
            except BaseException as error:
                # Never include subprocess output/request bodies: they may contain secrets.
                state["failure"] = {"step": state.get("current_step"), "type": type(error).__name__,
                    "recovery": "Inspect the owned service logs, fix the reported prerequisite, then repeat the same command. Configuration, credentials and data are retained."}
                write_json(state_path, state)
                print(json.dumps(state["failure"]), file=sys.stderr)
                raise
    print(f"Deployment report: {home}/report.json")
    if settings.get("mode") != "worker":
        print(f"User files: {home}/experiments")


if __name__ == "__main__":
    main()
