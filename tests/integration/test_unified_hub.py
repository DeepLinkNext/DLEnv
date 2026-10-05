"""Real unified Hub process, shared access, actual wheels and JSONL data."""

from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from uenv.sdk import SchemaRegistry
from uenv.sdk.data_preparation import normalize_rows
from uenv.sdk.hub import HubClient
from uenv.sdk.package_release import package_catalog
from uenv.sdk.package_loader import load_package
from uenv.sdk.package_release import build_release
from uenv.sdk.schema_registry import canonical_bytes

ROOT = Path(__file__).resolve().parents[2]
HUB_BINARY = (
    Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
)


@unittest.skipUnless(
    os.environ.get("UENV_HUB_TEST"), "Requires built isolated Hub binary"
)
class HubIntegrationTests(unittest.TestCase):
    def test_archived_publication_leaves_exact_history_and_shared_files_readable(self):
        dataset = {**self.dataset, "id":"archive-history"}
        rows = deepcopy(self.rows)
        for row in rows: row["task"]["dataset"] = dataset
        file = self.directory / "archive-history.jsonl"
        file.write_bytes(b"".join(canonical_bytes(row)+b"\n" for row in rows))
        manifest = self.publish_rows(dataset, [file])
        before = self.hub.samples(dataset, limit=20)
        request = self.hub.archive_data_publication(dataset["id"], dataset["revision"], reason="superseded fixture")
        self.assertEqual(self.hub.archive_data_publication(dataset["id"], dataset["revision"], reason="superseded fixture"), request)
        self.assertEqual(self.hub.list_datasets(id=dataset["id"])["datasets"], [])
        self.assertEqual(self.hub.dataset_directory(id=dataset["id"])["versions"], [])
        self.assertNotIn(dataset["id"], [x["id"] for x in self.hub.dataset_directory()["datasets"]])
        self.assertEqual(self.hub.list_releases("data", dataset["id"])["releases"], [])
        self.assertEqual(self.hub.data(dataset), manifest)
        self.assertEqual(self.hub.samples(dataset, limit=20), before)
        self.assertEqual(self.hub.publish_data_manifest(manifest), manifest)
        self.assertEqual(self.hub.list_datasets(id=dataset["id"])["datasets"], [])
        with self.hub.cached_data_file(manifest, manifest["files"][0]) as path:
            self.assertTrue(path.read_bytes())
        with self.assertRaises(ValueError):
            self.hub.archive_data_publication(dataset["id"], "missing", reason="not found")
        with self.assertRaises(ValueError):
            self.hub.archive_data_publication(dataset["id"], dataset["revision"], reason="changed reason")
        with self.assertRaises(Exception):
            self.hub.archive_data_publication(dataset["id"], dataset["revision"], reason="")

    def test_declared_directory_completes_without_rewriting_legacy_or_merging_data_ids(self):
        from uenv.sdk.data_preparation import sample_entry
        identity = {**self.dataset, "id":"publication-directory", "revision":"same-revision"}
        refs = [{**identity,"split":split} for split in ("train","test")]
        self.hub.declare_data_publication(self.component,refs)
        page=self.hub.dataset_directory(id=identity["id"])
        self.assertEqual(page["versions"][0]["publication_status"],"publishing")
        self.assertEqual(page["versions"][0]["partitions"],[])
        for i,ref in enumerate(refs):
            rows=list(normalize_rows(self.package,ref,[{"id":"a","question":"2 + 3?","answer":"#### 5"}]))
            source=self.directory/f"directory-{i}.jsonl"
            source.write_bytes(b"".join(canonical_bytes(row)+b"\n" for row in rows))
            index=self.directory/f"directory-index-{i}.json"
            index.write_bytes(canonical_bytes({"samples":[sample_entry(row) for row in rows]}))
            self.hub.publish_data(ref,[source],schemas=self.schemas,dataset_package=self.component,execution_index=index)
            if i==0:
                self.assertEqual(self.hub.list_datasets(id=identity["id"])["datasets"],[])
                with self.assertRaises(ValueError):self.hub.data(ref)
                # Lost reply/retry retains the original immutable declaration.
                self.hub.declare_data_publication(self.component,refs)
        page=self.hub.dataset_directory(id=identity["id"])
        self.assertEqual(page["versions"][0]["publication_status"],"complete")
        self.assertEqual(page["versions"][0]["expected_partitions"],2)
        self.assertEqual(len(self.hub.list_datasets(id=identity["id"])["datasets"]),2)
        for ref in refs:self.assertEqual(len(self.hub.samples(ref,limit=20)),1)
        self.assertEqual(self.hub.dataset_directory(id=self.dataset["id"])["versions"][0]["publication_status"],"legacy_unknown")
        ids=[row["id"] for row in self.hub.dataset_directory()["datasets"]]
        self.assertIn(identity["id"],ids);self.assertIn(self.dataset["id"],ids)
        with self.assertRaises(ValueError):self.hub.declare_data_publication(self.component,[refs[0]])
        with self.assertRaises(ValueError):self.hub.declare_data_publication({**self.component,"digest":"sha256:"+"f"*64},refs)

    def test_large_resource_streams_and_reuses_the_shared_file_cache(self):
        from uenv.sdk.package_release import _file_digest
        large = self.directory / "large-resource.bin"
        size = 512 * 1024 * 1024 + 1
        with large.open("wb") as stream:
            stream.truncate(size)
        ref = self.hub.upload(large)
        self.assertEqual(ref["size_bytes"], size)
        self.assertEqual(self.hub.upload(large), ref)
        dataset = {**self.dataset, "revision": "large-resource"}
        # Use a fixture-owned author package for this publication.
        author = self.author_source(ROOT / "packages/datasets/gsm8k", dataset)
        from uenv.sdk.data_publication import build_dataset_release, publish_dataset_release
        source = self.directory / "resource-rows.jsonl"
        source.write_text(json.dumps({"id":"a", "question":"2+3?", "answer":"#### 5"}) + "\n")
        bundle = self.directory / "resource-bundle"
        script = "from uenv.sdk.data_publication import build_dataset_release; import json,sys; build_dataset_release(sys.argv[1],json.loads(sys.argv[2]),sys.argv[3],sys.argv[4])"
        subprocess.run([sys.executable, "-c", script, str(author), json.dumps(dataset), str(source), str(bundle)], check=True, timeout=120)
        snapshot = json.loads((bundle / "dataset-release.json").read_text())
        self.hub.publish_package(bundle / "release", snapshot["manifest"]["dataset_package"])
        for reference in snapshot["manifest"]["files"] + snapshot["manifest"]["schemas"] + [snapshot["manifest"]["execution_index"]]:
            self.hub.upload(bundle / "blobs" / reference["digest"].removeprefix("sha256:"), media_type=reference["media_type"])
        snapshot["manifest"]["artifacts"] = [ref]
        manifest = self.hub.publish_data_manifest(snapshot["manifest"])
        client = HubClient(self.hub.origin.geturl(), cache=self.directory / "resource-cache")
        with client.cached_data_file(manifest, ref) as path:
            self.assertEqual(_file_digest(path), (ref["digest"], size))
        from unittest.mock import patch
        with patch.object(client, "_open", side_effect=AssertionError("cached resource downloaded twice")):
            with client.cached_data_file(manifest, ref) as cached:
                self.assertEqual(cached, path)
        with path.open("r+b") as stream: stream.write(b"corrupt")
        with client.cached_data_file(manifest, ref) as repaired:
            self.assertEqual(_file_digest(repaired), (ref["digest"], size))
        self.assertFalse(list((self.directory / "files").glob(".upload-*")))

    def test_sdk_sharded_publication_and_adaptive_sample_reads(self):
        dataset = {**self.dataset, "revision": "large-sharded"}
        author = self.author_source(ROOT / "packages/datasets/gsm8k", dataset)
        source = self.directory / "large-rows.jsonl"
        with source.open("w") as stream:
            for i in range(7):
                stream.write(json.dumps({"id": str(i), "question": "x" * (5 * 1024 * 1024), "answer": "#### 5"}) + "\n")
        bundle = self.directory / "large-bundle"
        script = """import json,os,sys
from uenv.sdk import data_publication as publication
from uenv.sdk.hub import HubClient
publication.SHARD_BYTES = 12 * 1024 * 1024
snapshot = publication.build_dataset_release(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], sys.argv[4])
publication.publish_dataset_release(HubClient(sys.argv[5]), sys.argv[4])
print(json.dumps(snapshot))
"""
        result = subprocess.run([sys.executable, "-c", script, str(author), json.dumps(dataset), str(source), str(bundle), self.hub.origin.geturl()],
            env={**os.environ}, check=True, capture_output=True, text=True, timeout=180)
        snapshot = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(len(snapshot["manifest"]["files"]), 4)
        self.assertEqual(self.hub.dataset_release(dataset), snapshot)
        ids = ["6", "4", "2", "0", "1", "3", "5"]
        with self.assertRaisesRegex(ValueError, "SAMPLE_RESPONSE_TOO_LARGE"):
            self.hub._json("/data/samples", {"dataset": dataset, "sample_ids": ids, "limit": 7})
        selected = self.hub.samples(dataset, sample_ids=ids, limit=7)
        self.assertEqual([row["task"]["sample_id"] for row in selected], ids)
        self.assertTrue(all(len(row["task"]["input"]["data"]["instruction"]) == 5 * 1024 * 1024 for row in selected))
        ordered = self.hub.samples(dataset, limit=9)
        self.assertEqual([row["task"]["sample_id"] for row in ordered], [str(i) for i in range(7)])
        self.assertEqual(self.hub.samples(dataset, offset=3, limit=9), ordered[3:])



    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="uenv-hub-test-")
        cls.directory = Path(cls.temp.name)
        cls.process = None
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                cls.port = sock.getsockname()[1]
            cfg = cls.directory / "hub.yaml"
            cls.config_path = cfg
            cfg.write_text(f'''# Isolated Hub integration configuration
server:
  host: 127.0.0.1
  port: {cls.port}
database:
  url: sqlite://{cls.directory}/hub.db
packages:
  artifact_dir: {cls.directory}/files
rate_limit:
  enabled: false
''')
            cls.log = (cls.directory / "hub.log").open("w+")
            cls.process = subprocess.Popen(
                [
                    str(HUB_BINARY),
                    "--config",
                    str(cfg),
                ],
                stdout=cls.log,
                stderr=cls.log,
                cwd=cls.directory,
                env={
                    k: v for k, v in os.environ.items() if not k.startswith("UENV_HUB_")
                },
            )
            cls.hub = HubClient(
                f"http://127.0.0.1:{cls.port}",  timeout=30
            )
            deadline = time.monotonic() + 20
            while True:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=1)
                    conn.request("GET", "/healthz")
                    status = conn.getresponse().status
                    conn.close()
                    if status == 200:
                        break
                except OSError:
                    pass
                if cls.process.poll() is not None or time.monotonic() > deadline:
                    cls.log.flush()
                    raise RuntimeError((cls.directory / "hub.log").read_text()[-3000:])
                time.sleep(0.05)
            cls.bundle = cls.directory / "release"
            cls.component = build_release(ROOT / "packages/datasets/gsm8k", cls.bundle)
            cls.hub.publish_package(cls.bundle, cls.component)
            cls.dataset = {
                "id": "datasets/hub-test",
                "revision": "fixed-1",
                "split": "test",
                "subset": "",
            }
            # Reuse the actual package's Adapter and models.
            cls.package = load_package(ROOT / "packages/datasets/gsm8k")
            cls.rows = list(
                normalize_rows(
                    cls.package,
                    cls.dataset,
                    [
                        {"id": "a", "question": "2 + 3?", "answer": "#### 5"},
                        {"id": "b", "question": "3 + 4?", "answer": "#### 7"},
                    ],
                )
            )
            cls.samples_path = cls.directory / "samples.jsonl"
            cls.samples_path.write_bytes(
                b"".join(canonical_bytes(r) + b"\n" for r in cls.rows)
            )
            manifest = json.loads((cls.bundle / "manifest.json").read_bytes())
            cls.schemas = [cls.bundle / r["uri"] for r in manifest["schemas"]]
            from uenv.sdk.data_preparation import sample_entry
            cls.execution_index = cls.directory / "execution-index.json"
            cls.execution_index.write_bytes(canonical_bytes({"samples":[sample_entry(r) for r in cls.rows]}))
            cls.data_manifest = cls.hub.publish_data(
                cls.dataset, [cls.samples_path], schemas=cls.schemas,
                dataset_package=cls.component, execution_index=cls.execution_index,
            )
        except BaseException:
            cls.tearDownClass()
            raise

    def author_source(self, original, dataset):
        """Each synthetic data publication now owns a distinct actual code build."""
        import hashlib, shutil, re
        key = hashlib.sha256(canonical_bytes(dataset)).hexdigest()[:12]
        target = self.directory / ("author-" + Path(original).name + "-" + key)
        if not target.exists():
            shutil.copytree(original,target)
            version = "1.0." + str(int(key,16))
            declaration = target / "package.yaml"
            declaration.write_text(re.sub(r"(?m)^version: .*$", "version: " + version, declaration.read_text()))
            project = target / "pyproject.toml"
            project.write_text(re.sub(r'(?m)^version = ".*"$', 'version = "' + version + '"', project.read_text()))
        return target

    def publish_rows(self, dataset, files, *, schemas=(), artifacts=()):
        from uenv.sdk.data_preparation import sample_entry, _digest
        if dataset == self.dataset:
            component, schema_paths = self.component, self.schemas
        else:
            source = self.author_source(ROOT / "packages/datasets/gsm8k", dataset)
            bundle = source.parent / (source.name + "-bundle")
            if not bundle.exists():
                subprocess.run([sys.executable,"-c",
                    "from uenv.sdk.package_release import build_release; import sys; build_release(sys.argv[1],sys.argv[2])",
                    str(source),str(bundle)],check=True,capture_output=True,text=True)
            manifest = json.loads((bundle / "manifest.json").read_bytes())
            component = {"id":manifest["id"],"version":manifest["version"],"digest":_digest(manifest)}
            self.hub.publish_package(bundle,component)
            schema_paths = [bundle / ref["uri"] for ref in manifest["schemas"]]
        entries=[]
        for path in files:
            rows=[json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
            if dataset != self.dataset:
                for row in rows:
                    row["task"]["input"]["schema_ref"] = manifest["task_schema"]
                    row["task"]["input_digest"] = _digest(row["task"]["input"])
                    if "private_data" in row: row["private_data"]["schema_ref"] = manifest["private_schema"]
                Path(path).write_bytes(b"".join(canonical_bytes(row)+b"\n" for row in rows))
            entries.extend(sample_entry(row) for row in rows)
        index=self.directory / ("index-"+_digest(dataset).split(":")[1]+".json")
        index.write_bytes(canonical_bytes({"samples":entries}))
        return self.hub.publish_data(dataset,files,schemas=schema_paths,artifacts=artifacts,
            dataset_package=component,execution_index=index)

    def publish_author(self, original, dataset, source, **options):
        # Subprocesses keep different versions of author modules independent.
        author = self.author_source(original,dataset)
        paths = list(source) if isinstance(source,(tuple,list)) else [source]
        if options.get("normalized"):
            import yaml
            from uenv.sdk.data_preparation import _digest
            original_version=yaml.safe_load((Path(original)/"package.yaml").read_text())["version"]
            version=yaml.safe_load((author/"package.yaml").read_text())["version"]
            rewritten=[]
            for i,path in enumerate(paths):
                rows=[json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
                for row in rows:
                    for value in (row["task"]["input"],row.get("private_data")):
                        if value: value["schema_ref"]=value["schema_ref"].replace("/"+original_version+"/","/"+version+"/")
                    row["task"]["input_digest"]=_digest(row["task"]["input"])
                output=author/("normalized-"+str(i)+".jsonl")
                output.write_bytes(b"".join(canonical_bytes(row)+b"\n" for row in rows));rewritten.append(output)
            paths=rewritten
        options["artifact_files"]=[str(p) for p in options.get("artifact_files",[])]
        result=subprocess.run([sys.executable,"-c",
            "import json,os,sys; from uenv.sdk.hub import HubClient; h=HubClient(sys.argv[1]); print(json.dumps(h.publish_dataset(sys.argv[2],json.loads(sys.argv[3]),json.loads(sys.argv[4]),**json.loads(sys.argv[5]))))",
            self.hub.origin.geturl(),str(author),json.dumps(dataset),json.dumps([str(p) for p in paths]),json.dumps(options)],
            env={**os.environ},capture_output=True,text=True,timeout=120)
        if result.returncode: raise ValueError(result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    @classmethod
    def tearDownClass(cls):
        if cls.process is not None and cls.process.poll() is None:
            cls.process.terminate()
            try:
                cls.process.wait(10)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait()
        if hasattr(cls, "log"):
            cls.log.close()
        cls.temp.cleanup()

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated runtime"
    )
    def test_hub_repository_attachments_use_the_same_worker_scoring_path(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(cancel=False, repository=True, hub=self.hub)

    def test_package_download_integrity_catalog_and_cache_reuse(self):
        installed, identity = self.hub.install_package(
            self.component, self.directory / "cache"
        )
        self.assertEqual(identity, self.component)
        self.assertFalse((installed / "package.yaml").exists())
        index = package_catalog(installed, identity)
        self.assertEqual(index["components"][0]["component"], identity)
        self.assertEqual(index["components"][0]["roles"], ["environment", "scorer"])
        self.assertEqual(
            self.hub.install_package(identity, self.directory / "cache")[0], installed
        )

    def test_worker_startup_installer_downloads_pinned_wheel_and_reuses_verified_cache(
        self,
    ):
        # Exercise the same manifest resolver invoked by ordinary Worker startup.
        with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
            rootfs = Path(temporary)
            digest = self.component["digest"].removeprefix("sha256:")
            def start(endpoint):
                return subprocess.run([sys.executable, "-m", "uenv.sdk.component_registry"],
                    input=json.dumps({"operation":"installed", "rootfs":str(rootfs), "backend":{},
                        "resource_cache":str(self.directory / "worker-files/dataset-resources"),
                        "components":{"datasets":[self.dataset]},
                        "hub":{"endpoint":endpoint}}),
                    text=True, capture_output=True, timeout=60)

            first = start(f"http://127.0.0.1:{self.port}")
            self.assertEqual(first.returncode, 0, first.stderr)
            directory = rootfs / "packages" / digest
            from uenv.sdk.package_release import verify_release

            manifest, _, wheel, _ = verify_release(directory, self.component)
            self.assertEqual(manifest["version"], self.component["version"])
            self.assertTrue(wheel.is_file())
            # A restart can use the exact same cache with the Hub unreachable.
            cached = start("http://127.0.0.1:1")
            self.assertEqual(cached.returncode, 0, cached.stderr)
            # Existing but corrupted bytes must not count as an installed package.
            wheel.chmod(0o600)
            wheel.write_bytes(wheel.read_bytes() + b"corruption")
            corrupt = start("http://127.0.0.1:1")
            self.assertNotEqual(corrupt.returncode, 0)

    def test_data_selection_order_pagination_and_bridge_preparation(self):
        agent_bundle = self.directory / "plain-agent-release"
        agent = build_release(ROOT / "packages/agents/plain_agent", agent_bundle)
        self.hub.publish_package(agent_bundle, agent)
        registry = SchemaRegistry.bundled()
        self.assertEqual(
            self.hub.samples(self.dataset, sample_ids=["b", "a"], registry=registry),
            self.rows[::-1],
        )
        self.assertEqual(
            self.hub.samples(self.dataset, offset=1, limit=1), self.rows[1:]
        )
        import grpc
        from uenv.bridge import UEnvClient

        run = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_bytes()
        )["run_spec"]
        run["agent"]["implementation"] = agent
        run["dataset_package"] = self.component
        with UEnvClient(
            registry=registry, channel=grpc.insecure_channel("127.0.0.1:1")
        ) as bridge:
            prepared = bridge.prepare_hub(
                run, hub=self.hub, dataset=self.dataset, sample_ids=["b"]
            )
        self.assertEqual(prepared["episodes"][0]["task"], self.rows[1]["task"])
        self.assertEqual(
            prepared["episodes"][0]["private_data"], self.rows[1]["private_data"]
        )

    def test_author_publication_handles_swe_hidden_files_without_dataset_branches(self):
        dataset = {**self.dataset, "id": "datasets/author-swe", "revision": "1"}
        source = self.directory / "swe-source.jsonl"
        patch = "diff --git a/test.py b/test.py\n+assert True\n"
        source.write_text(
            json.dumps(
                dict(
                    instance_id="one",
                    problem_statement="Repair it",
                    repo="example/repo",
                    base_commit="a" * 40,
                    test_patch=patch,
                    FAIL_TO_PASS=["test_one"],
                    PASS_TO_PASS=[],
                    test_cmd="python -m pytest",
                )
            )
            + "\n"
        )
        published = self.publish_author(
            ROOT / "packages/datasets/swe_verified", dataset, source
        )
        self.assertEqual(len(published["data"]["artifacts"]), 1)
        rows = self.hub.samples(dataset)
        reference = rows[0]["private_data"]["data"]["test_patch"]
        destination = self.directory / "downloaded-test.patch"
        self.hub.download_data_file(dataset, reference, destination)
        self.assertEqual(destination.read_text(), patch)
        self.assertEqual(rows[0]["task"]["sample_id"], "one")
        run = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_bytes()
        )["run_spec"]
        from uenv.bridge import UEnvClient

        with UEnvClient("http://127.0.0.1:1") as bridge:
            with self.assertRaisesRegex(ValueError, "DATASET_PACKAGE_MISMATCH"):
                bridge.prepare_hub(run, hub=self.hub, dataset=dataset)

    def test_version_browsing_is_paginated_and_does_not_infer_data_code_identity(self):
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._json(
                "/releases/list",
                dict(kind="data", id=self.dataset["id"], offset=2**64, limit=1),
            )
        first = self.hub.list_releases("data", self.dataset["id"], limit=1)
        self.assertEqual(first["releases"][0], self.data_manifest)
        overview = self.hub.describe_dataset(
            self.dataset["id"], package_id=self.component["id"]
        )
        self.assertEqual(
            overview["packages"]["releases"][0]["id"], self.component["id"]
        )
        self.assertEqual(
            overview["data"]["releases"][0]["dataset"]["id"], self.dataset["id"]
        )
        dataset = {**self.dataset, "id": "datasets/pages", "revision": "1"}
        for revision in ("1", "2"):
            selected = {**dataset, "revision": revision}
            rows = list(
                normalize_rows(
                    self.package,
                    selected,
                    [{"id": "a", "question": "Q", "answer": "#### 1"}],
                )
            )
            path = self.directory / ("page-" + revision + ".jsonl")
            path.write_bytes(canonical_bytes(rows[0]) + b"\n")
            self.publish_rows(selected, [path], schemas=self.schemas)
        first = self.hub.list_releases("data", dataset["id"], limit=1)
        self.assertEqual(first["next_offset"], 1)
        second = self.hub.list_releases(
            "data", dataset["id"], offset=first["next_offset"], limit=1
        )
        self.assertEqual(second["releases"][0]["dataset"]["revision"], "2")
        self.assertNotIn("next_offset", second)

    def test_shared_dataset_discovery_paginates_all_namespaces_and_counts_rows(
        self,
    ):
        for identity in ("browse/a", "browse/b", "hidden/browse-secret"):
            dataset = {**self.dataset, "id": identity}
            rows = list(
                normalize_rows(
                    self.package,
                    dataset,
                    [
                        {"id": "one", "question": "Q", "answer": "#### 1"},
                        {"id": "two", "question": "Q", "answer": "#### 2"},
                    ],
                )
            )
            path = self.directory / (identity.replace("/", "-") + ".jsonl")
            path.write_bytes(b"".join(canonical_bytes(row) + b"\n" for row in rows))
            for _ in range(2):
                self.publish_rows(dataset, [path], schemas=self.schemas)
        reader = HubClient(self.hub.origin.geturl())
        first = reader.list_datasets(search="browse", limit=1)
        self.assertEqual(first["datasets"][0]["dataset"]["id"], "browse/a")
        self.assertEqual(first["datasets"][0]["sample_count"], 2)
        second = reader.list_datasets(search="browse", offset=first["next_offset"], limit=1)
        self.assertEqual(second["datasets"][0]["dataset"]["id"], "browse/b")
        third = reader.list_datasets(search="browse", offset=second["next_offset"], limit=1)
        self.assertEqual(third["datasets"][0]["dataset"]["id"], "hidden/browse-secret")
        self.assertNotIn("next_offset", third)
        self.assertEqual(reader.list_datasets(search="%")["datasets"], [])
        self.assertEqual(len(reader.list_datasets(search="SECRET")["datasets"]), 1)
        self.assertEqual(
            reader.list_datasets(search="BROWSE/A")["datasets"], first["datasets"]
        )
        self.assertEqual(len(reader.list_datasets(id="hidden/browse-secret")["datasets"]), 1)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            reader._json("/data/list", dict(offset=-1, limit=1))

    def test_training_cache_reuses_verified_files_repairs_damage_and_preserves_integrity(
        self,
    ):
        from unittest.mock import patch

        cache = self.directory / "training-cache"
        hub = HubClient(self.hub.origin.geturl(),  cache=cache)
        with patch.object(hub, "_download", wraps=hub._download) as download:
            hub.prefetch_data(self.dataset)
            initial = download.call_count
            self.assertGreater(initial, 0)
            self.assertEqual(list(hub.iter_samples(self.dataset)), self.rows)
            self.assertEqual(list(hub.iter_samples(self.dataset)), self.rows)
            self.assertEqual(download.call_count, initial)
            reference = self.data_manifest["files"][0]
            (cache / reference["digest"].removeprefix("sha256:")).write_bytes(b"broken")
            self.assertEqual(list(hub.iter_samples(self.dataset)), self.rows)
            self.assertEqual(download.call_count, initial + 1)
        reader = HubClient(self.hub.origin.geturl(), cache=cache)
        self.assertEqual(list(reader.iter_samples(self.dataset)), self.rows)

    def publish_cli_directory(self, original, dataset, sources):
        import shutil
        directory = self.directory / (dataset["id"].replace("/", "-") + "-input")
        directory.mkdir()
        for source in sources:
            shutil.copyfile(source, directory / source.name)
        (directory / "dataset.yaml").write_text(json.dumps({"id": dataset["id"], "splits": [
            {"split": dataset["split"], "subset": dataset["subset"], "files": [p.name for p in sources]}]}))
        component = self.directory / (directory.name + "-package.json")
        code = self.author_source(original, dataset)
        prefix = [sys.executable, "-m", "uenv.bridge.commands"]
        for arguments in (["package", "publish", str(code), "--output", str(component)],
                          ["data", "publish", str(directory), "--package", str(component)]):
            result = subprocess.run(prefix + arguments + ["--hub", self.hub.origin.geturl()],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)[0]

    def test_author_cli_publishes_raw_data_then_prefetches_and_streams_it(self):
        dataset = {**self.dataset, "id": "datasets/cli-author"}
        dataset_path = self.directory / "cli-author-dataset.json"
        dataset_path.write_bytes(canonical_bytes(dataset))
        source = self.directory / "cli-author-source.jsonl"
        source.write_text(
            json.dumps({"id": "cli", "question": "2+3?", "answer": "#### 5"}) + "\n"
        )

        def cli(*args):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "uenv.bridge.commands",
                    "data",
                    *map(str, args),
                    "--hub",
                    self.hub.origin.geturl(),
                ],
                env={**os.environ},
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        published = self.publish_cli_directory(ROOT / "packages/datasets/gsm8k", dataset, [source])
        self.assertEqual(published["data"]["dataset"]["id"], dataset["id"])
        dataset = published["data"]["dataset"]
        dataset_path.write_bytes(canonical_bytes(dataset))
        cache = self.directory / "cli-training-cache"
        cli("prefetch", "--dataset", dataset_path, "--cache", cache)
        row = json.loads(cli("fetch", "--dataset", dataset_path, "--cache", cache))
        self.assertEqual(row["task"]["sample_id"], "cli")
        summary = cli(
            "info", "--id", dataset["id"], "--package-id", self.component["id"]
        )
        self.assertIn("样本数", summary)
        self.assertIn(dataset["id"], summary)
        self.assertIn(dataset["revision"], summary)
        overview = json.loads(
            cli(
                "info",
                "--id",
                dataset["id"],
                "--package-id",
                self.component["id"],
                "--json",
            )
        )
        self.assertEqual(overview["datasets"][0]["dataset"], dataset)
        self.assertEqual(overview["datasets"][0]["sample_count"], 1)
        info = json.loads(cli("info", dataset["id"], "--json"))
        self.assertNotIn("packages", info)
        self.assertEqual(info["datasets"], overview["datasets"])
        listing = json.loads(cli("list", "--search", "cli-author", "--json"))
        self.assertEqual(listing["datasets"], info["datasets"])
        preview_args = (
            "preview",
            dataset["id"],
            "--revision",
            dataset["revision"],
            "--split",
            dataset["split"],
        )
        visible = json.loads(cli(*preview_args, "--json"))
        self.assertNotIn("private_data", visible)
        private = json.loads(cli(*preview_args, "--include-private", "--json"))
        self.assertEqual(private["private_data"]["data"]["answer"], "5")
        self.assertIn("2+3?", cli(*preview_args))
        self.assertNotIn("sha256:", cli(*preview_args))

    def test_standard_publication_rejects_wrong_package_and_handles_explicit_attachments(
        self,
    ):
        dataset = {**self.dataset, "id": "datasets/standard-swe"}
        package = load_package(ROOT / "packages/datasets/swe_verified")
        attachment = self.directory / "standard-hidden.patch"
        attachment.write_text("hidden test material")
        # The standardized source may contain a non-Hub URI. Its exact reference
        # is retained; upload ownership is proven by the explicit matching bytes.
        import hashlib

        ref = dict(
            uri="uenv-file://sha256:"
            + hashlib.sha256(attachment.read_bytes()).hexdigest(),
            digest="sha256:" + hashlib.sha256(attachment.read_bytes()).hexdigest(),
            size_bytes=attachment.stat().st_size,
            media_type="text/plain",
        )
        rows = list(
            normalize_rows(
                package,
                dataset,
                [
                    dict(
                        instance_id="std",
                        problem_statement="Fix",
                        repo="owner/repo",
                        base_commit="b" * 40,
                        test_patch=ref,
                        FAIL_TO_PASS=["test"],
                        PASS_TO_PASS=[],
                    )
                ],
            )
        )
        path = self.directory / "standard-swe.jsonl"
        path.write_bytes(canonical_bytes(rows[0]) + b"\n")
        from jsonschema import ValidationError

        with self.assertRaises((ValueError, ValidationError)):
            self.publish_author(
                ROOT / "packages/datasets/gsm8k", dataset, path, normalized=True
            )
        with self.assertRaisesRegex(ValueError, "local file"):
            self.publish_author(
                package["directory"], dataset, path, normalized=True
            )
        self.publish_author(
            package["directory"],
            dataset,
            path,
            normalized=True,
            artifact_files=[attachment],
        )
        actual=self.hub.samples(dataset)
        self.assertEqual(actual[0]["task"]["input"]["data"],rows[0]["task"]["input"]["data"])
        self.assertEqual(actual[0]["private_data"]["data"],rows[0]["private_data"]["data"])

    def test_multi_source_cli_mixes_jsonl_and_parquet_and_rejects_duplicate_ids(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        dataset = {**self.dataset, "id": "datasets/multi-source"}
        descriptor = self.directory / "multi-dataset.json"
        descriptor.write_bytes(canonical_bytes(dataset))
        first = self.directory / "first.jsonl"
        first.write_text(
            json.dumps(dict(id="first", question="1+1?", answer="2")) + "\n"
        )
        second = self.directory / "second.parquet"
        pq.write_table(
            pa.Table.from_pylist(
                [
                    {
                        "prompt": [
                            {"role": "system", "content": "Old instruction"},
                            {"role": "user", "content": "2+2?"},
                        ],
                        "reward_model": {"ground_truth": "4"},
                    }
                ]
            ),
            second,
        )
        published = self.publish_cli_directory(ROOT / "packages/datasets/gsm8k", dataset, [first, second])
        dataset = published["data"]["dataset"]
        rows = list(self.hub.iter_samples(dataset))
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            {r["private_data"]["data"]["answer"] for r in rows}, {"2", "4"}
        )
        self.assertNotIn("Old instruction", json.dumps(rows))
        rejected = {**dataset, "id": "datasets/multi-source-rejected"}
        with self.assertRaisesRegex(ValueError, "Duplicate sample_id"):
            self.publish_author(
                ROOT / "packages/datasets/gsm8k", rejected, [first, first]
            )
        self.assertEqual(self.hub.list_datasets(id=rejected["id"])["datasets"], [])
        with self.assertRaisesRegex(ValueError, "at least one source"):
            self.publish_author(ROOT / "packages/datasets/gsm8k", rejected, [])
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.publish_author(
                ROOT / "packages/datasets/gsm8k",
                rejected,
                [first, self.directory / "missing.parquet"],
            )

    def test_multi_source_raw_swe_uploads_patch_attachments_automatically(self):
        dataset = {**self.dataset, "id": "datasets/raw-swe-parts"}
        paths = []
        for i in range(2):
            p = self.directory / f"raw-swe-{i}.jsonl"
            p.write_text(
                json.dumps(
                    dict(
                        instance_id=f"case-{i}",
                        repo="owner/repo",
                        base_commit="b" * 40,
                        problem_statement="Fix",
                        test_patch=f"tests {i}",
                        patch=f"reference {i}",
                        FAIL_TO_PASS=["test"],
                        PASS_TO_PASS=[],
                    )
                )
                + "\n"
            )
            paths.append(p)
        self.publish_author(
            ROOT / "packages/datasets/swe_verified", dataset, paths
        )
        rows = list(self.hub.iter_samples(dataset))
        self.assertEqual(len(rows), 2)
        for row in rows:
            private = row["private_data"]["data"]
            self.assertIn("uenv-hub-file://", private["test_patch"]["uri"])
            self.assertIn("uenv-hub-file://", private["reference_patch"]["uri"])
            self.assertNotIn("reference", str(row["task"]))

    def test_bridge_index_rejects_valid_but_unrelated_private_schema(self):
        from uenv.bridge import UEnvClient

        index = package_catalog(self.bundle, self.component)
        index["datasets"] = [self.hub.dataset_release(self.dataset)]
        registry = SchemaRegistry.bundled()
        run = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_bytes()
        )["run_spec"]
        run["dataset_package"] = self.component
        row = deepcopy(self.rows[0])
        # EmptyConfig is a valid registered schema, but not this Scorer's input.
        row["private_data"] = {
            "schema_ref": "uenv://schemas/vnext/EmptyConfig",
            "data": {},
        }
        with UEnvClient("http://127.0.0.1:1", index=index, registry=registry) as bridge:
            with self.assertRaisesRegex(ValueError, "SCORER_PRIVATE_SCHEMA_MISMATCH"):
                bridge.prepare(run, [row])
            run["purpose"] = "trajectory_collection"
            run["scoring"] = {"enabled": False}
            self.assertNotIn("private_data", bridge.prepare(run, [row])["episodes"][0])

    def test_immutable_publication_retries_and_conflicts(self):
        self.assertEqual(
            self.hub.publish_package(self.bundle, self.component), self.component
        )
        self.assertEqual(
            self.hub.publish_data(
                self.dataset, [self.samples_path], schemas=self.schemas,
                dataset_package=self.component, execution_index=self.execution_index,
            ),
            self.data_manifest,
        )
        changed = deepcopy(self.data_manifest)
        changed["files"] = changed["files"] * 2
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_"):
            self.hub._json("/data/publish", changed)
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        manifest["internet_access"] = not manifest["internet_access"]
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_409"):
            self.hub._json("/packages/publish", manifest)

    def test_code_data_binding_and_execution_index_are_enforced_by_hub(self):
        from uenv.sdk.data_preparation import sample_entry, _digest
        release = self.hub.dataset_release(self.dataset)
        self.assertEqual(release["manifest"]["dataset_package"],self.component)
        changed = deepcopy(self.data_manifest)
        changed["dataset_package"]["digest"] = "sha256:" + "0"*64
        with self.assertRaisesRegex(ValueError,"HUB_HTTP_422"):
            self.hub.publish_data_manifest(changed)
        second = {**self.dataset,"revision":"second"}
        rows = deepcopy(self.rows)
        for row in rows:
            row["task"]["dataset"] = second
        samples = self.directory / "second.jsonl"
        samples.write_bytes(b"".join(canonical_bytes(row)+b"\n" for row in rows))
        index = self.directory / "second-index.json"
        index.write_bytes(canonical_bytes({"samples":[sample_entry(row) for row in rows]}))
        published = self.hub.publish_data(second,[samples],dataset_package=self.component,execution_index=index,schemas=self.schemas)
        self.assertEqual(published["dataset_package"], self.component)
        self.assertEqual(self.hub.samples(second), rows)
        with self.assertRaisesRegex(ValueError,"HUB_HTTP_422"):
            self.hub.publish_data(self.dataset,[self.samples_path],dataset_package=self.component,execution_index=index,schemas=self.schemas)

    def test_restart_keeps_fixed_versions_indices_without_credentials(self):
        cls = type(self)
        cls.process.terminate()
        cls.process.wait(10)
        cls.process = subprocess.Popen(
            [
                str(HUB_BINARY),
                "--config",
                str(cls.config_path),
            ],
            stdout=cls.log,
            stderr=cls.log,
            cwd=cls.directory,
            env={k: v for k, v in os.environ.items() if not k.startswith("UENV_HUB_")},
        )
        deadline = time.monotonic() + 15
        while True:
            try:
                self.assertEqual(self.hub.package(self.component)[1], self.component)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(
            self.hub.samples(self.dataset, sample_ids=["b"]), self.rows[1:]
        )
        import sqlite3

        with sqlite3.connect(self.directory / "hub.db") as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != '_sqlx_migrations'"
                )
            }
            self.assertEqual(
                tables,
                {
                    "archived_data_publications",
                    "audit_log",
                    "data_publications",
                    "unified_image_archives",
                    "unified_uploads",
                    "unified_releases",
                    "unified_samples",
                },
            )
        self.assertFalse((self.directory / "import").exists())


    def test_missing_selection_tampering_and_legacy_route_rejected(self):
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub.samples(self.dataset, sample_ids=["missing"])
        with self.assertRaises(Exception):
            self.hub.samples(self.dataset, sample_ids=["a"], offset=0)
        forged = deepcopy(self.component)
        forged["digest"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.hub.package(forged)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub._json("/swe/verified/instances", {})
        ref = deepcopy(self.data_manifest["files"][0])
        ref["uri"] = "forged"
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_403"):
            self.hub._download(
                {"dataset": self.dataset, "artifact": ref}, self.directory / "forged"
            )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_hub_downloaded_package_and_rows_execute_through_real_server_worker(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(cancel=False, hub=self.hub, hub_dataset=self.dataset)

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_hub_selection_cli_uses_the_same_execution_path(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False, cli=True, hub=self.hub, hub_dataset=self.dataset
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_independent_agent_and_tool_wheels_execute_with_hub_dataset(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False, hub=self.hub, hub_dataset=self.dataset, packaged=True
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT")
        and os.environ.get("UENV_OPENHANDS_TEST"),
        "Requires pinned OpenHands in isolated runtime",
    )
    def test_published_openhands_native_and_independent_tools_share_worker_step(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            openhands=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_worker_downloads_missing_fixed_packages_before_registration(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            auto_sync=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated runtime"
    )
    def test_plain_agent_uses_published_workspace_tool(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            workspace_tools=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT")
        and os.environ.get("UENV_OPENHANDS_TEST")
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires isolated OpenHands and dedicated Docker",
    )
    def test_openhands_mcp_uses_same_workspace_tool_in_docker(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            workspace_tools=True,
            openhands=True,
            docker=True,
        )

    def test_package_and_data_cli_use_the_same_client_contracts(self):
        import sys

        component_path = self.directory / "component.json"
        component_path.write_bytes(canonical_bytes(self.component))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uenv.bridge.commands",
                "package",
                "fetch",
                "--component",
                str(component_path),
                "--hub",
                self.hub.origin.geturl(),
                "--cache",
                str(self.directory / "cli-cache"),
            ],
            env={**os.environ},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(json.loads(result.stdout)["component"], self.component)
        selection = self.directory / "selection.json"
        selection.write_bytes(
            canonical_bytes({"dataset": self.dataset, "sample_ids": ["a"], "limit": 1})
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uenv.bridge.commands",
                "data",
                "fetch",
                "--selection",
                str(selection),
                "--hub",
                self.hub.origin.geturl(),
            ],
            env={**os.environ},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(json.loads(result.stdout), self.rows[0])

    def test_unregistered_package_schema_and_missing_revision_are_rejected(self):
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        manifest["version"] = "2.0.0"
        manifest["task_schema"] = "uenv://missing/schema"
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._json("/packages/publish", manifest)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub.package({"id": manifest["id"], "version": "2.0.0"})
        data = deepcopy(self.data_manifest)
        data["dataset"]["revision"] = ""
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._json("/data/publish", data)

    def test_corrupt_published_file_is_not_returned_as_a_valid_sample(self):
        ref = self.data_manifest["files"][0]
        path = self.directory / "files/unified" / ref["digest"].removeprefix("sha256:")
        original = path.read_bytes()
        try:
            path.write_bytes(b"x" * len(original))
            with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
                self.hub.samples(self.dataset, limit=1)
        finally:
            path.write_bytes(original)

    def test_publication_audit_is_atomic_and_retries_do_not_duplicate_it(self):
        import sqlite3

        with sqlite3.connect(self.directory / "hub.db") as db:
            before = db.execute(
                "SELECT count(*) FROM audit_log WHERE action='PUBLISH'"
            ).fetchone()[0]
        self.hub.publish_package(self.bundle, self.component)
        with sqlite3.connect(self.directory / "hub.db") as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_log WHERE action='PUBLISH'"
                ).fetchone()[0],
                before,
            )
            self.assertGreaterEqual(before, 2)

    def test_upload_digest_mismatch_does_not_publish_bytes(self):
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._open(
                "PUT",
                "/files/sha256:" + "0" * 64,
                b"wrong",
                {"Content-Type": "application/octet-stream"},
            )
        self.assertFalse((self.directory / "files/unified" / ("0" * 64)).exists())


if __name__ == "__main__":
    unittest.main()
