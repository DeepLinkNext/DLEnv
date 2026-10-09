"""Download fixed dataset sources, preserving originals and verifying every saved file."""
import argparse
import re
from importlib.resources import files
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


def download(output, resources, version="v1"):
    if not re.fullmatch(r"v[1-9][0-9]*", version):
        raise ValueError("Invalid source version")
    filename = "source.json" if version == "v1" else f"source-{version}.json"
    manifest = resources.joinpath(filename)
    if not manifest.is_file():
        raise ValueError("Source version is not declared by this package")
    spec = json.loads(manifest.read_text(encoding="utf-8"))
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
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
    declaration = resources.joinpath("dataset.yaml")
    target = output / "dataset.yaml"
    if version == "v1" and declaration.is_file():
        content = declaration.read_bytes()
        if target.exists() and target.read_bytes() != content:
            raise ValueError("Existing dataset.yaml differs; preserve it and choose a new directory")
        if not target.exists():
            target.write_bytes(content)
    print(f"downloaded/verified {sum(bool(e.get('url') or e.get('source_url')) for e in entries)} source files")


def check_sources(spec, raw):
    """Verify package-declared original files before normalization."""
    for entry in spec["files"] + spec.get("companions", []):
        path = Path(raw) / entry["path"]
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if path.stat().st_size != entry["size_bytes"] or digest != entry["sha256"]:
            raise ValueError("Missing or changed full-source file: " + str(path))

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, help="Installed dataset Python package owning sources/")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", default="v1")
    args = parser.parse_args()
    download(args.output, files(args.package).joinpath("sources"), args.version)

if __name__ == "__main__":
    main()
