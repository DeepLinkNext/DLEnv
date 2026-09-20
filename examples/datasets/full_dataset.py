"""Full, fixed dataset examples using the SDK publication and Bridge APIs."""
import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from uuid import NAMESPACE_URL, uuid5

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_sources(spec, raw):
    """Fail on missing/truncated/replaced shards before running trusted adapters."""
    for entry in spec["files"] + spec.get("companions", []):
        path = raw / entry["path"]
        if not path.is_file() or path.stat().st_size != entry["size_bytes"] or sha(path) != entry["sha256"]:
            raise ValueError(f"Missing or changed full-source file: {path}")


def selectors(spec, partitions):
    if spec["name"] == "pubmedqa":
        official = read(HERE / "pubmedqa/official-splits.json")
        groups = {"test": official["test"]}
        for fold, splits in official["folds"].items():
            groups.update({f"fold{fold}-{name}": ids for name, ids in splits.items()})
        allowed = set(partitions["all"])
        groups = {k: ["all/" + sample for sample in ids] for k, ids in groups.items()}
        if any(not set(ids) <= allowed for ids in groups.values()):
            raise ValueError("Official PubMedQA IDs do not match the source")
    else:
        groups = partitions
    result = {}
    for name, selection in spec["selections"].items():
        ids = groups[name]
        if len(ids) != selection["count"] or len(set(ids)) != len(ids):
            raise ValueError(f"Incomplete or duplicated partition: {name}")
        result[name] = {**selection, "sample_ids": ids}
    return result


def prepare(args):
    from uenv.sdk.data_preparation import normalize_rows
    from uenv.sdk.data_publication import build_dataset_release, dataset_catalog
    from uenv.sdk.package_loader import load_package, load_yaml
    from uenv.sdk.schema_registry import canonical_bytes
    import yaml

    spec = read(HERE / args.name / "source.json")
    check_sources(spec, args.raw)
    runtime_map = read(args.runtime_map) if args.runtime_map else {}
    if args.runtime_map:
        from uenv.sdk.runtime_resources import validate_runtime
        if not isinstance(runtime_map, dict) or not runtime_map:
            raise ValueError("runtime-map must map every prefixed sample ID to a runtime object")
        for runtime in runtime_map.values():
            validate_runtime(runtime)
        spec = {**spec, "runtime_map_sha256": sha(args.runtime_map)}
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.package_version):
        raise ValueError("Use a new, unpublished semantic package version")
    original = ROOT / "packages/datasets" / args.name
    declaration = load_yaml(original / "dataset.yaml")
    if args.package_version == declaration["version"]:
        raise ValueError("Full publication needs a new version; the original may already bind demo data")
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    package_path = args.output / "package"
    shutil.copytree(original, package_path, ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__", "*.pyc"))
    declaration["version"] = args.package_version
    (package_path / "dataset.yaml").write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
    project = package_path / "pyproject.toml"
    text, replacements = re.subn(r'(?m)^version\s*=\s*"[^"]+"', f'version = "{args.package_version}"', project.read_text(encoding="utf-8"))
    if replacements != 1:
        raise ValueError("Expected exactly one project version")
    project.write_text(text, encoding="utf-8")
    package = load_package(package_path.resolve())
    # The complete source manifest determines identity; source partitions remain explicit.
    identity = {"id": "full-" + args.name.replace("_", "-"), "revision": "sha256:" + hashlib.sha256(canonical_bytes(spec)).hexdigest(), "split": "all", "subset": "with-problem-statement" if args.name == "swe_smith" else ""}
    artifacts = args.output / "artifacts"
    artifacts.mkdir()

    def upload(path, *, media_type="application/octet-stream"):
        path = Path(path)
        digest = sha(path)
        target = artifacts / digest
        if not target.exists():
            shutil.copyfile(path, target)
        return {"uri": "uenv-hub-file://sha256:" + digest, "digest": "sha256:" + digest, "size_bytes": path.stat().st_size, "media_type": media_type}

    partitions, missing_runtime, bound_runtime = {}, [], 0
    with (args.output / "normalized.jsonl").open("x", encoding="utf-8") as stream:
        for partition, expected in spec["partitions"].items():
            paths = [args.raw / row["path"] for row in spec["files"] if row["partition"] == partition]
            rows = (row for path in paths for row in package["adapter"].read_rows(path))
            ids = []
            for sample in normalize_rows(package, identity, rows, upload_file=upload):
                task = sample["task"]
                # Namespace source IDs so train/test and translated partitions cannot collide.
                task["sample_id"] = partition + "/" + task["sample_id"]
                task["task_id"] = "sha256:" + hashlib.sha256(canonical_bytes([identity, task["sample_id"]])).hexdigest()
                if args.runtime_map:
                    if task["sample_id"] not in runtime_map:
                        raise ValueError("runtime-map is missing sample: " + task["sample_id"])
                    runtime = runtime_map[task["sample_id"]]
                    if "runtime" in task and task["runtime"] != runtime:
                        raise ValueError("runtime-map conflicts with source-pinned runtime")
                    task["runtime"] = runtime
                if "runtime" in task:
                    bound_runtime += 1
                elif args.name.startswith("swe_"):
                    missing_runtime.append({"sample_id": task["sample_id"], "repo": task["input"]["data"]["repo"], "base_commit": task["input"]["data"]["base_commit"]})
                ids.append(task["sample_id"])
                stream.write(json.dumps(sample, ensure_ascii=False) + "\n")
            if len(ids) != expected:
                raise ValueError(f"{partition}: expected {expected} complete samples, got {len(ids)}")
            partitions[partition] = ids
    if args.runtime_map and set(runtime_map) != {identity for ids in partitions.values() for identity in ids}:
        raise ValueError("runtime-map must match the full publication exactly")
    selected = selectors(spec, partitions)
    build_dataset_release(package_path, identity, args.output / "normalized.jsonl", args.output / "bundle", normalized=True, artifact_files=sorted(artifacts.iterdir()))
    write(args.output / "catalog.json", dataset_catalog(args.output / "bundle"))
    write(args.output / "dataset.json", identity)
    write(args.output / "selections.json", selected)
    write(args.output / "runtime-required.json", missing_runtime)
    report = {"name": args.name, "raw_count": spec["raw_count"], "accepted_count": sum(map(len, partitions.values())), "excluded_count": spec["raw_count"] - sum(map(len, partitions.values())), "exclusion_reason": "empty problem_statement (existing SWE-Smith Adapter)" if args.name == "swe_smith" else None, "partitions": {k: len(v) for k, v in partitions.items()}, "bound_runtime_count": bound_runtime, "missing_runtime_count": len(missing_runtime), "package_version": args.package_version, "source_manifest": spec}
    write(args.output / "report.json", report)
    print(json.dumps({k: v for k, v in report.items() if k != "source_manifest"}, ensure_ascii=False))


def selection(prepared, split, purpose=None):
    value = read(prepared / "selections.json")[split]
    if purpose and value["purpose"] != purpose:
        raise ValueError(f"{split} is for {value['purpose']}, not {purpose}")
    if not value["sample_ids"] or len(value["sample_ids"]) != value["count"] or len(set(value["sample_ids"])) != value["count"]:
        raise ValueError("Invalid full partition selection")
    return value


def publish(args):
    from uenv.sdk.data_publication import publish_dataset_release
    from uenv.sdk.hub import HubClient
    bundle = args.prepared / "bundle"
    expected = read(bundle / "dataset-release.json")
    hub = HubClient(os.environ["UENV_HUB_URL"], token=os.environ["UENV_HUB_PUBLISH_TOKEN"])
    result = publish_dataset_release(hub, bundle)
    if hub.dataset_release(expected["manifest"]["dataset"]) != expected:
        raise ValueError("Published snapshot differs from the verified bundle")
    print(json.dumps(result, ensure_ascii=False))


def pages(ids, size):
    if not 1 <= size <= 1000:
        raise ValueError("page-size must be between 1 and 1000")
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def configure(args):
    import yaml
    from uenv.bridge.client import bind_installed_dataset
    from uenv.sdk.package_loader import load_yaml
    from uenv.sdk.run_config import prepare_run
    chosen = selection(args.prepared, args.split)
    report = read(args.prepared / "report.json")
    if report["name"].startswith("swe_"):
        if report.get("bound_runtime_count", 0) != report["accepted_count"]:
            raise ValueError("Full SWE execution requires per-sample fixed images: prepare with --runtime-map")
        if args.backend == "process":
            raise ValueError("These full SWE examples use their per-sample Docker/Podman images")
    name = "train" if chosen["purpose"] == "training" else "run"
    run = load_yaml(HERE / report["name"] / (name + ".yaml"))
    run["dataset"] = {
        **read(args.prepared / "dataset.json"),
        "sample_ids": chosen["sample_ids"],
    }
    run["model"].update(endpoint=args.model_endpoint, model_id=args.model_id, credential_ref=args.credential_ref)
    run["backend"]["implementation"]["id"] = "backends/" + args.backend
    run["backend"]["config"] = {"runtime_profile": args.runtime_profile} if args.backend == "process" else {}
    if args.backend == "process" and not args.runtime_profile:
        raise ValueError("Select an administrator-verified Process runtime profile")
    if args.image:
        run["runtime"] = {"image": args.image}
    index = load_yaml(args.index)
    bound, _, _ = bind_installed_dataset(run, index)
    prepare_run(bound, index)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(yaml.safe_dump(run, allow_unicode=True, sort_keys=False))


def execute(args):
    from uenv.bridge import UEnvClient
    from uenv.bridge.client import bind_installed_dataset
    from uenv.sdk.hub import HubClient
    from uenv.sdk.package_loader import load_yaml
    from uenv.sdk.run_config import prepare_run
    purpose = "training" if args.command == "training-input" else "evaluation"
    if not 1 <= args.page_size <= 1000 or args.batch_size < 1 or args.timeout <= 0:
        raise ValueError("Positive batch size/timeout and page-size between 1 and 1000 required")
    chosen = selection(args.prepared, args.split, purpose)
    run, index = load_yaml(args.run), load_yaml(args.index)
    if run["purpose"] != purpose:
        raise ValueError("RunSpec purpose does not match the selected split")
    # Validate before any remote upload; the installed data release owns the
    # component binding while the user config keeps one dataset selection.
    bound, configured_dataset, configured_ids = bind_installed_dataset(run, index)
    resolved = prepare_run(bound, index)
    expected = read(args.prepared / "bundle/dataset-release.json")
    component = expected["manifest"]["dataset_package"]
    if any(component.get(k) != v for k, v in resolved["dataset_package"].items()):
        raise ValueError("RunSpec does not select this full dataset publication")
    resolved["dataset_package"] = deepcopy(component)
    identity = read(args.prepared / "dataset.json")
    if configured_dataset != identity or configured_ids != chosen["sample_ids"]:
        raise ValueError("Run dataset does not match the selected full partition")
    hub = HubClient(os.environ["UENV_HUB_URL"], token=os.environ["UENV_HUB_TOKEN"])
    if hub.dataset_release(identity) != expected:
        raise ValueError("Hub publication differs from the locally verified full data")
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    counts, scored, reward_sum, errors, processed = Counter(), 0, 0.0, 0, 0
    run_id = resolved["run_id"]
    with UEnvClient(os.environ["UENV_ENDPOINT"], token=os.environ["UENV_TOKEN"], index=index) as client:
        stream = (args.output / "samples.jsonl").open("x", encoding="utf-8") if purpose == "training" else None
        try:
            for number, ids in enumerate(pages(chosen["sample_ids"], args.page_size)):
                page_run = deepcopy(resolved)
                page_run.pop("dataset_package")
                page_run["dataset"] = {**identity, "sample_ids": ids}
                prepared = client.prepare_hub(page_run, hub=hub, seed=args.seed, batch_id=str(uuid5(NAMESPACE_URL, run_id + ":page:" + str(number))))
                if [e["task"]["sample_id"] for e in prepared["episodes"]] != ids:
                    raise ValueError("Incomplete Hub page")
                if stream:
                    for episode in prepared["episodes"]:
                        stream.write(json.dumps({k: episode[k] for k in ("task", "private_data") if k in episode}, ensure_ascii=False) + "\n")
                else:
                    summary = client.evaluate_prepared(prepared, batch_size=args.batch_size, output=args.output / f"results-{number:05d}.jsonl", timeout=args.timeout)
                    counts.update(summary["execution_status_counts"])
                    scored += summary["scored_episodes"]
                    reward_sum += (summary["mean_reward"] or 0) * summary["scored_episodes"]
                    errors += summary["score_errors"]
                    if summary["episodes"] != len(ids):
                        raise ValueError("Missing evaluation results")
                processed += len(ids)
                print(f"{args.split}: {processed}/{chosen['count']}", flush=True)
        finally:
            if stream:
                stream.close()
    result = {"run_id": run_id, "split": args.split, "purpose": purpose, "samples": processed, "execution_status_counts": dict(counts), "scored_episodes": scored, "score_errors": errors, "mean_reward": reward_sum / scored if scored else None}
    if purpose == "training":
        write(args.output / "train.json", resolved)
        write(args.output / "catalog.json", index)
    write(args.output / "summary.json", result)
    if purpose == "evaluation" and (counts["completed"] != processed or scored != processed or errors):
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="Verify all source files and build an offline full dataset bundle")
    p.add_argument("--name", choices=sorted(p.parent.name for p in HERE.glob("*/source.json")), required=True)
    p.add_argument("--raw", type=Path, required=True)
    p.add_argument("--package-version", required=True)
    p.add_argument("--runtime-map", type=Path, help="All prefixed sample IDs mapped to fixed {image: repository@sha256:...} objects")
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(function=prepare)
    p = sub.add_parser("publish", help="Publish the verified full data using an authorized Hub publishing credential")
    p.add_argument("--prepared", type=Path, required=True)
    p.set_defaults(function=publish)
    p = sub.add_parser("configure")
    for key in ("prepared", "index", "output"):
        p.add_argument("--" + key, type=Path, required=True)
    for key in ("split", "model-endpoint", "model-id"):
        p.add_argument("--" + key, required=True)
    p.add_argument("--credential-ref", default="")
    p.add_argument("--backend", choices=["process", "docker", "podman"], required=True)
    p.add_argument("--runtime-profile")
    p.add_argument("--image", help="Fixed repository@sha256 image; omit only when every sample supplies one")
    p.set_defaults(function=configure)
    for command in ("evaluate", "training-input"):
        p = sub.add_parser(command)
        for key in ("prepared", "run", "index", "output"):
            p.add_argument("--" + key, type=Path, required=True)
        p.add_argument("--split", required=True)
        p.add_argument("--page-size", type=int, default=100)
        p.add_argument("--batch-size", type=int, default=10)
        p.add_argument("--seed", type=int, default=0)
        p.add_argument("--timeout", type=float, default=7200)
        p.set_defaults(function=execute)
    args = parser.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
