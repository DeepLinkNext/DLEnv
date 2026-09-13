"""Load files, then call the same UEnvClient methods as Python integrations."""

import argparse
import json
import sys
import os
from pathlib import Path

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_yaml
from .client import UEnvClient


def main(argv=None):
    parser = argparse.ArgumentParser(description="Submit and manage unified UEnv runs")
    parser.add_argument("--endpoint", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--run", type=Path)
    action.add_argument(
        "--status", metavar="RUN_ID", help="Read current run state counts"
    )
    action.add_argument(
        "--cancel-run",
        metavar="RUN_ID",
        help="Cancel the run and reject later new batches",
    )
    action.add_argument(
        "--upload-file",
        type=Path,
        help="Upload task material using the same UEnvClient.upload_file API",
    )
    parser.add_argument(
        "--media-type",
        help="Uploaded file media type; default application/octet-stream",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--samples", type=Path)
    source.add_argument(
        "--hub-selection",
        type=Path,
        help="HubSampleQuery YAML/JSON with a fixed dataset revision",
    )
    parser.add_argument(
        "--hub-endpoint", help="Authenticated Hub origin; token from UENV_HUB_TOKEN"
    )
    parser.add_argument(
        "--index",
        type=Path,
        help="Installed package index exported by package preparation",
    )
    parser.add_argument(
        "--raw-package",
        type=Path,
        help="Trusted selected dataset package; read and normalize the package source format before submission",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        help="Data identity YAML/JSON with id, revision, split and subset; used with --raw-package",
    )
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--output", type=Path, help="Write unchanged EpisodeResult JSONL; requires --wait")
    parser.add_argument("--batch-size", type=int, help="Evaluate in batches through the same submission API; requires --wait")
    args = parser.parse_args(argv)
    if (args.output is not None or args.batch_size is not None) and not (args.run and args.wait):
        parser.error("--output and --batch-size require --run and --wait")
    if args.batch_size is not None and args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.status is not None or args.cancel_run is not None:
        if any(
            (
                args.samples,
                args.hub_selection,
                args.hub_endpoint,
                args.index,
                args.raw_package,
                args.dataset,
                args.wait,
                args.media_type,
            )
        ):
            parser.error(
                "Run management cannot be combined with submission or upload arguments"
            )
        with UEnvClient(args.endpoint, token=os.environ.get("UENV_TOKEN")) as client:
            result = (
                client.run_status(args.status)
                if args.status is not None
                else client.cancel_run(args.cancel_run)
            )
            print(json.dumps(result, ensure_ascii=False))
        return
    if args.upload_file:
        if any(
            (
                args.samples,
                args.hub_selection,
                args.hub_endpoint,
                args.index,
                args.raw_package,
                args.dataset,
                args.wait,
            )
        ):
            parser.error(
                "--upload-file cannot be combined with task submission arguments"
            )
        with UEnvClient(args.endpoint, token=os.environ.get("UENV_TOKEN")) as client:
            print(
                json.dumps(
                    client.upload_file(
                        args.upload_file,
                        media_type=args.media_type or "application/octet-stream",
                    ),
                    ensure_ascii=False,
                )
            )
        return
    if args.media_type:
        parser.error("--media-type is only valid with --upload-file")
    if not (args.samples or args.hub_selection):
        parser.error("--run requires --samples or --hub-selection")
    if bool(args.raw_package) != bool(args.dataset):
        parser.error("--raw-package and --dataset are required together")
    if bool(args.hub_selection) != bool(args.hub_endpoint):
        parser.error("--hub-selection and --hub-endpoint are required together")
    if args.hub_selection and args.raw_package:
        parser.error("Hub rows are already normalized; --raw-package is not applicable")
    registry = SchemaRegistry.bundled()
    index = json.loads(args.index.read_text(encoding="utf-8")) if args.index else {}
    for schema in index.get("schemas", []):
        registry.register(schema)
    samples = (
        args.samples
        if args.raw_package
        else [
            json.loads(line)
            for line in args.samples.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if args.samples
        else None
    )
    with UEnvClient(
        args.endpoint,
        token=os.environ.get("UENV_TOKEN"),
        registry=registry,
        index=index,
    ) as client:
        run = load_yaml(args.run)
        if args.hub_selection:
            from uenv.sdk.hub import HubClient

            selection = load_yaml(args.hub_selection)
            registry.validate("HubSampleQuery", selection)
            hub = HubClient(args.hub_endpoint, token=os.environ.get("UENV_HUB_TOKEN"))
            prepared = client.prepare_hub(run, hub=hub, **selection)
        else:
            prepared = (
                client.prepare_raw(
                    run,
                    samples,
                    package_directory=args.raw_package,
                    dataset=load_yaml(args.dataset),
                )
                if args.raw_package
                else client.prepare(run, samples)
            )
        if args.wait:
            summary = client.evaluate_prepared(prepared, batch_size=args.batch_size or 100,
                                               output=args.output)
            print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
            return summary["exit_code"]
        receipt = client.submit_prepared(prepared)
        print(
            json.dumps(
                {"run_id": prepared["run_spec"]["run_id"], "receipt": receipt},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    raise SystemExit(main())
