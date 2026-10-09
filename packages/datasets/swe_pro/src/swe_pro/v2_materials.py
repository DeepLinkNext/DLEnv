"""Read pinned official V2 bytes; this module never downloads or publishes."""
import hashlib
import json
from pathlib import Path

SOURCE_COMMIT = "66f92766bba642462d4bbe5479e83f91f9211862"
DATASET_REVISION = "2d52cb3df914a3fcf80c7f66738b3a88ae37fc50"
MANIFEST_SHA256 = "9d84f8507c89241d42d8b3ef911600a1ec75dbbb32687ce9b45b93318502c0bd"
PARQUET_SHA256 = "1067f72c1f43bbc578276888625db3b836cebb535546c9eaf824c5d5dd104a7f"
HF_TEST_PATCH_EXCEPTION = {"instance_ansible__ansible-b748edea457a4576847a10275678127895d2f02f-v1055803c3a812189a1133297f7f5468579283f86": "de75a60721e458b5491a322f01989dfbdbd730ce6b2bfe8b8ecdf5f411b61a3d"}
FILES = {"verifier_script": "test.sh", "test_script": "run_script.sh", "test_parser": "parser.py", "verifier_config": "config.json", "test_patch": "test_patch.patch"}

def official_rows(path, rows):
    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != PARQUET_SHA256:
        raise ValueError("SWE_PRO_V2_PARQUET_HASH_MISMATCH")
    root = Path(path).parent / "official" / "v2"
    manifest = (root / "SHA256SUMS").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != MANIFEST_SHA256:
        raise ValueError("SWE_PRO_V2_MANIFEST_HASH_MISMATCH")
    hashes = {name.strip().removeprefix("./"): sha for sha, name in (line.split(maxsplit=1) for line in manifest.decode().splitlines())}
    binding = json.loads((Path(path).parent / "image-bindings.json").read_bytes())
    if binding.get("source_commit") != SOURCE_COMMIT or binding.get("dataset_revision") != DATASET_REVISION:
        raise ValueError("SWE_PRO_V2_IMAGE_BINDING_PROVENANCE_MISMATCH")
    expected_ids = {name.split("/")[1] for name in hashes if name.startswith("tasks/")}
    if len(expected_ids) != 642 or set(binding["tasks"]) != expected_ids:
        raise ValueError("SWE_PRO_V2_COMPLETE_IMAGE_BINDINGS_REQUIRED")
    seen = set()
    for source in rows:
        row = dict(source)
        instance = row["instance_id"]
        if Path(instance).name != instance or instance in (".", "..") or instance in seen:
            raise ValueError("SWE_PRO_INVALID_INSTANCE_ID")
        seen.add(instance)
        task = root / "tasks" / instance
        def read(relative):
            name = "tasks/" + instance + "/" + relative
            content = (root / name).read_bytes()
            if hashlib.sha256(content).hexdigest() != hashes.get(name):
                raise ValueError("SWE_PRO_V2_ORIGINAL_FILE_HASH_MISMATCH:" + relative)
            return content.decode("utf-8"), hashes[name]
        row["problem_statement"], _ = read("instruction.md")
        hf_test_patch = row.get("test_patch")
        row["verifier_hashes"] = {}
        for key, name in FILES.items():
            row[key], row["verifier_hashes"][name] = read("tests/" + name)
        row["reference_patch"], _ = read("solution/gold_patch.diff")
        if hf_test_patch != row["test_patch"] and hashlib.sha256(hf_test_patch.encode()).hexdigest() != HF_TEST_PATCH_EXCEPTION.get(instance):
            raise ValueError("SWE_PRO_V2_HF_TEST_PATCH_MISMATCH")
        if row.get("patch") != row["reference_patch"]:
            raise ValueError("SWE_PRO_V2_HF_GOLD_PATCH_MISMATCH")
        config = json.loads(row["verifier_config"])
        from .dataset_adapter import normalize_test_ids
        for canonical, field in (("FAIL_TO_PASS", "fail_to_pass"), ("PASS_TO_PASS", "pass_to_pass")):
            expected = normalize_test_ids(config[field])
            source_values = row.get(canonical, row.get(field))
            if source_values is not None and normalize_test_ids(source_values) != expected:
                raise ValueError("SWE_PRO_V2_HF_CONFIG_MISMATCH:" + field)
            row[canonical] = expected
        b = binding["tasks"][instance]
        if b.get("base_commit") != row["base_commit"] or b.get("repo") != row["repo"]:
            raise ValueError("SWE_PRO_V2_IMAGE_REPOSITORY_MISMATCH")
        row["runtime"] = {"image": b["image"]}
        row.pop("image_name", None); row.pop("image_cache_key", None)
        row["repo_source_path"] = b["repo_source_path"]
        row["source_commit"] = SOURCE_COMMIT; row["dataset_revision"] = DATASET_REVISION
        row["dataset_format"] = "swe-pro-v2"
        yield row
    if seen != expected_ids:
        raise ValueError("SWE_PRO_V2_COMPLETE_SPLIT_REQUIRED")
