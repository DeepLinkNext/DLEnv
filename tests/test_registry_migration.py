import hashlib,json,sqlite3,tempfile,unittest
from pathlib import Path
from scripts.migrate_registry_distribution import prepare,inventory,digest,rewrite
from uenv.sdk.schema_registry import canonical_bytes

class RegistryMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.db=self.root/'hub.db';self.blobs=self.root/'blobs';self.blobs.mkdir()
        self.source='origin/task@sha256:'+'a'*64
        index={"samples":[{"sample_id":"one","task_digest":"sha256:"+"b"*64,"runtime":{"image":self.source}}]}
        raw=canonical_bytes(index);h=digest(index);(self.blobs/h.removeprefix('sha256:')).write_bytes(raw)
        def ref(d,media='application/json',size=1):return dict(uri='uenv-hub-file://'+d,digest=d,size_bytes=size,media_type=media)
        self.archive=ref('sha256:'+'c'*64,'application/x-tar');self.asset=ref('sha256:'+'d'*64)
        self.manifest={"release_format":"dataset.v1","dataset":{"id":"demo","revision":"r1","split":"test","subset":""},
            "dataset_package":{"id":"datasets/demo","version":"1.0.0","digest":"sha256:"+"f"*64},"files":[self.asset],"schemas":[],
            "artifacts":[self.archive,self.asset],"execution_index":ref(h,size=len(raw)),
            "images":[{"image":self.source,"archive":self.archive,"image_id":"sha256:"+"e"*64}]}
        self.mapping={"image":self.source,"registry_image":self.source.replace('origin/task','registry/uenv/task'),"platform":"linux/amd64"}
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE unified_releases(kind TEXT,id TEXT,revision TEXT,body TEXT)')
            db.execute('INSERT INTO unified_releases VALUES(?,?,?,?)',('data','demo','r1',json.dumps(self.manifest)))
            db.execute('CREATE TABLE audit_log(details TEXT)')
            db.execute('INSERT INTO audit_log VALUES(?)',(json.dumps(self.manifest),))
        self.state=self.root/'state.json'
        self.state.write_text(json.dumps({"resolved_dataset":{"dataset":self.manifest["dataset"],"manifest_digest":digest(self.manifest)},
                                          "result":{"text":digest(self.manifest)}}))
    def test_stages_complete_migration_preserves_inputs_attachments_and_audit(self):
        before=self.db.read_bytes();state=self.state.read_bytes()
        report=prepare(self.db,self.blobs,[self.mapping],self.root/'candidate',state_json=[self.state])
        self.assertEqual(report['phase'],'candidate-only-not-applied')
        self.assertEqual(self.db.read_bytes(),before);self.assertEqual(self.state.read_bytes(),state)
        with sqlite3.connect(self.root/'candidate/hub.db') as db:
            new=json.loads(db.execute('SELECT body FROM unified_releases').fetchone()[0])
            self.assertEqual(new['images'],[self.mapping]);self.assertEqual(new['artifacts'],[self.asset])
            self.assertEqual(json.loads(db.execute('SELECT details FROM audit_log').fetchone()[0]),self.manifest)
        converted=json.loads((self.root/'candidate/state-0.json').read_text())
        self.assertEqual(converted['resolved_dataset']['manifest_digest'],digest(new))
        self.assertEqual(converted['result']['text'],digest(self.manifest))
    def test_refuses_missing_changed_mapping_and_reused_destination(self):
        for mappings in [[],[{**self.mapping,"registry_image":self.mapping["registry_image"].replace('a'*64,'b'*64)}]]:
            with self.assertRaises(ValueError):prepare(self.db,self.blobs,mappings,self.root/'bad')
        self.assertFalse((self.root/'bad').exists())
        prepare(self.db,self.blobs,[self.mapping],self.root/'candidate')
        with self.assertRaises(ValueError):prepare(self.db,self.blobs,[self.mapping],self.root/'candidate')
    def test_preserves_historical_requests_results_and_batch_hashes(self):
        state=self.root/'server.db'
        resolved={"dataset":self.manifest["dataset"],"manifest_digest":digest(self.manifest)}
        with sqlite3.connect(state) as db:
            db.execute('CREATE TABLE episodes(request TEXT,plan TEXT,result TEXT)')
            db.execute('INSERT INTO episodes VALUES(?,?,?)',tuple(json.dumps(resolved) for _ in range(3)))
            db.execute('CREATE TABLE workers(registration TEXT,heartbeat TEXT)')
            db.execute('INSERT INTO workers VALUES(?,NULL)',(json.dumps({"datasets":[resolved]}),))
            db.execute('CREATE TABLE batches(digest TEXT)')
            db.execute('INSERT INTO batches VALUES(?)',(digest(resolved),))
        prepare(self.db,self.blobs,[self.mapping],self.root/'candidate',state_databases=[state])
        with sqlite3.connect(self.root/'candidate/state-0.db') as db:
            for text in db.execute('SELECT request,plan,result FROM episodes').fetchone():
                self.assertEqual(json.loads(text),resolved)
            self.assertEqual(db.execute('SELECT digest FROM batches').fetchone()[0],digest(resolved))
            updated=json.loads(db.execute('SELECT registration FROM workers').fetchone()[0])
            self.assertNotEqual(updated["datasets"][0]["manifest_digest"],resolved["manifest_digest"])
        unrelated={"manifest_digest":digest(self.manifest),"text":"user payload"}
        self.assertEqual(rewrite(unrelated,{}, {digest(self.manifest):"new"}),unrelated)

    def test_inventory_authenticates_execution_index(self):
        self.assertEqual(inventory(self.db,self.blobs)[0]['image'],self.source)
        next(self.blobs.iterdir()).write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError,'INDEX_INTEGRITY'):inventory(self.db,self.blobs)
if __name__=='__main__':unittest.main()
