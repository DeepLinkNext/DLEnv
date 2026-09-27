"""Actual Hub HTTP/storage with a controllable engine; real engine smoke is separate."""
import json
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import tarfile
import unittest
from unittest.mock import patch

from tests.dataset_fixtures import publication_hub
from uenv.sdk.data_publication import build_dataset_release, publish_dataset_release
from uenv.sdk.package_loader import load_yaml

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "example/task@sha256:" + "a" * 64
CONFIG = b'{"os":"linux","architecture":"amd64"}'
CONFIG_ID = "sha256:" + hashlib.sha256(CONFIG).hexdigest()


class HubImageImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug")) / "uenv-hub"
        if not cls.binary.is_file() or os.name == "nt":
            raise unittest.SkipTest("Requires actual Linux Hub binary")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        engine = self.root / "docker"
        engine.write_text(f"#!{sys.executable}\n" + '''import sys,json,io,tarfile
from pathlib import Path
r=Path(__file__).parent
args=sys.argv[1:]
with (r/'commands.jsonl').open('a') as f: f.write(json.dumps(args)+'\\n')
if (r/'fail').exists(): sys.exit(1)
if args[:2]==['image','inspect']:
    arch='arm64' if (r/'wrong-platform').exists() else 'amd64'
    print('sha256:'+'b'*64+' linux/'+arch)
elif args[:2]==['image','save']:
    with tarfile.open(args[args.index('--output')+1], 'w') as tar:
        for name,data in [('manifest.json', b'[{"Config":"config.json"}]'),
                          ('config.json', b'{"os":"linux","architecture":"amd64"}')]:
            entry=tarfile.TarInfo(name);entry.size=len(data);tar.addfile(entry,io.BytesIO(data))
elif args[:2]!=['image','pull']: sys.exit(2)
''')
        engine.chmod(0o755)
        environment = patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]})
        environment.start()
        self.addCleanup(environment.stop)

    def test_import_validates_platform_recovers_and_reuses_archive_after_restart(self):
        with publication_hub(self.root, self.binary) as hub:
            with self.assertRaises(ValueError):
                hub._json("/images/import", {"image": "example/task:latest"})
            self.assertFalse((self.root / "commands.jsonl").exists())
            (self.root / "fail").touch()
            with self.assertRaises(ValueError): hub.import_image(IMAGE)
            (self.root / "fail").unlink()
            (self.root / "wrong-platform").touch()
            with self.assertRaisesRegex(ValueError, "IMAGE_PLATFORM_MISMATCH"): hub.import_image(IMAGE)
            (self.root / "wrong-platform").unlink()
            result = hub.import_image(IMAGE)
            self.assertEqual(result["image"], IMAGE)
            # The engine reports a manifest ID; publication needs config bytes.
            self.assertEqual(result["image_id"], CONFIG_ID)
            self.assertNotEqual(result["image_id"], "sha256:" + "b" * 64)
            commands = (self.root / "commands.jsonl").read_bytes()
            self.assertEqual(hub.import_image(IMAGE), result)
            self.assertEqual((self.root / "commands.jsonl").read_bytes(), commands)
        with publication_hub(self.root, self.binary) as hub:
            self.assertEqual(hub.import_image(IMAGE), result)
            self.assertEqual((self.root / "commands.jsonl").read_bytes(), commands)
        self.assertFalse(list((self.root / "metadata-files/unified").glob('.image-*')))

    def test_cached_engine_manifest_identity_is_corrected_without_reexport(self):
        import sqlite3
        from uenv.sdk.schema_registry import canonical_bytes
        with publication_hub(self.root, self.binary) as hub:
            expected = hub.import_image(IMAGE)
            self.assertEqual(expected['image_id'], CONFIG_ID)
        commands = (self.root / 'commands.jsonl').read_bytes()
        with sqlite3.connect(self.root / 'metadata-hub.db') as db:
            old = {**expected, 'image_id': 'sha256:' + 'b' * 64}
            db.execute('UPDATE unified_image_archives SET body=?', [canonical_bytes(old).decode()])
        with publication_hub(self.root, self.binary) as hub:
            self.assertEqual(hub.import_image(IMAGE), expected)
            self.assertEqual(hub.import_image(IMAGE), expected)
        self.assertEqual((self.root / 'commands.jsonl').read_bytes(), commands)

    def test_publisher_imports_once_then_commits_complete_manifest_and_retries(self):
        package = ROOT / "packages/datasets/gsm8k"
        fixture = ROOT / "tests/fixtures/manual_examples/datasets/gsm8k"
        identity = load_yaml(fixture / "dataset-ref.json")
        original = self.root / "original"
        build_dataset_release(package, identity, fixture / "source.jsonl", original)
        source = self.root / "rows.jsonl"
        rows = [json.loads(line) for line in (original / "samples.jsonl").read_bytes().splitlines()]
        for row in rows: row['task']['runtime'] = {'image': IMAGE}
        source.write_text(''.join(json.dumps(row)+'\n' for row in rows))
        bundle = self.root / "bundle"
        build_dataset_release(package, identity, source, bundle, normalized=True,
                              implementation_release=original / 'release')
        with publication_hub(self.root, self.binary) as hub:
            (self.root / "fail").touch()
            with self.assertRaises(ValueError): publish_dataset_release(hub, bundle)
            self.assertEqual(hub.list_datasets(id=identity['id'])['datasets'], [])
            (self.root / "fail").unlink()
            result = publish_dataset_release(hub, bundle)
            manifest = hub.data(identity)
            self.assertEqual(manifest, result['data'])
            self.assertEqual(len(manifest['images']), 1)
            self.assertIn(manifest['images'][0]['archive'], manifest['artifacts'])
            with hub.cached_data_file(manifest, manifest['images'][0]['archive']) as path:
                with tarfile.open(path) as archive:
                    self.assertEqual(archive.extractfile('config.json').read(), CONFIG)
                self.assertEqual(manifest['images'][0]['image_id'], CONFIG_ID)
            self.assertEqual(publish_dataset_release(hub, bundle), result)
            commands = [json.loads(line) for line in (self.root / 'commands.jsonl').read_text().splitlines()]
            self.assertEqual(sum(row[:2] == ['image', 'save'] for row in commands), 1)


if __name__ == '__main__': unittest.main()
