import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock
from deploy.installer import release, node


class ProgramAccessTests(unittest.TestCase):
    def fixture(self, root):
        prefix = root / 'release'
        prefix.mkdir(mode=0o700)
        files = {'bin/uenv-server': b'executable', 'deploy/installer/public.py': b'public'}
        for name, raw in files.items():
            p = prefix / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            p.chmod(0o755 if name.startswith('bin/') else 0o600)
        manifest = ''.join(hashlib.sha256(raw).hexdigest()+'  '+name+'\n' for name, raw in files.items())
        # The existing installer does not install this build-only audit record.
        manifest += hashlib.sha256(b'build record').hexdigest()+'  role-wheel-compatibility.json\n'
        (prefix/'SHA256SUMS').write_text(manifest)
        identity = hashlib.sha256(manifest.encode()).hexdigest()
        (prefix/'.INSTALL_SOURCE').write_text(identity)
        (prefix/'.INSTALL_SOURCE').chmod(0o600)
        p = prefix/'venv/lib/public.py'
        p.parent.mkdir(parents=True)
        p.write_bytes(b'generated public SDK')
        p.chmod(0o600)
        private = prefix/'credentials/private.json'
        private.parent.mkdir(mode=0o700)
        private.write_bytes(b'not program data')
        private.chmod(0o600)
        for p in prefix.rglob('*'):
            if p.is_dir(): p.chmod(0o700)
        return prefix, identity

    def test_restrictive_umask_and_idempotence(self):
        with tempfile.TemporaryDirectory() as raw:
            old = os.umask(0o077)
            try:
                prefix, identity = self.fixture(Path(raw))
                report = release.prepare_program_access(prefix, identity)
            finally:
                os.umask(old)
            self.assertEqual(report['verified_program_files'], 2)
            self.assertEqual(report['build_only_manifest_files'], 1)
            self.assertEqual(stat.S_IMODE(prefix.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((prefix/'venv/lib').stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((prefix/'venv/lib/public.py').stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((prefix/'credentials').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((prefix/'credentials/private.json').stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((prefix/'.INSTALL_SOURCE').stat().st_mode), 0o600)
            again = release.prepare_program_access(prefix, identity)
            self.assertEqual((again['directory_mode_changes'], again['file_mode_changes']), (0, 0))

    def test_plan_is_readonly(self):
        with tempfile.TemporaryDirectory() as raw:
            prefix, identity = self.fixture(Path(raw))
            before = {str(p): stat.S_IMODE(p.stat().st_mode) for p in [prefix, *prefix.rglob('*')]}
            result = release.prepare_program_access(prefix, identity, apply=False)
            self.assertFalse(result['applied'])
            self.assertGreater(result['directory_mode_changes'], 0)
            self.assertEqual(before, {str(p): stat.S_IMODE(p.stat().st_mode) for p in [prefix, *prefix.rglob('*')]})

    def test_identity_mismatch_rejected_before_permissions(self):
        with tempfile.TemporaryDirectory() as raw:
            prefix, identity = self.fixture(Path(raw))
            with self.assertRaisesRegex(ValueError, 'identity differs'):
                release.prepare_program_access(prefix, '0'*64)
            self.assertEqual(stat.S_IMODE(prefix.stat().st_mode), 0o700)

    def test_modified_payload_rejected_before_permissions(self):
        with tempfile.TemporaryDirectory() as raw:
            prefix, identity = self.fixture(Path(raw))
            (prefix/'bin/uenv-server').write_bytes(b'modified')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                release.prepare_program_access(prefix, identity)
            self.assertEqual(stat.S_IMODE(prefix.stat().st_mode), 0o700)

    def test_symlinks_never_change_external_permissions(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw);prefix, identity = self.fixture(root)
            outside = root/'private';outside.write_bytes(b'private');outside.chmod(0o600)
            p = prefix/'bin/uenv-server';p.unlink();p.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'path differs'):
                release.prepare_program_access(prefix, identity)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o600)
            p.unlink();p.write_bytes(b'executable');p.chmod(0o755)
            (prefix/'venv/external').symlink_to(outside)
            release.prepare_program_access(prefix, identity)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o600)

    def test_editable_configuration_stays_private_and_unchanged(self):
        with tempfile.TemporaryDirectory() as raw:
            prefix, identity = self.fixture(Path(raw))
            cfg = prefix/'deploy/config/server.yaml'
            cfg.parent.mkdir(mode=0o700)
            cfg.write_bytes(b'private: changed-by-user')
            cfg.chmod(0o600)
            manifest = prefix/'SHA256SUMS'
            manifest.write_text(manifest.read_text()+hashlib.sha256(b'original template').hexdigest()+'  deploy/config/server.yaml\n')
            identity = hashlib.sha256(manifest.read_bytes()).hexdigest()
            (prefix/'.INSTALL_SOURCE').write_text(identity)
            result = release.prepare_program_access(prefix, identity)
            self.assertEqual(result['editable_configuration_files_preserved'], 1)
            self.assertEqual(cfg.read_bytes(), b'private: changed-by-user')
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(cfg.parent.stat().st_mode), 0o700)

    def test_program_install_calls_owner_under_private_umask(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw);source, identity = self.fixture(root)
            # Generated files are created by the external venv/pip operation.
            for name in release.PROGRAM_REQUIRED_TREES:
                (source/name).mkdir(exist_ok=True)
            target = root/'installed'
            def create(path):
                p = Path(path)/'venv-placeholder'
                p.parent.mkdir(exist_ok=True)
                (p.parent/'lib').mkdir()
                (p.parent/'lib/sdk.py').write_bytes(b'public SDK')
            old = os.umask(0o077)
            try:
                with mock.patch.object(release, 'validate_release', return_value=[]), mock.patch.object(release.venv, 'EnvBuilder') as builder, mock.patch.object(release.subprocess, 'run'):
                    builder.return_value.create.side_effect = create
                    release.main(['--bundle', str(source), '--prefix', str(target)])
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((target/'venv/lib/sdk.py').stat().st_mode), 0o644)
            self.assertTrue((target/'INSTALLATION_COMPLETE').is_file())


class GenerationAccessTests(unittest.TestCase):
    def fixture(self, root):
        home = root/'home'
        generation = home/'generations'/'release-generation'
        for directory in [generation/'config', generation/'tls/server', home/'releases', home/'state/server', home/'credentials']:
            directory.mkdir(parents=True, exist_ok=True)
        for p in home.rglob('*'):
            if p.is_dir(): p.chmod(0o700)
        home.chmod(0o700)
        for p in [generation/'config/server.yaml', generation/'tls/server/private-key.pem', home/'state/server/private', home/'credentials/private']:
            p.write_bytes(b'private role input')
            p.chmod(0o600)
        return home, generation, node.configuration_hashes(generation)

    def test_only_verified_shared_ancestors_gain_traverse(self):
        with tempfile.TemporaryDirectory() as raw:
            home, generation, hashes = self.fixture(Path(raw))
            home.chmod(0o755)
            private = generation/'tls/server/private-key.pem'
            owner = (private.stat().st_uid, private.stat().st_gid)
            report = node.prepare_generation_access(home, generation, hashes)
            self.assertTrue(report['private_files_unchanged'])
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(generation.stat().st_mode), 0o711)
            self.assertEqual(stat.S_IMODE((generation/'config').stat().st_mode), 0o711)
            self.assertEqual(stat.S_IMODE((generation/'tls').stat().st_mode), 0o711)
            self.assertEqual(stat.S_IMODE((generation/'tls/server').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
            self.assertEqual((private.stat().st_uid, private.stat().st_gid), owner)
            self.assertEqual(stat.S_IMODE((home/'state/server').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((home/'credentials').stat().st_mode), 0o700)
            self.assertEqual(node.prepare_generation_access(home, generation, hashes)['ancestor_mode_changes'], 0)

    def test_plan_preserves_private_modes(self):
        with tempfile.TemporaryDirectory() as raw:
            home, generation, hashes = self.fixture(Path(raw))
            before = {str(p): stat.S_IMODE(p.stat().st_mode) for p in [home, *home.rglob('*')]}
            self.assertFalse(node.prepare_generation_access(home, generation, hashes, apply=False)['applied'])
            self.assertEqual(before, {str(p): stat.S_IMODE(p.stat().st_mode) for p in [home, *home.rglob('*')]})

    def test_changed_configuration_or_symlink_cannot_gain_permissions(self):
        with tempfile.TemporaryDirectory() as raw:
            home, generation, hashes = self.fixture(Path(raw))
            p = generation/'config/server.yaml'
            p.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                node.prepare_generation_access(home, generation, hashes)
            self.assertEqual(stat.S_IMODE(generation.stat().st_mode), 0o700)
            p.unlink();p.symlink_to(home/'credentials/private')
            with self.assertRaisesRegex(ValueError, 'unsafe path'):
                node.prepare_generation_access(home, generation, hashes)
            self.assertEqual(stat.S_IMODE((home/'credentials/private').stat().st_mode), 0o600)

    def test_configuration_owner_handles_private_umask(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw);home = root/'home';generation = home/'generations'/'new';release_dir = home/'releases'/'new';source = root/'source'
            source.mkdir();release_dir.mkdir(parents=True)
            payload = b'private role configuration'
            (source/'server.yaml').write_bytes(payload)
            configs = {'server': {'metadata': {'hub': {'cache': 'state/server/cache'}}, 'database': 'state/server/server.db', 'files': 'state/server/files'}}
            hashes = {'server.yaml': hashlib.sha256(payload).hexdigest()}
            old = os.umask(0o077)
            try:
                with mock.patch.object(node, 'load_configurations', return_value=(configs, hashes)), mock.patch.object(node, 'configuration_directory', return_value=source):
                    node.build_configuration(home, release_dir, generation, {'mode': 'local'}, {'server': (os.getuid(), os.getgid())})
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE(generation.stat().st_mode), 0o711)
            self.assertEqual(stat.S_IMODE((generation/'config/server.yaml').stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((home/'state/server').stat().st_mode), 0o700)


if __name__ == '__main__':
    unittest.main()
