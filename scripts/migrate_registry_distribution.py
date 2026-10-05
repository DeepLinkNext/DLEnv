"""One-time offline conversion to Registry image publications.

Always writes a new candidate directory; never edits a live DB, input JSON, blob
or container engine. Source database snapshots use SQLite backup. Cutover is a
separate operation after all admitted work is terminal and cleaned.
"""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

from uenv.sdk.schema_registry import SchemaRegistry, canonical_bytes

def digest(value):
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()

def connect_readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)

def inventory(database, artifacts):
    """Include archived versions: history is a resource reference, not garbage."""
    images = {}
    with connect_readonly(database) as db:
        for body, in db.execute("SELECT body FROM unified_releases WHERE kind='data'"):
            manifest = json.loads(body)
            entries = {item["image"]: item for item in manifest.get("images", [])}
            ref = manifest["execution_index"]
            path = Path(artifacts) / ref["digest"].removeprefix("sha256:")
            data = path.read_bytes()
            if len(data) != ref["size_bytes"] or "sha256:"+hashlib.sha256(data).hexdigest() != ref["digest"]:
                raise ValueError("MIGRATION_INDEX_INTEGRITY_MISMATCH")
            for sample in json.loads(data)["samples"]:
                image = sample.get("runtime", {}).get("image")
                if not image:
                    continue
                previous = entries.get(image, {})
                identity = previous.get("image_id")
                if image in images and identity and images[image] and images[image] != identity:
                    raise ValueError("MIGRATION_IMAGE_IDENTITY_CONFLICT")
                images[image] = identity or images.get(image)
    return [{"image": key, "legacy_config_digest": value} for key, value in sorted(images.items())]

def synchronize(required, hub, destination):
    """Use the real Hub synchronization/validation use case; checkpoint every image."""
    destination = Path(destination)
    mappings = json.loads(destination.read_text()) if destination.exists() else []
    by_image = {item["image"]:item for item in mappings}
    for item in required:
        # Recheck Registry availability even on a resumed migration.
        result = hub.import_image(item["image"])
        if item["image"] in by_image and by_image[item["image"]] != result:
            raise ValueError("MIGRATION_MAPPING_CHANGED")
        by_image[item["image"]] = result
        staged = destination.with_suffix(".tmp")
        staged.write_bytes(canonical_bytes(list(by_image.values())))
        staged.replace(destination)
    return list(by_image.values())

def convert_manifest(manifest, mappings, required=None):
    result = deepcopy(manifest)
    previous = result.get("images", [])
    names = required if required is not None else [item["image"] for item in previous]
    archives = {canonical_bytes(item["archive"]) for item in previous if "archive" in item}
    # Only image archive references disappear; test/model/data attachments survive.
    result["artifacts"] = [ref for ref in result.get("artifacts", []) if canonical_bytes(ref) not in archives]
    if names:
        result["images"] = [deepcopy(mappings[name]) for name in sorted(set(names))]
    else:
        result.pop("images", None)
    SchemaRegistry.bundled().validate("HubDataManifest", result)
    return result

def rewrite(value, manifests, hashes):
    if isinstance(value, list):
        return [rewrite(v, manifests, hashes) for v in value]
    if not isinstance(value, dict):
        return value
    if value.get("release_format") == "dataset.v1" and "dataset" in value:
        key = digest(value)
        if key in manifests:
            return deepcopy(manifests[key])
        if any("archive" in item for item in value.get("images", [])):
            raise ValueError("MIGRATION_UNINVENTORIED_MANIFEST")
    if set(value) == {"dataset", "manifest_digest"}:
        SchemaRegistry.bundled().validate("ResolvedDataset", value)
        return {**value, "manifest_digest": hashes.get(value["manifest_digest"], value["manifest_digest"])}
    result = {}
    for key, child in value.items():
        # Only typed publication digest fields change; model output strings and
        # unrelated artifact digests must never be globally substituted.
        result[key] = rewrite(child, manifests, hashes)
    return result

def quote_identifier(value):
    return '"' + value.replace('"','""') + '"'

def rewrite_database(db, manifests, hashes, *, publication=False):
    # Historical task plans, results, batch hashes and audit evidence describe
    # the original execution and MUST NOT be rewritten. Only current catalog
    # metadata changes, together with explicitly supplied installed JSON.
    allowed = {"unified_releases": {"body"}} if publication else {"workers": {"registration", "heartbeat"}}
    changes = 0
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    for table, in tables:
        # Preserve original audit evidence and schema history, not runtime state.
        if table not in allowed:
            continue
        columns = db.execute("PRAGMA table_info("+quote_identifier(table)+")").fetchall()
        for column in columns:
            name, kind = column[1], column[2].upper()
            if name not in allowed[table] or "TEXT" not in kind:
                continue
            query = "SELECT rowid,"+quote_identifier(name)+" FROM "+quote_identifier(table)
            for rowid, text in db.execute(query).fetchall():
                if not isinstance(text, str) or not text.lstrip().startswith(("{","[")):
                    continue
                try: old = json.loads(text)
                except ValueError: continue
                new = rewrite(old, manifests, hashes)
                if old != new:
                    db.execute("UPDATE "+quote_identifier(table)+" SET "+quote_identifier(name)+"=? WHERE rowid=?",
                               (canonical_bytes(new).decode(),rowid))
                    changes += 1
    return changes

def prepare(hub_database, artifacts, mappings, output, state_databases=(), state_json=()):
    output = Path(output)
    if output.exists():
        raise ValueError("MIGRATION_OUTPUT_MUST_BE_NEW")
    required = inventory(hub_database, artifacts)
    by_image = {}
    for item in mappings:
        SchemaRegistry.bundled().validate("DatasetImage", item)
        if item["image"].rsplit("@",1)[1] != item["registry_image"].rsplit("@",1)[1]:
            raise ValueError("MIGRATION_CONTENT_CHANGED")
        if item["image"] in by_image:
            raise ValueError("MIGRATION_DUPLICATE_MAPPING")
        by_image[item["image"]] = item
    if not {item["image"] for item in required} <= set(by_image):
        raise ValueError("MIGRATION_INCOMPLETE_IMAGES")
    output.mkdir(parents=True)
    manifests, hashes = {}, {}
    with connect_readonly(hub_database) as source, sqlite3.connect(output/"hub.db") as db:
        source.backup(db)
        for body, in db.execute("SELECT body FROM unified_releases WHERE kind='data'"):
            old = json.loads(body)
            ref = old["execution_index"]
            index = json.loads((Path(artifacts)/ref["digest"].removeprefix("sha256:")).read_bytes())
            names = [entry["runtime"]["image"] for entry in index["samples"] if entry.get("runtime", {}).get("image")]
            new = convert_manifest(old, by_image, names)
            if old != new:
                manifests[digest(old)] = new; hashes[digest(old)] = digest(new)
        changed = rewrite_database(db, manifests, hashes, publication=True)
        # SQLx migration 0013 creates the new table during the upgraded Hub's first
        # start. Mirrors are re-registered via its ordinary import endpoint.
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    files = [{"source":str(Path(hub_database).resolve()),"candidate":"hub.db","changed_json_cells":changed}]
    for number, source_path in enumerate(state_databases):
        target = output/f"state-{number}.db"
        with connect_readonly(source_path) as source, sqlite3.connect(target) as db:
            source.backup(db);changed=rewrite_database(db,manifests,hashes);db.commit()
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        files.append({"source":str(Path(source_path).resolve()),"candidate":target.name,"changed_json_cells":changed})
    for number, source_path in enumerate(state_json):
        raw = Path(source_path).read_bytes()
        value = json.loads(raw)
        target = output/f"state-{number}.json"
        target.write_bytes(canonical_bytes(rewrite(value,manifests,hashes)))
        files.append({"source":str(Path(source_path).resolve()),"candidate":target.name,"source_sha256":hashlib.sha256(raw).hexdigest()})
    report = {"phase":"candidate-only-not-applied","images":len(required),"manifest_digest_map":hashes,"files":files,
              "cutover_requirements":["all admitted tasks terminal and cleanup completed","all publishers stopped",
              "repeat final snapshots after quiescence","upgrade Hub Server Worker SDK together",
              "re-register mirrored images via Hub import","reload transformed installed dataset manifests",
              "preserve closed execution evidence and idempotency hashes; use new run IDs for new submissions",
              "validate exact historical result reads and new execution before reclaiming TAR"]}
    (output/"plan.json").write_bytes(canonical_bytes(report))
    (output/"registry-images.json").write_bytes(canonical_bytes(mappings))
    return report

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub-db",type=Path,required=True)
    parser.add_argument("--artifacts",type=Path,required=True,help="Hub unified blob directory")
    parser.add_argument("--inventory",type=Path)
    parser.add_argument("--sync-hub",help="candidate upgraded Hub endpoint, not a legacy live Hub")
    parser.add_argument("--mappings",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--state-db",type=Path,action="append",default=[])
    parser.add_argument("--state-json",type=Path,action="append",default=[])
    args=parser.parse_args()
    required=inventory(args.hub_db,args.artifacts)
    if args.inventory:args.inventory.write_bytes(canonical_bytes(required))
    if args.sync_hub:
        if not args.mappings:parser.error("--sync-hub requires --mappings")
        from uenv.sdk.hub import HubClient
        synchronize(required,HubClient(args.sync_hub),args.mappings)
    if args.output:
        if not args.mappings:parser.error("--output requires --mappings")
        report=prepare(args.hub_db,args.artifacts,json.loads(args.mappings.read_text()),args.output,args.state_db,args.state_json)
        print(json.dumps({"phase":report["phase"],"images":report["images"],"files":len(report["files"])}))
if __name__=="__main__":main()
