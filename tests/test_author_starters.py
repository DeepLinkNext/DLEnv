"""Offline CLI starters and pre-sealing workspace identity resolution."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from uenv.bridge.commands import main
from uenv.bridge.gateway_hub import GatewayHubClient
from uenv.sdk.hub import HubClient
from uenv.sdk.package_release import verify_release


class AuthorStarterTests(unittest.TestCase):
    def test_current_directory_defaults_and_no_partial_overwrite(self):
        from uenv.sdk.scaffolding import initialize_project
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.run([sys.executable, '-c',
                'from uenv.bridge.commands import main; main(["init","dataset"])'],
                cwd=root, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(result.stdout)['directory'], str(root.resolve()))
            self.assertEqual((root/'data/source.jsonl').read_bytes(), b'')
            original = {p.relative_to(root):p.read_bytes() for p in root.rglob('*') if p.is_file()}
            with self.assertRaises(FileExistsError): initialize_project('dataset', root)
            self.assertEqual(original, {p.relative_to(root):p.read_bytes() for p in root.rglob('*') if p.is_file()})

    def test_each_installed_cli_starter_validates_and_builds_through_existing_sdk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for kind in ('dataset', 'agent', 'tools'):
                target = root/kind
                with patch('uenv.bridge.commands.load_client_settings', side_effect=AssertionError('offline init')), redirect_stdout(io.StringIO()):
                    main(['init', kind, str(target)])
                code = target/'code' if kind == 'dataset' else target
                # Fresh processes are required by the existing author module loader.
                subprocess.run([sys.executable, '-c',
                    'import sys; from uenv.bridge.commands import main; main(sys.argv[1:])',
                    'package', 'validate', str(code)], check=True, capture_output=True)
                release = root/(kind+'-release')
                result = subprocess.run([sys.executable, '-c',
                    'import json,sys; from uenv.sdk.package_release import build_release; '
                    'print(json.dumps(build_release(sys.argv[1],sys.argv[2],package_id=sys.argv[3])))',
                    str(code), str(release), 'workspaces/test/'+kind], check=True, capture_output=True, text=True)
                component = json.loads(result.stdout)
                manifest, _, _, _ = verify_release(release, component)
                self.assertEqual(manifest['id'], 'workspaces/test/'+kind)
                self.assertIn('id: my-', (code/('package.yaml' if kind == 'dataset' else kind+'.yaml')).read_text())
                for tool in manifest['provided_tools']:
                    self.assertTrue(tool['implementation']['id'].startswith(component['id']+'/tools/'))
                for schema in manifest['schemas']:
                    contents = json.loads((release/schema['uri']).read_bytes())
                    if '$id' in contents and not contents['$id'].startswith('uenv://schemas/vnext/'):
                        self.assertIn(component['id'], contents['$id'])

    def test_platform_short_names_and_explicit_foreign_ids(self):
        gateway = Mock(origin='https://platform.example', request=Mock(return_value={'namespace':'workspaces/alice/'}))
        hub = GatewayHubClient(gateway)
        self.assertEqual(hub.publication_id('my-agent'), 'workspaces/alice/my-agent')
        self.assertEqual(hub.publication_id('agents/custom'), 'workspaces/alice/agents/custom')
        self.assertEqual(hub.publication_id('workspaces/alice/my-agent'), 'workspaces/alice/my-agent')
        with self.assertRaisesRegex(ValueError, 'HUB_NAMESPACE_REQUIRED'):
            hub.publication_id('workspaces/bob/my-agent')
        gateway.request.assert_called_with('/hub/namespace')
        self.assertEqual(HubClient('http://standalone.example').publication_id('agents/custom'), 'agents/custom')


if __name__ == '__main__': unittest.main()
