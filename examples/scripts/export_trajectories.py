"""Export evaluation results or every saved training batch via the public Bridge APIs."""
import argparse
import json
import os
from pathlib import Path

from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient
from uenv.bridge.client_settings import load_client_settings
from uenv.bridge.result_export import export_results, iter_run_results


def training_results(client, directory):
    # The trainer saves runs before submission, including batches whose update fails.
    runs = sorted(directory.glob("run-*.json"))
    if not runs:
        raise ValueError("No training batch run files found")
    seen = set()
    for path in runs:
        run_id = json.loads(path.read_text(encoding="utf-8"))["run_id"]
        if run_id in seen:
            raise ValueError("Duplicate training run ID")
        seen.add(run_id)
        yield from iter_run_results(client, run_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--results", type=Path)
    source.add_argument("--training-directory", type=Path)
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    parser.add_argument("--endpoint")
    parser.add_argument("--hub", help="Hub for saved dataset schemas; defaults to client YAML")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--attachments", action="store_true")
    args = parser.parse_args(argv)
    home = Path(os.environ.get("UENV_HOME", "."))
    output = args.output or Path(os.environ.get("TRACE_DIR", str(home / "results/trajectories")))
    connection = load_client_settings(args.config, server=args.endpoint, hub=args.hub, require_hub=False)
    hub = HubClient(connection.hub) if connection.hub else None
    with UEnvClient(connection.server, hub=hub) as client:
        if args.training_directory:
            report = export_results(client, training_results(client, args.training_directory), output,
                                    attachments=args.attachments)
        else:
            path = args.results or Path(os.environ.get("RESULTS_FILE", str(home / "results/evaluation.jsonl")))
            with path.open(encoding="utf-8") as stream:
                report = export_results(client, (json.loads(line) for line in stream if line.strip()), output,
                                        attachments=args.attachments)
    print(json.dumps(report, ensure_ascii=False))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
