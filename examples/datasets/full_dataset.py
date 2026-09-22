"""Full, fixed dataset examples using the SDK publication and Bridge APIs."""
import argparse
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
from pathlib import Path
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


def split_memberships(spec):
    """Only PubMedQA needs official fold membership beyond source-file splits."""
    if spec["name"] != "pubmedqa":
        return None
    official = read(HERE / "pubmedqa/official-splits.json")
    groups = {"test": official["test"]}
    for fold, splits in official["folds"].items():
        groups.update({f"fold{fold}-{name}": ids for name, ids in splits.items()})
    memberships = {}
    for name, ids in groups.items():
        if len(ids) != spec["splits"][name]["count"] or len(set(ids)) != len(ids):
            raise ValueError("Invalid official PubMedQA partition: " + name)
        for sample_id in ids:
            memberships.setdefault("labeled/" + sample_id, []).append(name)
    return memberships


def prepare(args):
    from uenv.sdk.data_preparation import normalize_rows
    from uenv.sdk.data_publication import build_dataset_release
    from uenv.sdk.package_loader import load_package
    from uenv.sdk.package_release import build_release
    from uenv.sdk.schema_registry import canonical_bytes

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
    if getattr(args, "image_engine", None):
        spec = {**spec, "image_engine": args.image_engine}
    package_path = ROOT / "packages/datasets" / args.name
    package = load_package(package_path.resolve())
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    implementation = args.output / "implementation"
    component = build_release(package_path, implementation)
    # Include layout and exact code identity: changed data, resources or code
    # cannot silently overwrite a previously published DatasetRef.
    revision = "sha256:" + hashlib.sha256(canonical_bytes({
        "layout": "official-splits-v1", "source": spec, "implementation": component,
    })).hexdigest()
    publications = {}
    for name, info in spec["splits"].items():
        if Path(name).name != name or name in {".", ".."}:
            raise ValueError("Invalid publication name")
        publications[name] = {"purpose": info["purpose"], "count": info["count"], "dataset": {
            "id": "full-" + args.name.replace("_", "-"), "revision": revision,
            "split": info["split"], "subset": info["subset"],
        }}
    artifacts = args.output / "artifacts"
    artifacts.mkdir()

    def upload(path, *, media_type="application/octet-stream"):
        path = Path(path)
        digest = sha(path)
        target = artifacts / digest
        if not target.exists():
            shutil.copyfile(path, target)
        return {"uri": "uenv-hub-file://sha256:" + digest, "digest": "sha256:" + digest, "size_bytes": path.stat().st_size, "media_type": media_type}

    memberships = split_memberships(spec)
    partitions, seen, counts, missing_runtime, bound_runtime = {}, set(), Counter(), [], 0
    with ExitStack() as stack:
        streams = {}
        for name in publications:
            directory = args.output / "splits" / name
            directory.mkdir(parents=True)
            streams[name] = stack.enter_context((directory / "normalized.jsonl").open("x", encoding="utf-8"))
        for partition, expected in spec["partitions"].items():
            targets = list(publications) if memberships is not None else [partition]
            paths = [args.raw / row["path"] for row in spec["files"] if row["partition"] == partition]
            rows = (row for path in paths for row in package["adapter"].read_rows(path))
            count = 0
            for sample in normalize_rows(package, publications[targets[0]]["dataset"], rows, upload_file=upload):
                task = sample["task"]
                task["sample_id"] = partition + "/" + task["sample_id"]
                sample_id = task["sample_id"]
                if sample_id in seen:
                    raise ValueError("Duplicate source sample: " + sample_id)
                seen.add(sample_id)
                if args.runtime_map:
                    if sample_id not in runtime_map:
                        raise ValueError("runtime-map is missing sample: " + sample_id)
                    runtime = runtime_map[sample_id]
                    if "runtime" in task and task["runtime"] != runtime:
                        raise ValueError("runtime-map conflicts with source-pinned runtime")
                    task["runtime"] = runtime
                if "runtime" in task:
                    bound_runtime += 1
                elif args.name.startswith("swe_"):
                    missing_runtime.append({"sample_id": sample_id, "repo": task["input"]["data"]["repo"], "base_commit": task["input"]["data"]["base_commit"]})
                destinations = memberships.get(sample_id, []) if memberships is not None else targets
                if not destinations:
                    raise ValueError("Source sample has no official split: " + sample_id)
                for name in destinations:
                    task["dataset"] = publications[name]["dataset"]
                    task["task_id"] = "sha256:" + hashlib.sha256(canonical_bytes([task["dataset"], sample_id])).hexdigest()
                    streams[name].write(json.dumps(sample, ensure_ascii=False) + "\n")
                    counts[name] += 1
                count += 1
            if count != expected:
                raise ValueError(f"{partition}: expected {expected} complete samples, got {count}")
            partitions[partition] = count
    if memberships is not None and set(memberships) != seen:
        raise ValueError("Official PubMedQA IDs do not match the source")
    if args.runtime_map and set(runtime_map) != seen:
        raise ValueError("runtime-map must match the full publication exactly")
    for name, publication in publications.items():
        if counts[name] != publication["count"]:
            raise ValueError("Incomplete official split: " + name)
        directory = args.output / "splits" / name
        build_dataset_release(package_path, publication["dataset"], directory / "normalized.jsonl", directory / "bundle",
                              normalized=True, artifact_files=sorted(artifacts.iterdir()), implementation_release=implementation, image_engine=getattr(args, "image_engine", None))
        write(directory / "dataset.json", publication["dataset"])
    write(args.output / "runtime-required.json", missing_runtime)
    report = {"name": args.name, "raw_count": spec["raw_count"], "accepted_count": len(seen),
              "excluded_count": spec["raw_count"] - len(seen),
              "exclusion_reason": "empty problem_statement (existing SWE-Smith Adapter)" if args.name == "swe_smith" else None,
              "partitions": partitions, "publications": publications, "bound_runtime_count": bound_runtime,
              "missing_runtime_count": len(missing_runtime), "package_version": component["version"], "source_manifest": spec}
    write(args.output / "report.json", report)
    print(json.dumps({k: v for k, v in report.items() if k != "source_manifest"}, ensure_ascii=False))


def selection(prepared, split, purpose=None, subset=""):
    matches = [(name, item) for name, item in read(prepared / "report.json")["publications"].items()
               if item["dataset"]["split"] == split and item["dataset"]["subset"] == subset]
    if len(matches) != 1:
        raise ValueError("Select one published split and subset")
    name, value = matches[0]
    if purpose and value["purpose"] != purpose:
        raise ValueError(f"{split} is for {value['purpose']}, not {purpose}")
    if value["count"] <= 0 or Path(name).name != name or name in {".", ".."}:
        raise ValueError("Invalid full partition publication")
    return {**value, "bundle": prepared / "splits" / name / "bundle"}


def publish(args):
    from uenv.sdk.data_publication import publish_dataset_release
    from uenv.sdk.hub import HubClient
    from uenv.bridge.client_settings import load_client_settings
    from uenv.sdk.data_publication import dataset_catalog
    connection = load_client_settings(getattr(args, "config", None))
    report = read(args.prepared / "report.json")
    publications = [selection(args.prepared, item["dataset"]["split"], subset=item["dataset"]["subset"])
                    for item in report["publications"].values()]
    if not publications:
        raise ValueError("No prepared data splits to publish")
    # Validate every split before the first remote write.
    for item in publications:
        snapshot = dataset_catalog(item["bundle"])["datasets"][0]
        if snapshot["manifest"]["dataset"] != item["dataset"] or len(snapshot["execution_index"]["samples"]) != item["count"]:
            raise ValueError("Prepared report differs from the verified bundle")
    hub = HubClient(connection.hub)
    for item in publications:
        expected = read(item["bundle"] / "dataset-release.json")
        if expected["manifest"]["dataset"] != item["dataset"]:
            raise ValueError("Prepared report differs from the verified bundle")
        result = publish_dataset_release(hub, item["bundle"])
        if hub.dataset_release(item["dataset"]) != expected:
            raise ValueError("Published snapshot differs from the verified bundle")
        print(json.dumps(result, ensure_ascii=False))


def pages(ids, size):
    if not 1 <= size <= 1000:
        raise ValueError("page-size must be between 1 and 1000")
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def configure(args):
    import yaml
    from uenv.sdk.package_loader import load_yaml
    chosen = selection(args.prepared, args.split, subset=getattr(args, "subset", ""))
    report = read(args.prepared / "report.json")
    if report["name"].startswith("swe_"):
        if report.get("bound_runtime_count", 0) != report["accepted_count"]:
            raise ValueError("Full SWE execution requires per-sample fixed images: prepare with --runtime-map")
        if args.backend == "process":
            raise ValueError("These full SWE examples use their per-sample Docker/Podman images")
    name = "train" if chosen["purpose"] == "training" else "run"
    run = load_yaml(HERE / report["name"] / (name + ".yaml"))
    run["dataset"] = deepcopy(chosen["dataset"])
    run["model"].update(endpoint=args.model_endpoint, model_id=args.model_id, credential_ref=args.credential_ref)
    run["backend"]["implementation"]["id"] = "backends/" + args.backend
    run["backend"]["config"] = {"runtime_profile": args.runtime_profile} if args.backend == "process" else {}
    if args.backend == "process" and not args.runtime_profile:
        raise ValueError("Select an administrator-verified Process runtime profile")
    if args.image:
        run["runtime"] = {"image": args.image}
    from uenv.bridge.client import resolve_hub_run
    from uenv.sdk.hub import HubClient
    from uenv.bridge.client_settings import load_client_settings
    connection = load_client_settings(getattr(args, "config", None))
    resolve_hub_run(run, HubClient(connection.hub))
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(yaml.safe_dump(run, allow_unicode=True, sort_keys=False))


def execute(args):
    from uenv.bridge import UEnvClient
    from uenv.sdk.hub import HubClient
    from uenv.sdk.package_loader import load_yaml
    purpose = "training" if args.command == "training-input" else "evaluation"
    if not 1 <= args.page_size <= 1000 or args.batch_size < 1 or args.timeout <= 0:
        raise ValueError("Positive batch size/timeout and page-size between 1 and 1000 required")
    chosen = selection(args.prepared, args.split, purpose, getattr(args, "subset", ""))
    run = load_yaml(args.run)
    if run["purpose"] != purpose:
        raise ValueError("RunSpec purpose does not match the selected split")
    # Validate before any remote upload; the installed data release owns the
    # component binding while the user config keeps one dataset selection.
    from uenv.bridge.client import _inline_dataset, resolve_hub_run
    from uenv.sdk import SchemaRegistry
    _, configured_dataset, configured_ids = _inline_dataset(run, SchemaRegistry.bundled())
    identity = chosen["dataset"]
    if configured_dataset != identity or configured_ids is not None:
        raise ValueError("Run dataset does not match the selected full partition")
    from uenv.bridge.client_settings import load_client_settings
    connection = load_client_settings(getattr(args, "config", None))
    hub = HubClient(connection.hub)
    resolved, _ = resolve_hub_run(run, hub)
    expected = read(chosen["bundle"] / "dataset-release.json")
    component = expected["manifest"]["dataset_package"]
    if any(component.get(k) != v for k, v in resolved["dataset_package"].items()):
        raise ValueError("RunSpec does not select this full dataset publication")
    resolved["dataset_package"] = deepcopy(component)
    if hub.dataset_release(identity) != expected:
        raise ValueError("Hub publication differs from the locally verified full data")
    all_ids = [entry["sample_id"] for entry in expected["execution_index"]["samples"]]
    if len(all_ids) != chosen["count"] or len(set(all_ids)) != len(all_ids):
        raise ValueError("Incomplete or duplicated full partition")
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    counts, scored, reward_sum, errors, processed = Counter(), 0, 0.0, 0, 0
    run_id = resolved["run_id"]
    with UEnvClient(connection.server) as client:
        stream = (args.output / "samples.jsonl").open("x", encoding="utf-8") if purpose == "training" else None
        try:
            for number, ids in enumerate(pages(all_ids, args.page_size)):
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
    write(args.output / "summary.json", result)
    if purpose == "evaluation" and (counts["completed"] != processed or scored != processed or errors):
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="Verify all source files and build an offline full dataset bundle")
    p.add_argument("--name", choices=sorted(p.parent.name for p in HERE.glob("*/source.json")), required=True)
    p.add_argument("--raw", type=Path, required=True)
    p.add_argument("--image-engine", choices=["docker", "podman"], help="Export all fixed sample images into the bundle for Hub distribution")
    p.add_argument("--runtime-map", type=Path, help="All prefixed sample IDs mapped to fixed {image: repository@sha256:...} objects")
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(function=prepare)
    p = sub.add_parser("publish", help="Publish the verified full data to Hub")
    p.add_argument("--prepared", type=Path, required=True)
    p.set_defaults(function=publish)
    p = sub.add_parser("configure")
    for key in ("prepared", "output"):
        p.add_argument("--" + key, type=Path, required=True)
    for key in ("split", "model-endpoint", "model-id"):
        p.add_argument("--" + key, required=True)
    p.add_argument("--subset", default="", help="Published subset, e.g. fold0 or with-problem-statement")
    p.add_argument("--credential-ref", default="")
    p.add_argument("--backend", choices=["process", "docker", "podman"], required=True)
    p.add_argument("--runtime-profile")
    p.add_argument("--image", help="Fixed repository@sha256 image; omit only when every sample supplies one")
    p.set_defaults(function=configure)
    for command in ("evaluate", "training-input"):
        p = sub.add_parser(command)
        for key in ("prepared", "run", "output"):
            p.add_argument("--" + key, type=Path, required=True)
        p.add_argument("--split", required=True)
        p.add_argument("--subset", default="")
        p.add_argument("--page-size", type=int, default=100)
        p.add_argument("--batch-size", type=int, default=10)
        p.add_argument("--seed", type=int, default=0)
        p.add_argument("--timeout", type=float, default=7200)
        p.set_defaults(function=execute)
    for command in ("publish", "configure", "evaluate", "training-input"):
        sub.choices[command].add_argument("--config", type=Path, help="Client connection YAML")
    args = parser.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
