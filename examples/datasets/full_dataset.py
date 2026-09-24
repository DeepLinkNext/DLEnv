"""Full, fixed dataset examples using the SDK publication and Bridge APIs."""
import argparse
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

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


def split_memberships(spec, raw):
    path = spec.get("memberships_file")
    if path is None:
        return None
    memberships = read(raw / path)
    counts = Counter(name for names in memberships.values() for name in names)
    if counts != Counter({name: info["count"] for name, info in spec["splits"].items()}):
        raise ValueError("Official memberships do not match declared partitions")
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

    memberships = split_memberships(spec, args.raw)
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
                elif spec.get("requires_sample_runtime"):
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
                              normalized=True, artifact_files=sorted(artifacts.iterdir()), implementation_release=implementation)
        write(directory / "dataset.json", publication["dataset"])
    write(args.output / "runtime-required.json", missing_runtime)
    report = {"name": args.name, "raw_count": spec["raw_count"], "accepted_count": len(seen),
              "excluded_count": spec["raw_count"] - len(seen),
              "exclusion_reason": spec.get("exclusion_reason"),
              "partitions": partitions, "publications": publications, "bound_runtime_count": bound_runtime,
              "missing_runtime_count": len(missing_runtime), "requires_sample_runtime": bool(spec.get("requires_sample_runtime")), "package_version": component["version"], "source_manifest": spec}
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
        expected["manifest"] = result["data"]
        if hub.dataset_release(item["dataset"]) != expected:
            raise ValueError("Published snapshot differs from the verified bundle")
        print(json.dumps(result, ensure_ascii=False))


def configure(args):
    import yaml
    from uenv.sdk.package_loader import load_yaml
    chosen = selection(args.prepared, args.split, subset=getattr(args, "subset", ""))
    report = read(args.prepared / "report.json")
    if report.get("requires_sample_runtime"):
        if report.get("bound_runtime_count", 0) != report["accepted_count"]:
            raise ValueError("Full SWE execution requires per-sample fixed images: prepare with --runtime-map")
        if args.backend == "process":
            raise ValueError("These full SWE examples use their per-sample Docker/Podman images")
    name = "train" if chosen["purpose"] == "training" else "evaluation"
    run = load_yaml(HERE / report["name"] / (name + ".yaml"))
    run["dataset"] = deepcopy(chosen["dataset"])
    run["model"].update(endpoint=args.model_endpoint, model_id=args.model_id, credential_ref=args.credential_ref)
    run["backend"]["implementation"]["id"] = "backends/" + args.backend
    if args.image:
        run["runtime"] = {"image": args.image}
    from uenv.bridge.client import resolve_hub_run
    from uenv.sdk.hub import HubClient
    from uenv.bridge.client_settings import load_client_settings
    connection = load_client_settings(getattr(args, "config", None))
    resolve_hub_run(run, HubClient(connection.hub))
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(yaml.safe_dump(run, allow_unicode=True, sort_keys=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="Verify all source files and build an offline full dataset bundle")
    p.add_argument("--name", choices=sorted(p.parent.name for p in HERE.glob("*/source.json")), required=True)
    p.add_argument("--raw", type=Path, required=True)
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
    p.add_argument("--image", help="Fixed repository@sha256 image; omit only when every sample supplies one")
    p.set_defaults(function=configure)
    for command in ("publish", "configure"):
        sub.choices[command].add_argument("--config", type=Path, help="Client connection YAML")
    args = parser.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
