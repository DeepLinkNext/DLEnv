"""Small CLI boundary; publication and Python callers use the same functions."""

import argparse
import json
import os
import sys
from pathlib import Path

from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.sdk.package_release import build_release, install_release


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "run":
        from uenv.bridge.cli import main as run

        return run(argv[1:])
    parser = argparse.ArgumentParser(prog="uenv")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Submit using the same Bridge CLI and RunSpec")
    package = commands.add_parser(
        "package", help="Validate, build and install immutable Python component code"
    )
    operations = package.add_subparsers(dest="operation", required=True)
    validate = operations.add_parser("validate")
    validate.add_argument("directory", type=Path)
    build = operations.add_parser("build")
    build.add_argument("directory", type=Path)
    build.add_argument("--output", required=True, type=Path)
    install = operations.add_parser("install")
    install.add_argument("directory", type=Path)
    install.add_argument(
        "--component",
        required=True,
        type=Path,
        help="Pinned ResolvedComponent JSON returned by build or the Hub",
    )
    install.add_argument("--cache", required=True, type=Path)
    publish = operations.add_parser(
        "publish", help="Publish an already built immutable bundle"
    )
    publish.add_argument("directory", type=Path)
    publish.add_argument("--component", required=True, type=Path)
    publish.add_argument("--hub", required=True)
    fetch = operations.add_parser(
        "fetch", help="Download and verify a selected Hub package"
    )
    fetch.add_argument("--component", required=True, type=Path)
    fetch.add_argument("--hub", required=True)
    fetch.add_argument("--cache", required=True, type=Path)
    index = operations.add_parser(
        "index", help="Export package metadata for an administrator's installed catalog"
    )
    index.add_argument("directory", type=Path)
    index.add_argument("--component", required=True, type=Path)
    location = operations.add_parser(
        "location", help="Export verified Worker package identity and runtime path"
    )
    location.add_argument("directory", type=Path)
    location.add_argument("--component", required=True, type=Path)
    location.add_argument("--runtime-directory", required=True, type=Path)
    location.add_argument(
        "--native-profile",
        action="append",
        default=[],
        help="Process profile already verified by the administrator",
    )
    data = commands.add_parser(
        "data", help="Publish normalized JSONL or fetch a fixed sample selection"
    )
    data_operations = data.add_subparsers(dest="operation", required=True)
    data_publish = data_operations.add_parser("publish")
    data_publish.add_argument("--hub", required=True)
    data_publish.add_argument("--dataset", required=True, type=Path)
    data_publish.add_argument("--samples", required=True, action="append", type=Path)
    data_publish.add_argument("--schema", action="append", default=[], type=Path)
    data_fetch = data_operations.add_parser("fetch")
    data_fetch.add_argument("--hub", required=True)
    data_fetch.add_argument("--selection", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "data":
        from uenv.sdk.hub import HubClient
        from uenv.sdk.package_loader import load_yaml

        hub = HubClient(args.hub, token=os.environ.get("UENV_HUB_TOKEN"))
        if args.operation == "publish":
            print(
                json.dumps(
                    hub.publish_data(
                        load_yaml(args.dataset), args.samples, schemas=args.schema
                    )
                )
            )
        else:
            selection = load_yaml(args.selection)
            from uenv.sdk import SchemaRegistry

            SchemaRegistry.bundled().validate("HubSampleQuery", selection)
            for row in hub.samples(**selection):
                print(json.dumps(row, ensure_ascii=False))
        return
    if args.operation in {"publish", "fetch", "index", "location"}:
        from uenv.sdk.hub import HubClient, package_catalog, package_installation

        component = json.loads(args.component.read_text(encoding="utf-8"))
        if args.operation == "location":
            result = package_installation(
                args.directory, component, runtime_directory=args.runtime_directory, native_profiles=args.native_profile
            )
        elif args.operation == "index":
            result = package_catalog(
                args.directory, component
            )
        else:
            hub = HubClient(args.hub, token=os.environ.get("UENV_HUB_TOKEN"))
            if args.operation == "publish":
                result = hub.publish_package(args.directory, component)
            else:
                directory, component = hub.install_package(component, args.cache)
                result = {"directory": str(directory), "component": component}
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.operation == "validate":
        warnings = validate_author_package(load_package(args.directory))
        print(json.dumps({"valid": True, "warnings": warnings}, ensure_ascii=False))
    elif args.operation == "build":
        print(json.dumps(build_release(args.directory, args.output)))
    elif args.operation == "install":
        component = json.loads(args.component.read_text(encoding="utf-8"))
        directory = install_release(args.directory, args.cache, component)
        print(json.dumps({"directory": str(directory), "component": component}))


if __name__ == "__main__":
    main()
