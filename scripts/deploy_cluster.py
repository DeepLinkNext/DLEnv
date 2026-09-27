"""Coordinate the existing node installer across local/SSH targets."""

import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
# Complete releases bundle these deployment-only dependencies outside service wheels.
if (ROOT / "runtime/controller-deps").is_dir():
    sys.path.insert(0, str(ROOT / "runtime/controller-deps"))
from deployment_cluster_config import load_cluster, effective_configs, check_host_layout
from deployment_content import yaml
from deploy_local import atomic, write_json, deployment_lock, configuration_changes
from install_release import release_directory, validate_release
from release_files import file_digest, payload_files
from deployment_ssh import connection
from deployment_tls import certificates


def stage_path(client, cluster, node):
    # Names are validated before reaching the shell. Never accept a target path
    # supplied by a remote response without checking its canonical ownership.
    home = client.run(["sh", "-c", 'printf %s "$HOME"']).strip()
    if not home.startswith("/") or "\n" in home:
        raise ValueError("Invalid remote home")
    path = f"{home}/.cache/uenv-clusters/{cluster.name}/{node.name}"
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
    code = """import json,sys,os
from pathlib import Path
home=Path(sys.argv[1]); release=(home/'current').resolve()
sys.path.insert(0,str(release/'scripts'))
from deployment_content import initialize_hub
print(json.dumps(initialize_hub(release,sys.argv[2],publish=True,components=json.load(sys.stdin),installation_root=home)))
"""
    ca = node.install_dir + "/config/../tls/hub/ca.crt"
    return [
        "env",
        *(["UENV_CA_CERT=" + ca] if cluster.tls["mode"] != "disabled" else []),
        node.install_dir + "/current/venv/bin/python",
        "-I",
        "-B",
        "-c",
        code,
        node.install_dir,
        cluster.endpoint("hub"),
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
                node.install_dir + "/current/scripts/deployment_content.py",
                "workers",
            ],
            input=json.dumps({"metrics": listen, "expected": expected}),
            root=True,
        )
    )


def installed_node(client, node):
    """Read the installed node through its installer; never activate services."""
    code = """import json,sys
from pathlib import Path
home=Path(sys.argv[1]); release=(home/'current').resolve()
sys.path.insert(0,str(release/'scripts'))
from deploy_local import read,check_units,check_configuration,content,check_services
from release_files import file_digest
state=read(home/'deployment-state.json')
if state.get('configuration_update'):
 print(json.dumps({'configuration_update':state['configuration_update']}));sys.exit(0)
check_units(state); check_configuration(state)
result={'step':state.get('current_step'), 'release':file_digest(release/'SHA256SUMS'),
        'publish_client_command':state['settings'].get('publish_client_command', True),
        'configs':content(release,'configurations',{'directory':str(home/'config'),'roles':list(state['units'])})}
if result['step']=='complete':
 try:result['report']=check_services(home,state)
 except Exception as error:result['health_error']=str(error)
print(json.dumps(result))
"""
    output = client.run([
        "sh", "-c",
        'if test -f "$1/deployment-state.json" && test -x "$1/current/venv/bin/python"; then exec "$1/current/venv/bin/python" -I -B -c "$2" "$1"; else printf null; fi',
        "uenv-inspect", node.install_dir, code,
    ], root=True)
    return json.loads(output)


def recover_node_configuration(client, node):
    code = """import sys
from pathlib import Path
home=Path(sys.argv[1]);sys.path.insert(0,str(home/'current/scripts'))
from deploy_local import read,recover_configuration,deployment_lock
with deployment_lock(home):
 state=read(home/'deployment-state.json')
 if state.get('configuration_update'):recover_configuration(home,state)
"""
    client.run([node.install_dir + "/current/venv/bin/python", "-I", "-B", "-c", code, node.install_dir], root=True, timeout=None)


def update_node_configuration(client, node, expected, desired, *, check_only=False, worker_paused=False):
    code = """import json,sys
from pathlib import Path
home=Path(sys.argv[1]);sys.path.insert(0,str(home/'current/scripts'))
from deploy_local import update_configuration
print(json.dumps(update_configuration(home,**json.load(sys.stdin))))
"""
    return json.loads(client.run([node.install_dir + "/current/venv/bin/python", "-I", "-B", "-c", code, node.install_dir],
        input=json.dumps({"expected": expected, "desired": desired, "check_only": check_only, "worker_paused": worker_paused}),
        root=True, timeout=None))


def maintain_worker_node(client, node, *, resume=False):
    code = """import json,sys
from pathlib import Path
home=Path(sys.argv[1]);sys.path.insert(0,str(home/'current/scripts'))
from deploy_local import worker_maintenance
print(json.dumps(worker_maintenance(home,**json.load(sys.stdin))))
"""
    return json.loads(client.run([node.install_dir + "/current/venv/bin/python", "-I", "-B", "-c", code, node.install_dir],
        input=json.dumps({"resume": resume}), root=True, timeout=None))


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


def execute(cluster, source, state_dir, *, check=False, interactive=True):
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
            for key in ("address", "install_dir", "roles"):
                if key in saved and saved[key] != getattr(node, key):
                    raise ValueError(
                        f"Changing installed node {node.name}/{key} requires explicit maintenance"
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
            observed = {n.name: installed_node(clients[n.name], n) for n in cluster.nodes}
            for node in cluster.nodes:
                if observed[node.name] and observed[node.name].get("configuration_update"):
                    if check:
                        raise ValueError("Configuration update was interrupted; repeat the install command to recover")
                    recover_node_configuration(clients[node.name], node)
                    observed[node.name] = installed_node(clients[node.name], node)
            # A previous controller interruption can leave intentionally paused
            # Workers. The journal records only Workers that were ready before it.
            if check and report.get("paused_workers"):
                raise ValueError("An interrupted update left Workers paused; repeat the install command to recover")
            for name in list(report.get("paused_workers", [])):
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
                if installed:
                    if installed.get('publish_client_command', True) != node.publish_client_command:
                        raise ValueError(f"Node {node.name}/publish_client_command is an installation setting; use a new installation directory")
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
                        raise ValueError(f"Changing installed node {node.name}/release requires explicit maintenance")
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
                        "address": node.address,
                        "install_dir": node.install_dir,
                        "roles": node.roles,
                    }
                    write_json(old, report)
                for role in ("hub", "server", "worker"):

                    def start(node):
                        print(f"START {node.name}/{role}", flush=True)
                        clients[node.name].run(
                            node_command(node, stages[node.name], cluster, phase=role),
                            root=True,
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
            write_json(old, report)
            return report
    except BaseException as error:
        report["state"] = "failed"
        report["failure"] = type(error).__name__
        write_json(old, report)
        raise
    finally:
        credential_cache.clear()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True, type=Path)
    parser.add_argument("--action", choices=("install", "check"), default="install")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    cluster = load_cluster(args.cluster, ROOT)
    plan = {
        "cluster": cluster.name,
        "nodes": [
            {
                "name": n.name,
                "address": n.address,
                "roles": n.roles,
                "connection": n.connection,
                "install_dir": n.install_dir,
            }
            for n in cluster.nodes
        ],
        "server": cluster.endpoint("server"),
        "hub": cluster.endpoint("hub"),
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.plan:
        return
    if (
        not args.yes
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
        report = execute(
            cluster,
            source,
            state,
            check=args.action == "check",
            interactive=sys.stdin.isatty(),
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("UEnv 集群部署检查通过。")


if __name__ == "__main__":
    main()
