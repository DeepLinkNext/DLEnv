"""Node operations over JSON stdin/stdout for the cluster coordinator."""
import argparse
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from deploy.installer import node


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("inspect", "recover", "configure", "profile-add", "worker", "publish", "credentials", "adopt"))
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--endpoint")
    args = parser.parse_args(argv)
    home = node.safe_home(args.prefix)
    if args.operation == "adopt":
        result = node.adopt_worker(home, **json.load(sys.stdin))
    elif args.operation == "inspect":
        result = node.inspect_installed(home)
    elif args.operation == "recover":
        result = node.recover_installed_configuration(home)
    elif args.operation == "configure":
        request=json.load(sys.stdin)
        if "additive_process_profile" in request:raise ValueError("PROFILE_MODE_REQUIRES_EXPLICIT_OPERATION")
        result = node.update_configuration(home, **request)
    elif args.operation == "profile-add":
        request=json.load(sys.stdin)
        if "additive_process_profile" in request:raise ValueError("PROFILE_MODE_IS_OPERATION_OWNED")
        result=node.update_configuration(home, additive_process_profile=True, **request)
    elif args.operation == "credentials":
        result = node.register_model_credential(home, **json.load(sys.stdin))
    elif args.operation == "worker":
        result = node.worker_maintenance(home, **json.load(sys.stdin))
    else:
        if not args.endpoint:
            parser.error("publish requires --endpoint")
        from deploy.installer.content import initialize_hub
        result = initialize_hub((home / "current").resolve(), args.endpoint,
                                publish=True, components=json.load(sys.stdin), installation_root=home)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
