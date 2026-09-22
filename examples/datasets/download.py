"""Download fixed dataset sources, preserving originals and verifying every saved file."""
import argparse
import hashlib
import json
from pathlib import Path
import urllib.request


def verify(data, entry):
    if len(data) != entry["size_bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("Size or SHA-256 mismatch: " + entry["path"])


def normalize(data, count):
    rows = []
    for number, line in enumerate(data.splitlines()):
        row = json.loads(line)
        if set(row) != {"question", "answer"} or not all(isinstance(v, str) and v for v in row.values()):
            raise ValueError("Expected official GSM8K question/answer rows")
        rows.append({"id": str(number), **row})
    if len(rows) != count:
        raise ValueError("Incomplete official split")
    return "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows).encode("utf-8")


def save(path, data, entry):
    verify(data, entry)
    if path.exists():
        verify(path.read_bytes(), entry)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)


def download(output, name):
    spec = json.loads((Path(__file__).parent / name / "source.json").read_text(encoding="utf-8"))
    entries = spec["files"] + spec.get("companions", [])
    def acquire(entry):
        source = entry.get("source", entry)
        original = output / source["path"]
        url = source.get("url", source.get("source_url"))
        if not url:
            if original.exists():
                verify(original.read_bytes(), source)
            else:
                print(f"Prepare separately before publication: {original}", flush=True)
            return
        if original.exists():
            data = original.read_bytes()
        else:
            with urllib.request.urlopen(url, timeout=120) as response:
                data = response.read(source["size_bytes"] + 1)
        save(original, data, source)
        if "source" in entry:
            if name != "gsm8k":
                raise ValueError("No normalization defined for this dataset")
            save(output / entry["path"], normalize(data, entry["records"]), entry)
    # SWE-Pro contains 1,462 small companion files; bound simultaneous requests.
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        for _ in pool.map(acquire, entries):
            pass
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    print(f"{name}: downloaded/verified {sum(bool(e.get('source') or e.get('source_url')) for e in entries)} source files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, choices=sorted(p.parent.name for p in Path(__file__).parent.glob("*/source.json")))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    download(args.output, args.name)
