"""Actual Hub HTTP/SQLite publication with a deterministic Registry transport fixture."""
import hashlib,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from tests.dataset_fixtures import publication_hub
from uenv.sdk.data_publication import build_dataset_release,publish_dataset_release
from uenv.sdk.package_loader import load_yaml
ROOT=Path(__file__).resolve().parents[1]
RAW=b'{"schemaVersion":2,"layers":[]}'
IMAGE="example/task@sha256:"+hashlib.sha256(RAW).hexdigest()

class HubImageImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary=Path(os.environ.get("UENV_SERVICE_BIN_DIR",ROOT/"target/debug"))/"uenv-hub"
        if not cls.binary.is_file() or os.name=="nt":raise unittest.SkipTest("Requires Linux Hub binary")
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)
        script=self.root/"skopeo"
        script.write_text(f"#!{sys.executable}\n"+"""import sys,json
from pathlib import Path
r=Path(__file__).parent;a=sys.argv[1:]
with (r/'calls').open('a') as f:f.write(json.dumps(a)+'\\n')
if (r/'fail').exists():sys.exit(1)
if a[0]=='copy':
 assert '--all' in a and '--preserve-digests' in a
 assert a[-2].startswith('docker://example/task@sha256:')
 (r/'present').touch()
elif 'inspect' in a:
 if not (r/'present').exists():sys.exit(1)
 if '--raw' in a:sys.stdout.write('bad' if (r/'bad-digest').exists() else '{"schemaVersion":2,"layers":[]}')
 else:print(json.dumps({'os':'linux','architecture':'arm64' if (r/'wrong-platform').exists() else 'amd64'}))
else:sys.exit(2)
""")
        script.chmod(0o755)
        env=patch.dict(os.environ,{"PATH":str(self.root)+os.pathsep+os.environ["PATH"]});env.start();self.addCleanup(env.stop)
    def calls(self):return [json.loads(l) for l in (self.root/'calls').read_text().splitlines()]
    def test_copy_pins_manifest_and_reuses_then_recovers_registry_content(self):
        with publication_hub(self.root,self.binary) as hub:
            result=hub.import_image(IMAGE)
            self.assertEqual(result['registry_image'].split('@')[1],IMAGE.split('@')[1])
            self.assertNotIn('archive',result)
            self.assertEqual(hub.import_image(IMAGE),result)
            self.assertEqual(sum(x[0]=='copy' for x in self.calls()),1)
            (self.root/'present').unlink()
            self.assertEqual(hub.import_image(IMAGE),result)
            self.assertEqual(sum(x[0]=='copy' for x in self.calls()),2)
        with publication_hub(self.root,self.binary) as hub:self.assertEqual(hub.import_image(IMAGE),result)
    def test_bad_platform_digest_and_transfer_failures_never_register_success(self):
        with publication_hub(self.root,self.binary) as hub:
            for marker in ['fail','bad-digest','wrong-platform']:
                (self.root/marker).touch()
                with self.subTest(marker=marker),self.assertRaises(ValueError):hub.import_image(IMAGE)
                (self.root/marker).unlink()
            self.assertEqual(hub.import_image(IMAGE)['image'],IMAGE)

    def test_parallel_imports_are_bounded_and_duplicate_images_copy_once(self):
        from concurrent.futures import ThreadPoolExecutor
        script=self.root/'skopeo'
        script.write_text(f"#!{sys.executable}\n"+r'''import sys,json,hashlib,fcntl,time
from pathlib import Path
r=Path(__file__).parent;a=sys.argv[1:]
def mutate(delta):
 with (r/'counter-lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  p=r/'counter';s=json.loads(p.read_text()) if p.exists() else {'active':0,'peak':0,'copies':0}
  s['active']+=delta;s['peak']=max(s['peak'],s['active']);s['copies']+=int(delta>0)
  p.write_text(json.dumps(s));return s
if a[0]=='copy':
 repo=a[-2].removeprefix('docker://').split('@')[0]
 key=hashlib.sha256(repo.encode()).hexdigest()
 mutate(1)
 try:
  # A serial implementation cannot cross this barrier. Eighteen distinct requests
  # also exercise the bound while duplicate requests compete for the same image.
  end=time.monotonic()+10
  while mutate(0)['peak']<16:
   if time.monotonic()>end:sys.exit(4)
   time.sleep(.02)
  time.sleep(.15)
  (r/key).touch()
 finally:mutate(-1)
elif 'inspect' in a:
 key=a[-1].split('@')[0].rsplit('/',1)[1]
 if not (r/key).exists():sys.exit(1)
 if '--raw' in a:sys.stdout.write('{"schemaVersion":2,"layers":[]}')
 else:print(json.dumps({'os':'linux','architecture':'amd64'}))
else:sys.exit(2)
''')
        images=[IMAGE.replace('example/task',f'example/task{i}') for i in range(18)]
        requests=images+[images[0],images[0]]
        with publication_hub(self.root,self.binary) as hub,ThreadPoolExecutor(max_workers=20) as pool:
            results=list(pool.map(hub.import_image,requests))
        self.assertEqual([v['image'] for v in results],requests)
        self.assertEqual(results[0],results[-1])
        counter=json.loads((self.root/'counter').read_text())
        self.assertEqual(counter,{'active':0,'peak':16,'copies':18})

    def test_publisher_mirrors_before_manifest_without_creating_image_blob(self):
        package=ROOT/'packages/datasets/gsm8k';fixture=ROOT/'tests/fixtures/manual_examples/datasets/gsm8k'
        identity=load_yaml(fixture/'dataset-ref.json');original=self.root/'original'
        build_dataset_release(package,identity,fixture/'source.jsonl',original)
        rows=[json.loads(l) for l in (original/'samples.jsonl').read_bytes().splitlines()]
        for row in rows:row['task']['runtime']={'image':IMAGE}
        source=self.root/'rows.jsonl';source.write_text(''.join(json.dumps(x)+'\n' for x in rows));bundle=self.root/'bundle'
        build_dataset_release(package,identity,source,bundle,normalized=True,implementation_release=original/'release')
        with publication_hub(self.root,self.binary) as hub:
            (self.root/'fail').touch()
            with self.assertRaises(ValueError):publish_dataset_release(hub,bundle)
            self.assertEqual(hub.list_datasets(id=identity['id'])['datasets'],[])
            (self.root/'fail').unlink();result=publish_dataset_release(hub,bundle)
            self.assertEqual(hub.data(identity),result['data'])
            self.assertEqual(result['data']['artifacts'],[])
            copies=sum(x[0]=='copy' for x in self.calls())
            self.assertEqual(copies,2) # failed attempt plus successful retry
            self.assertEqual(publish_dataset_release(hub,bundle),result)
            self.assertEqual(sum(x[0]=='copy' for x in self.calls()),copies)

if __name__=='__main__':unittest.main()
