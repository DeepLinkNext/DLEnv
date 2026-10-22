"""Real Hub HTTP and installed SDK preserve archived package history."""
import os,tempfile,unittest
from pathlib import Path
from tests.dataset_fixtures import publication_hub
from uenv.sdk.package_release import build_release
ROOT=Path(__file__).resolve().parents[1]
class HubPackageLifecycleTests(unittest.TestCase):
    def test_archive_keeps_resolve_and_artifact_reads_after_republication(self):
        binary=Path(os.environ.get("UENV_SERVICE_BIN_DIR",ROOT/"target/debug"))/"uenv-hub"
        if not binary.is_file() or os.name=="nt":self.skipTest("Requires Linux Hub binary")
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);release=root/"release"
            component=build_release(ROOT/"packages/datasets/gsm8k",release)
            with publication_hub(root,binary) as hub:
                hub.publish_package(release,component)
                cache=root/"cache";cache.mkdir()
                abandoned=cache/(".hub-download-"+component["digest"].removeprefix("sha256:")+"-abandoned")
                abandoned.mkdir();(abandoned/"partial").write_bytes(b"incomplete")
                installed,_=hub.install_package(component,cache)
                self.assertFalse(abandoned.exists())
                self.assertTrue((installed/"manifest.json").is_file())
                self.assertFalse(list(cache.glob(".uenv-install-*")))
                from uenv.sdk.package_release import package_cache_lock, reclaim_downloads
                abandoned.mkdir();(abandoned/"partial").write_bytes(b"incomplete")
                (abandoned/"partial").chmod(0o444);abandoned.chmod(0o555)
                with package_cache_lock(cache,component["digest"]):
                    self.assertEqual(reclaim_downloads(cache),0)
                    self.assertTrue(abandoned.exists())
                self.assertEqual(reclaim_downloads(cache),1)
                self.assertTrue((installed/"manifest.json").is_file())
                before=hub.package_sources(component)
                self.assertEqual(hub.package_catalog(role="dataset")["packages"],[{"id":component["id"],"version_count":1}])
                hub.archive_package(component["id"],component["version"],reason="superseded")
                hub.archive_package(component["id"],component["version"],reason="superseded")
                self.assertEqual(hub.package_catalog()["packages"],[])
                self.assertEqual(hub.list_packages()["releases"],[])
                self.assertEqual(hub.list_releases("package",component["id"])["releases"],[])
                self.assertEqual(hub.package_sources(component),before)
                hub.publish_package(release,component)
                self.assertEqual(hub.package_catalog()["packages"],[])
                with self.assertRaises(ValueError):hub.archive_package(component["id"],component["version"],reason="changed")
                with self.assertRaisesRegex(ValueError,"HUB_HTTP_404"):hub.archive_package("missing","1.0.1",reason="none")
