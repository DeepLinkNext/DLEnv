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

def image_name(task):
    instance = task["sample_id"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", instance):
        raise ValueError("Invalid official instance ID")
    return "swebench/sweb.eval.x86_64." + instance.lower().replace("__", "_1776_") + ":latest"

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
    name = "swe_verified"
    if version != "v1":
        raise ValueError("V2 is supported only for SWE-Pro")
    raw = Path(raw)
    filename = "source-v2.json" if version == "v2" else "source.json"
    spec = json.loads(source_resources().joinpath(filename).read_bytes())
    prepare_source_directory(raw, spec, dataset_id="full-swe-verified", task_from_row=task_from_row,
        prepare_mapping=lambda tasks, output: prepare_images(name, tasks, output, engine or "docker",
            image_for_task=image_name, repository_path=lambda task: "/testbed", image_mappings=image_mappings),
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
