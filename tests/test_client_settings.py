"""One connection source across installed commands, direct CLI and examples."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from uenv.bridge.client_settings import load_client_settings
from uenv.bridge.commands import main
from uenv.bridge.cli import main as run
from uenv.bridge.evaluation import evaluate_prepared

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_local as deploy


class ClientSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "client.yaml"
        self.config.write_text("server: http://localhost:19100\nhub: https://hub.example\n")

    def test_explicit_file_never_merges_environment_or_default(self):
        with patch.dict(os.environ, {"UENV_ENDPOINT": "http://wrong", "UENV_HUB_URL": "http://wrong"}), \
             patch("uenv.bridge.client_settings.default_config_path", side_effect=AssertionError):
            settings = load_client_settings(self.config)
            self.assertEqual(settings.server, "http://localhost:19100")
            self.assertEqual(settings.hub, "https://hub.example")
            for text in ("server: [", "server: http://other\n", "server: null\nhub: http://other\n", "[]", "server: a\nhub: b\nwork_dir: c\n"):
                self.config.write_text(text)
                with self.assertRaises(ValueError): load_client_settings(self.config)

    def test_missing_file_and_mixed_sources_fail_without_fallback(self):
        with self.assertRaises(ValueError): load_client_settings(self.root / "missing.yaml")
        with self.assertRaises(ValueError): load_client_settings(self.config, server="http://other")
        with self.assertRaises(ValueError): load_client_settings(server="http://other")
        self.assertEqual(load_client_settings(server="http://other", require_hub=False).server, "http://other")

    def test_installed_interpreter_uses_its_own_configuration(self):
        venv = self.root / "nondefault-install/release/venv"
        venv.mkdir(parents=True)
        (venv / "uenv-client.yaml").symlink_to(self.config)
        with patch("uenv.bridge.client_settings.sys.prefix", str(venv)):
            self.assertEqual(load_client_settings().hub, "https://hub.example")
            self.config.unlink()
            with self.assertRaises(ValueError): load_client_settings()

    def test_top_level_and_direct_commands_share_status_and_cancel(self):
        for entry, prefix in ((main, ["--config", str(self.config), "run"]), (run, ["--config", str(self.config)])):
            for action, method in (("--status", "run_status"), ("--cancel-run", "cancel_run")):
                instance=Mock();getattr(instance, method).return_value={"completed": 1}
                with patch("uenv.bridge.cli.UEnvClient") as client, redirect_stdout(io.StringIO()):
                    client.return_value.__enter__.return_value=instance
                    entry([*prefix, action, "run-id"])
                    client.assert_called_once_with("http://localhost:19100")
                    getattr(instance, method).assert_called_once_with("run-id")

    def test_export_uses_same_config_and_creates_output_parent(self):
        results=self.root/'results.jsonl';results.write_text('')
        output=self.root/'new-parent/archive'
        with patch('uenv.bridge.client.UEnvClient') as client, redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--config',str(self.config),'export','--results',str(results),'--output',str(output)]),0)
            client.assert_called_once_with('http://localhost:19100')
        self.assertEqual(json.loads((output/'index.json').read_text())['exit_code'],0)

    def test_management_rejects_submission_options(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            run(['--endpoint','http://server','--hub-endpoint','http://hub','--status','id'])
        self.assertEqual(error.exception.code,2)

    def test_evaluation_creates_parent_but_never_overwrites_results(self):
        client=Mock()
        client.iter_results.return_value=iter([{'execution_status':'completed','score':{'status':'ok','reward':0}}])
        prepared={'batch_id':'batch','run_spec':{'run_id':'run'},'episodes':[{'episode_id':'episode'}]}
        output=self.root/'nested/results.jsonl'
        result=evaluate_prepared(client,prepared,output=output)
        self.assertEqual(result['episodes'],1)
        original=output.read_bytes();client.reset_mock()
        with self.assertRaises(FileExistsError): evaluate_prepared(client,prepared,output=output)
        client.submit_prepared.assert_not_called()
        self.assertEqual(output.read_bytes(),original)


@unittest.skipUnless(sys.platform == 'linux', 'Installed Linux filesystem semantics')
class InstalledClientConfigurationTests(unittest.TestCase):
    def test_configuration_follows_active_generation_and_detects_edits(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary);release=home/'releases/version';(release/'venv').mkdir(parents=True)
            first=home/'generations/first';second=home/'generations/second'
            settings={'client':{'server':'http://server:19100','hub':'http://hub:19120'}}
            with patch.object(deploy,'load_configurations',return_value=({},{})):
                deploy.build_configuration(home,release,first,settings,{})
                deploy.switch_link(home/'config',first/'config')
                self.assertEqual((first/'config/client.yaml').stat().st_mode & 0o777,0o644)
                with patch('uenv.bridge.client_settings.sys.prefix',str(release/'venv')):
                    self.assertEqual(load_client_settings().server,'http://server:19100')
                    changed={'client':{'server':'http://new:19100','hub':'http://newhub:19120'}}
                    deploy.build_configuration(home,release,second,changed,{})
                    deploy.switch_link(home/'config',second/'config')
                    self.assertEqual(load_client_settings().hub,'http://newhub:19120')
                    deploy.switch_link(home/'config',first/'config')
                    self.assertEqual(load_client_settings().hub,'http://hub:19120')
            state={'configuration_hashes':deploy.configuration_hashes(first)}
            (first/'config/client.yaml').write_text('server: http://user\nhub: http://hub\n')
            with self.assertRaisesRegex(ValueError,'User-modified'):deploy.check_configuration(state)

    def test_public_command_is_idempotent_and_preserves_other_installations(self):
        with tempfile.TemporaryDirectory() as temporary:
            home=Path(temporary)/'home';commands=Path(temporary)/'bin'
            with patch.object(deploy,'COMMAND_DIRECTORY',commands):
                deploy.publish_client_command(home)
                deploy.publish_client_command(home)
                self.assertEqual((commands/'uenv').readlink(),home/'current/bin/uenv')
                with self.assertRaisesRegex(ValueError,'Existing command retained'):
                    deploy.publish_client_command(Path(temporary)/'other')
                (commands/'uenv').unlink();(commands/'uenv').write_text('unrelated executable')
                with self.assertRaises(ValueError):deploy.publish_client_command(home)
                self.assertEqual((commands/'uenv').read_text(),'unrelated executable')


if __name__ == '__main__': unittest.main()
