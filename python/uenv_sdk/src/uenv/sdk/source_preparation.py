"""Author-side preparation mechanics; callers own source rows and repository rules."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from uenv.sdk.source_files import check_sources

def pull(engine, image):
    subprocess.run([engine, "pull", "--platform", "linux/amd64", image], check=True, timeout=1800)

def save_mapping(path, value):
    """Keep the previous verified record intact if writing the next one fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".uenv-images-", dir=path.parent) as temporary:
        staged = Path(temporary) / "mapping.json"
        staged.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)

def prepare_images(source_identity, tasks, output, engine, *, image_for_task, repository_path, image_mappings=None):
    if not tasks:
        raise ValueError("Expected a nonempty complete repository source")
    sample_ids = [task["sample_id"] for task in tasks]
    if len(set(sample_ids)) != len(sample_ids):
        raise ValueError("Duplicate sample ID")
    complete = output.exists()
    previous = json.loads(output.read_bytes()) if complete else {}
    if complete and (not isinstance(previous, dict) or set(previous) != set(sample_ids)):
        raise ValueError("Existing image mapping does not match the complete repository source")
    progress = output.with_name(output.name + ".partial")
    source = hashlib.sha256(json.dumps([source_identity, tasks], sort_keys=True).encode()).hexdigest()
    if not complete and progress.exists():
        record = json.loads(progress.read_bytes())
        if (not isinstance(record, dict) or set(record) != {"source", "images"}
                or record["source"] != source or not isinstance(record["images"], dict)
                or not set(record["images"]) <= set(sample_ids)):
            raise ValueError("Partial image mapping does not match the complete repository source")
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
        image = image_for_task(task)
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
        path = repository_path(task)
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

def prepare_source_directory(raw, spec, *, dataset_id, task_from_row, prepare_mapping,
                             render_row=None, preserve_sources=False,
                             validate_tasks=None, extra_outputs=None):
    """Stage all declared partitions before committing author-prepared source files."""
    records, tasks = {}, []
    check_sources(spec, raw)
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
        tasks.extend(task_from_row(row) for row in rows)
    if validate_tasks is not None:
        validate_tasks(tasks)
    mapping_path = raw / "uenv-images.json"
    prepare_mapping(tasks, mapping_path)
    mapping = json.loads(mapping_path.read_bytes())
    # Stage every split first. A write failure leaves the current declaration and
    # completed files intact; the verified image mapping can be reused on retry.
    with tempfile.TemporaryDirectory(prefix=".uenv-source-", dir=raw) as temporary:
        staged_root = Path(temporary)
        publications, outputs = [], []
        for filename, content in (extra_outputs(tasks, mapping) if extra_outputs else {}).items():
            bound = staged_root / filename
            bound.write_bytes(content)
            target = raw / filename
            if target.exists() and target.read_bytes() != content:
                raise ValueError("Existing source bindings differ; choose a new directory")
            outputs.append((bound, target))
        for partition, info in spec["splits"].items():
            files = []
            for entry in spec["files"]:
                if entry.get("partition") != partition:
                    continue
                if preserve_sources:
                    files.append(entry["path"])
                    continue
                relative = Path(entry["path"]).with_suffix(".prepared.jsonl")
                destination = staged_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("x", encoding="utf-8") as stream:
                    for original in records[entry["path"]]:
                        row = render_row(original, mapping)
                        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                target = raw / relative
                if target.exists() and target.read_bytes() != destination.read_bytes():
                    raise ValueError("Existing prepared source differs: " + str(target))
                outputs.append((destination, target))
                files.append(relative.as_posix())
            publications.append({"split": info["split"], "subset": info["subset"], "files": files, "count": info["count"]})
        # JSON is valid YAML; no YAML dependency is required by this source script.
        declaration = staged_root / "dataset.yaml"
        declaration.write_text(json.dumps({"id": dataset_id, "splits": publications}, indent=2) + "\n", encoding="utf-8")
        for staged, target in outputs:
            if not target.exists():
                staged.replace(target)
        declaration.replace(raw / "dataset.yaml")
