"""Coordinate the existing node installer across local/SSH targets."""

import argparse
from copy import deepcopy
import os
import re
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
# Complete releases bundle these deployment-only dependencies outside service wheels.
if (ROOT / "runtime/controller-deps").is_dir():
    sys.path.insert(0, str(ROOT / "runtime/controller-deps"))
from deploy.installer.topology import load_cluster, effective_configs, check_host_layout
from deploy.installer.content import yaml
from deploy.installer.state import atomic, write_json, deployment_lock
from deploy.installer.configuration import configuration_changes
from deploy.installer.node import worker_startup_timeout
from deploy.installer.release import release_directory, validate_release
from deploy.installer.release_files import file_digest, payload_files
from deploy.installer.ssh import connection
from deploy.installer.tls import certificates


def stage_path(client, cluster, node, release_identity=None):
    # Names are validated before reaching the shell. Never accept a target path
    # supplied by a remote response without checking its canonical ownership.
    cache = node.staging_directory or client.run(
        ["sh", "-c", 'printf %s "${XDG_CACHE_HOME:-$HOME/.cache}"']
    )
    root = PurePosixPath(cache)
    if not root.is_absolute() or any(c in cache for c in "\n\r\0") or ".." in root.parts:
        raise ValueError("Invalid target cache directory")
    path = str(root / "uenv-clusters" / cluster.name / node.name)
    if release_identity is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", release_identity):
            raise ValueError("Invalid staging release identity")
        path = str(PurePosixPath(path) / "releases" / release_identity)
    client.run(["mkdir", "-p", "--", path])
    actual = client.run(["realpath", "--", path]).strip()
    if actual != path:
        raise ValueError("Staging path contains a symlink")
    client.run(["chmod", "700", "--", path])
    return path


def pack_release(source, destination):
    with tarfile.open(destination, "w:gz") as archive:
        for name, p in sorted(payload_files(source).items()):
            archive.add(p, arcname="release/" + name, recursive=False)
        archive.add(
            source / "SHA256SUMS", arcname="release/SHA256SUMS", recursive=False
        )


def node_command(node, stage, cluster, *, phase=None, action="install", plan=False):
    name = cluster.name + "-" + node.name
    if len(name) > 16:
        name = cluster.name[:7] + "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
    command = [
        "bash",
        stage + "/release/install.sh",
        "--bundle",
        stage + "/release",
        "--prefix",
        node.install_dir,
        "--name",
        name,
        "--roles",
        ",".join(node.roles),
        "--cluster-node",
        "--hub-endpoint",
        cluster.endpoint("hub"),
        "--config-dir",
        stage + "/config",
        "--yes",
        "--action",
        action,
    ]
    if phase:
        command += ["--phase", phase]
    if plan:
        command += ["--plan"]
    role = node.roles[0]
    if cluster.tls["mode"] != "disabled":
        command = [
            "env",
            "UENV_CA_CERT=" + stage + f"/config/tls/{role}/ca.crt",
            *command,
        ]
    if role in node.service_auth:
        command=["env","UENV_SERVICE_AUTH_FILE="+node.service_auth[role],*command]
    return command


def upload_node(client, node, stage, cluster, archive, folder):
    archive_hash = file_digest(archive)
    target = stage + "/release.tar.gz"
    client.upload(archive, target)
    if client.run(["sha256sum", target]).split()[0] != archive_hash:
        raise ValueError("Remote release checksum mismatch")
    # A stable directory lets subsequent invocations compare the same node inputs.
    client.run(["mkdir", "-p", stage + "/release", stage + "/config"])
    client.run(
        ["tar", "-xzf", target, "--strip-components=1", "-C", stage + "/release"]
    )
    cfg = effective_configs(cluster, node)
    files = {}
    for role, value in cfg.items():
        local = folder / (role + ".yaml")
        atomic(local, yaml.safe_dump(value, sort_keys=False))
        files[role + ".yaml"] = local
    info = folder / "node.json"
    write_json(
        info,
        {
            "endpoints": {
                role: cluster.endpoint(role) for role in node.roles if role != "worker"
            },
            "client": {role: cluster.endpoint(role) for role in ("server", "hub")},
            "publish_client_command": node.publish_client_command,
            **({"systemd_slice": node.systemd_slice} if node.systemd_slice else {}),
            **({"registry_auth": node.registry_auth} if node.registry_auth else {}),
            "service_auth":node.service_auth
        },
    )
    files["node.json"] = info
    if cluster.tls["mode"] != "disabled":
        for role in node.roles:
            client.run(["mkdir", "-p", stage + "/config/tls/" + role])
            for name in ("ca.crt", "certificate.pem", "private-key.pem"):
                files["tls/" + role + "/" + name] = (
                    folder.parent / "certificates" / node.name / role / name
                )
    for name, path in files.items():
        client.upload(path, stage + "/config/" + name)


def publication_command(node, cluster):
    ca = node.install_dir + "/config/../tls/hub/ca.crt"
    return [
        "env",
        *(["UENV_SERVICE_AUTH_FILE="+node.service_auth["hub"]] if "hub" in node.service_auth else []),
        *(["UENV_CA_CERT=" + ca] if cluster.tls["mode"] != "disabled" else []),
        node.install_dir + "/current/venv/bin/python",
        "-I",
        "-B",
        node.install_dir + "/current/deploy/installer/operations.py",
        "publish", "--prefix", node.install_dir,
        "--endpoint", cluster.endpoint("hub"),
    ]


def report_workers(client, node, cluster, expected):
    cfg = effective_configs(cluster, node)["server"]
    listen = cfg.get("metrics", {}).get("listen")
    if not listen:
        raise ValueError(
            "Cluster verification requires loopback Server metrics endpoint"
        )
    env = (
        ["env", "UENV_CA_CERT=" + node.install_dir + "/config/../tls/server/ca.crt"]
        if cluster.tls["mode"] != "disabled"
        else []
    )
    return json.loads(
        client.run(
            [
                *env,
                node.install_dir + "/current/venv/bin/python",
                "-I",
                "-B",
                node.install_dir + "/current/deploy/installer/content.py",
                "workers",
            ],
            input=json.dumps({"metrics": listen, "expected": expected}),
            root=True,
        )
    )


def installed_node(client, node):
    """Read the installed node through its operation interface; never activate services."""
    output = client.run([
        "sh", "-c",
        'if test -f "$1/deployment-state.json" && test -x "$1/current/venv/bin/python"; then '
        'if ! test -f "$1/current/deploy/installer/operations.py"; then '
        'echo "Installed node uses an older installer layout; use its matching release installer for maintenance until a supported deployment upgrade is complete." >&2; exit 2; fi; '
        'exec "$1/current/venv/bin/python" -I -B "$1/current/deploy/installer/operations.py" inspect --prefix "$1"; else printf null; fi',
        "uenv-inspect", node.install_dir,
    ], root=True)
    return json.loads(output)


def installed_configuration(client, node):
    """Read untouched dependency configuration through its installed helpers.

    A scoped Worker install does not maintain the dependency's service units.
    Configuration integrity remains mandatory; live registration is verified
    against Server at the end. The installed release owns its configuration
    format, including on nodes using an older release than the new Worker.
    """
    script = '''import json, sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str((home / "current").resolve()))
from deploy.installer.node import safe_home, read, check_configuration, content
from deploy.installer.release_files import file_digest
home = safe_home(home)
state = read(home / "deployment-state.json")
if state.get("home") != str(home) or state.get("format") != 1:
    raise ValueError("Deployment journal identity/version mismatch")
if state.get("configuration_update"):
    raise ValueError("Untouched node has an interrupted configuration update")
check_configuration(state)
release = (home / "current").resolve()
print(json.dumps({"step": state.get("current_step"),
    "release": file_digest(release / "SHA256SUMS"),
    "publish_client_command": state["settings"].get("publish_client_command", True),
    "systemd_slice": state["settings"].get("systemd_slice"),
    "registry_auth": state["settings"].get("registry_auth", {}),
    "service_auth": state["settings"].get("service_auth", {}),
    "configs": content(release, "configurations", {"directory": str(home / "config"),
        "roles": list(state["units"])})}))
'''
    output = client.run(["sh", "-c",
        'if test -f "$1/deployment-state.json" && test -x "$1/current/venv/bin/python"; then '
        'exec "$1/current/venv/bin/python" -I -B -c "$2" "$1"; else printf null; fi',
        "uenv-config-inspect", node.install_dir, script], root=True)
    return json.loads(output)


def selected_worker_nodes(cluster, names):
    if names is None:
        return None
    if not names or len(set(names)) != len(names):
        raise ValueError("--nodes requires distinct topology node names")
    known = {node.name: node for node in cluster.nodes}
    if set(names) - known.keys():
        raise ValueError("--nodes contains an unknown topology node")
    if any(set(known[name].roles) != {"worker"} for name in names):
        raise ValueError("--nodes currently selects Worker-only nodes; use the full cluster command for other roles")
    return set(names)


def node_operation(client, node, operation, request=None, *, management_root=None):
    root = node.install_dir + "/current" if management_root is None else str(management_root)
    from pathlib import PurePosixPath
    if not PurePosixPath(root).is_absolute() or ".." in PurePosixPath(root).parts:
        raise ValueError("MANAGEMENT_ROOT_MUST_BE_ABSOLUTE")
    return json.loads(client.run([
        node.install_dir + "/current/venv/bin/python", "-I", "-B",
        root + "/deploy/installer/operations.py",
        operation, "--prefix", node.install_dir,
    ], input=json.dumps(request or {}), root=True, timeout=None))


def recover_node_configuration(client, node):
    return node_operation(client, node, "recover")


def update_node_configuration(client, node, expected, desired, *, check_only=False, worker_paused=False):
    return node_operation(client, node, "configure", {
        "expected": expected, "desired": desired, "check_only": check_only,
        "worker_paused": worker_paused,
    })


def add_node_process_profile(client, node, expected, desired, *, check_only=False, worker_paused=False, management_root=None):
    """Explicit additive profile operation using the shared node dispatcher.

    Optional management_root is an immutable staged management release whose
    authority is verified by its publication/stage owner before this call.
    Call Worker maintenance first; the node rechecks actual inactive/PID0 state.
    """
    return node_operation(client,node,'profile-add',{'expected':expected,'desired':desired,
        'check_only':check_only,'worker_paused':worker_paused},management_root=management_root)


def maintain_worker_node(client, node, *, resume=False):
    return node_operation(client, node, "worker", {"resume": resume})


def host_inventory(client, node):
    # Standard Linux utilities are available before installation Python exists.
    output = client.run([
        "sh", "-ec",
        'cat /proc/sys/kernel/random/boot_id; realpath -m -- "$1"; '
        'getconf _NPROCESSORS_ONLN; '
        "awk '/^MemTotal:/{print $2*1024}' /proc/meminfo",
        "uenv-host", node.install_dir,
    ])
    identity, path, cpu, memory = output.strip().splitlines()
    return identity, path, int(cpu), int(float(memory))


def check_hosts(cluster, inventories):
    groups, paths = {}, {}
    for node in cluster.nodes:
        identity, path, cpu, memory = inventories[node.name]
        groups.setdefault(identity, []).append(node)
        paths[node.name] = path
    for group in groups.values():
        check_host_layout(group, paths)
        _, _, cpu, memory = inventories[group[0].name]
        capacities = [n.configs['worker']['resource_capacity'] for n in group if 'worker' in n.roles]
        if sum(c['cpu_cores'] for c in capacities) > cpu:
            raise ValueError('Combined Worker CPU exceeds host capacity: ' + ', '.join(n.name for n in group))
        if sum(c['memory_bytes'] for c in capacities) + len(group) * 2**30 > memory:
            raise ValueError('Combined Worker memory exceeds host capacity: ' + ', '.join(n.name for n in group))


def execute(cluster, source, state_dir, *, check=False, interactive=True, nodes=None):
    scoped_nodes = selected_worker_nodes(cluster, nodes)
    credential_cache = {}
    clients = {}
    stages = {}
    expected_workers = {}
    report = {"cluster": cluster.name, "nodes": {}}
    old = state_dir / "report.json"
    if old.exists():
        previous = json.loads(old.read_text())
        report["nodes"] = previous.get("nodes", {}).copy()
        report["paused_workers"] = previous.get("paused_workers", []).copy()
        if set(previous.get("nodes", {})) - set(n.name for n in cluster.nodes):
            raise ValueError("Removing nodes requires explicit maintenance; retained")
        for node in cluster.nodes:
            saved = previous.get("nodes", {}).get(node.name, {})
            for key in ("address", "install_dir", "roles", "publish_client_command", "systemd_slice", "registry_auth", "service_auth"):
                if key in saved and saved[key] != getattr(node, key):
                    raise ValueError(
                        f"Changing installed node {node.name}/{key} installation setting requires explicit maintenance"
                    )
    try:
        with ExitStack() as stack:
            for node in cluster.nodes:
                print(f"CONNECT {node.name}", flush=True)
                clients[node.name] = stack.enter_context(
                    connection(
                        node,
                        credential_cache,
                        interactive=interactive,
                        known_hosts=state_dir / "known_hosts",
                    )
                )
            observed = {n.name: (installed_configuration(clients[n.name], n)
                                if scoped_nodes is not None and n.name not in scoped_nodes
                                else installed_node(clients[n.name], n)) for n in cluster.nodes}
            for node in cluster.nodes:
                if observed[node.name] and observed[node.name].get("configuration_update"):
                    if scoped_nodes is not None and node.name not in scoped_nodes:
                        raise ValueError(f"Node {node.name} outside --nodes requires recovery")
                    if check:
                        raise ValueError("Configuration update was interrupted; repeat the install command to recover")
                    recover_node_configuration(clients[node.name], node)
                    observed[node.name] = installed_node(clients[node.name], node)
            # A previous controller interruption can leave intentionally paused
            # Workers. The journal records only Workers that were ready before it.
            if check and report.get("paused_workers"):
                raise ValueError("An interrupted update left Workers paused; repeat the install command to recover")
            for name in list(report.get("paused_workers", [])):
                if scoped_nodes is not None and name not in scoped_nodes:
                    raise ValueError(f"Paused node {name} outside --nodes requires recovery")
                node = next(n for n in cluster.nodes if n.name == name)
                maintain_worker_node(clients[name], node, resume=True)
                observed[name] = installed_node(clients[name], node)
                report["paused_workers"].remove(name)
                write_json(old, report)
            pending = []
            changed_nodes = []
            installed_configs = {}
            verified_nodes = {}
            inventories = {n.name: host_inventory(clients[n.name], n) for n in cluster.nodes}
            check_hosts(cluster, inventories)
            for node in cluster.nodes:
                installed = observed[node.name]
                if installed and installed.get("systemd_slice") != node.systemd_slice:
                    raise ValueError(f"Changing installed node {node.name}/systemd_slice installation setting requires explicit maintenance")
                if installed and installed.get("registry_auth", {}) != node.registry_auth:
                    raise ValueError(f"Changing installed node {node.name}/registry_auth installation setting requires explicit maintenance")
                if scoped_nodes is not None and node.name not in scoped_nodes:
                    if not installed or installed.get("step") != "complete":
                        raise ValueError(f"Node {node.name} outside --nodes must already be installed")
                    if installed.get("publish_client_command", True) != node.publish_client_command:
                        raise ValueError(f"Node {node.name} outside --nodes has a different installation setting")
                    if configuration_changes(installed["configs"], effective_configs(cluster, node)):
                        raise ValueError(f"Node {node.name} configuration change is outside --nodes")
                    print(f"PRESERVED {node.name}", flush=True)
                    continue
                if installed:
                    if ("publish_client_command" in installed
                            and installed["publish_client_command"] != node.publish_client_command):
                        raise ValueError(f"Changing installed node {node.name}/publish_client_command installation setting requires explicit maintenance")
                    desired = effective_configs(cluster, node)
                    installed_configs[node.name] = installed['configs']
                    changes = configuration_changes(installed['configs'], desired)
                    if changes:
                        if check or installed['step'] != 'complete':
                            raise ValueError(f"Node {node.name}/configuration differs from the installed configuration")
                        changed_nodes.append(node)
                    if installed.get('health_error'):
                        raise ValueError(installed['health_error'])
                    if not check and installed['release'] != file_digest(source / 'SHA256SUMS'):
                        raise ValueError(f"Changing installed node {node.name}/release installation setting requires explicit maintenance")
                    if installed['step'] == 'complete':
                        if node not in changed_nodes:
                            verified_nodes[node.name] = installed['report']
                            print(f"UNCHANGED {node.name}", flush=True)
                        continue
                if check:
                    raise ValueError(f"Node {node.name} installation is incomplete")
                if report['nodes'].get(node.name, {}).get('state') == 'ready':
                    raise ValueError(f"Completed node {node.name} has lost its installation; explicit maintenance required")
                pending.append(node)
            # Validate every proposed update before any service is stopped.
            for node in changed_nodes:
                update_node_configuration(clients[node.name], node, installed_configs[node.name],
                                          effective_configs(cluster, node), check_only=True)
            if pending:
                certificates(cluster, state_dir / "certificates")
                for node in pending:
                    stages[node.name] = stage_path(clients[node.name], cluster, node)
                archive = state_dir / "release.tar.gz"
                pack_release(source, archive)
                for node in pending:
                    print(f"UPLOAD {node.name}", flush=True)
                    folder = state_dir / node.name
                    folder.mkdir(exist_ok=True, mode=0o700)
                    upload_node(
                        clients[node.name],
                        node,
                        stages[node.name],
                        cluster,
                        archive,
                        folder,
                    )
                # Complete every node's installation preflight before activating any service.
                for node in pending:
                    print(f"CHECK {node.name}", flush=True)
                    clients[node.name].run(
                        node_command(
                            node, stages[node.name], cluster, phase="prepare", plan=True
                        ),
                        root=True,
                    )
                for node in pending:
                    print(f"PREPARE {node.name}", flush=True)
                    clients[node.name].run(
                        node_command(node, stages[node.name], cluster, phase="prepare"),
                        root=True,
                    )
                    report["nodes"][node.name] = {
                        "state": "prepared",
                        "publish_client_command": node.publish_client_command,
                        "systemd_slice": node.systemd_slice,
                        "registry_auth": node.registry_auth,
                        "service_auth":node.service_auth,
                        "address": node.address,
                        "install_dir": node.install_dir,
                        "roles": node.roles,
                    }
                    write_json(old, report)
                for role in ("hub", "server", "worker"):

                    def start(node):
                        print(f"START {node.name}/{role}", flush=True)
                        options = {"root": True}
                        if role == "worker":
                            deliver_registered_credentials(clients[node.name], node, state_dir)
                            preparation = node.configs["worker"]["runtime"].get("preparation", {})
                            limits = ({"worker_preparation_timeout_ms": preparation["total_timeout_ms"]}
                                      if "total_timeout_ms" in preparation else {})
                            # Activation runs archive preparation/probing, then
                            # waits for service prewarm. Neither should be cut
                            # short by the transport's default 30-minute limit.
                            options["timeout"] = 2 * worker_startup_timeout(limits) + 600
                        clients[node.name].run(
                            node_command(node, stages[node.name], cluster, phase=role),
                            **options,
                        )

                    selected = [n for n in pending if role in n.roles]
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        list(pool.map(start, selected))
                    if role == "hub" and not cluster.external_hub:
                        hub = next(n for n in cluster.nodes if "hub" in n.roles)
                        # Existing publication APIs enforce exact identities and immutable versions.
                        for worker in [n for n in pending if "worker" in n.roles]:
                            components = worker.configs["worker"]["components"]
                            clients[hub.name].run(
                                publication_command(
                                    hub, cluster
                                ),
                                root=True,
                                input=json.dumps(components),
                                timeout=1800,
                            )
            server_changes = any("server" in configuration_changes(installed_configs[n.name], effective_configs(cluster, n))
                                 for n in changed_nodes)
            try:
                if server_changes:
                    for node in [n for n in cluster.nodes if "worker" in n.roles]:
                        report.setdefault("paused_workers", []).append(node.name)
                        write_json(old, report)
                        print(f"DRAIN {node.name}/worker", flush=True)
                        maintain_worker_node(clients[node.name], node)
                for node in sorted(changed_nodes, key=lambda n: min(("hub", "server", "worker").index(r) for r in n.roles)):
                    print(f"UPDATE {node.name}", flush=True)
                    update_node_configuration(clients[node.name], node, installed_configs[node.name],
                                              effective_configs(cluster, node), worker_paused=server_changes and "worker" in node.roles)
            finally:
                # Keep unfinished entries in the journal if a restart fails.
                for name in list(report.get("paused_workers", [])):
                    node = next(n for n in cluster.nodes if n.name == name)
                    maintain_worker_node(clients[name], node, resume=True)
                    report["paused_workers"].remove(name)
                    write_json(old, report)
            for node in changed_nodes:
                verified = installed_node(clients[node.name], node)
                if verified.get("health_error"):
                    raise ValueError(verified["health_error"])
                verified_nodes[node.name] = verified["report"]
            for node in cluster.nodes:
                if scoped_nodes is not None and node.name not in scoped_nodes:
                    continue
                if node.name in verified_nodes:
                    output = verified_nodes[node.name]
                else:
                    output = json.loads(clients[node.name].run(
                        node_command(node, stages[node.name], cluster, phase="complete"),
                        root=True,
                    ))
                if "worker" in node.roles:
                    verified = output["verified_worker"]
                    desired = effective_configs(cluster, node)["worker"]
                    if verified["worker_id"] != desired["worker_id"] or verified["endpoint"] != desired["endpoint"]:
                        raise ValueError("Installed Worker identity differs from cluster configuration")
                    expected_workers[verified["worker_id"]] = verified
                report["nodes"][node.name] = {
                    "state": "ready",
                    "publish_client_command": node.publish_client_command,
                    "roles": node.roles,
                    "address": node.address,
                    "install_dir": node.install_dir,
                }
                write_json(old, report)
            server = next(n for n in cluster.nodes if "server" in n.roles)
            report["workers"] = report_workers(
                clients[server.name], server, cluster, expected_workers
            )
            report["server"] = cluster.endpoint("server")
            report["hub"] = cluster.endpoint("hub")
            report["state"] = "ready"
            if scoped_nodes is not None:
                report["checked_nodes"] = sorted(scoped_nodes)
            else:
                report.pop("checked_nodes", None)
            write_json(old, report)
            return report
    except BaseException as error:
        report["state"] = "failed"
        report["failure"] = type(error).__name__
        write_json(old, report)
        raise
    finally:
        credential_cache.clear()


def selected_maintenance_node(cluster, names):
    """Maintenance is explicit, single-node and never owns a shared Hub."""
    if not names or len(names) != 1:
        raise ValueError("Maintenance requires exactly one explicit --nodes target")
    matches = [node for node in cluster.nodes if node.name == names[0]]
    if len(matches) != 1 or not matches[0].roles or not set(matches[0].roles) <= {"server", "worker"}:
        raise ValueError("Maintenance target must be one Server/Worker node without Hub")
    return matches[0]


def installed_maintenance_identity(client, node):
    """Read the installed journal and public TLS identities through its owner."""
    script = r"""from pathlib import Path
import json,sys
home=Path(sys.argv[1]);sys.path.insert(0,str((home/'current').resolve()))
from deploy.installer import node
from deploy.installer.release_files import file_digest
home=node.safe_home(home);state=node.read(home/'deployment-state.json')
node.check_units(state);node.check_configuration(state)
previous=state.get('previous');tls={}
for role in state['units']:
 directory=Path(state['active']['generation'])/'tls'/role
 if directory.is_dir():tls[role]={name:file_digest(directory/name) for name in ('ca.crt','certificate.pem')}
print(json.dumps({'roles':sorted(state['units']),'previous_release':file_digest(Path(previous['release'])/'SHA256SUMS') if previous else None,'tls':tls}))
"""
    return json.loads(client.run([node.install_dir+'/current/venv/bin/python','-I','-B','-c',script,node.install_dir],root=True))


def maintenance_auth_check(client, node, stage, cluster):
    """Use the candidate SDK credential owner before any service changes."""
    request = {"roles": node.roles, "files": node.service_auth,
               "server_origin":cluster.endpoint("server"),
               "worker_origin":effective_configs(cluster,node).get("worker",{}).get("endpoint"),
               "origins": sorted({cluster.endpoint("hub"), cluster.endpoint("server"),
                   *([effective_configs(cluster, node)["worker"]["endpoint"]] if "worker" in node.roles else [])}),
               "worker_id": effective_configs(cluster, node).get("worker", {}).get("worker_id"),
               "worker_ids": [effective_configs(cluster,n)["worker"]["worker_id"] for n in cluster.nodes if "worker" in n.roles]}
    script = r"""import importlib.util,json,os,sys,zipfile
from pathlib import Path
stage=Path(sys.argv[1]);request=json.load(sys.stdin)
wheels=list((stage/'release/wheels').glob('uenv_sdk-*.whl'))+list((stage/'release/role-wheels').glob('uenv_sdk-*.whl'))
contents={zipfile.ZipFile(p).read('uenv/sdk/service_auth.py') for p in wheels}
if len(contents)!=1:raise ValueError('CANDIDATE_SERVICE_AUTH_OWNER_REQUIRED')
owner=type(sys)('candidate_service_auth');exec(compile(next(iter(contents)),'candidate_sdk/service_auth.py','exec'),owner.__dict__)
result={};role_credentials={}
for role in request['roles']:
 path=request['files'].get(role)
 if not path:raise ValueError('ROLE_SERVICE_AUTH_REQUIRED')
 os.environ['UENV_SERVICE_AUTH_FILE']=path
 value=owner.credentials();role_credentials[role]=value
 allowed={'server.episode','server.control','server.management'} if role=='server' else {'worker.dispatch'}
 scopes={scope for item in value['incoming'] for scope in item['scopes']}
 if scopes!=allowed:raise ValueError('ROLE_SERVICE_AUTH_SCOPES_DIVERGED')
 if role=='worker' and any(item.get('worker_id')!=request['worker_id'] for item in value['incoming']):raise ValueError('WORKER_SERVICE_AUTH_IDENTITY_DIVERGED')
 if role=='server' and any('server.control' in item['scopes'] and item.get('worker_id') not in request['worker_ids'] for item in value['incoming']):raise ValueError('CONTROL_SERVICE_AUTH_IDENTITY_DIVERGED')
 for origin in request['origins']:owner.authorization(origin)
 result[role]={'incoming_count':len(value['incoming']),'outgoing_count':len(value['outgoing']),'scopes_verified':True,'destinations_verified':True}
if {'server','worker'}<=role_credentials.keys():
 server=role_credentials['server'];worker=role_credentials['worker']
 for sender,receiver,origin,scope in [(worker,server,request['server_origin'],'server.control'),(server,worker,request['worker_origin'],'worker.dispatch')]:
  token=sender['outgoing'].get(origin)
  if not token or not any(entry['token']==token and scope in entry['scopes'] and (scope!='server.control' or entry.get('worker_id')==request['worker_id']) for entry in receiver['incoming']):
   raise ValueError('ROLE_SERVICE_AUTH_MUTUAL_TRUST_DIVERGED')
print(json.dumps(result))
"""
    return json.loads(client.run(["python3", "-I", "-B", "-c", script, stage],
                                 input=json.dumps(request), root=True))


def prepared_program_access(client, target, candidate, *, apply=False, phase=None):
    """Run the management source's verified access owners without changing the release."""
    if phase is not None and (phase not in {'server','worker','complete'} or not apply):
        raise ValueError('Invalid prepared maintenance phase')
    owners={}
    for name in ('release','node'):
        data=(ROOT/'deploy/installer'/f'{name}.py').read_bytes()
        owners[name]={'source':data.decode('utf-8'),'sha256':hashlib.sha256(data).hexdigest()}
    script=r"""import hashlib,json,sys,types
from pathlib import Path
request=json.load(sys.stdin);home=Path(sys.argv[1])
sys.path.insert(0,str((home/'current').resolve()))
import deploy.installer
for name in ('release','node'):
 item=request['owners'][name];source=item['source']
 if hashlib.sha256(source.encode('utf-8')).hexdigest()!=item['sha256']:raise ValueError('Management access owner source hash differs')
 fullname='deploy.installer.'+name
 module=types.ModuleType(fullname);module.__file__=str(home/'current/deploy/installer'/ (name+'.py'));module.__package__='deploy.installer'
 sys.modules[fullname]=module;setattr(deploy.installer,name,module)
 exec(compile(source,module.__file__,'exec'),module.__dict__)
from deploy.installer import node,release
home=node.safe_home(home);state=node.read(home/'deployment-state.json')
if state.get('home')!=str(home) or state.get('format')!=1 or state.get('current_step')!='prepared':raise ValueError('Prepared access journal differs')
node.check_units(state);node.check_configuration(state)
active=state['active']
if (home/'current').resolve()!=Path(active['release']):raise ValueError('Prepared access current identity differs')
if release.file_digest(Path(active['release'])/'SHA256SUMS')!=request['candidate']:raise ValueError('Prepared phase candidate differs')
if request['phase'] is not None:
 from types import SimpleNamespace
 args=SimpleNamespace(mode=None,bundle=Path(active['release']),prefix=home,name=state['settings']['name'],
  roles=','.join(node.roles_for(state['settings'])),cluster_node=True,phase=request['phase'],
  action='install',plan=False,yes=True,hub_endpoint='',json=False)
 import io
 from contextlib import redirect_stdout
 output=io.StringIO()
 with redirect_stdout(output):node.execute(args)
 report=json.loads(output.getvalue()) if output.getvalue().strip() else None
 print(json.dumps({'phase':request['phase'],'report':report,'owner_sha256':{k:v['sha256'] for k,v in request['owners'].items()}}))
 sys.exit(0)
program=release.prepare_program_access(Path(active['release']),request['candidate'],apply=request['apply'])
generation=node.prepare_generation_access(home,Path(active['generation']),state['configuration_hashes'],apply=request['apply'])
print(json.dumps({'program':program,'generation':generation,'owner_sha256':{k:v['sha256'] for k,v in request['owners'].items()}}))
"""
    return json.loads(client.run([target.install_dir+'/current/venv/bin/python','-I','-B','-c',script,target.install_dir],
        input=json.dumps({'owners':owners,'candidate':candidate,'apply':apply,'phase':phase}),root=True,timeout=None))


def prepared_maintenance_phases(client, target, stage, candidate):
    """Validate the existing prepared generation without preparing it again."""
    script = r"""import json,sys
from pathlib import Path
home=Path(sys.argv[1]);stage=Path(sys.argv[2]);candidate=sys.argv[3]
sys.path.insert(0,str((home/'current').resolve()))
from deploy.installer import node
from deploy.installer.release import validate_release
from deploy.installer.release_files import file_digest
home=node.safe_home(home);state=node.read(home/'deployment-state.json')
if state.get('format')!=1 or state.get('home')!=str(home) or state.get('current_step')!='prepared' or state.get('configuration_update'):
 raise ValueError('Prepared maintenance journal identity diverged')
active=state['active'];release=Path(active['release']);generation=Path(active['generation'])
if release.parent!=home/'releases' or generation.parent!=home/'generations' or release.resolve()!=release or generation.resolve()!=generation:
 raise ValueError('Prepared maintenance generation ownership diverged')
if (home/'current').resolve()!=release or file_digest(release/'SHA256SUMS')!=candidate:
 raise ValueError('Prepared maintenance active release diverged')
node.check_units(state);node.check_configuration(state);validate_release(stage/'release')
_,expected_release,expected_generation=node.deployment_paths(stage/'release',home,state['settings'])
if release!=expected_release or generation!=expected_generation:raise ValueError('Prepared generation differs from the declared candidate and configuration')
if file_digest(stage/'release/SHA256SUMS')!=candidate:raise ValueError('Prepared stage candidate diverged')
info=node.read(stage/'config/node.json')
for key in ('endpoints','client','publish_client_command','systemd_slice','registry_auth','service_auth'):
 default=True if key=='publish_client_command' else None if key=='systemd_slice' else {}
 if info.get(key,default)!=state['settings'].get(key,default):raise ValueError('Prepared stage settings diverged')
from deploy.installer.configuration import configuration_changes
actual=node.content(release,'configurations',{'directory':str(home/'config'),'roles':list(state['units'])})
staged=node.content(stage/'release','configurations',{'directory':str(stage/'config'),'roles':list(state['units'])})
if configuration_changes(actual,staged):raise ValueError('Prepared stage configuration diverged')
pending=[]
for role in ('server','worker'):
 if role not in state['units']:continue
 try:node.check_roles(home,state,[role])
 except Exception:pending.append(role)
 if role=='worker' and not state.get('worker_prepared') and role not in pending:pending.append(role)
print(json.dumps(pending+['complete']))
"""
    return json.loads(client.run([target.install_dir+'/current/venv/bin/python','-I','-B','-c',script,target.install_dir,stage,candidate],root=True))


def maintain_cluster_node(cluster, source, state_dir, *, action, nodes, interactive=True, plan_only=False):
    """Coordinate one installed node through the existing verified node lifecycle."""
    target = selected_maintenance_node(cluster, nodes)
    if action not in {"upgrade", "rollback"}:
        raise ValueError("Unsupported node maintenance action")
    old = state_dir / "report.json"
    prior = json.loads(old.read_text()) if old.is_file() else {}
    saved = prior.get('nodes', {})
    if set(saved) - {node.name for node in cluster.nodes}:
        raise ValueError("Maintenance cannot remove installed nodes")
    for node in cluster.nodes:
        for key in ('address','install_dir','roles','publish_client_command','systemd_slice','registry_auth','service_auth'):
            value = saved.get(node.name, {}).get(key)
            if key in saved.get(node.name,{}) and value != getattr(node,key):
                if not (node.name == target.name and key == 'service_auth' and action == 'upgrade'):
                    raise ValueError("Maintenance cannot change node installation identity")
    if cluster.tls['mode'] == 'managed' and not (state_dir/'certificates').is_dir():
        raise ValueError("Maintenance requires the existing cluster TLS identity")
    resume_record_path=state_dir/'maintenance.json'
    resume_record=json.loads(resume_record_path.read_text()) if resume_record_path.is_file() else {}
    candidate=file_digest(source/'SHA256SUMS')
    cache = {}
    try:
        with ExitStack() as stack:
            clients = {node.name: stack.enter_context(connection(node, cache, interactive=interactive,
                       known_hosts=state_dir/'known_hosts')) for node in cluster.nodes}
            observed = {node.name: installed_configuration(clients[node.name], node) for node in cluster.nodes}
            resuming=action=='upgrade' and (observed.get(target.name) or {}).get('step')=='prepared'
            if resuming and (resume_record.get('state')!='planned' or resume_record.get('action')!='upgrade' or resume_record.get('target')!=target.name or resume_record.get('candidate_release')!=candidate):
                raise ValueError('Prepared maintenance does not match its planned operation')
            for node in cluster.nodes:
                current = observed[node.name]
                if not current or (current.get('step') != 'complete' and not (resuming and node.name==target.name)):
                    raise ValueError("Maintenance requires complete installed dependency identities")
                for key in ('publish_client_command','systemd_slice','registry_auth'):
                    default = True if key == 'publish_client_command' else {} if key == 'registry_auth' else None
                    if current.get(key,default) != getattr(node,key):
                        raise ValueError("Maintenance cannot change installation settings")
                if configuration_changes(current['configs'],effective_configs(cluster,node)):
                    raise ValueError("Maintain configuration through its existing owner before release maintenance")
                if node.name != target.name and current.get('service_auth',{}) != node.service_auth:
                    raise ValueError("Service authentication change is outside maintenance target")
            if 'server' in target.roles and observed[target.name].get('service_auth',{}) != target.service_auth and any('worker' in n.roles and n.name!=target.name for n in cluster.nodes):
                raise ValueError('Server authentication migration requires compatible dependent Workers')
            check_hosts(cluster, {node.name: host_inventory(clients[node.name],node) for node in cluster.nodes})
            identity=installed_maintenance_identity(clients[target.name],target)
            if identity['roles']!=sorted(target.roles):
                raise ValueError('Maintenance target roles differ from its installed journal')
            if resuming and (observed[target.name]['release']!=candidate or identity['previous_release']!=resume_record.get('previous_release') or observed[target.name].get('service_auth',{})!=target.service_auth):
                raise ValueError('Prepared maintenance release or authentication identity diverged')
            if action=='rollback' and not identity['previous_release']:
                raise ValueError('No previous release is recorded for maintenance rollback')
            if cluster.tls['mode']=='provided':
                certificates(cluster,state_dir/'certificates')
            if cluster.tls['mode']!='disabled':
                for role in target.roles:
                    expected={name:file_digest(state_dir/'certificates'/target.name/role/name) for name in ('ca.crt','certificate.pem')}
                    if identity['tls'].get(role)!=expected:
                        raise ValueError('Maintenance TLS identity differs from the installed node')
            stage = stage_path(clients[target.name],cluster,target,file_digest(source / "SHA256SUMS"))
            if not resuming:
                archive = state_dir/'maintenance-release.tar.gz'
                pack_release(source,archive)
                folder = state_dir/(target.name+'-maintenance');folder.mkdir(exist_ok=True,mode=0o700)
                upload_node(clients[target.name],target,stage,cluster,archive,folder)
            phases=prepared_maintenance_phases(clients[target.name],target,stage,candidate) if resuming else None
            auth = maintenance_auth_check(clients[target.name],target,stage,cluster) if action=='upgrade' else None
            access=prepared_program_access(clients[target.name],target,candidate,apply=False) if resuming else None
            if not resuming:
                args = node_command(target,stage,cluster,phase='prepare' if action=='upgrade' else None,action=action,plan=True)
                clients[target.name].run(args,root=True)
            result={'action':action,'target':target.name,'preserved_nodes':[n.name for n in cluster.nodes if n.name!=target.name],
                    'candidate_release':file_digest(source/'SHA256SUMS'),'previous_release':identity['previous_release'] if resuming else observed[target.name]['release'],
                    'service_auth_change':observed[target.name].get('service_auth',{})!=target.service_auth,
                    'service_auth_check':auth,'program_access_check':access,'resuming':resuming,'pending_phases':phases,'state':'planned'}
            if plan_only:return result
            write_json(state_dir/'maintenance.json',result)
            if resuming:
                result['program_access']=prepared_program_access(clients[target.name],target,candidate,apply=True)
                write_json(state_dir/'maintenance.json',result)
            if not resuming:
                clients[target.name].run(node_command(target,stage,cluster,phase='prepare' if action=='upgrade' else None,action=action),root=True,timeout=None)
            if action=='upgrade':
                for role in (phases if resuming else ('server','worker','complete')):
                    if role!='complete' and role not in target.roles:continue
                    if resuming:
                        prepared_program_access(clients[target.name],target,candidate,apply=True,phase=role)
                    else:
                        clients[target.name].run(node_command(target,stage,cluster,phase=role),root=True,timeout=None)
            current=installed_node(clients[target.name],target)
            if current.get('step')!='complete' or current.get('health_error'):
                raise ValueError('Maintained node failed its installed health checks')
            if current['release']!=(result['candidate_release'] if action=='upgrade' else identity['previous_release']):
                raise ValueError('Maintained node release differs from the verified candidate')
            if configuration_changes(current['configs'],effective_configs(cluster,target)):
                raise ValueError('Maintained node configuration differs from the declared topology')
            if 'worker' in target.roles:
                verified=current['report']['verified_worker'];desired=effective_configs(cluster,target)['worker']
                if verified['worker_id']!=desired['worker_id'] or verified['endpoint']!=desired['endpoint']:
                    raise ValueError('Maintained Worker identity differs from the declared topology')
                server=next(node for node in cluster.nodes if 'server' in node.roles)
                result['workers']=report_workers(clients[server.name],server,cluster,{verified['worker_id']:verified})
            for node in cluster.nodes:
                if node.name!=target.name and installed_configuration(clients[node.name],node)!=observed[node.name]:
                    raise ValueError('Untouched dependency identity changed during maintenance')
            result.update(state='ready',release=current['release'])
            write_json(state_dir/'maintenance.json',result)
            prior.setdefault('nodes',{})[target.name]={'state':'ready',**{key:getattr(target,key) for key in ('address','roles','install_dir','publish_client_command','systemd_slice','registry_auth','service_auth')}}
            write_json(old,prior)
            return result
    finally:
        cache.clear()


def management_targets(cluster):
    """Advertise only registered topology identities, never arbitrary SSH targets."""
    result = []
    for node in cluster.nodes:
        if "worker" in node.roles:
            worker = effective_configs(cluster, node)["worker"]
            result.append({"worker_id": worker["worker_id"], "name": node.name,
                           "process_profiles": sorted(worker["runtime"].get("process_profiles", {}))})
    return {"workers": result, "server": cluster.endpoint("server"), "hub": cluster.endpoint("hub")}


def _selected_resource(configs, request):
    """Only resource selection changes here; node preflight still validates config."""
    desired = deepcopy(configs)
    worker = desired["worker"]
    role = request["role"]
    key = {"dataset": "datasets", "agent": "agents", "tools": "tools"}[role]
    entry = deepcopy(request["dataset"] if role == "dataset" else request["component"])
    identity = ("id", "revision", "split", "subset") if role == "dataset" else ("id", "version")
    entries = worker["components"][key]
    matches = [i for i, current in enumerate(entries) if all(current.get(k) == entry.get(k) for k in identity)]
    if len(matches) > 1:
        raise ValueError("DUPLICATE_RESOURCE_CONFIGURATION")
    if role == "dataset":
        profiles = request.get("process_profiles", [])
        if any(profile not in worker["runtime"].get("process_profiles", {}) for profile in profiles):
            raise ValueError("PROCESS_PROFILE_NOT_INSTALLED")
        if profiles:
            entry["process_profiles"] = sorted(set(profiles))
    if matches:
        current = entries[matches[0]]
        if "digest" in entry and current.get("digest", entry["digest"]) != entry["digest"]:
            raise ValueError("COMPONENT_DIGEST_CONFLICT")
        if role == "dataset":
            profiles = sorted(set(current.get("process_profiles", [])) | set(entry.get("process_profiles", [])))
            if profiles:
                entry["process_profiles"] = profiles
        entries[matches[0]] = {**current, **entry}
    else:
        entries.append(entry)
    return desired


def _without_selected(configs, request):
    values = deepcopy(configs)
    key = {"dataset": "datasets", "agent": "agents", "tools": "tools"}[request["role"]]
    reference = request["dataset"] if request["role"] == "dataset" else request["component"]
    fields = ("id", "revision", "split", "subset") if request["role"] == "dataset" else ("id", "version")
    values["worker"]["components"][key] = [item for item in values["worker"]["components"][key]
        if not all(item.get(field) == reference.get(field) for field in fields)]
    return json.dumps(values, sort_keys=True)


def enable_resources(cluster_path, request):
    """Maintain selected existing nodes; never install a new node or a runtime."""
    allowed = {"worker_ids", "role", "component", "dataset", "process_profiles"}
    if not isinstance(request, dict) or set(request) - allowed or request.get("role") not in {"dataset", "agent", "tools"}:
        raise ValueError("INVALID_RESOURCE_ENABLEMENT")
    identifiers = request.get("worker_ids")
    if (not isinstance(identifiers, list) or not identifiers or len(identifiers) > 100
            or any(not isinstance(v, str) or not v for v in identifiers) or len(set(identifiers)) != len(identifiers)):
        raise ValueError("INVALID_WORKER_SELECTION")
    component = request.get("component")
    if (not isinstance(component, dict) or set(component) != {"id", "version", "digest"}
            or not all(isinstance(v, str) and v for v in component.values())
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", component["digest"])):
        raise ValueError("PINNED_COMPONENT_REQUIRED")
    if request["role"] == "dataset":
        dataset = request.get("dataset")
        if not isinstance(dataset, dict) or set(dataset) != {"id", "revision", "split", "subset"} or not all(isinstance(v, str) for v in dataset.values()):
            raise ValueError("PINNED_DATASET_REQUIRED")
    elif "dataset" in request or "process_profiles" in request:
        raise ValueError("DATASET_SETTINGS_ON_CODE_PACKAGE")
    profiles = request.get("process_profiles", [])
    if not isinstance(profiles, list) or any(not isinstance(p, str) for p in profiles):
        raise ValueError("INVALID_PROCESS_PROFILES")
    path = Path(cluster_path).resolve(strict=True)
    cluster = load_cluster(path, ROOT)
    state = Path.home() / ".local/state/uenv/clusters" / cluster.name
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise ValueError("CLUSTER_STATE_SYMLINK")
    results, cache = [], {}
    with deployment_lock(state):
        cluster = load_cluster(path, ROOT)
        targets = {effective_configs(cluster, n)["worker"]["worker_id"]: n for n in cluster.nodes if "worker" in n.roles}
        if set(identifiers) - targets.keys():
            raise ValueError("WORKER_NOT_MANAGED_BY_CLUSTER")
        before_bytes = path.read_bytes()
        raw = yaml.safe_load(before_bytes)
        # Check purely local constraints for all targets before any remote write.
        for identifier in identifiers:
            _selected_resource(effective_configs(cluster, targets[identifier]), request)
        try:
            for identifier in identifiers:
                node = targets[identifier]
                try:
                    source = effective_configs(cluster, node)
                    desired = _selected_resource(source, request)
                    with connection(node, cache, interactive=False) as client:
                        installed = installed_node(client, node)
                        if not installed:
                            raise ValueError("WORKER_NOT_INSTALLED")
                        if installed.get("configuration_update"):
                            recover_node_configuration(client, node)
                            installed = installed_node(client, node)
                        if installed.get("step") != "complete":
                            raise ValueError("NODE_INSTALLATION_INCOMPLETE")
                        current = installed["configs"]
                        # A previous interrupted request may have saved desired
                        # selection before changing this node. Only that exact
                        # resource difference can converge; preserve other drift.
                        if _without_selected(current, request) != _without_selected(source, request):
                            raise ValueError("NODE_CONFIGURATION_DRIFT")
                        if json.dumps(_selected_resource(current, request), sort_keys=True) != json.dumps(desired, sort_keys=True):
                            raise ValueError("NODE_RESOURCE_CONFIGURATION_DRIFT")
                        update_node_configuration(client, node, current, desired, check_only=True)
                        if path.read_bytes() != before_bytes:
                            raise ValueError("CLUSTER_CONFIGURATION_CHANGED")
                        authored = _selected_resource({"worker": node.configs["worker"]}, request)["worker"]
                        if authored != node.configs["worker"]:
                            directory = path.parent / ".console-config"
                            directory.mkdir(mode=0o700, exist_ok=True)
                            if directory.is_symlink():
                                raise ValueError("CLUSTER_CONFIG_SYMLINK")
                            output = directory / (cluster.name + "-" + node.name + "-worker.yaml")
                            atomic(output, yaml.safe_dump(authored, sort_keys=False))
                            raw["hosts"][node.name]["configs"]["worker"] = output.relative_to(path.parent).as_posix()
                            before_bytes = yaml.safe_dump(raw, sort_keys=False).encode()
                            atomic(path, before_bytes)
                            node.configs["worker"] = authored
                        update_node_configuration(client, node, current, desired)
                        verified = installed_node(client, node)
                        if verified.get("health_error") or verified.get("configs") != desired:
                            raise ValueError("WORKER_PREPARATION_NOT_READY")
                        references = verified.get("report", {}).get("verified_worker", {}).get("components", [])
                        if component not in references:
                            raise ValueError("WORKER_COMPONENT_NOT_VERIFIED")
                        results.append({"worker_id": identifier, "state": "succeeded"})
                except Exception as error:
                    # Do not publish SSH errors, paths or raw remote output.
                    code = str(error) if isinstance(error, ValueError) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,100}", str(error)) else type(error).__name__
                    results.append({"worker_id": identifier, "state": "failed", "error": code})
        finally:
            cache.clear()
    return {"workers": results}


def register_cluster_credential(cluster_path, request):
    """Keep secrets in the installer-owned store and deliver to every managed Worker."""
    if not isinstance(request, dict) or set(request) - {"reference", "secret"}:
        raise ValueError("INVALID_CREDENTIAL_REQUEST")
    reference, secret = request.get("reference"), request.get("secret")
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", reference):
        raise ValueError("INVALID_CREDENTIAL_REFERENCE")
    if secret is not None and (not isinstance(secret, str) or not 1 <= len(secret) <= 16384 or any(c in secret for c in "\r\n\0")):
        raise ValueError("INVALID_CREDENTIAL_VALUE")
    cluster = load_cluster(cluster_path, ROOT)
    state = Path.home() / ".local/state/uenv/clusters" / cluster.name
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    if state.is_symlink() or state.stat().st_mode & 0o077:
        raise ValueError("CREDENTIAL_STORE_NOT_PRIVATE")
    if not any("worker" in node.roles for node in cluster.nodes):
        raise ValueError("NO_MANAGED_WORKERS")
    results, cache = [], {}
    with deployment_lock(state):
        path = state / "model-credentials.json"
        if path.is_symlink() or (path.exists() and path.stat().st_mode & 0o077):
            raise ValueError("CREDENTIAL_STORE_NOT_PRIVATE")
        values = json.loads(path.read_bytes()) if path.exists() else {}
        if not isinstance(values, dict) or any(not isinstance(v, str) for v in values.values()):
            raise ValueError("INVALID_CREDENTIAL_STORE")
        if secret is None:
            if reference not in values:
                raise ValueError("CREDENTIAL_VALUE_REQUIRED")
            secret = values[reference]
        elif reference in values and values[reference] != secret:
            raise ValueError("CREDENTIAL_REFERENCE_CONFLICT")
        values[reference] = secret
        write_json(path, values)
        try:
            for node in cluster.nodes:
                if "worker" not in node.roles:
                    continue
                identifier = effective_configs(cluster, node)["worker"]["worker_id"]
                try:
                    with connection(node, cache, interactive=False) as client:
                        result = node_operation(client, node, "credentials", {"reference": reference, "secret": secret})
                        if result != {"credential_ref": reference, "present": True}:
                            raise ValueError("CREDENTIAL_DELIVERY_NOT_CONFIRMED")
                    results.append({"worker_id": identifier, "state": "succeeded"})
                except Exception:
                    results.append({"worker_id": identifier, "state": "failed", "error": "CREDENTIAL_DELIVERY_FAILED"})
        finally:
            cache.clear()
    return {"credential_ref": reference, "workers": results}


def deliver_registered_credentials(client, node, state_dir):
    """A newly installed Worker receives registered keys before its first start."""
    path = Path(state_dir) / "model-credentials.json"
    if not path.exists():
        return
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("CREDENTIAL_STORE_NOT_PRIVATE")
    values = json.loads(path.read_bytes())
    for reference, secret in values.items():
        result = node_operation(client, node, "credentials", {"reference": reference, "secret": secret})
        if result != {"credential_ref": reference, "present": True}:
            raise ValueError("CREDENTIAL_DELIVERY_NOT_CONFIRMED")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True, type=Path)
    parser.add_argument("--nodes", nargs="+", help="Install/check Worker-only nodes, or maintain one Server/Worker node")
    parser.add_argument("--action", choices=("install", "check", "upgrade", "rollback", "targets", "enable", "credentials"), default="install")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    if args.nodes is not None and args.action not in {"install", "check", "upgrade", "rollback"}:
        parser.error("--nodes is supported for install/check/upgrade/rollback")
    if args.action in {"targets", "enable", "credentials"}:
        if args.action == "targets":
            result = management_targets(load_cluster(args.cluster, ROOT))
        elif args.action == "enable":
            result = enable_resources(args.cluster, json.load(sys.stdin))
        else:
            result = register_cluster_credential(args.cluster, json.load(sys.stdin))
        print(json.dumps(result, ensure_ascii=False))
        return
    cluster = load_cluster(args.cluster, ROOT)
    selected = ({selected_maintenance_node(cluster,args.nodes).name} if args.action in {"upgrade","rollback"}
                else selected_worker_nodes(cluster, args.nodes))
    plan = {
        "cluster": cluster.name,
        "nodes": [
            {
                "name": n.name,
                "address": n.address,
                "roles": n.roles,
                "connection": n.connection,
                "install_dir": n.install_dir,
                "systemd_slice": n.systemd_slice,
                "registry_auth": n.registry_auth,
                "service_auth":n.service_auth,
            }
            for n in cluster.nodes
        ],
        "server": cluster.endpoint("server"),
        "hub": cluster.endpoint("hub"),
    }
    if selected is not None:
        plan["selected_nodes"] = sorted(selected)
        plan["preserved_nodes"] = sorted(n.name for n in cluster.nodes if n.name not in selected)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.plan and args.action not in {"upgrade","rollback"}:
        return
    if (
        not args.yes and not args.plan
        and input("Apply/check these deployment targets [y/N]? ").lower() != "y"
    ):
        return
    # Keep deployment state separate from the selected YAML and release payload.
    state = Path.home() / ".local/state/uenv/clusters" / cluster.name
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state.is_symlink():
        raise ValueError("Cluster state is a symlink")
    with deployment_lock(state), release_directory(cluster.release) as source:
        validate_release(source)
        if args.action in {"upgrade","rollback"}:
            report=maintain_cluster_node(cluster,source,state,action=args.action,nodes=args.nodes,interactive=sys.stdin.isatty(),plan_only=args.plan)
            print(json.dumps(report,ensure_ascii=False,indent=2));return
        report = execute(
            cluster,
            source,
            state,
            check=args.action == "check",
            interactive=sys.stdin.isatty(),
            nodes=args.nodes,
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("UEnv 所选 Worker 部署检查通过。" if selected is not None else "UEnv 集群部署检查通过。")


if __name__ == "__main__":
    main()
