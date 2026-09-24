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


def export_results(client, results, output, *, attachments=False):
    """Create a new archive directory. Record partial/failed episodes independently.

    O(events + references) work per episode; digest sets only deduplicate within
    that episode, preserve each episode's file-reference checks.
    """
    root = Path(output).absolute()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = {"episodes": [], "exit_code": 0}

    def write(path, value):
        with path.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")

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
                    stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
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
                        data = client.read_result_file(result, reference)
                        if len(data) != reference["size_bytes"] or "sha256:" + hashlib.sha256(data).hexdigest() != reference["digest"]:
                            raise ValueError("Artifact integrity mismatch")
                        filename = f"file-{len(entry['files']):06d}"
                        with (directory / filename).open("xb") as stream:
                            stream.write(data)
                        item["path"] = filename
                    except Exception as error:
                        item["error"] = type(error).__name__
                        report["exit_code"] = 1
        except Exception as error:
            # Do not persist transport exception text that may contain credentials.
            entry["errors"].append(type(error).__name__)
            report["exit_code"] = 1
        write(directory / "export.json", entry)
        write_path = root / "index.json"
        # Replace only our own index; a partial export retains completed evidence.
        temporary = root / ".index.json.tmp"
        write(temporary, report)
        temporary.replace(write_path)
    if not report["episodes"]:
        write(root / "index.json", report)
    return report
