"""Exercise the coordinator's node interface across an actual interpreter boundary."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.installer import cluster, node, operations


class ProcessConnection:
    def run(self, command, *, root=False, input=None, timeout=30):
        return subprocess.run(command, input=input, capture_output=True, text=True,
                              check=True, timeout=timeout).stdout


class NodeOperationsTests(unittest.TestCase):
    def test_coordinator_reads_interrupted_node_without_service_or_sdk_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / 'node'
            release = home / 'current'
            shutil.copytree(ROOT / 'deploy', release / 'deploy',
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            (release / 'venv/bin').mkdir(parents=True)
            (release / 'venv/bin/python').symlink_to(sys.executable)
            pending = {'backup': str(home / 'backup')}
            (home / 'deployment-state.json').write_text(json.dumps({'configuration_update': pending}))
            installed = SimpleNamespace(install_dir=str(home))
            self.assertEqual(cluster.installed_node(ProcessConnection(), installed),
                             {'configuration_update': pending})

    def test_uninstalled_node_is_reported_without_creating_a_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / 'missing'
            self.assertIsNone(cluster.installed_node(ProcessConnection(), SimpleNamespace(install_dir=str(home))))
            self.assertFalse(home.exists())

    def test_configuration_operation_preserves_preflight_and_coordination_flags(self):
        request = {'expected': {'worker': {'capacity': 1}}, 'desired': {'worker': {'capacity': 2}},
                   'check_only': True, 'worker_paused': False}
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
             patch.object(node, 'update_configuration', return_value={'changed': ['worker']}) as update, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            operations.main(['configure', '--prefix', temporary])
            update.assert_called_once_with(Path(temporary), **request)
            self.assertEqual(json.loads(output.getvalue()), {'changed': ['worker']})

    def test_content_invokes_the_owned_old_release_when_maintaining_a_rollback_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            release = Path(temporary)
            legacy = release / 'scripts/deployment_content.py'
            legacy.parent.mkdir()
            legacy.write_text('import json,sys\nprint(json.dumps({"entry":"old","request":json.load(sys.stdin)}))\n')
            self.assertEqual(node.content(release, 'health', {'value': 1}),
                             {'entry': 'old', 'request': {'value': 1}})
            current = release / 'deploy/installer/content.py'
            current.parent.mkdir(parents=True)
            current.write_text('import json,sys\nprint(json.dumps({"entry":"new","request":json.load(sys.stdin)}))\n')
            self.assertEqual(node.content(release, 'health', {'value': 2}),
                             {'entry': 'new', 'request': {'value': 2}})




class AdditiveProfileOperationsTests(unittest.TestCase):
    def setUp(self):
        p=patch.object(node,"safe_home",lambda value:Path(value));p.start();self.addCleanup(p.stop)
    def test_profile_cli_forwards_explicit_mode(self):
        request={'expected':{},'desired':{},'check_only':True,'worker_paused':True}
        with patch.object(sys,'stdin',io.StringIO(json.dumps(request))),patch.object(node,'update_configuration',return_value={'changed':['worker']}) as update,contextlib.redirect_stdout(io.StringIO()):
            operations.main(['profile-add','--prefix',str(ROOT/'fixture-home')])
        update.assert_called_once_with(ROOT/'fixture-home',additive_process_profile=True,**request)
    def test_ordinary_cli_cannot_smuggle_profile_mode(self):
        with patch.object(sys,'stdin',io.StringIO(json.dumps({'additive_process_profile':True}))),self.assertRaisesRegex(ValueError,'EXPLICIT_OPERATION'):
            operations.main(['configure','--prefix',str(ROOT/'fixture-home')])
    def test_shared_dispatcher_preserves_default_and_selects_new_owner(self):
        class Connection:
            def __init__(self):self.calls=[]
            def run(self,cmd,**kw):self.calls.append((cmd,kw));return '{}'
        c=Connection();n=SimpleNamespace(install_dir='/owned/home')
        cluster.node_operation(c,n,'inspect');self.assertEqual(c.calls[-1][0][3],'/owned/home/current/deploy/installer/operations.py')
        cluster.add_node_process_profile(c,n,{}, {},management_root='/owned/manager-new',check_only=True,worker_paused=True)
        self.assertEqual(c.calls[-1][0][3],'/owned/manager-new/deploy/installer/operations.py')
        self.assertEqual(c.calls[-1][0][4],'profile-add')

if __name__ == "__main__":
    unittest.main()
