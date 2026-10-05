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
