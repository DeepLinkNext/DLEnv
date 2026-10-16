"""Real CLI -> Web -> isolated Hub publication, plus authorization failures."""
import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from unittest.mock import patch
import yaml
from tests.test_platform_identity import PlatformHTTPTests
from tests.dataset_fixtures import publication_hub
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.web import create_app
from uenv.bridge.commands import main
from uenv.bridge.gateway_hub import GatewayHubClient
from uenv.bridge.management_gateway import ManagementGatewayClient, GatewayError
from uenv.sdk.package_release import build_source_release
from uenv.sdk.data_publication import build_dataset_release, publish_prepared_directory

ROOT = Path(__file__).resolve().parents[1]


class CustomerPublicationTests(PlatformHTTPTests):
    async def open(self):
        self.settings['publication_enabled'] = True
        if not hasattr(self, 'hub'):
            binary = Path(os.environ.get('UENV_SERVICE_BIN_DIR', ROOT / 'target/debug')) / 'uenv-hub'
            if not binary.is_file():
                self.skipTest('Requires actual Hub binary')
            self.hub_context = publication_hub(self.root, binary)
            self.hub = await asyncio.to_thread(self.hub_context.__enter__)
            self.addAsyncCleanup(asyncio.to_thread, self.hub_context.__exit__, None, None, None)
        http = TestClient(TestServer(create_app('http://server', state_dir=self.root/'state',
            console_settings=self.settings, client_factory=self.factory, hub=self.hub)))
        await http.start_server()
        return http

    async def setup_client(self):
        token = self.root/'personal.token'; token.write_text(self.token); token.chmod(0o600)
        profile = self.root/'client.yaml'
        profile.write_text(json.dumps({'platform':str(self.http.make_url('/')).rstrip('/'), 'token_file':str(token)}))
        self.profile = profile
        self.gateway = ManagementGatewayClient(str(self.http.make_url('/')).rstrip('/'), token=self.token)
        self.customer_hub = GatewayHubClient(self.gateway)
        response = await self.http.get('/api/hub/namespace', headers=self.headers)
        self.prefix = (await response.json())['namespace']
        author = self.root/'author'
        shutil.copytree(ROOT/'packages/datasets/gsm8k', author)
        declaration = yaml.safe_load((author/'package.yaml').read_text())
        declaration['id'] = self.prefix + 'gsm8k'
        (author/'package.yaml').write_text(yaml.safe_dump(declaration))
        return author

    async def test_image_import_requires_authorized_repository_and_reuses_receipt(self):
        image = 'docker.io/alice/environment@sha256:' + 'a'*64
        endpoint = '/api/hub/images/import'
        response = await self.http.post(endpoint,headers=self.headers,json={'image':image})
        self.assertEqual(response.status,403)
        self.settings['publication_image_prefixes'] = {self.alice['workspace_id']:['docker.io/alice/']}
        await self.http.close(); self.http = await self.open()
        # Registry copying is the explicit test boundary; HTTP, authorization,
        # original HubClient dispatch and persistent journal are real.
        result = {'image':image,'registry_image':'registry.example/uenv/environment@sha256:'+'a'*64,'platform':'linux/amd64'}
        with patch.object(type(self.hub),'import_image',return_value=result) as importer:
            for _ in range(2):
                response = await self.http.post(endpoint,headers=self.headers,json={'image':image})
                self.assertEqual(response.status,200,await response.text())
                self.assertEqual(await response.json(),result)
            from uenv.bridge.platform_quota import DEFAULT
            self.assertEqual(importer.call_count,2) # revalidate expired/reclaimed receipts
            importer.assert_called_with(image,storage={'workspace_id':self.alice['workspace_id'],
                'max_bytes':DEFAULT['max_image_bytes'],'retention_days':DEFAULT['image_retention_days']})
            response=await self.http.post(endpoint,headers=self.headers,json={'image':image,'storage':{'workspace_id':'other','max_bytes':10**12,'retention_days':999}})
            self.assertEqual(response.status,400)
            self.assertEqual(importer.call_count,2)
            from uenv.sdk.hub import ImageStorageQuotaExceeded
            importer.side_effect=ImageStorageQuotaExceeded('WORKSPACE_IMAGE_STORAGE_QUOTA')
            response=await self.http.post(endpoint,headers=self.headers,json={'image':image})
            self.assertEqual(response.status,429)
            self.assertEqual((await response.json())['error'],'WORKSPACE_IMAGE_STORAGE_QUOTA')
            importer.side_effect=None
            for bad in (image.replace('/alice/','/alice-other/'),image.replace('@sha256:'+'a'*64,':latest')):
                response = await self.http.post(endpoint,headers=self.headers,json={'image':bad})
                self.assertIn(response.status,(400,403))
            response = await self.http.post(endpoint+'?source=other',headers=self.headers,json={'image':image})
            self.assertEqual(response.status,400)
        self.factory.assert_not_called()

    async def test_cli_publish_fetch_private_default_public_visibility_and_restart(self):
        author = await self.setup_client()
        declaration = yaml.safe_load((author/'package.yaml').read_text())
        declaration['id'] = 'gsm8k'
        (author/'package.yaml').write_text(yaml.safe_dump(declaration))
        original = (author/'package.yaml').read_bytes()
        output = self.root/'component.json'
        with redirect_stdout(io.StringIO()):
            await asyncio.to_thread(main, ['--config',str(self.profile),'package','publish',str(author),'--output',str(output)])
        component = json.loads(output.read_text())
        self.assertEqual(component['id'], self.prefix+'gsm8k')
        self.assertEqual((author/'package.yaml').read_bytes(), original)
        # Same CLI path prepares and publishes a short data ID, using the existing Adapter.
        data = self.root/'raw-data'; data.mkdir()
        shutil.copyfile(ROOT/'tests/fixtures/manual_examples/datasets/gsm8k/source.jsonl', data/'rows.jsonl')
        (data/'dataset.yaml').write_text(yaml.safe_dump({'id':'problems', 'splits':[
            {'split':'test', 'files':['rows.jsonl']}]}))
        original_data = (data/'dataset.yaml').read_bytes()
        captured = io.StringIO()
        with redirect_stdout(captured):
            await asyncio.to_thread(main, ['--config',str(self.profile),'data','publish',str(data),'--package',str(output)])
        published = json.loads(captured.getvalue())
        self.assertEqual(published[0]['data']['dataset']['id'], self.prefix+'problems')
        self.assertEqual((data/'dataset.yaml').read_bytes(), original_data)
        self.assertEqual(published[0]['data']['dataset_package'], component)
        response = await self.http.get('/api/packages/catalog?view=mine', headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['packages'][0]['id'], component['id'])
        response = await self.http.get('/api/packages/catalog?view=public', headers=self.headers)
        self.assertEqual((await response.json())['packages'], [])
        with redirect_stdout(io.StringIO()):
            await asyncio.to_thread(main,['--config',str(self.profile),'package','fetch','--component',str(output),'--cache',str(self.root/'cache')])
            await asyncio.to_thread(main,['--config',str(self.profile),'hub','visibility','package',component['id'],
                '--version',component['version'],'--visibility','public'])
        await self.http.close(); self.http = await self.open()
        # Same built source and immutable version can be retried after restart.
        self.gateway = ManagementGatewayClient(str(self.http.make_url('/')).rstrip('/'), token=self.token)
        self.customer_hub = GatewayHubClient(self.gateway)
        manifest, actual = await asyncio.to_thread(self.hub.package, component)
        result = await asyncio.to_thread(self.gateway.request, '/hub/publications/package', manifest)
        self.assertEqual(result, actual)
        response = await self.http.get('/api/packages/catalog?view=public', headers=self.headers)
        self.assertEqual(len((await response.json())['packages']), 1)
        self.factory.assert_not_called()

    async def test_data_adapter_builds_locally_and_publishes_fixed_partitions(self):
        author = await self.setup_client()
        component = await asyncio.to_thread(build_source_release, author, self.root/'release')
        await asyncio.to_thread(self.customer_hub.publish_package, self.root/'release', component)
        fixture = ROOT/'tests/fixtures/manual_examples/datasets/gsm8k'
        selected = json.loads((fixture/'dataset-ref.json').read_text())
        prepared = self.root/'prepared'
        snapshots = []
        for index, split in enumerate(('train','test')):
            dataset = {**selected,'id':self.prefix+'problems','split':split}
            code = "import json,sys; from uenv.sdk.data_publication import build_dataset_release; build_dataset_release(sys.argv[1],json.loads(sys.argv[2]),sys.argv[3],sys.argv[4],implementation_release=sys.argv[5])"
            await asyncio.to_thread(subprocess.run,[sys.executable,'-c',code,str(author),json.dumps(dataset),
                str(fixture/'source.jsonl'),str(prepared/str(index)),str(self.root/'release')],check=True,capture_output=True)
            from uenv.sdk.data_publication import dataset_catalog
            snapshots.append(dataset_catalog(prepared/str(index))['datasets'][0])
        values = await asyncio.to_thread(publish_prepared_directory, self.customer_hub, prepared, component)
        repeated = await asyncio.to_thread(publish_prepared_directory, self.customer_hub, prepared, component)
        self.assertEqual(values, repeated)
        for snapshot in snapshots:
            self.assertEqual(await asyncio.to_thread(self.hub.data, snapshot['manifest']['dataset']), snapshot['manifest'])
        self.factory.assert_not_called()

    async def test_no_cross_workspace_namespace_or_digest_claim_and_no_raw_scoring(self):
        author = await self.setup_client()
        component = await asyncio.to_thread(build_source_release, author, self.root/'release')
        await asyncio.to_thread(self.customer_hub.publish_package, self.root/'release', component)
        response = await self.http.post('/api/platform/users', headers=self.operator, json={'name':'other'})
        bob = await response.json()
        response = await self.http.post('/api/platform/tokens', headers=self.operator,
            json={k:bob[k] for k in ('user_id','workspace_id')})
        bob_headers = {'Authorization':'Bearer '+(await response.json())['token']}
        manifest, _ = await asyncio.to_thread(self.hub.package, component)
        response = await self.http.post('/api/hub/publications/package', headers=bob_headers, json=manifest)
        self.assertEqual(response.status,403)
        stolen = {**manifest,'id':'workspaces/'+bob['workspace_id']+'/stolen'}
        response = await self.http.post('/api/hub/publications/package', headers=bob_headers, json=stolen)
        self.assertEqual(response.status,400)
        response = await self.http.post('/api/hub/files/read', headers=bob_headers,
            json={'package':component,'artifact':manifest['artifacts'][0]})
        self.assertEqual(response.status,404)
        changed = {**manifest,'internet_access':not manifest['internet_access']}
        response = await self.http.post('/api/hub/publications/package', headers=self.headers, json=changed)
        self.assertEqual(response.status,409)
        response = await self.http.post('/api/hub/visibility', headers=bob_headers,
            json={'kind':'package','id':component['id'],'version':component['version'],'visibility':'public'})
        self.assertEqual(response.status,404)
