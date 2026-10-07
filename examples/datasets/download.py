"""Download fixed dataset sources, preserving originals and verifying every saved file."""
import argparse
import hashlib
import json
from pathlib import Path
import urllib.request


def verify(data, entry):
    if len(data) != entry["size_bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("Size or SHA-256 mismatch: " + entry["path"])


def save(path, data, entry):
    verify(data, entry)
    if path.exists():
        verify(path.read_bytes(), entry)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)


def download(output, name, version="v1"):
    if version not in {"v1", "v2"} or (version == "v2" and name != "swe_pro"):
        raise ValueError("V2 is supported only for SWE-Pro")
    filename = "source-v2.json" if version == "v2" else "source.json"
    spec = json.loads((Path(__file__).parent / name / filename).read_text(encoding="utf-8"))
    entries = spec["files"] + spec.get("companions", [])
    def acquire(entry):
        source = entry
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
    # Bound requests for both original and V2 official companion files.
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
    declaration = Path(__file__).parent / name / "dataset.yaml"
    target = output / "dataset.yaml"
    if version == "v1" and declaration.is_file():
        content = declaration.read_bytes()
        if target.exists() and target.read_bytes() != content:
            raise ValueError("Existing dataset.yaml differs; preserve it and choose a new directory")
        if not target.exists():
            target.write_bytes(content)
    print(f"{name}: downloaded/verified {sum(bool(e.get('source') or e.get('source_url')) for e in entries)} source files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, choices=sorted(p.parent.name for p in Path(__file__).parent.glob("*/source.json")))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", choices=["v1", "v2"], default="v1", help="SWE-Pro source version; other datasets retain v1")
    args = parser.parse_args()
    download(args.output, args.name, args.version)
