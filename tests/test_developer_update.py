"""Developer entry builds first and delegates maintenance to the existing installer."""
from pathlib import Path
from contextlib import nullcontext
import json
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT / "scripts"))
import update_dev
from deploy.installer.release_files import write_checksums


class DeveloperUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name);self.release=self.home / "releases/current-build"
        (self.release / "runtime/python/bin").mkdir(parents=True)
        (self.release / "runtime/python/bin/python3").write_bytes(b"python")
        (self.release / "runtime/provenance.json").write_text(json.dumps({"openhands":True}))
        (self.release / "runtime/bubblewrap/usr/bin").mkdir(parents=True)
        (self.release / "runtime/bubblewrap/usr/bin/bwrap").write_bytes(b"launcher")
        write_checksums(self.release)
        self.state={"home":str(self.home),"current_step":"complete","units":dict.fromkeys(("hub","server","worker")),
                    "active":{"release":str(self.release),"generation":str(self.home / "generation")}}

    def test_reuses_only_verified_python_and_preserves_openhands_choice(self):
        (self.release / "runtime/python/extra.py").write_text("do not package me")
        archive=self.home / "python.tar.gz"
        digest,openhands,launcher=update_dev.build_inputs(self.release,archive)
        self.assertTrue(openhands);self.assertEqual(len(digest),64)
        self.assertEqual(launcher,self.release / "runtime/bubblewrap/usr/bin/bwrap")
        with tarfile.open(archive) as tar:self.assertEqual(tar.getnames(),["python/bin/python3"])
        (self.release / "runtime/python/bin/python3").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"modified"):update_dev.build_inputs(self.release,archive)

    def test_build_failure_never_runs_installer(self):
        with patch.object(update_dev.subprocess,"check_output",return_value=json.dumps(self.state)), \
             patch.object(update_dev.build_release,"main",side_effect=RuntimeError("build failed")), \
             patch.object(update_dev.subprocess,"run") as run:
            with self.assertRaisesRegex(RuntimeError,"build failed"):
                update_dev.main(["--prefix",str(self.home),"--output",str(self.home / "dist"),"--yes"])
            run.assert_not_called()

    def test_build_then_upgrade_and_check_with_same_interpreter(self):
        bundle=self.home / "new-release.tar.gz"
        with patch.object(update_dev.subprocess,"check_output",return_value=json.dumps(self.state)), \
             patch.object(update_dev.build_release,"main",return_value=bundle) as build, \
             patch.object(update_dev,"release_directory",return_value=nullcontext(self.home)), \
             patch.object(update_dev.subprocess,"run") as run:
            result=update_dev.main(["--prefix",str(self.home),"--output",str(self.home / "dist"),"--yes"])
        self.assertEqual(result,bundle)
        self.assertIn("--with-openhands",build.call_args.args[0])
        commands=[call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands),2)
        self.assertEqual(commands[0][-4:],["--action","upgrade","--bundle",str(self.home)])
        self.assertEqual(commands[1][-2:],["--action","check"])
        self.assertIn("UENV_INSTALL_PYTHON=" + sys.executable,commands[0])

    def test_explicit_launcher_reaches_existing_builder_without_early_service_changes(self):
        replacement=self.home / 'new-bwrap';replacement.write_bytes(b'new launcher')
        with patch.object(update_dev.subprocess,"check_output",return_value=json.dumps(self.state)), \
             patch.object(update_dev.build_release,"main",side_effect=RuntimeError("build stopped")) as build, \
             patch.object(update_dev.subprocess,"run") as run:
            with self.assertRaisesRegex(RuntimeError,"build stopped"):
                update_dev.main(["--prefix",str(self.home),"--output",str(self.home / "dist"),
                                 "--bubblewrap",str(replacement),"--yes"])
        args=build.call_args.args[0]
        self.assertEqual(args[args.index('--bubblewrap')+1],str(replacement.resolve()))
        run.assert_not_called()

    def test_unsupported_shared_deployment_rejected_before_build(self):
        del self.state["units"]["hub"]
        with patch.object(update_dev.subprocess,"check_output",return_value=json.dumps(self.state)), \
             patch.object(update_dev.build_release,"main") as build, \
             self.assertRaisesRegex(ValueError,"all three"):
            update_dev.main(["--prefix",str(self.home),"--yes"])
        build.assert_not_called()

if __name__ == "__main__":unittest.main()
