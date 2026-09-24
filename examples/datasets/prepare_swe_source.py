"""Prepare official SWE images and data with fixed per-task image references."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile


PRO_HELPER_SHA256 = "d1a858866dd2622c0e37986dd7b86698e5ea53546f30901d1bf0d6ba1b97384f"


def image_name(name, task, pro_source=None):
    instance = task["sample_id"]
    if name in {"swe_lite", "swe_verified"}:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", instance):
            raise ValueError("Invalid official instance ID")
        # SWE-bench v4.1.0 TestSpec.instance_image_key uses _1776_ for remote images.
        return "swebench/sweb.eval.x86_64." + instance.lower().replace("__", "_1776_") + ":latest"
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


def prepare_images(name, tasks, output, engine, pro_source=None):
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
    mapping = {}
    for number, task in enumerate(tasks, 1):
        image = image_name(name, task, pro_source)
        repository = image.rsplit(":", 1)[0]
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
        if task["sample_id"] in previous:
            available = subprocess.run([engine, "image", "inspect", fixed], capture_output=True, timeout=60)
            if available.returncode:
                pull(engine, fixed)
        runtime = {"image": fixed}
        commit = task["base_commit"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
            raise ValueError("Expected an exact task commit")
        path = "/app" if name == "swe_pro" else "/testbed"
        subprocess.run([
            engine, "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "256m", "--entrypoint", "git",
            runtime["image"], "-c", "safe.directory=" + path, "-C", path,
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


def prepare_raw(raw, name, engine):
    """SWE-only source preparation; public publication remains dataset independent."""
    spec = json.loads((Path(__file__).parent / name / "source.json").read_bytes())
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
    mapping_path = raw / "uenv-images.json"
    prepare_images(name, tasks, mapping_path, engine, raw / "official-image-helper" if name == "swe_pro" else None)
    mapping = json.loads(mapping_path.read_bytes())
    # Stage every split first. A write failure leaves the current declaration and
    # completed files intact; the verified image mapping can be reused on retry.
    with tempfile.TemporaryDirectory(prefix=".uenv-swe-", dir=raw) as temporary:
        staged_root = Path(temporary)
        publications, outputs = [], []
        for partition, info in spec["splits"].items():
            files = []
            for entry in spec["files"]:
                if entry.get("partition") != partition:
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
    parser.add_argument("--engine", choices=["docker", "podman"], default="docker")
    args = parser.parse_args()
    prepare_raw(args.raw, args.name, args.engine)
