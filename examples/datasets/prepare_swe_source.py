"""Prepare fixed SWE source declarations; V2 image distribution belongs to Hub."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile


PRO_HELPER_SHA256 = "d1a858866dd2622c0e37986dd7b86698e5ea53546f30901d1bf0d6ba1b97384f"


def image_name(name, task, pro_source=None, version="v1"):
    instance = task["sample_id"]
    if name in {"swe_lite", "swe_verified"}:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", instance):
            raise ValueError("Invalid official instance ID")
        # SWE-bench v4.1.0 TestSpec.instance_image_key uses _1776_ for remote images.
        return "swebench/sweb.eval.x86_64." + instance.lower().replace("__", "_1776_") + ":latest"
    if name == "swe_pro" and version == "v2":
        image = task["image"]
        if not re.fullmatch(r"ghcr\.io/scaleapi/swe-bench_pro-v2@sha256:[0-9a-f]{64}", image):
            raise ValueError("Expected the pinned official SWE-Pro V2 image")
        return image
    if name != "swe_pro" or pro_source is None:
        raise ValueError("SWE-Pro requires --pro-source pointing to the pinned official checkout")
    helper = pro_source / "helper_code/image_uri.py"
    if hashlib.sha256(helper.read_bytes()).hexdigest() != PRO_HELPER_SHA256:
        raise ValueError("Official SWE-Pro image helper differs from the documented version")
    spec = importlib.util.spec_from_file_location("swe_pro_official_image_uri", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.get_dockerhub_image_uri(instance, "jefzda", task["repo"])


def pull(engine, image):
    subprocess.run([engine, "pull", "--platform", "linux/amd64", image], check=True, timeout=1800)


def save_mapping(path, value):
    """Keep the previous verified record intact if writing the next one fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".uenv-images-", dir=path.parent) as temporary:
        staged = Path(temporary) / "mapping.json"
        staged.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)


def prepare_images(name, tasks, output, engine, pro_source=None, image_mappings=None):
    if not tasks:
        raise ValueError("Expected a nonempty complete SWE source")
    sample_ids = [task["sample_id"] for task in tasks]
    if len(set(sample_ids)) != len(sample_ids):
        raise ValueError("Duplicate sample ID")
    complete = output.exists()
    previous = json.loads(output.read_bytes()) if complete else {}
    if complete and (not isinstance(previous, dict) or set(previous) != set(sample_ids)):
        raise ValueError("Existing image mapping does not match the complete SWE source")
    progress = output.with_name(output.name + ".partial")
    source = hashlib.sha256(json.dumps([name, tasks], sort_keys=True).encode()).hexdigest()
    if not complete and progress.exists():
        record = json.loads(progress.read_bytes())
        if (not isinstance(record, dict) or set(record) != {"source", "images"}
                or record["source"] != source or not isinstance(record["images"], dict)
                or not set(record["images"]) <= set(sample_ids)):
            raise ValueError("Partial image mapping does not match the complete SWE source")
        previous = record["images"]
    aliases = {}
    for record in image_mappings or []:
        if (not isinstance(record, dict) or set(record) != {"image", "registry_image", "platform"}
                or record["platform"] != "linux/amd64"
                or not all(isinstance(record[k], str) and re.fullmatch(r".+@sha256:[0-9a-f]{64}", record[k]) for k in ("image", "registry_image"))
                or record["image"].rsplit("@", 1)[1] != record["registry_image"].rsplit("@", 1)[1]
                or record["image"] in aliases):
            raise ValueError("Invalid existing Hub DatasetImage mapping")
        aliases[record["image"]] = record["registry_image"]
    mapping = {}
    for number, task in enumerate(tasks, 1):
        image = image_name(name, task, pro_source)
        repository = image.split("@", 1)[0] if "@" in image else image.rsplit(":", 1)[0]
        if task["sample_id"] not in previous:
            pull(engine, image)
            digests = json.loads(subprocess.check_output(
                [engine, "image", "inspect", "--format", "{{json .RepoDigests}}", image], text=True))
            matches = {v.removeprefix("docker.io/") for v in digests
                       if v.removeprefix("docker.io/").startswith(repository + "@sha256:")}
            if len(matches) != 1:
                raise ValueError("Could not identify one immutable digest for " + image)
            fixed = matches.pop()
        else:
            runtime = previous[task["sample_id"]]
            if not isinstance(runtime, dict) or set(runtime) != {"image"} or not isinstance(runtime["image"], str):
                raise ValueError("Invalid existing image mapping")
            fixed = runtime["image"]
            if not fixed.startswith(repository + "@sha256:"):
                raise ValueError("Existing image mapping uses another image repository")
        if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", fixed):
            raise ValueError("Expected an immutable SHA-256 image digest")
        probe_image = aliases.get(fixed, fixed)
        if task["sample_id"] in previous:
            available = subprocess.run([engine, "image", "inspect", probe_image], capture_output=True, timeout=60)
            if available.returncode:
                pull(engine, probe_image)
        runtime = {"image": fixed}
        commit = task["base_commit"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
            raise ValueError("Expected an exact task commit")
        path = "/app" if name == "swe_pro" else "/testbed"
        subprocess.run([
            engine, "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "256m", "--entrypoint", "git",
            probe_image, "-c", "safe.directory=" + path, "-C", path,
            "cat-file", "-e", commit + "^{commit}",
        ], check=True, timeout=120)
        mapping[task["sample_id"]] = runtime
        if not complete and task["sample_id"] not in previous:
            previous[task["sample_id"]] = runtime
            save_mapping(progress, {"source": source, "images": previous})
        print(f"images: {number}/{len(tasks)}", flush=True)
    if not complete:
        save_mapping(output, mapping)
    progress.unlink(missing_ok=True)


def prepare_v2_images(tasks, declarations, output):
    """Bind pinned author metadata without pulling images or running containers."""
    ids = [task["sample_id"] for task in tasks]
    if not ids or len(ids) != len(set(ids)) or set(declarations) != set(ids):
        raise ValueError("V2 image metadata must cover the complete unique source")
    mapping, bound_tasks = {}, []
    for task in tasks:
        record = declarations[task["sample_id"]]
        if (not isinstance(record, dict)
                or set(record) != {"image", "platform", "repo_source_path"}
                or not isinstance(record["image"], str)
                or record["platform"] != "linux/amd64"
                or record["repo_source_path"] not in ("/app", "/testbed")):
            raise ValueError("V2 requires pinned image, platform and repository path metadata")
        bound = {**task, "image": record["image"]}
        fixed = image_name("swe_pro", bound, version="v2")
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", task["base_commit"]):
            raise ValueError("Expected an exact task commit")
        mapping[task["sample_id"]] = {"image": fixed, "repo_source_path": record["repo_source_path"]}
        bound_tasks.append(bound)
    # Preserve immutable completed output and validate an old V2 checkpoint before
    # replacing it with the complete metadata result. There is no new progress store.
    if output.exists() and json.loads(output.read_bytes()) != mapping:
        raise ValueError("Existing V2 image mapping differs from pinned metadata")
    progress = output.with_name(output.name + ".partial")
    if progress.exists():
        previous = json.loads(progress.read_bytes())
        source = hashlib.sha256(json.dumps(["swe_pro", "v2", bound_tasks], sort_keys=True).encode()).hexdigest()
        if (not isinstance(previous, dict) or set(previous) != {"source", "images"}
                or previous["source"] != source or not isinstance(previous["images"], dict)
                or any(key not in mapping or value != mapping[key] for key, value in previous["images"].items())):
            raise ValueError("Partial image mapping does not match pinned V2 source metadata")
    if not output.exists():
        save_mapping(output, mapping)
    progress.unlink(missing_ok=True)
    print(f"image declarations: {len(mapping)}/{len(tasks)} (no image transfer)", flush=True)


def prepare_raw(raw, name, engine=None, version="v1", image_mappings=None):
    """SWE-only source preparation; public publication remains dataset independent."""
    if version not in {"v1", "v2"} or (version == "v2" and name != "swe_pro"):
        raise ValueError("V2 is supported only for SWE-Pro")
    if version == "v2" and (engine is not None or image_mappings is not None):
        raise ValueError("V2 source preparation is offline; remove --engine and --image-mappings, then use uenv data publish for images")
    filename = "source-v2.json" if version == "v2" else "source.json"
    spec = json.loads((Path(__file__).parent / name / filename).read_bytes())
    records, tasks = {}, []
    for entry in spec["files"] + spec.get("companions", []):
        path = raw / entry["path"]
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if digest != entry["sha256"] or path.stat().st_size != entry["size_bytes"]:
            raise ValueError("Changed or incomplete source: " + str(path))
    for entry in spec["files"]:
        if entry.get("partition") is None:
            continue
        path = raw / entry["path"]
        if path.suffix == ".parquet":
            import pyarrow.parquet as parquet
            rows = [row for batch in parquet.ParquetFile(path).iter_batches() for row in batch.to_pylist()]
        else:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if len(rows) != entry["records"]:
            raise ValueError("Incomplete official source: " + str(path))
        records[entry["path"]] = rows
        tasks.extend({"sample_id": row["instance_id"], "repo": row["repo"], "base_commit": row["base_commit"]} for row in rows)
    if version == "v2":
        names = [line.split(maxsplit=1)[1].strip().removeprefix("./")
                 for line in (raw / "official/v2/SHA256SUMS").read_text().splitlines()]
        ids = {name.split("/")[1] for name in names if name.startswith("tasks/")}
        if (len(ids) != 642 or set(spec["images"]) != ids
                or len(tasks) != 642 or {task["sample_id"] for task in tasks} != ids):
            raise ValueError("SWE-Pro V2 requires the complete official 642-task source")
    mapping_path = raw / "uenv-images.json"
    if version == "v2":
        prepare_v2_images(tasks, spec["images"], mapping_path)
    else:
        prepare_images(name, tasks, mapping_path, engine or "docker",
                       raw / "official-image-helper" if name == "swe_pro" else None,
                       image_mappings)
    mapping = json.loads(mapping_path.read_bytes())
    # Stage every split first. A write failure leaves the current declaration and
    # completed files intact; the verified image mapping can be reused on retry.
    with tempfile.TemporaryDirectory(prefix=".uenv-swe-", dir=raw) as temporary:
        staged_root = Path(temporary)
        publications, outputs = [], []
        if version == "v2":
            bindings = {"source_commit": spec["source_commit"], "dataset_revision": spec["dataset_revision"],
                        "tasks": {task["sample_id"]: {**mapping[task["sample_id"]],
                                  "repo": task["repo"], "base_commit": task["base_commit"]} for task in tasks}}
            bound = staged_root / "image-bindings.json"
            bound.write_text(json.dumps(bindings, indent=2) + "\n", encoding="utf-8")
            target = raw / bound.name
            if target.exists() and target.read_bytes() != bound.read_bytes():
                raise ValueError("Existing V2 image bindings differ; choose a new directory")
            outputs.append((bound, target))
        for partition, info in spec["splits"].items():
            files = []
            for entry in spec["files"]:
                if entry.get("partition") != partition:
                    continue
                if version == "v2":
                    # The published V2 Adapter verifies the original Parquet and
                    # enriches it with original verifier files and image bindings.
                    files.append(entry["path"])
                    continue
                relative = Path(entry["path"]).with_suffix(".prepared.jsonl")
                destination = staged_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("x", encoding="utf-8") as stream:
                    for original in records[entry["path"]]:
                        row = dict(original)
                        runtime = mapping[row["instance_id"]]
                        if row.get("runtime") not in (None, runtime):
                            raise ValueError("Source runtime conflicts with the verified image")
                        # Source image aliases are interpreted here, before Adapter input.
                        for key in ("image_name", "image_cache_key"):
                            row.pop(key, None)
                        row["runtime"] = runtime
                        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                target = raw / relative
                if target.exists() and target.read_bytes() != destination.read_bytes():
                    raise ValueError("Existing prepared source differs: " + str(target))
                outputs.append((destination, target))
                files.append(relative.as_posix())
            publications.append({"split": info["split"], "subset": info["subset"], "files": files, "count": info["count"]})
        # JSON is valid YAML; no YAML dependency is required by this source script.
        declaration = staged_root / "dataset.yaml"
        declaration.write_text(json.dumps({"id": "full-" + name.replace("_", "-"), "splits": publications}, indent=2) + "\n", encoding="utf-8")
        for staged, target in outputs:
            if not target.exists():
                staged.replace(target)
        declaration.replace(raw / "dataset.yaml")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--name", required=True, choices=["swe_lite", "swe_verified", "swe_pro"])
    parser.add_argument("--engine", choices=["docker", "podman"], help="V1 container engine (default: docker); omit for offline V2")
    parser.add_argument("--version", choices=["v1", "v2"], default="v1", help="SWE-Pro source version; other datasets retain v1")
    parser.add_argument("--image-mappings", type=Path, help="V1 only: existing Hub DatasetImage JSON array for source verification")
    args = parser.parse_args()
    mappings = json.loads(args.image_mappings.read_bytes()) if args.image_mappings else None
    prepare_raw(args.raw, args.name, args.engine, args.version, mappings)
