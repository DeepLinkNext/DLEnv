"""Adoption writes the normal journal; credential delivery keeps its owner checks."""
import hashlib,json,os,subprocess,tempfile,unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch
from deploy.installer import node
from deploy.installer.release_files import write_checksums,file_digest


class AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.home=self.root/'worker';self.release=self.root/'release';self.units=self.root/'units'
        self.unit='uenv-existing-worker.service';self.pid=765432
        for p in (self.home/'config',self.home/'credentials',self.home/'tls/worker',self.release/'bin',self.units):p.mkdir(parents=True,exist_ok=True)
        (self.release/'bin/uenv-worker').write_text('binary');write_checksums(self.release)
        (self.release/'.INSTALL_SOURCE').write_text(file_digest(self.release/'SHA256SUMS'))
        (self.release/'INSTALLATION_COMPLETE').write_text('installed')
        (self.home/'current').symlink_to(self.release,target_is_directory=True)
        (self.home/'tls/worker/ca.crt').write_text('ca')
        self.config={'worker_id':'original-worker','hub':{'endpoint':'https://hub'},'runtime':{'model_credentials_file':'credentials/models.json'}}
        (self.home/'config/worker.yaml').write_text(json.dumps(self.config))
        self.store=self.home/'credentials/models.json';self.store.write_text('{"previous":"original"}');self.store.chmod(0o600)
        self.env={'UENV_INSTALL_ROOT':str(self.home),'UENV_CA_CERT':str(self.home/'tls/worker/ca.crt')}
        self.command=[str(self.release/'bin/uenv-worker'),'--config',str(self.home/'config/worker.yaml'),'--delegate-cgroup','{}']
        (self.units/self.unit).write_text('[Service]\nUser=root\nKillMode=mixed\nTimeoutStopSec=infinity\n'+''.join('Environment='+k+'='+v+'\n' for k,v in self.env.items())+'ExecStart='+' '.join(self.command)+'\n')
        self.expected={'unit_sha256':file_digest(self.units/self.unit),'config_sha256':file_digest(self.home/'config/worker.yaml'),'release_sha256':file_digest(self.release/'SHA256SUMS'),'worker_id':'original-worker'}
        original_read=Path.read_bytes;original_resolve=Path.resolve
        def read(p):
            if str(p)==f'/proc/{self.pid}/cmdline':return '\0'.join(self.command).encode()+b'\0'
            if str(p)==f'/proc/{self.pid}/environ':return b'\0'.join((k+'='+v).encode() for k,v in self.env.items())
            return original_read(p)
        def resolve(p,*a,**kw):
            if str(p)==f'/proc/{self.pid}/exe':return self.release/'bin/uenv-worker'
            return original_resolve(p,*a,**kw)
        def run(args,**kw):
            if args[:2]==['systemctl','show']:
                output=str(self.pid) if '--property=MainPID' in args else 'FragmentPath='+str(self.units/self.unit)+'\nDropInPaths=\n'
            else:output=''
            return subprocess.CompletedProcess(args,0,stdout=output)
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        for obj,name,value in [(node,'UNIT_DIRECTORY',self.units),(Path,'read_bytes',read),(Path,'resolve',resolve),(node,'run',run),(node.subprocess,'run',run)]:self.stack.enter_context(patch.object(obj,name,value))
        self.stack.enter_context(patch.object(node,'content',side_effect=lambda *a,**kw:{'worker':self.config}))
        self.stack.enter_context(patch.object(node,'configuration_settings'))

    def adopt(self,**kw):return node.adopt_worker(self.home,unit=self.unit,expected=self.expected,**kw)

    def test_plan_then_adopt_and_deliver_using_existing_interface(self):
        before=(self.home/'config/worker.yaml').read_bytes()
        self.assertFalse(self.adopt(check_only=True)['adopted']);self.assertFalse((self.home/'deployment-state.json').exists())
        result=self.adopt();self.assertEqual(result['pid'],self.pid);self.assertFalse(result['service_restarted'])
        node.register_model_credential(self.home,'console_relay','new-secret')
        self.assertEqual(json.loads(self.store.read_text()),{'previous':'original','console_relay':'new-secret'})
        self.assertEqual((self.home/'config/worker.yaml').read_bytes(),before)
        state=json.loads((self.home/'deployment-state.json').read_text());self.assertEqual(state['owned_releases'],[])
        with self.assertRaises(ValueError):self.adopt()
        (self.units/self.unit).write_text('changed')
        with self.assertRaises(ValueError):node.register_model_credential(self.home,'console_second','no')
        self.assertNotIn('console_second',json.loads(self.store.read_text()))

    def test_changed_inputs_or_process_refuse_ownership(self):
        (self.home/'config/worker.yaml').write_text('{}')
        with self.assertRaises(ValueError):self.adopt()
        self.assertFalse((self.home/'deployment-state.json').exists())
        (self.home/'config/worker.yaml').write_text(json.dumps(self.config))
        self.command[0]='/other/binary'
        with self.assertRaises(ValueError):self.adopt()
        self.assertFalse((self.home/'deployment-state.json').exists())

    def environment_file(self, text='UENV_GATEWAY_AUTH="private value"\n'):
        path=self.home/'credentials/gateway.env';path.write_text(text);path.chmod(0o600)
        unit=self.units/self.unit
        unit.write_text(unit.read_text()+f'EnvironmentFile=-{path}\n')
        self.expected['unit_sha256']=file_digest(unit)
        return path

    def test_private_environment_file_is_verified_and_retained_under_owner_checks(self):
        path=self.environment_file();self.env['UENV_GATEWAY_AUTH']='private value'
        self.assertFalse(self.adopt(check_only=True)['adopted'])
        self.adopt()
        state=json.loads((self.home/'deployment-state.json').read_text())
        self.assertEqual(state['configuration_hashes'][str(path)],file_digest(path))
        self.assertNotIn('private value',json.dumps(state))
        node.register_model_credential(self.home,'console_relay','new-secret')
        path.write_text('UENV_GATEWAY_AUTH=changed\n')
        with self.assertRaises(ValueError):node.register_model_credential(self.home,'console_second','no')
        self.assertNotIn('console_second',json.loads(self.store.read_text()))

    def test_environment_file_must_match_live_process_and_be_private(self):
        path=self.environment_file()
        with self.assertRaises(ValueError):self.adopt()
        self.assertFalse((self.home/'deployment-state.json').exists())
        self.env['UENV_GATEWAY_AUTH']='private value';path.chmod(0o644)
        with self.assertRaises(ValueError):self.adopt()
        self.assertFalse((self.home/'deployment-state.json').exists())

    def test_environment_file_symlink_or_complex_assignment_is_rejected(self):
        path=self.environment_file();self.env['UENV_GATEWAY_AUTH']='private value'
        other=self.root/'external.env';path.rename(other);path.symlink_to(other)
        with self.assertRaises(ValueError):self.adopt()
        path.unlink();path.write_text('UENV_GATEWAY_AUTH=unquoted spaces\n');path.chmod(0o600)
        with self.assertRaises(ValueError):self.adopt()


if __name__=='__main__':unittest.main()
