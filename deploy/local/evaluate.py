"""Explicit model task acceptance through the installed client and authorized Hub.

Edit run.yaml first. --prepare-only prepares training/collection input without
model calls; normal execution requires --confirm-model-use and a new output path.
"""
import argparse
import json
import os
from pathlib import Path
import yaml
from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--confirm-model-use", action="store_true")
    args = parser.parse_args()
    if not args.prepare_only and not args.confirm_model_use:
        parser.error("Confirm the configured endpoint, task and possible model costs with --confirm-model-use")
    if args.output.exists():
        raise FileExistsError("Output exists; preserve it and choose another path")
    directory = args.directory
    run = yaml.safe_load((directory / "config/run.yaml").read_text())
    if not args.prepare_only and run["model"]["model_id"] == "REPLACE_WITH_YOUR_MODEL":
        parser.error("Configure run.yaml with your real model first")
    index = json.loads((directory / "config/catalog.json").read_text())
    hub = HubClient(os.environ["UENV_HUB_ENDPOINT"], token=os.environ["UENV_HUB_TOKEN"])
    with UEnvClient(os.environ["UENV_ENDPOINT"], token=os.environ["UENV_TOKEN"], index=index) as client:
        prepared = client.prepare_hub(run, hub=hub, seed=0)
        if args.prepare_only:
            with args.output.open("x") as output:
                json.dump(prepared, output, ensure_ascii=False, indent=2)
            return
        summary = client.evaluate_prepared(prepared, batch_size=2, output=args.output, timeout=600)
        checks = []
        for line in args.output.read_text().splitlines():
            result = json.loads(line)
            trajectory = client.load_trajectory(result)
            checks.append({"episode_id": result["episode_id"], "trajectory": "readable", "result": result})
        report = args.output.with_suffix(args.output.suffix + ".acceptance.json")
        with report.open("x") as output:
            json.dump({"summary": summary, "episodes": checks}, output, ensure_ascii=False, indent=2)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if summary["exit_code"] or (run["scoring"]["enabled"] and summary["scored_episodes"] != summary["episodes"]):
            raise SystemExit("Task acceptance failed; retain the result and acceptance report for diagnosis")


if __name__ == "__main__":
    main()
