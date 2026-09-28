"""User-facing deployment entry points reuse installation and health policy."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deploy.installer.node as deploy


from deploy.installer import cli as installer_cli
from uenv.bridge.commands import main


@unittest.skipUnless(sys.platform == 'linux', 'Linux installer')
class InstallationEntry(unittest.TestCase):
    def test_shell_uses_bundled_python_even_with_unusable_host_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copy2(ROOT / 'install.sh', root)
            python = root / 'runtime/python/bin/python3'
            python.parent.mkdir(parents=True)
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            python.chmod(0o755)
            result = subprocess.run(['bash', root / 'install.sh', '--plan'],
                env={**os.environ, 'UENV_INSTALL_PYTHON': '/does/not/exist'},
                capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), ['-E', '-s', '-B', str(root / 'deploy/installer/cli.py'), '--plan'])
            python.unlink()
            (root / 'deployment.json').write_text('{}')
            result = subprocess.run(['bash', root / 'install.sh'], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('bundled Python is missing', result.stderr)

    def test_bridge_rejects_deployment_status_without_launching_installer(self):
        with patch('subprocess.run') as run, contextlib.redirect_stderr(io.StringIO()), \
             self.assertRaises(SystemExit) as error:
            main(['status'])
        self.assertEqual(error.exception.code, 2)
        run.assert_not_called()

    def test_check_has_readable_output_and_optional_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary)
            state={'format':1, 'home':str(home), 'settings':{'mode':'local', 'hub_endpoint':'',
                'config_dir':None}, 'active':{'release':str(home/'release')},
                'units':{'hub':'hub', 'server':'server', 'worker':'worker'}}
            (home/'deployment-state.json').write_text(json.dumps(state))
            for options in ([], ['--json']):
                output=io.StringIO()
                with patch.object(deploy, 'check_services', return_value={'services':'passed','worker_registration':'passed'}) as check, contextlib.redirect_stdout(output):
                    installer_cli.main(['--prefix',str(home),'--action','check',*options])
                check.assert_called_once()
                if options:
                    self.assertEqual(json.loads(output.getvalue())['worker_registration'],'passed')
                else:
                    self.assertIn('Worker：就绪',output.getvalue())
                    self.assertIn('安装时',output.getvalue())

    def test_probe_resolves_candidate_launcher_before_current_link_exists(self):
        config={'components': {}, 'runtime':{'python':'current/venv/bin/python','platform_rootfs':'config/../rootfs',
            'process_profiles':{'tutorial':{'rootfs':'config/../rootfs','bubblewrap':'current/runtime/bin/bwrap'}}}}
        with patch.object(deploy,'load_configurations',return_value=({'worker':config},{})):
            result=json.loads(deploy.probe_configuration(Path('/opt/uenv'),Path('/opt/uenv/releases/new'),Path('/opt/uenv/generations/new'),{}))
        self.assertEqual(result['runtime']['process_profiles']['tutorial']['bubblewrap'],'/opt/uenv/releases/new/runtime/bin/bwrap')

    @contextlib.contextmanager
    def repeat_install_fixture(self, memory_gib=1, disk_gib=1):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, home = root / 'source', root / 'installed'
            (source / 'runtime').mkdir(parents=True)
            home.mkdir()
            (source / 'SHA256SUMS').write_text('fixture')
            with tarfile.open(source / 'runtime/rootfs.tar.gz', 'w:gz'):
                pass
            (source / 'deployment.json').write_text(json.dumps({'format': 1,
                'default_backend': 'process',
                'rootfs_sha256': deploy.file_digest(source / 'runtime/rootfs.tar.gz')}))
            launcher = source / 'bwrap'
            launcher.write_text('fixture')
            launcher.chmod(0o755)
            settings = {'mode': 'worker', 'hub_endpoint': '', 'config_dir': None, 'ports': {}, 'name': 'repeat', 'bubblewrap': str(launcher), 'worker_capacity': 1,
                'resource_capacity': {'cpu_cores': 1, 'memory_bytes': 4 * 2**30,
                                      'disk_bytes': 4 * 2**30}}
            release = home / 'releases' / deploy.file_digest(source / 'SHA256SUMS')[:20]
            state = {'format': 1, 'home': str(home), 'settings': settings,
                'current_step': 'complete', 'active': {'release': str(release),
                'settings': settings}, 'units': {}, 'unit_hashes': {}}
            read_text, is_dir = Path.read_text, Path.is_dir
            def read(path, *args, **kwargs):
                if str(path) == '/proc/meminfo':
                    return f'MemAvailable: {memory_gib * 1024**2} kB\n'
                if str(path) == '/sys/fs/cgroup/cgroup.controllers':
                    return 'cpu memory pids'
                return read_text(path, *args, **kwargs)
            with patch.object(deploy, 'validate_release'), patch.object(deploy, 'run'), \
                 patch.object(deploy, 'control_resources', return_value={'memory_bytes': 2**30}), \
                 patch.object(deploy, 'check_unit_origin'), \
                 patch.object(deploy, 'control_resources', return_value={'memory_bytes': 2**30}), \
                 patch.object(deploy, 'UNIT_DIRECTORY', root / 'units'), \
                 patch.object(Path, 'read_text', read), \
                 patch.object(Path, 'is_dir', lambda p: True if str(p) == '/run/systemd/system' else is_dir(p)), \
                 patch.object(deploy.shutil, 'disk_usage', return_value=SimpleNamespace(free=disk_gib * 2**30)):
                yield source, home, settings, state

    def test_completed_repeat_with_low_free_resources_only_checks_health(self):
        with self.repeat_install_fixture() as (source, home, settings, state):
            with patch.object(deploy, 'install_program') as install, \
                 patch.object(deploy, 'check_services', return_value={'services': 'passed'}) as health:
                deploy.preflight(source, home, settings, state)
                deploy.deploy(source, home, settings, state, 'install')
            install.assert_not_called()
            health.assert_called_once_with(home, state)
            self.assertEqual(json.loads((home / 'report.json').read_text())['services'], 'passed')
            self.assertEqual(state['current_step'], 'complete')

    def test_new_or_incomplete_install_and_maintenance_keep_resource_checks(self):
        for memory, disk, message in ((1, 16, 'Available memory'), (8, 1, 'Insufficient free space')):
            for kind in ('new', 'incomplete', 'upgrade'):
                with self.subTest(kind=kind, memory=memory, disk=disk), \
                     self.repeat_install_fixture(memory, disk) as (source, home, settings, state):
                    action = 'install'
                    if kind == 'new':
                        state = None
                    elif kind == 'incomplete':
                        state['current_step'] = 'programs'
                    else:
                        action = kind
                    with self.assertRaisesRegex(ValueError, message):
                        deploy.preflight(source, home, settings, state, action)

    def test_repeated_install_rejects_different_identity_before_capacity_checks(self):
        for changed in ('release', 'settings'):
            with self.subTest(changed=changed), self.repeat_install_fixture() as (source, home, settings, state):
                state['active'] = json.loads(json.dumps(state['active']))
                if changed == 'release':
                    state['active']['release'] = str(home / 'releases/other')
                else:
                    state['active']['settings']['name'] = 'other'
                with self.assertRaisesRegex(ValueError, 'Existing deployment differs'):
                    deploy.preflight(source, home, settings, state)

    def test_repeated_install_still_rejects_modified_configuration_and_unhealthy_services(self):
        with self.repeat_install_fixture() as (source, home, settings, state):
            config = home / 'worker.yaml'
            config.write_text('listen: 127.0.0.1:19110\ncomponents: {}\n')
            state['configuration_hashes'] = {str(config): deploy.file_digest(config)}
            config.write_text('listen: 127.0.0.1:19111\ncomponents: {}\n')
            with self.assertRaisesRegex(ValueError, 'User-modified configuration retained'):
                deploy.preflight(source, home, settings, state)
            config.write_text('listen: 127.0.0.1:19110\ncomponents: {}\n')
            deploy.preflight(source, home, settings, state)
            with patch.object(deploy, 'check_services', side_effect=ValueError('unhealthy')), \
                 patch.object(deploy, 'install_program') as install:
                with self.assertRaisesRegex(ValueError, 'unhealthy'):
                    deploy.deploy(source, home, settings, state, 'install')
                install.assert_not_called()

    def test_uninstall_reexec_preserves_relative_configuration_after_changing_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'custom-install'
            runtime = home / 'releases/version/runtime/python'
            interpreter = runtime / 'bin/python3'
            interpreter.parent.mkdir(parents=True)
            interpreter.write_text('owned interpreter')
            caller = root
            (caller / 'relative config').mkdir(parents=True)
            state = {'format': 1, 'home': str(home), 'settings': {'mode': 'local',
                'hub_endpoint': '', 'config_dir': None},
                'active': {'release': str(home / 'releases/version')}, 'units': {}, 'unit_hashes': {}}
            (home / 'deployment-state.json').write_text(json.dumps(state))
            scratch = root / 'uninstaller'
            scratch.mkdir()
            original = Path.cwd()
            try:
                os.chdir(caller)
                with patch('sys.executable', str(interpreter)), patch('sys.base_prefix', str(runtime)), \
                     patch.object(deploy.tempfile, 'mkdtemp', return_value=str(scratch)), \
                     patch.object(deploy.os, 'execv', side_effect=OSError('capture child')) as launch, \
                     patch.object(deploy, 'check_units'), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(OSError, 'capture child'):
                        installer_cli.main(['--prefix', 'custom-install', '--action', 'uninstall',
                                     '--config-dir', 'relative config', '--yes'])
                self.assertEqual(Path.cwd(), scratch.parent)
                child_args = launch.call_args.args[1][5:]
                self.assertEqual(child_args, ['--action', 'uninstall', '--prefix', str(home),
                    '--yes', '--config-dir', str(caller / 'relative config')])
                # Parse and execute the actual forwarded arguments in the new cwd.
                with patch.object(deploy, 'check_units'), patch.object(deploy, 'relocate_uninstaller'), \
                     patch.object(deploy, 'quiesce'), patch.object(deploy, 'backup_state', return_value='backup'), \
                     patch.object(deploy, 'run'), patch.object(deploy, 'remove_owned_programs') as remove, \
                     contextlib.redirect_stdout(io.StringIO()):
                    installer_cli.main(child_args)
                self.assertEqual(remove.call_count, 2)
                self.assertEqual(remove.call_args.args[0], home)
                self.assertTrue(json.loads((home / 'deployment-state.json').read_text())['uninstalled'])
                self.assertFalse(scratch.exists())
                self.assertTrue(interpreter.is_file())
            finally:
                os.chdir(original)

    def test_uninstall_relocation_failure_keeps_installation_and_removes_scratch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            home=root/'install'
            runtime=home/'releases/version/runtime/python'
            interpreter=runtime/'bin/python3'
            interpreter.parent.mkdir(parents=True)
            interpreter.write_text('owned interpreter')
            scratch=root/'uninstaller'
            scratch.mkdir()
            with patch('sys.executable',str(interpreter)), patch('sys.base_prefix',str(runtime)), \
                 patch.object(deploy.tempfile,'mkdtemp',return_value=str(scratch)), patch.object(deploy.os,'chdir'), \
                 patch.object(deploy.os,'execv',side_effect=OSError('cannot launch')) as launch:
                with self.assertRaisesRegex(OSError,'cannot launch'):
                    deploy.relocate_uninstaller(home)
            self.assertTrue(interpreter.is_file())
            self.assertFalse(scratch.exists())
            self.assertEqual(launch.call_args.args[1][-3:],['--prefix',str(home),'--yes'])


if __name__ == '__main__':
    unittest.main()
