"""Prepare the complete, explicitly source-corrected DSCodeBench publication."""
import argparse
import codecs
import hashlib
import json
from pathlib import Path
import pickle
import shutil
import tarfile
import tempfile

if __package__:
    from .source_repairs import repair_rows
else:
    from source_repairs import repair_rows


SOURCE_SHA = "5cf59cf14161016b2b50701db3ae77a186d597841e1777c47393ea78f3a6dc4c"
VGG_WEIGHT = "vgg16_weights_tf_dim_ordering_tf_kernels.h5"
# Each private scoring file must fit the existing 64 MiB Workspace limit.
ASSET_CHUNK_BYTES = 32 * 1024 * 1024
ASSETS = {
    "20news-bydate.tar.gz": "8f1b2514ca22a5ade8fbb9cfa5727df95fa587f4c87b786e15c759fa66d95610",
    VGG_WEIGHT: "8b81f25be4126c5ec088f19901b2b34e9a40e3d46246c9d208a3d727462b4f5c",
    "imdb.npz": "69664113be75683a8fe16e3ed0ab59fda8886cb3cd7ada244f7d9544e4676b9f",
    "reuters.npz": "d6586e694ee56d7a4e65172e12b3e987c03096cb01eab99753921ef915959916",
}
# A previously verified 1.6.1 cache can be reused without unpickling author input.
CACHE_SHA = "63d1ef3e8d4ed6ff44015b1bf863c0fd05bb2cb679e13b2987ba8ab722c3b30c"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path, expected):
    if digest(path) != expected:
        raise ValueError("DSCODEBENCH_SOURCE_DIGEST_MISMATCH: " + path.name)


def build_news_cache(archive, destination):
    """Use the same sklearn cache format as the pinned scientific runtime."""
    import sklearn
    import numpy as np
    from sklearn.datasets import load_files

    if sklearn.__version__ != "1.6.1":
        raise ValueError("DSCODEBENCH_CACHE_REQUIRES_SCIKIT_LEARN_1_6_1")
    verify(archive, ASSETS[archive.name])
    with tempfile.TemporaryDirectory(prefix="dscodebench-news-") as temporary:
        root = Path(temporary)
        with tarfile.open(archive, "r:gz") as source:
            members = source.getmembers()
            for member in members:
                target = (root / member.name).resolve()
                if not target.is_relative_to(root.resolve()) or not (member.isfile() or member.isdir()):
                    raise ValueError("DSCODEBENCH_UNSAFE_NEWS_ARCHIVE")
            source.extractall(root, members=members, filter="data")
        cache = {
            split: load_files(root / ("20news-bydate-" + split), encoding="latin1")
            for split in ("train", "test")
        }
        if (len(cache["train"].data), len(cache["test"].data)) != (11314, 7532):
            raise ValueError("DSCODEBENCH_NEWS_COUNTS_MISMATCH")
        # Filenames are provenance only; stable relative names avoid encoding an
        # author machine's temporary path into the immutable cache identity.
        for split, data in cache.items():
            data.filenames = np.asarray([Path(name).relative_to(root).as_posix() for name in data.filenames])
        destination.write_bytes(codecs.encode(pickle.dumps(cache), "zlib_codec"))


def attach_assets(rows, assets):
    indexed = {row["problem_id"]: row for row in rows}
    for sample_id, names, cache_dir in (
        ("sklearn_65", ["20news-bydate_py3.pkz"], "/tmp/scikit_learn_data"),
        ("keras_64", ["imdb.npz", "reuters.npz"], "/tmp/.keras/datasets"),
    ):
        row = indexed[sample_id]
        copies = ["shutil.copyfile(" + repr("asset-" + assets[name]["sha256"]) + ",p/" + repr(name) + ")" for name in names]
        row["scoring_assets"] = [assets[name]["path"] for name in names]
        row["evaluation_plan"] = {
            "cwd": "/workspace", "timeout_ms": 1800000, "test_argv": [],
            "setup_argv": [["/usr/bin/python3", "-c", "import pathlib,shutil;p=pathlib.Path(" + repr(cache_dir) + ");p.mkdir(parents=True,exist_ok=True);" + ";".join(copies)]],
        }


    # VGG16's unchanged reference uses the official ImageNet weights. Its
    # 553 MB cache cannot be transported as one Workspace file. Reassemble
    # authenticated bounded attachments privately, before either test process.
    row = indexed["keras_61"]
    names = sorted(name for name in assets if name.startswith(VGG_WEIGHT + ".part"))
    row["scoring_assets"] = [assets[name]["path"] for name in names]
    setup = "\n".join([
        "import pathlib,shutil,hashlib",
        "p=pathlib.Path('/tmp/.keras/models');p.mkdir(parents=True,exist_ok=True)",
        "target=p/" + repr(VGG_WEIGHT),
        "with target.open('wb') as output:",
        " for name in " + repr(["asset-" + assets[name]["sha256"] for name in names]) + ":",
        "  with open(name,'rb') as source: shutil.copyfileobj(source,output,1024*1024)",
        "with target.open('rb') as source:",
        " if hashlib.file_digest(source,'md5').hexdigest()!='64373286793e3c8b2b4e3219cbf3544b': raise ValueError('DSCODEBENCH_WEIGHT_DIGEST_MISMATCH')",
    ])
    row["evaluation_plan"] = {"cwd": "/workspace", "timeout_ms": 1800000,
                              "test_argv": [], "setup_argv": [["/usr/bin/python3", "-c", setup]]}


def prepare(source, output):
    source, output = source.resolve(), output.resolve()
    if output.exists():
        raise ValueError("Choose a new output directory; existing publications are never overwritten")
    raw = source / "DSCodeBench.json"
    verify(raw, SOURCE_SHA)
    original = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(original) != 1000 or len({row["problem_id"] for row in original}) != 1000:
        raise ValueError("DSCODEBENCH_EXPECTED_COMPLETE_1000")
    rows, changes = repair_rows(original)
    for name in ("imdb.npz", "reuters.npz", VGG_WEIGHT):
        verify(source / name, ASSETS[name])
    cached = source / "20news-bydate_py3.pkz"
    if cached.exists():
        verify(cached, CACHE_SHA)
    else:
        verify(source / "20news-bydate.tar.gz", ASSETS["20news-bydate.tar.gz"])
    output.parent.mkdir(parents=True, exist_ok=True)
    # Stage all outputs before making the new publishable directory visible.
    with tempfile.TemporaryDirectory(prefix=".dscodebench-", dir=output.parent) as temporary:
        stage = Path(temporary) / "publication"
        asset_dir = stage / "assets"
        asset_dir.mkdir(parents=True)
        news = asset_dir / "20news-bydate_py3.pkz"
        if cached.exists():
            shutil.copyfile(cached, news)
            verify(news, CACHE_SHA)
        else:
            build_news_cache(source / "20news-bydate.tar.gz", news)
        for name in ("imdb.npz", "reuters.npz"):
            shutil.copyfile(source / name, asset_dir / name)
            verify(asset_dir / name, ASSETS[name])
        with (source / VGG_WEIGHT).open("rb") as weights:
            index = 0
            while chunk := weights.read(ASSET_CHUNK_BYTES):
                (asset_dir / (VGG_WEIGHT + f".part{index:04d}")).write_bytes(chunk)
                index += 1
        assets = {path.name: {"path": str(output / "assets" / path.name), "sha256": digest(path), "size_bytes": path.stat().st_size}
                  for path in asset_dir.iterdir()}
        attach_assets(rows, assets)
        payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        (stage / "DSCodeBench.json").write_text(payload, encoding="utf-8", newline="\n")
        (stage / "dataset.yaml").write_text("id: full-dscodebench-repaired\nsplits:\n- split: test\n  subset: ''\n  files: [DSCodeBench.json]\n  count: 1000\n", encoding="utf-8")
        provenance = {
            "original_sha256": SOURCE_SHA, "source_corrected": True,
            "not_unmodified_official_benchmark": True, "records": 1000,
            "source_changes": changes, "scoring_assets": assets,
            "num_tests": 200, "test_seed": 42,
            "runtime_requirement": "CPU TensorFlow with oneDNN enabled (TF_ENABLE_ONEDNN_OPTS=1)",
            "output_sha256": digest(stage / "DSCodeBench.json"),
        }
        (stage / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        stage.rename(output)
    return provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = prepare(args.source, args.output)
    print(json.dumps({"output": str(args.output), "records": result["records"], "source_corrected": True}))


if __name__ == "__main__":
    main()
