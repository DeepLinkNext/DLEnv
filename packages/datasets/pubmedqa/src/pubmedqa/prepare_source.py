"""Partition the official PubMedQA JSON without changing its records or labels."""
import argparse
from importlib.resources import files
import hashlib
import json
from pathlib import Path


def prepare(directory):
    directory = Path(directory)
    here = files(__package__).joinpath("sources")
    spec = json.loads(here.joinpath("source.json").read_bytes())
    for entry in spec["files"]:
        source = directory / entry["path"]
        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != entry["sha256"] or source.stat().st_size != entry["size_bytes"]:
            raise ValueError("Changed official PubMedQA source: " + entry["path"])
    rows = json.loads((directory / "ori_pqal.json").read_bytes())
    official = json.loads(here.joinpath("official-splits.json").read_bytes())
    groups = {"test": official["test"]}
    for fold, splits in official["folds"].items():
        groups.update({f"fold{fold}-{name}": ids for name, ids in splits.items()})
    memberships = {}
    for name, ids in groups.items():
        for sample_id in ids:
            memberships.setdefault("labeled/" + sample_id, []).append(name)
    outputs = {directory / "official-memberships.json": json.dumps(memberships, sort_keys=True).encode()}
    for name, ids in groups.items():
        if len(ids) != spec["splits"][name]["count"] or len(set(ids)) != len(ids):
            raise ValueError("Invalid official partition " + name)
        outputs[directory / (name + ".json")] = json.dumps({i: rows[i] for i in ids}, ensure_ascii=False).encode()
    if set(rows) != set().union(*(set(ids) for ids in groups.values())):
        raise ValueError("Official sample IDs differ from the source")
    for path, content in outputs.items():
        if path.exists() and path.read_bytes() != content:
            raise ValueError("Refusing to replace a changed partition: " + str(path))
    for path, content in outputs.items():
        if not path.exists():
            path.write_bytes(content)
    print("PubMedQA: prepared test and all 10 official train/dev folds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    prepare(parser.parse_args().directory)
