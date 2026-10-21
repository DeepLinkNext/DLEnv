"""Cluster topology and effective node configuration; no remote side effects."""

from dataclasses import dataclass, field
from copy import deepcopy
from pathlib import Path, PurePosixPath
import ipaddress
import re
from urllib.parse import urlsplit
from deploy.installer.content import yaml

ROLES = ("hub", "server", "worker")


def mapping(value, allowed, label):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f"Invalid or unknown fields in {label}")
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", value):
        raise ValueError("Names require 1..16 lowercase letters/digits/hyphens")
    return value


def systemd_slice(value):
    """Validate one systemd unit name, never a path or arbitrary directive."""
    if (not isinstance(value, str) or len(value) > 255
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.slice", value)):
        raise ValueError("systemd_slice must name one systemd .slice unit")
    return value


def registry_auth(value):
    """Explicit target-host client paths; never inline registry credentials."""
    value = mapping(value, ["docker_config", "podman_auth_file"], "registry_auth")
    for key, path in value.items():
        if (not isinstance(path, str) or not path.startswith("/")
                or len(path) > 4096 or ".." in PurePosixPath(path).parts
                or any(ord(c) < 32 or ord(c) == 127 for c in path)):
            raise ValueError(f"registry_auth.{key} requires an absolute target-host path without control characters or parent traversal")
    return dict(value)


def service_auth(value):
    value=mapping(value,ROLES,'service_auth')
    for path in value.values():
        if not isinstance(path,str) or not path.startswith('/') or '..' in PurePosixPath(path).parts or any(ord(c)<32 for c in path):
            raise ValueError('service_auth requires absolute target-host private file paths')
    return dict(value)


def absolute(base, value):
    return (base / value).resolve(strict=True)


def origin(address, port, tls=True):
    hostname = f"[{address}]" if ":" in address else address
    return f"{'https' if tls else 'http'}://{hostname}:{port}"


@dataclass
class Node:
    name: str
    address: str
    roles: list[str]
    connection: str
    ssh: dict
    install_dir: str
    configs: dict
    publish_client_command: bool = True
    staging_directory: str | None = None
    systemd_slice: str | None = None
    registry_auth: dict = field(default_factory=dict)
    service_auth: dict = field(default_factory=dict)


@dataclass
class Cluster:
    name: str
    release: Path
    nodes: list[Node]
    tls: dict
    external_hub: str | None
    directory: Path

    def endpoint(self, role):
        if role == "hub" and self.external_hub:
            return self.external_hub
        node = next(n for n in self.nodes if role in n.roles)
        cfg = node.configs[role]
        port = (
            cfg["server"]["port"]
            if role == "hub"
            else int(cfg["listen"].rsplit(":", 1)[1])
        )
        return origin(node.address, port, self.tls["mode"] != "disabled")


def load_cluster(path, release_root):
    path = Path(path).resolve(strict=True)
    raw = mapping(
        yaml.safe_load(path.read_text(encoding="utf-8")),
        [
            "name",
            "release",
            "install_dir",
            "tls",
            "hosts",
            "external_hub",
        ],
        "cluster",
    )
    name = identifier(raw.get("name", "local"))
    base = path.parent
    release = (
        absolute(base, raw["release"])
        if raw.get("release")
        else Path(release_root).resolve()
    )
    ssh_fields = [
        "host",
        "user",
        "port",
        "auth",
        "identity_file",
        "known_hosts",
        "password_env",
        "sudo_password_env",
        "passphrase_env",
        "credential_group",
    ]
    tls = mapping(
        raw.get("tls", {"mode": "managed"}),
        ["mode", "ca_certificate", "certificates"],
        "tls",
    )
    if tls.get("mode") not in {"managed", "provided", "disabled"}:
        raise ValueError("tls.mode must be managed, provided or disabled")
    if tls["mode"] == "provided":
        tls = deepcopy(tls)
        tls["ca_certificate"] = str(absolute(base, tls["ca_certificate"]))
        for host, entries in tls.get("certificates", {}).items():
            for role, pair in mapping(entries, ROLES, "certificates").items():
                mapping(pair, ["certificate", "private_key"], "certificate files")
                for key in ("certificate", "private_key"):
                    pair[key] = str(absolute(base, pair[key]))
    hosts = raw.get("hosts")
    if not isinstance(hosts, dict) or not hosts:
        raise ValueError("hosts must be a nonempty mapping")
    nodes = []
    targets = set()
    counts = dict.fromkeys(ROLES, 0)
    for key, row in hosts.items():
        identifier(key)
        row = mapping(
            row,
            ["address", "connection", "ssh", "install_dir", "configs", "publish_client_command", "staging_directory", "systemd_slice", "registry_auth", "service_auth"],
            key,
        )
        selected_slice = systemd_slice(row["systemd_slice"]) if "systemd_slice" in row else None
        selected_auth = registry_auth(row.get("registry_auth", {}))
        publish_client_command = row.get("publish_client_command", True)
        if type(publish_client_command) is not bool:
            raise ValueError(f"hosts.{key}.publish_client_command must be a boolean")
        selected = mapping(row.get("configs", {}), ROLES, f"hosts.{key}.configs")
        if not selected:
            raise ValueError(f"hosts.{key}.configs must specify at least one service YAML")
        roles = [role for role in ROLES if role in selected]
        connection = row.get("connection", "ssh")
        if connection not in {"local", "ssh"}:
            raise ValueError("Invalid connection")
        address = row.get("address", "127.0.0.1" if connection == "local" else None)
        if not isinstance(address, str) or not re.fullmatch(
            r"[a-zA-Z0-9.:-]+", address
        ):
            raise ValueError("A service address or IP is required")
        if connection == "local" and "ssh" in row:
            raise ValueError(f"hosts.{key}: local connections do not use ssh settings")
        settings = dict(mapping(row.get("ssh", {}), ssh_fields, f"hosts.{key}.ssh"))
        if connection == "ssh":
            if not isinstance(settings.get("user"), str) or not settings["user"].strip():
                raise ValueError(f"hosts.{key}.ssh.user is required")
            if settings.get("auth") not in {"key", "password"}:
                raise ValueError(f"hosts.{key}.ssh.auth must be key or password")
            port = settings.get("port", 22)
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError(f"hosts.{key}.ssh.port must be in 1..65535")
        settings.setdefault("credential_group", key)
        for field in ("identity_file", "known_hosts"):
            if settings.get(field):
                settings[field] = str(
                    absolute(base, Path(settings[field]).expanduser())
                )
        prefix = row.get("install_dir", raw.get("install_dir", "/opt/uenv"))
        staging_directory = row.get("staging_directory")
        if "staging_directory" in row and (
            not isinstance(staging_directory, str)
            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", staging_directory)
            or ".." in PurePosixPath(staging_directory).parts
            or len(PurePosixPath(staging_directory).parts) < 3
        ):
            raise ValueError("Dedicated absolute staging directory required")
        if (
            not isinstance(prefix, str)
            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", prefix)
            or ".." in Path(prefix).parts
            or len(Path(prefix).parts) < 3
        ):
            raise ValueError("Dedicated absolute installation directory required")
        target = (
            connection,
            settings.get("host", address),
            settings.get("port", 22),
            prefix,
        )
        if target in targets:
            raise ValueError("Duplicate deployment target; combine roles on one node")
        targets.add(target)
        configs = {}
        for role in roles:
            configured_path = selected[role]
            if not isinstance(configured_path, str) or not configured_path.strip():
                raise ValueError(f"hosts.{key}.configs.{role} must be a nonempty YAML path")
            config_path = absolute(base, configured_path)
            value = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Role configuration must be a mapping")
            if role == "worker":
                for entries in value["components"].values():
                    for component in entries:
                        source = component.get("source")
                        if source and (
                            Path(source).is_absolute()
                            or Path(source).parts[0] != "current"
                            or ".." in Path(source).parts
                        ):
                            raise ValueError(
                                "Cluster components must come from current/ in the release or reference a published Hub identity without source"
                            )
            if role == "server":
                listen = value.get("metrics", {}).get("listen", "")
                if not listen.startswith(("127.0.0.1:", "[::1]:")):
                    raise ValueError(
                        "Cluster verification requires Server metrics on loopback"
                    )
            configs[role] = value
            counts[role] += 1
        nodes.append(
            Node(
                key,
                address,
                [r for r in ROLES if r in roles],
                connection,
                settings,
                prefix,
                configs,
                publish_client_command,
                staging_directory,
                selected_slice,
                selected_auth,
                service_auth(row.get("service_auth",{})),
            )
        )
    external = raw.get("external_hub")
    if external:
        mapping(external, ["endpoint"], "external_hub")
        external = external["endpoint"]
        u = urlsplit(external)
        if (
            u.scheme not in ({"http", "https"} if tls["mode"] == "disabled" else {"https"})
            or not u.hostname
            or u.username
            or u.password
            or u.path not in {"", "/"}
            or u.query
            or u.fragment
        ):
            raise ValueError("External Hub requires an HTTPS origin, or HTTP with tls.mode: disabled")
    if (
        counts["server"] != 1
        or counts["worker"] < 1
        or counts["hub"] != (0 if external else 1)
    ):
        raise ValueError(
            "Require exactly one Server, one managed/external Hub, and at least one Worker"
        )
    cluster = Cluster(name, release, nodes, tls, external, base)
    groups = {}
    for node in nodes:
        host = ("local",) if node.connection == "local" else (
            node.ssh.get("host", node.address).lower(), node.ssh.get("port", 22)
        )
        groups.setdefault(host, []).append(node)
    for group in groups.values():
        check_host_layout(group)
    return cluster


def node_ports(node):
    ports = {}
    for role, cfg in node.configs.items():
        ports[role] = cfg["server"]["port"] if role == "hub" else int(cfg["listen"].rsplit(":", 1)[1])
        if role == "server" and cfg.get("metrics"):
            ports["metrics"] = int(cfg["metrics"]["listen"].rsplit(":", 1)[1])
    return ports


def check_host_layout(nodes, paths=None):
    """Reject overlapping installation roots and listeners on one physical host."""
    roots, listeners = [], {}
    for node in nodes:
        root = PurePosixPath(paths[node.name] if paths else node.install_dir)
        for other, previous in roots:
            if root == previous or root in previous.parents or previous in root.parents:
                raise ValueError(f"Installation directories overlap: {other} and {node.name}")
        roots.append((node.name, root))
        for role, port in node_ports(node).items():
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError(f"Invalid port for {node.name}/{role}")
            if port in listeners:
                raise ValueError(f"Port {port} conflicts: {listeners[port]} and {node.name}/{role}")
            listeners[port] = f"{node.name}/{role}"


def effective_configs(cluster, node):
    configs = deepcopy(node.configs)
    secure = cluster.tls["mode"] != "disabled"
    server = next(n.configs["server"] for n in cluster.nodes if "server" in n.roles)
    # Reachability follows the advertised address, independently of encryption.
    # Keep the local profile private even when it uses TLS.
    try:
        loopback = ipaddress.ip_address(node.address).is_loopback
    except ValueError:
        loopback = node.address.lower() == "localhost"
    if loopback:
        host = "127.0.0.1" if node.address.lower() == "localhost" else node.address
    else:
        host = "::" if ":" in node.address else "0.0.0.0"
    for role, cfg in configs.items():
        if role == "hub":
            cfg["server"]["host"] = host
        else:
            port = int(cfg["listen"].rsplit(":", 1)[1])
            cfg["listen"] = f"{'['+host+']' if ':' in host else host}:{port}"
        if role == "server":
            cfg["metadata"]["hub"]["endpoint"] = cluster.endpoint("hub")
        if role == "worker":
            cfg["worker_id"] = f"{cluster.name}-{node.name}"
            cfg["server_endpoint"] = cluster.endpoint("server")
            cfg["endpoint"] = origin(
                node.address, int(cfg["listen"].rsplit(":", 1)[1]), secure
            )
            cfg["epoch"] = server["epoch"]
            cfg["hub"] = {"endpoint": cluster.endpoint("hub")}
        cfg["tls"] = (
            {
                "certificate": f"config/../tls/{role}/certificate.pem",
                "private_key": f"config/../tls/{role}/private-key.pem",
            }
            if secure
            else None
        )
    return configs
