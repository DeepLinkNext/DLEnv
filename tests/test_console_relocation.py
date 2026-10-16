"""Local program relocation preserves management targets and pending intents."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from uenv.bridge.web import main
from uenv.bridge.web_state import SubmissionJournal


class ConsoleRelocationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.old = self.identity('old')
        self.new = self.identity('new')
        self.journal = SubmissionJournal(self.state, 'http://server:5000')
        self.journal.bind_management(self.old)

    def tearDown(self):
        if self.journal:
            self.journal.close()
        self.temp.cleanup()

    def identity(self, directory):
        release = self.root / directory
        release.mkdir()
        python = release / 'python'
        python.write_text('#!/bin/sh\nexit 0\n')
        python.chmod(0o700)
        return {'hub': 'https://hub:8090', 'settings': {
            'publication_enabled': True, 'release_directory': str(release),
            'deployment_python': str(python), 'training': {
                'python': str(python), 'ray_endpoint': 'http://ray:8265',
                'shared_directory': str(self.root / 'jobs')}}}

    def test_relocates_local_programs_and_keeps_history(self):
        self.journal.begin('submission-1', 'fingerprint', 'Historical run')
        self.journal.failed('submission-1', 'EXPECTED_FAILURE')
        self.journal.relocate_management(self.old, self.new)
        self.journal.bind_management(self.new)
        with self.assertRaises(ValueError):
            self.journal.bind_management(self.old)
        self.assertEqual(self.journal.get('submission-1')['name'], 'Historical run')
        self.assertEqual(self.journal._db.execute('SELECT previous,replacement FROM management_relocations').fetchone()[0], json.dumps(self.old, sort_keys=True))

    def test_refuses_changed_targets_or_stale_expected_binding(self):
        for field in ('ray_endpoint', 'shared_directory'):
            candidate = copy.deepcopy(self.new)
            candidate['settings']['training'][field] += '-other'
            with self.assertRaisesRegex(ValueError, 'TARGET_CHANGED'):
                self.journal.relocate_management(self.old, candidate)
        candidate = copy.deepcopy(self.new)
        candidate['hub'] = 'https://other-hub:8090'
        with self.assertRaisesRegex(ValueError, 'TARGET_CHANGED'):
            self.journal.relocate_management(self.old, candidate)
        with self.assertRaisesRegex(ValueError, 'BINDING_CHANGED'):
            self.journal.relocate_management(self.new, self.old)
        self.journal.bind_management(self.old)

    def test_refuses_missing_program(self):
        Path(self.new['settings']['deployment_python']).unlink()
        with self.assertRaisesRegex(ValueError, 'PATH_INVALID'):
            self.journal.relocate_management(self.old, self.new)

    def test_first_cluster_attachment_keeps_server_hub_and_history(self):
        topology = self.root / 'cluster.yaml'
        topology.write_text('name: existing')
        self.new['settings']['cluster_config'] = str(topology)
        targets = {'server': 'http://server:5000', 'hub': 'https://hub:8090',
                   'workers': [{'worker_id': 'existing-worker'}]}
        with self.assertRaisesRegex(ValueError, 'TARGET_CHANGED'):
            self.journal.relocate_management(self.old, self.new)
        with self.assertRaisesRegex(ValueError, 'TARGET_CHANGED'):
            self.journal.relocate_management(self.old, self.new,
                cluster_targets={**targets, 'server': 'http://other:5000'})
        with self.assertRaisesRegex(ValueError, 'ATTACHMENT_INVALID'):
            self.journal.relocate_management(self.old, self.new,
                cluster_targets={**targets, 'hub': 'https://other:8090'})
        self.journal.bind_management(self.old)
        self.journal.begin('old-run-001', 'fp', 'Preserved')
        self.journal.failed('old-run-001', 'FAILED')
        self.journal.relocate_management(self.old, self.new, cluster_targets=targets)
        self.journal.bind_management(self.new)
        self.assertEqual(self.journal.get('old-run-001')['name'], 'Preserved')
        with self.assertRaisesRegex(ValueError, 'ATTACHMENT_INVALID'):
            self.journal.relocate_management(self.new, self.new, cluster_targets=targets)

    def test_refuses_running_console(self):
        with self.assertRaises(BlockingIOError):
            SubmissionJournal(self.state, 'http://server:5000', recover_interrupted=False)

    def test_offline_open_does_not_recover_pending_intents(self):
        self.journal.begin('submission-1', 'fingerprint', 'Pending')
        self.journal.begin_operation('operation-1', 'training', 'fp', {})
        self.journal.close()
        self.journal = SubmissionJournal(self.state, 'http://server:5000', recover_interrupted=False)
        with self.assertRaisesRegex(ValueError, 'BUSY'):
            self.journal.relocate_management(self.old, self.new)
        self.assertEqual(self.journal.get('submission-1')['state'], 'preparing')
        self.assertEqual(self.journal.get_operation('operation-1')['state'], 'running')
        self.journal.bind_management(self.old)

    def test_refuses_unfinished_window(self):
        self.journal.begin('submission-1', 'fingerprint', 'Pending window')
        self.journal.save_window('submission-1', {'run_spec': {'run_id': 'run-1'}}, 16)
        with self.assertRaisesRegex(ValueError, 'BUSY'):
            self.journal.relocate_management(self.old, self.new)

    def test_cli_relocates_without_starting_web(self):
        import yaml
        old_config, new_config = self.root / 'old.yaml', self.root / 'new.yaml'
        old_config.write_text(yaml.safe_dump(self.old['settings']))
        new_config.write_text(yaml.safe_dump(self.new['settings']))
        self.journal.close()
        self.journal = None
        with patch('uenv.bridge.web.web.run_app') as run:
            main(['--endpoint', 'http://server:5000', '--hub', 'https://hub:8090',
                  '--state-dir', str(self.state), '--console-config', str(new_config),
                  '--relocate-console-from', str(old_config)])
            run.assert_not_called()
        self.journal = SubmissionJournal(self.state, 'http://server:5000')
        self.journal.bind_management(self.new)


if __name__ == '__main__':
    unittest.main()
