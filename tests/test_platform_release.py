"""Installer verification must reject tampering before touching an existing install."""

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
from deploy.installer.release_files import verify_checksums, write_checksums
from deploy.installer.release import release_directory, platform_wheels, main as install


class OptionalRolePublicationTests(unittest.TestCase):
    """Real offline pip/venv isolation; publication itself is a small test double."""

    def setUp(self):
        from tests.test_prepare_runtime_dependencies import write_test_wheel
        self.wheel = write_test_wheel
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.package = self.source / "packages/agents/openhands"
        self.package.mkdir(parents=True)
        self.stage = self.root / "stage"
        self.platform = self.stage / "wheels"
        self.role = self.stage / "role-wheels"
        self.platform.mkdir(parents=True)
        self.role.mkdir()
        self.output = self.stage / "defaults/optional/openhands"
        self.wheel(self.platform, "setuptools", {"setuptools/__init__.py": "VERSION='82.0.1'\n"}, version="82.0.1")
        self.wheel(self.platform, "grpcio", {"grpc.py": "VERSION='platform'\n"}, version="1.83.0")
        self.role_grpc = self.wheel(self.role, "grpcio", {"grpc.py": "VERSION='role'\n"}, version="1.67.1")
        self.wheel(self.role, "uenv-worker-python", {"uenv/worker/__init__.py": "VERSION='worker'\n"},
                   ["uenv-sdk==0.1.6"], version="0.1.1")
        self.wheel(self.role, "uenv-agent-openhands", {"uenv_openhands_agent/__init__.py": "VERSION='agent'\n"},
                   ["grpcio==1.67.1", "uenv-sdk==0.1.6"], version="1.0.11")
        self.wheel(self.role, "uenv-sdk", {
            "uenv/__init__.py": "", "uenv/sdk/__init__.py": "",
            "uenv/sdk/package_release.py": '''import json,sys
from pathlib import Path
def build_release(source, output):
 import grpc,setuptools,uenv.worker,uenv_openhands_agent
 if (Path(source)/'fail').exists():raise RuntimeError('component inspection failed')
 output=Path(output);output.mkdir(parents=True)
 (output/'receipt.json').write_text(json.dumps({'grpc':grpc.VERSION,'setuptools':setuptools.VERSION,
  'worker':uenv.worker.VERSION,'agent':uenv_openhands_agent.VERSION,'prefix':sys.prefix,'source':source}))
''',
        }, ['setuptools>=82,<83; extra == "build"'], version="0.1.6", extras=("build",))

    def build(self):
        from build_deployment import build_openhands_default
        # Force inherited import/config contamination to fail visibly if the
        # builder uses the host environment rather than its role wheelhouse.
        poison = self.root / "poison"
        poison.mkdir(exist_ok=True)
        (poison / "grpc.py").write_text("raise RuntimeError('host PYTHONPATH leaked')\n")
        temporary_directory = tempfile.TemporaryDirectory
        created = []
        def isolated_temporary(*args, **kwargs):
            directory = temporary_directory(*args, **kwargs, dir=self.root)
            created.append(Path(directory.name))
            return directory
        with patch.dict(os.environ, {"PYTHONPATH":str(poison), "PIP_FIND_LINKS":str(self.platform)}), \
             patch("build_deployment.tempfile.TemporaryDirectory", side_effect=isolated_temporary):
            try:
                build_openhands_default(self.source, self.stage)
            finally:
                self.assertTrue(created)
                self.assertTrue(all(not path.exists() for path in created))

    def test_optional_default_uses_role_dependencies_and_only_platform_build_tool(self):
        self.build()
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual({key: receipt[key] for key in ("grpc", "setuptools", "worker", "agent")},
                         {"grpc":"role", "setuptools":"82.0.1", "worker":"worker", "agent":"agent"})
        self.assertEqual(receipt["source"], str(self.package))
        self.assertFalse(Path(receipt["prefix"]).exists())
        self.assertFalse(list(self.role.glob("setuptools*.whl")))

    def test_missing_role_dependency_cannot_fall_back_to_platform_wheelhouse(self):
        shutil.move(self.role_grpc, self.platform / self.role_grpc.name)
        with self.assertRaises(subprocess.CalledProcessError):
            self.build()
        self.assertFalse(self.output.exists())

    def test_component_inspection_failure_cleans_role_build_environment(self):
        (self.package / "fail").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            self.build()
        self.assertFalse(self.output.exists())


class ReleaseVerification(unittest.TestCase):
    def test_default_worker_components_install_from_bundled_publications(self):
        import yaml
        from build_deployment import DEFAULT_PACKAGES
        from deploy.installer.content import selected_components
        from uenv.sdk.package_release import build_release
        from uenv.sdk.component_registry import install_components, installed_components, builtin_backends

        with tempfile.TemporaryDirectory() as temp:
            release = Path(temp) / "release"
            for name, source in DEFAULT_PACKAGES.items():
                build_release(ROOT / source, release / "defaults" / name)
            config = yaml.safe_load((ROOT / "deploy/config/worker.yaml").read_text())
            components = selected_components(release, config["components"])
            rootfs = Path(temp) / "rootfs"
            install_components(components, rootfs)
            catalog = installed_components(components, rootfs, builtin_backends(["process"]))
            self.assertEqual(
                {item["component"]["id"] for item in catalog["packages"]},
                {item["id"] for entries in components.values() for item in entries},
            )

    def test_role_wheel_policy_keeps_pure_and_compatible_binary_wheels(self):
        from build_release import normalize_role_wheels
        names = ["pure-1.0-py3-none-any.whl", "native-1.0-cp312-cp312-manylinux_2_31_x86_64.whl",
                 "legacy-1.0-cp311-abi3-manylinux2014_x86_64.whl"]
        with tempfile.TemporaryDirectory() as temp, patch("build_release.run") as command:
            root = Path(temp)
            for name in names:
                (root / name).write_bytes(b"unchanged")
            result = normalize_role_wheels(root, "x86_64")
            command.assert_not_called()
            self.assertEqual(result["glibc_minimum"], [2, 31])
            self.assertEqual({x["selected"] for x in result["wheels"]}, set(names))

    def test_role_wheel_policy_replaces_only_abi_not_resolved_version(self):
        from build_release import normalize_role_wheels
        old = "cryptography-50.0.1-cp311-abi3-manylinux_2_34_x86_64.whl"
        new = "cryptography-50.0.1-cp311-abi3-manylinux_2_28_x86_64.whl"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / old).write_bytes(b"old ABI")
            def download(*args):
                self.assertIn("--only-binary=:all:", args)
                self.assertIn("--no-deps", args)
                self.assertEqual(args[-1], "cryptography==50.0.1")
                self.assertIn("manylinux_2_31_x86_64", args)
                self.assertNotIn("manylinux_2_34_x86_64", args)
                (Path(args[args.index("--dest") + 1]) / new).write_bytes(b"compatible ABI")
            with patch("build_release.run", side_effect=download):
                result = normalize_role_wheels(root, "x86_64")
            self.assertFalse((root / old).exists())
            self.assertEqual((root / new).read_bytes(), b"compatible ABI")
            self.assertEqual(result["wheels"][0]["version"], "50.0.1")
            self.assertEqual(result["wheels"][0]["original"], old)

    def test_role_wheel_policy_rejects_missing_wrong_version_and_wrong_architecture(self):
        from build_release import normalize_role_wheels
        old = "native-1.0-cp311-abi3-manylinux_2_34_x86_64.whl"
        for replacement in (None, "native-2.0-cp311-abi3-manylinux_2_28_x86_64.whl",
                            "native-1.0-cp311-abi3-manylinux_2_28_aarch64.whl",
                            "native-1.0-cp311-abi3-linux_x86_64.whl",
                            "native-1.0-cp311-abi3-manylinux_2_34_x86_64.whl"):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / old).write_bytes(b"original")
                def download(*args):
                    if replacement:
                        (Path(args[args.index("--dest") + 1]) / replacement).write_bytes(b"invalid")
                with patch("build_release.run", side_effect=download), self.assertRaisesRegex(ValueError, "compatible role wheel"):
                    normalize_role_wheels(root, "x86_64")
                self.assertEqual((root / old).read_bytes(), b"original")
                self.assertEqual(list(root.iterdir()), [root / old])

    def test_role_wheel_policy_rejects_unsupported_architecture(self):
        from build_release import normalize_role_wheels
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, "architecture"):
            normalize_role_wheels(Path(temp), "unknown")

    def test_archive_contains_usable_dataset_sources_without_build_cache(self):
        import build_release

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "source"
            root.mkdir()
            for name in ("scripts", "deploy", "examples", "training-config", "packages/datasets", "packages/tools"):
                shutil.copytree(ROOT / name, root / name,
                                ignore=shutil.ignore_patterns("build", "dist", "*.egg-info", "__pycache__"))
            for name in ("python/uenv_sdk", "python/uenv_worker", "python/uenv_bridge", "packages/agents/openhands"):
                (root / name).mkdir(parents=True)
            (root / "docs/development").mkdir(parents=True)
            (root / "docs/development/unified_migration.md").write_text("Release documentation")
            shutil.copy2(ROOT / "docs/development/operational_entrypoints.md", root / "docs/development/operational_entrypoints.md")
            shutil.copytree(ROOT / "docs/user", root / "docs/user")
            shutil.copy2(ROOT / "install.sh", root / "install.sh")
            package = root / "packages/datasets/gsm8k"
            for name in ("build/stale.py", "dist/old.whl", "gsm8k.egg-info/PKG-INFO",
                         "src/gsm8k/__pycache__/environment.pyc", "src/gsm8k/old.pyc",
                         ".pytest_cache/state", ".venv/bin/python"):
                path = package / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"stale")
            target = Path(temporary) / "target"
            (target / "release").mkdir(parents=True)
            for name in ("uenv-server", "uenv-worker", "uenv-hub"):
                path = target / "release" / name
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            with patch.object(build_release, "ROOT", root), \
                 patch.object(build_release, "run"), \
                 patch.object(build_release, "build_environment", return_value={}), \
                 patch.object(build_release.subprocess, "check_output", side_effect=[
                     json.dumps({"target_directory": str(target)}), "test-revision", ""]):
                archive = build_release.main(["--version", "test-sources", "--skip-build",
                                              "--output", str(Path(temporary) / "output")])
            with release_directory(archive) as release:
                files = verify_checksums(release)
                # Run from outside the checkout, using only the extracted payload.
                result = subprocess.run(['bash', str(release / 'install.sh'), '--cluster',
                    str(release / 'deploy/config/cluster-local.yaml'), '--plan'],
                    cwd=temporary, env={**os.environ, 'UENV_INSTALL_PYTHON': sys.executable},
                    capture_output=True, text=True, check=True)
                self.assertEqual(len(json.loads(result.stdout)['nodes']), 1)
                runtime = subprocess.run([sys.executable, '-I', '-B',
                    str(release / 'deploy/runtime/prepare_runtime.py'), '--help'],
                    cwd=temporary, capture_output=True, text=True, check=True)
                self.assertIn('--rootfs', runtime.stdout)
                for source in (ROOT / "docs/user").rglob("*"):
                    if source.is_file():
                        self.assertEqual(files[source.relative_to(ROOT).as_posix()].read_bytes(), source.read_bytes())
                for name in ("docs/development/operational_entrypoints.md",
                             "deploy/systemd/uenv-web.service", "deploy/systemd/uenv-registry.service"):
                    self.assertEqual(files[name].read_bytes(), (ROOT / name).read_bytes())
                for mode in ("sync", "async"):
                    name = f"training-config/verl_{mode}.yaml"
                    self.assertEqual(files[name].read_bytes(), (ROOT / name).read_bytes())
                self.assertNotIn("training-config/agent-loop.yaml", files)
                # Compare the clean snapshot, not caches left by earlier tests.
                for source in (root / "examples/tutorial_qa").rglob("*"):
                    if source.is_file():
                        self.assertEqual(files[source.relative_to(root).as_posix()].read_bytes(), source.read_bytes())
                for source in (ROOT / "packages/datasets").glob("*/src/*/environment.py"):
                    name = source.relative_to(ROOT).as_posix()
                    self.assertEqual(files[name].read_bytes(), source.read_bytes())
                for name in ("pyproject.toml", "src/gsm8k/dataset_adapter.py",
                             "src/gsm8k/models.py", "src/gsm8k/scorer.py", "tests/test_contract.py"):
                    self.assertIn("packages/datasets/gsm8k/" + name, files)
                for source in (ROOT / "packages/tools").glob("*/src/*/tools.py"):
                    self.assertEqual(files[source.relative_to(ROOT).as_posix()].read_bytes(), source.read_bytes())
                shipped = release / "packages/datasets"
                self.assertFalse(list(shipped.rglob("*.pyc")))
                self.assertFalse(list(shipped.rglob("*.egg-info")))
                self.assertFalse(list(shipped.rglob("build")))
                self.assertFalse(list(shipped.rglob(".venv")))
                source = release / "packages/datasets/gsm8k/src/gsm8k/environment.py"
                source.write_text("modified")
                with self.assertRaisesRegex(ValueError, "integrity mismatch"):
                    verify_checksums(release)

    def test_build_environment_records_actual_tools_without_changing_platform_contract(self):
        from build_release import build_environment
        with patch('build_release.subprocess.check_output', side_effect=['rustc actual\n', 'cargo actual\n']), \
             patch('build_release.platform.freedesktop_os_release', return_value={'ID': 'test'}):
            info = build_environment()
        self.assertEqual(info['rustc'], 'rustc actual')
        self.assertEqual(info['cargo'], 'cargo actual')
        self.assertEqual(info['os_release'], {'ID': 'test'})

    def test_host_runtime_rebuilds_bytecode_and_checks_both_cache_and_source(self):
        from build_deployment import build_host_runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            python, stage = root / 'python', root / 'release'
            (python / 'lib/__pycache__').mkdir(parents=True)
            (python / 'lib/module.py').write_text('VALUE = 1')
            (python / 'lib/__pycache__/module.cpython-312.pyc').write_bytes(b'cache')
            (python / 'lib/legacy.pyc').write_bytes(b'cache')
            stage.mkdir()
            def system_program(rootfs, program, provenance, **kwargs):
                provenance.update({'/lib/ld-linux-test.so': {}, '/usr/bin/bwrap': {}})
            run = subprocess.run
            def build_command(command, **kwargs):
                if 'compileall' in command:
                    # The fixture is not a downloaded standalone interpreter;
                    # execute the real compiler with the test interpreter.
                    return run([sys.executable, *command[1:]], **kwargs)
                return subprocess.CompletedProcess(command, 0, 'bubblewrap 0.13.0\n')
            with patch('build_deployment.checked_archive', return_value=python), \
                 patch('build_deployment.copy_system_program', side_effect=system_program), \
                 patch('build_deployment.subprocess.run', side_effect=build_command):
                build_host_runtime(stage, root / 'python.tar.gz', 'verified', Path('/usr/bin/bwrap'))
            source = stage / 'runtime/python/lib/module.py'
            self.assertEqual(source.read_text(), 'VALUE = 1')
            caches = list(stage.rglob('*.pyc'))
            self.assertEqual(len(caches), 1)
            cache = caches[0]
            original = cache.read_bytes()
            self.assertEqual(int.from_bytes(original[4:8], 'little'), 3)
            write_checksums(stage)
            verify_checksums(stage)
            cache.write_bytes(b'tampered cache')
            with self.assertRaisesRegex(ValueError, 'Release integrity mismatch'):
                verify_checksums(stage)
            cache.write_bytes(original)
            source.write_text('VALUE = 2')
            with self.assertRaisesRegex(ValueError, 'Release integrity mismatch'):
                verify_checksums(stage)

    def test_unsupported_launcher_fails_before_copying_runtime(self):
        from build_deployment import bundle_bubblewrap
        from subprocess import CompletedProcess
        for version in ("bubblewrap 0.9.0", "bubblewrap 0.12.0", "bubblewrap 0.13.0-rc1", "unexpected"):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temp, \
                 patch('build_deployment.subprocess.run', return_value=CompletedProcess([], 0, version)), \
                 patch('build_deployment.copy_system_program') as copy:
                with self.assertRaisesRegex(ValueError, "bubblewrap >= 0.13.0"):
                    bundle_bubblewrap(Path(temp), Path('/trusted/bwrap'))
                copy.assert_not_called()
                self.assertEqual(list(Path(temp).iterdir()), [])

    def test_bundled_launcher_matches_selected_version_and_records_provenance(self):
        from build_deployment import bundle_bubblewrap
        from subprocess import CompletedProcess
        def copy(root, program, provenance, **kwargs):
            provenance.update({'/lib/ld-linux-test.so': {'sha256': 'loader'},
                               '/usr/bin/bwrap': {'sha256': 'launcher'}})
        for actual in ('bubblewrap 0.13.0', 'bubblewrap 0.9.0'):
            with self.subTest(actual=actual), tempfile.TemporaryDirectory() as temp, \
                 patch('build_deployment.copy_system_program', side_effect=copy), \
                 patch('build_deployment.subprocess.run', side_effect=[
                     CompletedProcess([], 0, 'bubblewrap 0.13.0'), CompletedProcess([], 0, actual)]):
                if actual.endswith('0.9.0'):
                    with self.assertRaisesRegex(ValueError, "differs"):
                        bundle_bubblewrap(Path(temp), Path('/trusted/bwrap'))
                else:
                    version, provenance = bundle_bubblewrap(Path(temp), Path('/trusted/bwrap'))
                    self.assertEqual(version, '0.13.0')
                    self.assertEqual(provenance['/usr/bin/bwrap']['sha256'], 'launcher')

    def test_checksum_rejects_changed_missing_and_undeclared_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            target = root / "bin/server"
            target.write_bytes(b"binary")
            write_checksums(root)
            verify_checksums(root)
            target.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                verify_checksums(root)
            target.write_bytes(b"binary")
            (root / "bin/SHA256SUMS").write_text("undeclared")
            with self.assertRaises(ValueError):
                verify_checksums(root)
            (root / "bin/SHA256SUMS").unlink()
            target.unlink()
            with self.assertRaises(ValueError):
                verify_checksums(root)

    def test_archive_rejects_traversal_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            for name, kind in (
                ("../escape", tarfile.REGTYPE),
                ("release/link", tarfile.SYMTYPE),
            ):
                path = Path(temp) / "bad.tar"
                with tarfile.open(path, "w") as archive:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    if kind == tarfile.SYMTYPE:
                        member.linkname = "/etc/passwd"
                    archive.addfile(member, io.BytesIO(b""))
                with self.assertRaises(ValueError):
                    with release_directory(path):
                        pass
            self.assertFalse((Path(temp).parent / "escape").exists())

    def test_installation_accepts_edited_and_additional_deployment_yaml(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "deploy/config"
            config.mkdir(parents=True)
            worker = config / "worker.yaml"
            worker.write_text("capacity: 1\n")
            (root / "install.sh").write_text("original program")
            write_checksums(root)
            manifest = (root / "SHA256SUMS").read_bytes()
            worker.write_text("capacity: 2\n")
            verify_checksums(root, allow_config_edits=True)
            # Build-time verification still rejects edits after checksumming.
            with self.assertRaisesRegex(ValueError, "integrity mismatch"):
                verify_checksums(root)
            (config / "worker-large.yaml").write_text("capacity: 4\n")
            actual = verify_checksums(root, allow_config_edits=True)
            self.assertIn("deploy/config/worker-large.yaml", actual)
            self.assertEqual((root / "SHA256SUMS").read_bytes(), manifest)
            with self.assertRaisesRegex(ValueError, "file set"):
                verify_checksums(root)
            worker.unlink()
            with self.assertRaisesRegex(ValueError, "file set"):
                verify_checksums(root, allow_config_edits=True)

    def test_training_files_can_be_edited_but_not_removed_before_install(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "training-config"
            config.mkdir()
            for mode in ("sync", "async"):
                (config / f"verl_{mode}.yaml").write_bytes(
                    (ROOT / "training-config" / f"verl_{mode}.yaml").read_bytes())
            write_checksums(root)
            trainer = config / "verl_sync.yaml"
            trainer.write_text(trainer.read_text() + "\n# user model and GPU settings\n")
            verify_checksums(root, allow_config_edits=True)
            with self.assertRaisesRegex(ValueError, "integrity mismatch"):
                verify_checksums(root)
            trainer.unlink()
            with self.assertRaisesRegex(ValueError, "file set"):
                verify_checksums(root, allow_config_edits=True)

    def test_editable_yaml_does_not_exempt_programs_or_other_directories(self):
        names = ["install.sh", "deploy/installer/cli.py", "bin/uenv-worker",
                 "wheels/sdk.whl", "runtime/rootfs.tar.gz", "defaults/plain/manifest.json",
                 "deploy/config/helper.py", "deploy/config/nested/worker.yaml",
                 "training-config/helper.py", "training-config/nested/verl_sync.yaml",
                 "deploy/unsupported/worker.yaml", "platform.json"]
        for name in names:
            for change in ("modified", "added"):
                with self.subTest(name=name, change=change), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if change == "modified":
                        target.write_text("original")
                    write_checksums(root)
                    target.write_text("changed")
                    with self.assertRaises(ValueError):
                        verify_checksums(root, allow_config_edits=True)

    def test_editable_yaml_still_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "deploy/config"
            config.mkdir(parents=True)
            target = config / "worker.yaml"
            target.write_text("capacity: 1\n")
            write_checksums(root)
            target.unlink()
            target.symlink_to(root / "SHA256SUMS")
            with self.assertRaisesRegex(ValueError, "regular files"):
                verify_checksums(root, allow_config_edits=True)

    def test_platform_mismatch_rejected_before_creating_prefix(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "release"
            source.mkdir()
            (source / "platform.json").write_text(
                json.dumps(
                    {
                        "system": "Unsupported",
                        "machine": "other",
                        "python": [0, 0],
                        "implementation": "other",
                    }
                )
            )
            write_checksums(source)
            prefix = root / "install"
            with self.assertRaisesRegex(ValueError, "does not match"):
                install(["--bundle", str(source), "--prefix", str(prefix)])
            self.assertFalse(prefix.exists())

    def test_root_distribution_metadata_is_distinct_from_vendored_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for name in ("uenv-sdk", "uenv-bridge", "uenv-worker-python", "setuptools"):
                with zipfile.ZipFile(directory / (name + ".whl"), "w") as wheel:
                    wheel.writestr(
                        name.replace("-", "_") + "-1.0.dist-info/METADATA",
                        f"Name: {name}\nVersion: 1.0\n",
                    )
                    if name == "setuptools":
                        wheel.writestr(
                            "setuptools/_vendor/packaging-1.0.dist-info/METADATA",
                            "Name: packaging\nVersion: 1.0\n",
                        )
            self.assertEqual(
                set(platform_wheels(directory)),
                {
                    "uenv-sdk[grpc,build]==1.0",
                    "uenv-bridge==1.0",
                    "uenv-worker-python==1.0",
                },
            )
            with zipfile.ZipFile(directory / "setuptools.whl", "a") as wheel:
                wheel.writestr(
                    "another-1.0.dist-info/METADATA", "Name: another\nVersion: 1.0\n"
                )
            with self.assertRaisesRegex(ValueError, "Invalid wheel metadata"):
                platform_wheels(directory)

    def test_existing_installation_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "keep").write_bytes(b"existing")
            with self.assertRaises(SystemExit) as error:
                install(["--bundle", "does-not-exist", "--prefix", str(root)])
            self.assertEqual(error.exception.code, 2)
            self.assertEqual((root / "keep").read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
