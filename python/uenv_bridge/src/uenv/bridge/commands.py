"""Small CLI boundary; publication and Python callers use the same functions."""

import argparse
import json
import sys
from pathlib import Path
from .client_settings import load_client_settings

from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.sdk.package_release import build_release, install_release


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    selection = argparse.ArgumentParser(add_help=False)
    selection.add_argument("--config", type=Path)
    selected, argv = selection.parse_known_args(argv)
    if argv and argv[0] == "run":
        from uenv.bridge.cli import main as run

        return run(argv[1:] + (["--config", str(selected.config)] if selected.config is not None else []))
    parser = argparse.ArgumentParser(prog="uenv")
    parser.add_argument("--config", type=Path, help="Client connection YAML; defaults to the installed configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    initialize = commands.add_parser("init", help="Create a local SDK starter project; no login required")
    initialize.add_argument("kind", choices=["dataset", "agent", "tools"])
    initialize.add_argument("directory", nargs="?", type=Path, default=Path("."))
    login = commands.add_parser("login", help="Connect using a personal token; save a user-owned platform profile")
    login.add_argument("--url", required=True)
    commands.add_parser("quota", help="Read current workspace policy and live Server usage")
    commands.add_parser("whoami", help="Verify the current platform identity and workspace")
    commands.add_parser("logout", help="Revoke this token and remove the local credential; no internal fallback")
    commands.add_parser("run", help="Submit using the same Bridge CLI and RunSpec")
    training = commands.add_parser("training", help="Prepare framework-neutral training input")
    training_ops = training.add_subparsers(dest="operation", required=True)
    prepare = training_ops.add_parser("prepare", help="Export selected Hub samples without running a model")
    prepare.add_argument("--run", required=True, type=Path)
    prepare.add_argument("--output", required=True, type=Path)
    start = training_ops.add_parser("start", help="Create a managed training job through the configured gateway")
    start.add_argument("--id", required=True)
    start.add_argument("--run", required=True, type=Path)
    start.add_argument("--trainer", required=True, type=Path)
    start.add_argument("--mode", choices=["sync", "async"], default="sync")
    start.add_argument("--name", default="")
    start.add_argument("--framework", choices=["verl", "slime"], default="verl")
    start.add_argument("--execution",choices=['local','managed'],default=None)
    start.add_argument("--output",type=Path)
    stages = start.add_mutually_exclusive_group()
    stages.add_argument('--prepare-only',action='store_true',help='Prepare public local inputs without importing CUDA or starting a model')
    stages.add_argument('--prepared',action='store_true',help='Start the unchanged completed preparation in --output; do not register or export again')
    start.add_argument('--reconnect-timeout',type=int,default=120,help='Bounded observation reconnect wait in seconds (1..900)')
    resume=training_ops.add_parser('resume',help='Resume the same local training from a committed native VeRL checkpoint')
    resume.add_argument('--from-directory',required=True,type=Path)
    resume.add_argument('--checkpoint',required=True,type=Path)
    resume.add_argument('--output',required=True,type=Path)
    resume.add_argument('--reconnect-timeout',type=int,default=120)
    for action in ("status", "stop"):
        command = training_ops.add_parser(action, help="Use the existing managed training API")
        command.add_argument("--id", required=True)
        if action == "stop":
            command.add_argument("--cancel-sampling", action=argparse.BooleanOptionalAction, default=True,
                                 help="Also cancel unfinished sampling runs (default true)")
    migrate = training_ops.add_parser("migrate", help="Verify a completed historical training and its sampling links")
    migrate.add_argument("--id", required=True)
    migrate.add_argument("--apply", action="store_true", help="Apply verified associations; default is read-only preview")
    hub_access = commands.add_parser("hub", help="Show the workspace namespace or manage published version visibility")
    hub_ops = hub_access.add_subparsers(dest="operation", required=True)
    hub_ops.add_parser("namespace")
    access = hub_ops.add_parser("visibility")
    access.add_argument("kind", choices=["package", "data"])
    access.add_argument("id")
    access.add_argument("--version", required=True, help="Exact package version or data revision")
    access.add_argument("--visibility", choices=["public", "private"], required=True)
    access.add_argument("--public-inputs", action="store_true")
    access.add_argument("--public-source", action="store_true")
    access.add_argument("--public-execute", action="store_true")
    config = commands.add_parser("config", help="Validate or export public YAML/full RunSpec without submission")
    config_ops = config.add_subparsers(dest="operation", required=True)
    for operation in ("validate", "export"):
        command = config_ops.add_parser(operation)
        command.add_argument("--run", required=True, type=Path)
        command.add_argument("--hub", default=None)
        if operation == "export":
            command.add_argument("--output", required=True, type=Path)
    export = commands.add_parser("export", help="Export result JSONL, verified trajectories and referenced attachments")
    export_source = export.add_mutually_exclusive_group(required=True)
    export_source.add_argument("--results", type=Path)
    export_source.add_argument("--run-id", help="Export currently saved results of a finished run")
    export.add_argument("--endpoint")
    export.add_argument("--hub", help="Hub for the saved dataset schemas; defaults to client YAML")
    export.add_argument("--output", required=True, type=Path)
    export.add_argument("--attachments", action="store_true")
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
        "publish", help="Build and publish author source, or publish an explicit offline bundle"
    )
    publish.add_argument("directory", type=Path)
    publish.add_argument("--component", type=Path, help="Pinned reference only when publishing a prebuilt bundle")
    publish.add_argument("--output", type=Path, help="Save the published code reference for data publication")
    publish.add_argument("--hub")
    fetch = operations.add_parser(
        "fetch", help="Download and verify a selected Hub package"
    )
    fetch.add_argument("--component", required=True, type=Path)
    fetch.add_argument("--hub")
    fetch.add_argument("--cache", required=True, type=Path)
    data = commands.add_parser(
        "data", help="Publish a data directory or read a published dataset"
    )
    data_operations = data.add_subparsers(dest="operation", required=True)
    browse = data_operations.add_parser("list", help="列出有权查看的数据版本和样本数量")
    browse.add_argument("--search", default="", help="按数据集 ID 搜索")
    preview = data_operations.add_parser(
        "preview", help="分页预览样本，不导出整个数据集"
    )
    preview.add_argument("id", help="数据集 ID；从 data list 中选择")
    preview.add_argument("--revision", required=True, help="明确的数据版本")
    preview.add_argument("--split", required=True, help="数据划分，例如 train 或 test")
    preview.add_argument("--subset", default="", help="数据子集；未划分时省略")
    preview.add_argument("--offset", type=int, default=0)
    preview.add_argument("--limit", type=int, default=5)
    preview.add_argument(
        "--include-private", action="store_true", help="同时显示有权读取的评分材料"
    )
    preview.add_argument("--full", action="store_true", help="不截短长文本")
    preview.add_argument(
        "--json", action="store_true", help="输出 JSONL；默认不包含评分材料"
    )
    data_build = data_operations.add_parser("build", help="Build a fixed code/data bundle offline")
    data_build.add_argument("--package", required=True, type=Path)
    data_build.add_argument("--dataset", required=True, type=Path)
    data_build.add_argument("--source", required=True, action="append", type=Path)
    data_build.add_argument("--normalized", action="store_true")
    data_build.add_argument("--artifact", action="append", default=[], type=Path)
    data_build.add_argument("--output", required=True, type=Path)

    data_prepare = data_operations.add_parser("prepare", help="Prepare immutable data partitions for resumable publication")
    data_prepare.add_argument("directory", type=Path)
    data_prepare.add_argument("--package", required=True, type=Path)
    data_prepare.add_argument("--output", required=True, type=Path)
    data_resolve = data_operations.add_parser("resolve", help="Export a fixed data snapshot for installation")
    data_resolve.add_argument("--dataset", required=True, type=Path)
    data_publish = data_operations.add_parser("publish")
    data_publish.add_argument("directory", type=Path, help="Data directory, or immutable partitions with --prepared")
    data_publish.add_argument("--prepared", action="store_true", help="Publish the unchanged output of data prepare without rerunning the Adapter")
    data_publish.add_argument("--image-concurrency", type=int, default=4, help="Concurrent Hub image preparations (1..16, default 4)")
    data_publish.add_argument(
        "--package",
        required=True,
        type=Path,
        help="Exact code reference saved by package publish --output",
    )
    data_fetch = data_operations.add_parser("fetch")
    selection_group = data_fetch.add_mutually_exclusive_group(required=True)
    selection_group.add_argument("--selection", type=Path)
    selection_group.add_argument(
        "--dataset", type=Path, help="Stream the entire fixed revision"
    )
    data_fetch.add_argument("--cache", type=Path)
    prefetch = data_operations.add_parser(
        "prefetch", help="Cache a fixed revision before training"
    )
    prefetch.add_argument("--dataset", required=True, type=Path)
    prefetch.add_argument("--cache", required=True, type=Path)
    prefetch.add_argument("--attachments", action="store_true")
    info = data_operations.add_parser(
        "info", help="Show data and selected code versions together"
    )
    info.add_argument("id", nargs="?", help="数据集 ID")
    info.add_argument("--id", dest="legacy_id", help=argparse.SUPPRESS)
    info.add_argument("--package-id", help="按需额外查看指定代码包；不表示绑定或兼容")
    for command in (browse, info):
        command.add_argument("--view", choices=["all", "public", "mine"], default="all", help="平台 Hub 的可用、公共或当前空间资源")
        command.add_argument("--offset", type=int, default=0)
        command.add_argument("--limit", type=int, default=100)
        command.add_argument("--json", action="store_true", help="输出结构化 JSON")
    for command in (browse, info, preview, data_prepare, data_publish, data_fetch, prefetch, data_resolve):
        command.add_argument(
            "--hub",
            default=None,
            help="Hub 地址；省略时读取客户端 YAML",
        )
    args = parser.parse_args(argv)
    args.config = selected.config
    if args.command == "init":
        from uenv.sdk.scaffolding import initialize_project
        print(json.dumps(initialize_project(args.kind, args.directory), ensure_ascii=False))
        return 0
    if args.command in {"login", "whoami", "logout"}:
        from . import client_identity
        if args.command != "whoami" and args.config is not None:
            parser.error("login/logout manage the user profile; do not pass --config")
        if args.command == "login":
            from getpass import getpass
            result = client_identity.login(args.url, getpass("Personal access token (hidden): ").strip())
        elif args.command == "whoami":
            result = client_identity.whoami(args.config)
        else:
            result = client_identity.logout()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "quota":
        from .management_gateway import ManagementGatewayClient
        connection=load_client_settings(args.config,allow_platform=True)
        if not connection.platform: parser.error("Quota lookup requires a personal platform login")
        manager=ManagementGatewayClient(connection.management,token_file=connection.management_token_file)
        print(json.dumps(manager.request("/quota"),ensure_ascii=False))
        return 0
    if args.command == "hub":
        from .management_gateway import ManagementGatewayClient
        connection = load_client_settings(args.config, allow_platform=True)
        if not connection.platform:
            parser.error("Hub ownership operations require a personal platform login")
        manager = ManagementGatewayClient(connection.management, token_file=connection.management_token_file)
        result = manager.request("/hub/namespace") if args.operation == "namespace" else manager.request(
            "/hub/visibility", {"kind":args.kind, "id":args.id, "version":args.version,
                "visibility":args.visibility, "public_inputs":args.public_inputs, "public_source":args.public_source, "public_execute":args.public_execute})
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "data" and args.operation == "publish" and not 1 <= args.image_concurrency <= 16:
        parser.error("--image-concurrency must be in 1..16")
    if args.command == "training":
        if args.operation in {"start", "resume", "migrate", "status", "stop"}:
            from .management_gateway import ManagementGatewayClient
            from uenv.sdk.package_loader import load_yaml
            connection = load_client_settings(args.config,allow_platform=True)
            manager = ManagementGatewayClient(connection.management, token_file=connection.management_token_file)
            if args.operation == 'start':
                from .training_configuration import load_training_files
                run, trainer = load_training_files(args.run, args.trainer, framework=args.framework)
            if connection.platform:
                if args.operation == 'migrate':
                    parser.error('Historical migration is an operator action')
                if args.operation == 'resume':
                    from .training_local import resume as resume_local
                    result=resume_local(manager,args.from_directory,args.checkpoint,directory=args.output,config=args.config,reconnect_timeout=args.reconnect_timeout)
                elif args.operation == 'start':
                    if args.execution == 'managed': parser.error('Personal training runs on your local GPU')
                    from .training_local import start as start_local
                    result = start_local(manager,args.id,run,trainer,
                        mode=args.mode,name=args.name,directory=args.output,config=args.config,reconnect_timeout=args.reconnect_timeout,framework=args.framework,
                        **({"prepare_only":args.prepare_only,"prepared":args.prepared} if args.prepare_only or args.prepared else {}))
                else:
                    from urllib.parse import quote
                    path = '/local-trainings/'+quote(args.id,safe='')
                    result = manager.request(path) if args.operation=='status' else manager.request(path+'/stop',{})
                print(json.dumps(result,ensure_ascii=False))
                return 0
            if args.operation=='start' and (args.execution=='local' or args.output is not None):
                parser.error('Local execution requires a personal platform login')
            if args.operation=='start' and (args.prepare_only or args.prepared):
                parser.error('Staged local training requires a personal platform login')
            if args.operation == "migrate":
                result = manager.request("/management/migrate-training", {"training_id": args.id, "apply": args.apply})
            elif args.operation == "resume":
                parser.error("Local recovery requires a personal platform login")
            elif args.operation == "start":
                result = manager.create_training(args.id, run, trainer, mode=args.mode, name=args.name, framework=args.framework)
            else:
                from urllib.parse import quote
                path = "/trainings/" + quote(args.id, safe="")
                result = manager.request(path) if args.operation == "status" else manager.request(
                    path + "/stop", {"cancel_sampling": args.cancel_sampling})
            print(json.dumps(result, ensure_ascii=False))
            return 0
        from .training_data import prepare_training
        print(json.dumps(prepare_training(args.run, args.output, config=args.config), ensure_ascii=False))
        return 0
    needs_hub = (args.command == "data" and args.operation != "build") or (args.command == "package" and args.operation in {"publish", "fetch"})
    if args.command == "config":
        # A complete protocol RunSpec can still be validated offline.
        from uenv.sdk.package_loader import load_yaml
        needs_hub = "schema_version" not in load_yaml(args.run) or args.hub is not None or args.config is not None
    if args.command == "export" or needs_hub:
        try:
            connection = load_client_settings(args.config, server=getattr(args, "endpoint", None),
                hub=getattr(args, "hub", None), require_server=args.command == "export", require_hub=needs_hub, allow_platform=args.command == "export" or (args.command == "data" and args.operation in {"list", "info", "preview", "prepare", "publish"}) or (args.command == "package" and args.operation in {"publish", "fetch"}))
        except ValueError as error:
            parser.error(str(error))
        if args.command == "export": args.endpoint = connection.server
        if needs_hub: args.hub = connection.hub
    if args.command == "config":
        from uenv.sdk.package_loader import load_yaml
        from uenv.sdk.run_config import prepare_run

        from uenv.sdk.hub import HubClient
        from .client import resolve_hub_run
        source = load_yaml(args.run)
        if args.hub:
            resolved, _ = resolve_hub_run(source, HubClient(args.hub))
        else:
            resolved = prepare_run(source)
        if args.operation == "export":
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(resolved, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
        print(json.dumps({"valid": True, "run_id": resolved["run_id"]}))
        return
    if args.command == "export":
        from uenv.sdk.package_loader import load_yaml
        from .client import UEnvClient
        from .result_export import export_results, iter_run_results
        from uenv.sdk.hub import HubClient
        from contextlib import nullcontext
        from .management_gateway import ManagementGatewayClient
        if connection.management:
            reader = nullcontext(ManagementGatewayClient(connection.management, token_file=connection.management_token_file))
        else:
            hub = HubClient(connection.hub) if connection.hub else None
            reader = UEnvClient(args.endpoint, hub=hub)
        with reader as client:
            if args.run_id:
                report = export_results(client, iter_run_results(client, args.run_id),
                                        args.output, attachments=args.attachments)
            else:
                with args.results.open(encoding="utf-8") as source:
                    report = export_results(client, (json.loads(line) for line in source if line.strip()),
                                            args.output, attachments=args.attachments)
        print(json.dumps(report, ensure_ascii=False))
        return report["exit_code"]
    if args.command == "data":
        from uenv.sdk.package_loader import load_yaml
        from uenv.sdk.data_publication import build_dataset_release, dataset_catalog
        if args.operation == "build":
            print(json.dumps(build_dataset_release(args.package, load_yaml(args.dataset), args.source, args.output,
                normalized=args.normalized, artifact_files=args.artifact), ensure_ascii=False))
            return
        from uenv.sdk.hub import HubClient
        from uenv.sdk.package_loader import load_yaml

        if connection.platform:
            from .gateway_hub import GatewayHubClient
            from .management_gateway import ManagementGatewayClient
            hub = GatewayHubClient(ManagementGatewayClient(connection.management,
                token_file=connection.management_token_file), view=getattr(args, "view", "all"))
        else:
            if getattr(args, "view", "all") != "all":
                parser.error("--view public/mine requires a logged-in platform connection")
            hub = HubClient(args.hub, cache=getattr(args, "cache", None))
        if args.operation in {"list", "info"}:
            from .data_output import format_dataset_list

            identity = None
            if args.operation == "info":
                if args.id and args.legacy_id:
                    parser.error("不要同时使用位置参数和 --id")
                identity = args.id or args.legacy_id
                if not identity:
                    parser.error("data info 需要数据集 ID；先运行 data list 查看")
            result = hub.list_datasets(
                id=identity,
                search=getattr(args, "search", ""),
                offset=args.offset,
                limit=args.limit,
            )
            if getattr(args, "package_id", None):
                result["packages"] = hub.list_releases(
                    "package", args.package_id, offset=args.offset, limit=args.limit
                )
            print(
                json.dumps(result, ensure_ascii=False)
                if args.json
                else format_dataset_list(result, identity)
            )
            return
        if args.operation == "preview":
            from .data_output import format_sample

            if connection.platform and args.include_private:
                parser.error("平台样本预览不提供评分材料，请去掉 --include-private")
            dataset = dict(
                id=args.id, revision=args.revision, split=args.split, subset=args.subset
            )
            preview = hub.preview_samples if connection.platform else hub.samples
            rows = preview(dataset, offset=args.offset, limit=args.limit)
            for row in rows:
                if not args.include_private:
                    row = {
                        key: value
                        for key, value in row.items()
                        if key != "private_data"
                    }
                print(
                    json.dumps(row, ensure_ascii=False)
                    if args.json
                    else format_sample(row, full=args.full)
                )
            if not args.json:
                print(f"显示 {len(rows)} 条样本，从第 {args.offset + 1} 条开始。")
                if len(rows) == args.limit:
                    print(
                        f"可用 --offset {args.offset + len(rows)} 继续读取（下一页可能为空）。"
                    )
                if not args.include_private and not connection.platform:
                    print("评分材料默认隐藏；需要时使用 --include-private。")
            return
        if args.operation == "resolve":
            print(json.dumps(hub.dataset_release(load_yaml(args.dataset)), ensure_ascii=False))
            return
        if args.operation == "prepare":
            from uenv.sdk.data_publication import prepare_dataset_directory
            component = json.loads(args.package.read_text(encoding="utf-8"))
            partitions = prepare_dataset_directory(hub, args.directory, component, args.output)
            print(json.dumps({"directory": str(args.output), "partitions": partitions}, ensure_ascii=False))
            return
        if args.operation == "publish":
            from uenv.sdk.data_publication import publish_dataset_directory, publish_prepared_directory
            component = json.loads(args.package.read_text(encoding="utf-8"))
            publish_data = publish_prepared_directory if args.prepared else publish_dataset_directory
            result = publish_data(hub, args.directory, component, image_concurrency=args.image_concurrency)
            print(json.dumps(result, ensure_ascii=False))
            return
        elif args.operation == "prefetch":
            print(
                json.dumps(
                    hub.prefetch_data(
                        load_yaml(args.dataset), attachments=args.attachments
                    ),
                    ensure_ascii=False,
                )
            )
        elif args.dataset:
            for row in hub.iter_samples(load_yaml(args.dataset)):
                print(json.dumps(row, ensure_ascii=False))
        else:
            selection = load_yaml(args.selection)
            from uenv.sdk import SchemaRegistry

            SchemaRegistry.bundled().validate("HubSampleQuery", selection)
            for row in hub.samples(**selection):
                print(json.dumps(row, ensure_ascii=False))
        return
    if args.operation in {"publish", "fetch"}:
        from uenv.sdk.hub import HubClient
        if connection.platform:
            from .gateway_hub import GatewayHubClient
            from .management_gateway import ManagementGatewayClient
            hub = GatewayHubClient(ManagementGatewayClient(connection.management, token_file=connection.management_token_file))
        else:
            hub = HubClient(args.hub)
        if args.operation == "publish":
            if args.output is not None and args.output.exists():
                parser.error("--output already exists; choose a new code reference file")
            if args.component is not None:
                component = json.loads(args.component.read_text(encoding="utf-8"))
                result = hub.publish_package(args.directory, component)
            else:
                import tempfile
                from uenv.sdk.package_release import build_source_release
                with tempfile.TemporaryDirectory(prefix="uenv-code-") as temporary:
                    release = Path(temporary) / "release"
                    from uenv.sdk.package_loader import declaration_path, load_yaml
                    identity = load_yaml(declaration_path(args.directory))["id"]
                    component = build_source_release(args.directory, release, package_id=hub.publication_id(identity))
                    result = hub.publish_package(release, component)
            if args.output is not None:
                with args.output.open("x", encoding="utf-8") as stream:
                    json.dump(result, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
        else:
            component = json.loads(args.component.read_text(encoding="utf-8"))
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
    sys.exit(main())
