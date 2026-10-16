"""Public installation command used by the repository install.sh."""
import argparse
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from deploy.installer import node


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="Install UEnv on one machine or a cluster; maintain an existing node.")
    parser.add_argument("--cluster", type=Path, help="Required for service installation: deploy/config/cluster-local.yaml or your multi-host YAML")
    parser.add_argument("--nodes", nargs="+", help="Install/check Worker-only nodes; upgrade/rollback exactly one Server/Worker node while preserving dependencies")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--roles", help=argparse.SUPPRESS)
    parser.add_argument("--cluster-node", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--phase", choices=("prepare", "hub", "server", "worker", "complete"), help=argparse.SUPPRESS)
    parser.add_argument("--prefix", type=Path)
    parser.add_argument("--mode", choices=("program-only", "local", "worker"))
    parser.add_argument("--config-dir", type=Path, help="Directory containing existing server.yaml, worker.yaml and hub.yaml")
    parser.add_argument("--tls-config", type=Path, help="Worker TLS certificate and private_key source files; only needed for an HTTPS Worker")
    parser.add_argument("--action", choices=("install", "check", "upgrade", "rollback", "uninstall"), default="install")
    parser.add_argument("--json", action="store_true", help="Print machine-readable output for --action check")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--name", default="local")
    parser.add_argument("--hub-endpoint", default="")
    args = parser.parse_args(argv)
    node_options = any((args.bundle, args.prefix, args.mode, args.config_dir, args.tls_config,
                        args.roles, args.cluster_node, args.phase, args.hub_endpoint, args.json, args.name != "local"))
    if args.cluster:
        if node_options:
            parser.error("--cluster owns node settings; use its YAML instead of node installation options")
        from deploy.installer.cluster import main as cluster_main
        return cluster_main(["--cluster", str(args.cluster),
                             "--action", args.action, *(["--yes"] if args.yes else []), *(["--plan"] if args.plan else []),
                             *(["--nodes", *args.nodes] if args.nodes is not None else [])])
    if args.nodes is not None:
        parser.error("--nodes requires --cluster")
    if args.action == "install" and not args.cluster_node and args.mode != "program-only":
        parser.error("--cluster is required for service installation; use --cluster deploy/config/cluster-local.yaml or --cluster deploy/config/cluster-multihost.yaml")
    if args.cluster_node and (not args.roles or not args.config_dir):
        parser.error("Cluster node operations require explicit --roles and --config-dir from the coordinator")
    try:
        return node.execute(args)
    except node.RequestError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
