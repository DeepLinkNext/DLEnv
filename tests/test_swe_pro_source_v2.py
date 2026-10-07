"""Behavior boundaries for the existing SWE-Pro source entry's V2 branch."""
import hashlib, importlib.util, json, subprocess, sys, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
def load(name):
    p=ROOT/'examples/datasets'/name
    spec=importlib.util.spec_from_file_location('v2_'+p.stem,p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
class SweProV2SourceTests(unittest.TestCase):
    def task(self):
        return {'sample_id':'instance_example__repo-one','repo':'example/repo','base_commit':'a'*40,'image':'ghcr.io/scaleapi/swe-bench_pro-v2@sha256:'+'1'*64}
    def test_actual_path_and_commit_are_checked_with_original_image_retained(self):
        m=load('prepare_swe_source.py'); t=self.task();alias='registry.example/uenv@sha256:'+'1'*64
        config=json.dumps({'Os':'linux','Architecture':'amd64','Config':{'WorkingDir':'/testbed'}})
        with tempfile.TemporaryDirectory()as d,patch.object(m.subprocess,'check_output',return_value=config),patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0))as run:
            p=Path(d)/'images.json';m.prepare_images('swe_pro',[t],p,'docker',version='v2',image_mappings=[{'image':t['image'],'registry_image':alias,'platform':'linux/amd64'}])
            self.assertEqual(json.loads(p.read_bytes())[t['sample_id']],{'image':t['image'],'repo_source_path':'/testbed'})
            cmd=run.call_args.args[0];self.assertIn(alias,cmd);self.assertIn('/testbed',cmd);self.assertIn(t['base_commit']+'^{commit}',cmd);self.assertIn('none',cmd)
    def test_configuration_does_not_replace_actual_git_verification(self):
        m=load('prepare_swe_source.py');config=json.dumps({'Os':'linux','Architecture':'amd64','Config':{'WorkingDir':'/app'}})
        def engine(cmd,**kw):
            if cmd[1]=='run':raise subprocess.CalledProcessError(1,cmd)
            return subprocess.CompletedProcess(cmd,0)
        with tempfile.TemporaryDirectory()as d,patch.object(m.subprocess,'check_output',return_value=config),patch.object(m.subprocess,'run',side_effect=engine):
            p=Path(d)/'images.json'
            with self.assertRaises(subprocess.CalledProcessError):m.prepare_images('swe_pro',[self.task()],p,'docker',version='v2')
            self.assertFalse(p.exists());self.assertFalse(p.with_name(p.name+'.partial').exists())
    def test_unusable_config_or_changed_path_preserves_existing_mapping(self):
        m=load('prepare_swe_source.py');t=self.task()
        with tempfile.TemporaryDirectory()as d:
            p=Path(d)/'images.json';m.save_mapping(p,{t['sample_id']:{'image':t['image'],'repo_source_path':'/app'}});before=p.read_bytes()
            for config in [{'Os':'linux','Architecture':'arm64','Config':{'WorkingDir':'/app'}},{'Os':'linux','Architecture':'amd64','Config':{'WorkingDir':'/testbed'}},{'Os':'linux','Architecture':'amd64','Config':{'WorkingDir':''}}]:
                with patch.object(m.subprocess,'check_output',return_value=json.dumps(config)),patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0))as run:
                    with self.assertRaises(ValueError):m.prepare_images('swe_pro',[t],p,'docker',version='v2')
                    self.assertEqual(p.read_bytes(),before);self.assertFalse(any(c.args[0][1]=='run' for c in run.call_args_list))
    def test_registry_alias_digest_mismatch_rejected_before_engine(self):
        m=load('prepare_swe_source.py');t=self.task()
        with tempfile.TemporaryDirectory()as d,patch.object(m.subprocess,'run')as run:
            with self.assertRaisesRegex(ValueError,'DatasetImage'):m.prepare_images('swe_pro',[t],Path(d)/'images.json','docker',version='v2',image_mappings=[{'image':t['image'],'registry_image':'r/x@sha256:'+'2'*64,'platform':'linux/amd64'}])
            run.assert_not_called()
    def test_v2_checkpoint_rejects_changed_task_commit_before_engine(self):
        m=load('prepare_swe_source.py');t=self.task()
        with tempfile.TemporaryDirectory()as d:
            p=Path(d)/'images.json';p.with_name(p.name+'.partial').write_text(json.dumps({'source':'changed','images':{}}))
            with patch.object(m.subprocess,'run')as run,self.assertRaisesRegex(ValueError,'Partial'):m.prepare_images('swe_pro',[t],p,'docker',version='v2')
            run.assert_not_called()
    def test_v2_preserves_parquet_and_requires_full_task_set(self):
        m=load('prepare_swe_source.py')
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);raw=root/'raw';raw.mkdir();(root/'swe_pro').mkdir();m.__file__=str(root/'prepare.py')
            data=b'fixed original parquet bytes';(raw/'test.parquet').write_bytes(data)
            rows=[{'instance_id':f'instance_example__repo-{i}','repo':'example/repo','base_commit':'a'*40}for i in range(642)]
            manifest=''.join('f'*64+'  tasks/'+r['instance_id']+'/instruction.md\n'for r in rows)
            (raw/'official/v2').mkdir(parents=True);(raw/'official/v2/SHA256SUMS').write_text(manifest)
            entry={'path':'test.parquet','partition':'test','records':642,'size_bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}
            companion={'path':'official/v2/SHA256SUMS','size_bytes':len(manifest),'sha256':hashlib.sha256(manifest.encode()).hexdigest()}
            source={'files':[entry],'companions':[companion],'source_commit':'a'*40,'dataset_revision':'b'*40,'images':{r['instance_id']:self.task()['image']for r in rows},'splits':{'test':{'split':'test','subset':'','count':642}}}
            spec=root/'swe_pro/source-v2.json';spec.write_text(json.dumps(source))
            parquet=types.ModuleType('pyarrow.parquet');parquet.ParquetFile=lambda p:types.SimpleNamespace(iter_batches=lambda:[types.SimpleNamespace(to_pylist=lambda:rows)])
            arrow=types.ModuleType('pyarrow');arrow.parquet=parquet
            def images(name,tasks,p,*args):m.save_mapping(p,{t['sample_id']:{'image':t['image'],'repo_source_path':'/app'}for t in tasks})
            with patch.dict(sys.modules,{'pyarrow':arrow,'pyarrow.parquet':parquet}),patch.object(m,'prepare_images',side_effect=images)as prepare:
                m.prepare_raw(raw,'swe_pro','docker','v2');self.assertEqual((raw/'test.parquet').read_bytes(),data);self.assertFalse(list(raw.glob('*.jsonl')))
                self.assertEqual(json.loads((raw/'dataset.yaml').read_bytes())['splits'][0]['files'],['test.parquet'])
                binding=json.loads((raw/'image-bindings.json').read_bytes());self.assertEqual(len(binding['tasks']),642);self.assertEqual(binding['source_commit'],'a'*40)
                source['images'].pop(rows[0]['instance_id']);spec.write_text(json.dumps(source));prepare.reset_mock()
                with self.assertRaisesRegex(ValueError,'complete official 642'):m.prepare_raw(raw,'swe_pro','docker','v2')
                prepare.assert_not_called()
    def test_v2_manifest_declares_original_complete_fixed_sources(self):
        s=json.loads((ROOT/'examples/datasets/swe_pro/source-v2.json').read_bytes());self.assertEqual(s['files'][0]['records'],642);self.assertTrue(s['files'][0]['path'].endswith('.parquet'));self.assertEqual(len(s['images']),642)
        material=[p for p in s['companions']if p['path'].startswith('official/v2/')and not p['path'].endswith('/SHA256SUMS')];self.assertEqual(len(material),6436)
        self.assertEqual({p['path'].split('/')[3]for p in material if p['path'].startswith('official/v2/tasks/')},set(s['images']))
    def test_v2_selection_does_not_apply_to_other_datasets(self):
        for module,method,args in [('download.py','download',(Path('/unused'),'scitab','v2')),('prepare_swe_source.py','prepare_raw',(Path('/unused'),'swe_verified','docker','v2'))]:
            with self.assertRaisesRegex(ValueError,'only for SWE-Pro'):getattr(load(module),method)(*args)
if __name__=='__main__':unittest.main()
