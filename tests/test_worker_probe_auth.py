import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from deploy.installer import node

class WorkerProbeAuthTests(unittest.TestCase):
    def test_probe_inherits_formal_role_auth_and_ca(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory);generation=home/'generations/g';(generation/'tls/worker').mkdir(parents=True);(generation/'tls/worker/ca.crt').write_text('public ca')
            settings={'name':'test','registry_auth':{'docker_config':str(home/'registry')},'service_auth':{'worker':str(home/'worker-auth.json')}}
            completed=mock.Mock(stdout='{}')
            with mock.patch.object(node,'load_configurations',return_value=({'worker':{'runtime':{'session_directory':'state/worker/session'}}},None)),mock.patch.object(node,'probe_configuration',return_value='{}'),mock.patch.object(node,'control_resources',return_value={}),mock.patch.object(node,'worker_startup_timeout',return_value=60),mock.patch.object(node,'run',return_value=completed) as run,mock.patch.object(node,'write_json'):
                node.prepare_worker(home,home/'release',generation,settings)
            argv=run.call_args.args[0]
            self.assertIn('--setenv=UENV_SERVICE_AUTH_FILE='+str(home/'worker-auth.json'),argv)
            self.assertIn('--setenv=UENV_CA_CERT='+str(generation/'tls/worker/ca.crt'),argv)
            self.assertIn('--setenv=DOCKER_CONFIG='+str(home/'registry'),argv)
            self.assertIn('--probe-runtime',argv)

    def test_unconfigured_auth_does_not_inherit_parent_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory);generation=home/'g';generation.mkdir();settings={'name':'test'}
            with mock.patch.dict(node.os.environ,{'UENV_SERVICE_AUTH_FILE':'/unrelated/private.json'}),mock.patch.object(node,'load_configurations',return_value=({'worker':{'runtime':{'session_directory':'state/worker/session'}}},None)),mock.patch.object(node,'probe_configuration',return_value='{}'),mock.patch.object(node,'control_resources',return_value={}),mock.patch.object(node,'worker_startup_timeout',return_value=60),mock.patch.object(node,'run',return_value=mock.Mock(stdout='{}')) as run,mock.patch.object(node,'write_json'):
                node.prepare_worker(home,home/'release',generation,settings)
            self.assertFalse(any(str(x).startswith('--setenv=UENV_SERVICE_AUTH_FILE=') for x in run.call_args.args[0]))
if __name__=='__main__':unittest.main()
