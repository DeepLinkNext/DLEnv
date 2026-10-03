"""Archive only files authorized by the existing result-reading boundary."""
import hashlib
import json
from pathlib import Path

from uenv.sdk.data_preparation import artifact_references


def iter_run_results(client, run_id):
    """Read saved results through the existing cursor API; never wait or cancel.

    Archive after submissions stop and the run finishes for a complete record.
    A live run can acquire further results after this snapshot.
    """
    client.run_status(run_id)  # Preserve RUN_NOT_FOUND instead of a successful empty archive.
    cursor = 0
    while True:
        page = client.results(run_id, after_sequence=cursor)
        if not page:
            return
        for event in page:
            if event["sequence"] <= cursor or event["result"]["run_id"] != run_id:
                raise ValueError("Result cursor or run identity mismatch")
            cursor = event["sequence"]
            yield event["result"]


def training_run_ids(directory):
    """Read immutable AgentLoop indices, never caller-provided arbitrary file URLs."""
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("INVALID_TRAINING_RUN_DIRECTORY")
    seen = set()
    for path in sorted(directory.glob("run-*.json")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
            raise ValueError("INVALID_TRAINING_RUN_INDEX")
        # The existing CLI also accepts ordinal file names. The stored run_id
        # is the identity; filenames never become result access grants.
        row = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(row, dict) or set(row) != {"run_id"}
                or not isinstance(row["run_id"], str) or not 1 <= len(row["run_id"]) <= 256
                or row["run_id"] in seen):
            raise ValueError("INVALID_TRAINING_RUN_INDEX")
        seen.add(row["run_id"])
        yield row["run_id"]


def associated_run_ids(client, training_id):
    client.management.get("training", training_id)
    offset = 0
    while True:
        page = client.management.catalog(training_id=training_id, offset=offset, limit=100, sort="oldest")
        for item in page["items"]:
            yield item["record"]["target"]["id"]
        if "next_offset" not in page:
            return
        offset = page["next_offset"]


def training_results(client, directory=None, *, training_id=None):
    """Export every indexed training Run through the same authorized result reader."""
    count = 0
    for run_id in (associated_run_ids(client, training_id) if training_id else training_run_ids(directory)):
        count += 1
        yield from iter_run_results(client, run_id)
    if not count:
        raise ValueError("NO_TRAINING_RUN_INDICES")


def export_results(client, results, output, *, attachments=False, max_bytes=None):
    """Create a new archive directory. Record partial/failed episodes independently.

    O(events + references) work per episode; digest sets only deduplicate within
    that episode, preserve each episode's file-reference checks.
    """
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
        raise ValueError("max_bytes must be a positive integer")
    used = 0

    def reserve(size):
        nonlocal used
        if max_bytes is not None and size > max_bytes - used:
            raise OverflowError("EXPORT_SIZE_LIMIT")
        used += size

    root = Path(output).absolute()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = {"episodes": [], "exit_code": 0}

    def write(path, value):
        encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
        with path.open("xb") as stream:
            for text in encoder.iterencode(value):
                chunk = text.encode("utf-8")
                reserve(len(chunk))
                stream.write(chunk)
            reserve(1)
            stream.write(b"\n")

    # Directory names are locally generated; neither remote IDs nor URIs become paths.
    for number, result in enumerate(results):
        client.registry.validate("EpisodeResult", result)
        directory = root / f"episode-{number:06d}"
        directory.mkdir(mode=0o700)
        write(directory / "result.json", result)
        entry = {"directory": directory.name,
                 "identity": {k: result[k] for k in ("run_id", "episode_id", "attempt_id", "dataset", "sample_id")},
                 "files": [], "errors": []}
        report["episodes"].append(entry)
        try:
            manifest, events = client.load_trajectory(result)
            write(directory / "manifest.json", manifest)
            with (directory / "events.jsonl").open("x", encoding="utf-8") as stream:
                for event in events:
                    line = json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
                    reserve(len(line.encode("utf-8")))
                    stream.write(line)
            entry["trajectory_status"] = manifest["trajectory_status"]
            if manifest["trajectory_status"] != "final_complete":
                report["exit_code"] = 1
            if attachments:
                seen = set()
                for reference in artifact_references([result, manifest, events]):
                    # Equal bytes at different URIs still require independent grants.
                    key = json.dumps(reference, sort_keys=True)
                    if key in seen:
                        continue
                    seen.add(key)
                    item = {"reference": reference}
                    entry["files"].append(item)
                    try:
                        # Refuse oversized downloads before allocating their bytes.
                        reserve(reference["size_bytes"])
                        data = client.read_result_file(result, reference)
                        if len(data) != reference["size_bytes"] or "sha256:" + hashlib.sha256(data).hexdigest() != reference["digest"]:
                            raise ValueError("Artifact integrity mismatch")
                        filename = f"file-{len(entry['files']):06d}"
                        with (directory / filename).open("xb") as stream:
                            stream.write(data)
                        item["path"] = filename
                    except OverflowError:
                        raise
                    except Exception as error:
                        item["error"] = type(error).__name__
                        report["exit_code"] = 1
        except OverflowError:
            raise
        except Exception as error:
            # Do not persist transport exception text that may contain credentials.
            entry["errors"].append(type(error).__name__)
            report["exit_code"] = 1
        write(directory / "export.json", entry)
        write_path = root / "index.json"
        # Replace only our own index; a partial export retains completed evidence.
        temporary = root / ".index.json.tmp"
        write(temporary, report)
        previous_size = write_path.stat().st_size if write_path.exists() else 0
        temporary.replace(write_path)
        used -= previous_size
    if not report["episodes"]:
        write(root / "index.json", report)
    return report
