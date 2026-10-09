"""Prepare this dataset's pinned sources; publish through uenv data prepare/publish."""
import argparse
import hashlib
import importlib.util
from importlib.resources import files
import json
from pathlib import Path
import re
import subprocess
from uenv.sdk.source_preparation import prepare_source_directory, prepare_images, save_mapping

PRO_HELPER_SHA256 = "d1a858866dd2622c0e37986dd7b86698e5ea53546f30901d1bf0d6ba1b97384f"

def image_name(task, pro_source=None, version="v1"):
    instance = task["sample_id"]
    if version == "v2":
        image = task["image"]
        if not re.fullmatch(r"ghcr\.io/scaleapi/swe-bench_pro-v2@sha256:[0-9a-f]{64}", image):
            raise ValueError("Expected the pinned official SWE-Pro V2 image")
        return image
    if pro_source is None:
        raise ValueError("SWE-Pro requires --pro-source pointing to the pinned official checkout")
    helper = pro_source / "helper_code/image_uri.py"
    if hashlib.sha256(helper.read_bytes()).hexdigest() != PRO_HELPER_SHA256:
        raise ValueError("Official SWE-Pro image helper differs from the documented version")
    spec = importlib.util.spec_from_file_location("swe_pro_official_image_uri", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.get_dockerhub_image_uri(instance, "jefzda", task["repo"])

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
        fixed = image_name(bound, version="v2")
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

def source_resources():
    return files(__package__).joinpath("sources")

def task_from_row(row):
    return {"sample_id": row["instance_id"], "repo": row["repo"], "base_commit": row["base_commit"]}

def render_row(original, mapping):
    row = dict(original)
    runtime = mapping[row["instance_id"]]
    if row.get("runtime") not in (None, runtime):
        raise ValueError("Source runtime conflicts with the verified image")
    for key in ("image_name", "image_cache_key"):
        row.pop(key, None)
    row["runtime"] = runtime
    return row

def prepare_raw(raw, engine=None, version="v1", image_mappings=None):
    name = "swe_pro"
    if version not in {"v1", "v2"}:
        raise ValueError("Unsupported SWE-Pro version")
    if version == "v2" and (engine is not None or image_mappings is not None):
        raise ValueError("V2 source preparation is offline; remove engine and image mappings")
    raw = Path(raw)
    filename = "source-v2.json" if version == "v2" else "source.json"
    spec = json.loads(source_resources().joinpath(filename).read_bytes())
    def validate(tasks):
        names = [line.split(maxsplit=1)[1].strip().removeprefix("./")
                 for line in (raw / "official/v2/SHA256SUMS").read_text().splitlines()]
        ids = {entry.split("/")[1] for entry in names if entry.startswith("tasks/")}
        if (len(ids) != 642 or set(spec["images"]) != ids or len(tasks) != 642
                or {task["sample_id"] for task in tasks} != ids):
            raise ValueError("SWE-Pro V2 requires the complete official 642-task source")
    def bindings(tasks, mapping):
        value = {"source_commit": spec["source_commit"], "dataset_revision": spec["dataset_revision"],
                 "tasks": {task["sample_id"]: {**mapping[task["sample_id"]], "repo": task["repo"],
                           "base_commit": task["base_commit"]} for task in tasks}}
        return {"image-bindings.json": (json.dumps(value, indent=2) + "\n").encode()}
    if version == "v2":
        prepare_source_directory(raw, spec, dataset_id="full-swe-pro", task_from_row=task_from_row,
            prepare_mapping=lambda tasks, output: prepare_v2_images(tasks, spec["images"], output),
            preserve_sources=True, validate_tasks=validate, extra_outputs=bindings)
        return
    prepare_source_directory(raw, spec, dataset_id="full-swe-pro", task_from_row=task_from_row,
        prepare_mapping=lambda tasks, output: prepare_images(name, tasks, output, engine or "docker",
            image_for_task=lambda task: image_name(task, raw / "official-image-helper"), repository_path=lambda task: "/app", image_mappings=image_mappings),
        render_row=render_row)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--engine", choices=["docker", "podman"])
    parser.add_argument("--version", default="v1")
    parser.add_argument("--image-mappings", type=Path)
    args = parser.parse_args()
    mappings = json.loads(args.image_mappings.read_bytes()) if args.image_mappings else None
    prepare_raw(args.raw, args.engine, args.version, mappings)
