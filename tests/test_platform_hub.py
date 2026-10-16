"""Version visibility and guarded reads through the existing Web/Hub API."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.platform_identity import IdentityStore, IdentityError
from uenv.bridge.web import create_app
from tests import test_platform_identity as identity_fixtures


class ResourcePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name); root.chmod(0o700)
        self.store = IdentityStore(root); self.addCleanup(self.store.close)
        self.alice = self.store.create_user('alice'); self.bob = self.store.create_user('bob')
        self.principal = self.store.authenticate(self.store.issue_token(self.alice['user_id'], self.alice['workspace_id'])['token'])
        self.policy = self.store.resources

    def assign(self, **kw):
        return self.policy.assign(**{'kind':'package','id':'team/agent','version':'1.0.0',
            'workspace_id':self.bob['workspace_id'], **kw})

    def test_private_public_versions_permissions_and_immutable_owner(self):
        self.assign()
        self.assertEqual(self.policy.scope(self.principal,'package'), {'versions':[]})
        with self.assertRaises(IdentityError): self.policy.require(self.principal,'package','team/agent','1.0.0')
        self.assign(visibility='public')
        self.assign(version='2.0.0')
        self.assertEqual(self.policy.scope(self.principal,'package'), {'versions':[{'id':'team/agent','version':'1.0.0'}]})
        self.assertEqual(self.policy.scope(self.principal,'package',view='mine'), {'versions':[]})
        with self.assertRaises(IdentityError): self.policy.require(self.principal,'package','team/agent','1.0.0',permission='source')
        with self.assertRaisesRegex(IdentityError,'HUB_OWNER_CONFLICT'): self.assign(workspace_id=self.alice['workspace_id'])
        self.assign(visibility='public',public_source=True)
        self.policy.require(self.principal,'package','team/agent','1.0.0',permission='source')
        with self.assertRaises(IdentityError): self.policy.require(self.principal,'package','team/agent','1.0.0',permission='execute')
        self.assign(visibility='public',public_execute=True)
        self.policy.require(self.principal,'package','team/agent','1.0.0',permission='execute')
        with self.assertRaises(IdentityError): self.policy.require(self.principal,'package','team/agent','1.0.0',permission='source')
        self.assign()
        with self.assertRaises(IdentityError): self.policy.require(self.principal,'package','team/agent','1.0.0')

    def test_dependencies_must_be_visible_and_cannot_be_revoked_under_public_data(self):
        self.assign()
        kw=dict(kind='data',id='dataset',version='revision',dependencies=[('team/agent','1.0.0')])
        self.assign(**kw)
        with self.assertRaisesRegex(IdentityError,'HUB_DEPENDENCY_NOT_ACCESSIBLE'): self.assign(**kw,visibility='public')
        self.assign(visibility='public')
        self.assign(**kw,visibility='public')
        with self.assertRaisesRegex(IdentityError,'HUB_DEPENDENCY_IN_USE'): self.assign()
        self.assign(**kw)
        self.assign()
        with self.assertRaisesRegex(IdentityError,'HUB_DEPENDENCY_NOT_ACCESSIBLE'):
            self.assign(**{**kw,'id':'another'},workspace_id=self.alice['workspace_id'])
        self.assertEqual(self.policy.scope(self.principal,'data'),{'versions':[]})


class HubHTTPTests(unittest.IsolatedAsyncioTestCase):
    close_http = identity_fixtures.PlatformHTTPTests.close_http

    async def open(self):
        client = TestClient(TestServer(create_app('http://server', state_dir=self.root/'state',
            console_settings=self.settings, client_factory=self.factory, hub=self.hub)))
        await client.start_server()
        return client

    async def asyncSetUp(self):
        self.hub = Mock(); self.hub.origin.geturl.return_value = 'http://hub'
        self.component = {'id':'datasets/test','version':'1.0.0','digest':'sha256:'+'a'*64}
        self.dataset = {'id':'data/test','revision':'fixed','split':'test','subset':''}
        self.hub.package.return_value = ({}, self.component)
        self.hub.data.return_value = {'dataset':self.dataset,'dataset_package':self.component}
        self.hub.samples.return_value = [{'task':{'sample_id':'one'},'private_data':{'answer':'hidden'}}]
        self.hub.package_sources.return_value = {'component':self.component,'files':[]}
        self.hub.dataset_directory.return_value = {'datasets':[]}
        self.hub.package_catalog.return_value = {'packages':[]}
        await identity_fixtures.PlatformHTTPTests.asyncSetUp(self)
        response = await self.http.post('/api/platform/users',headers=self.operator,json={'name':'bob'})
        self.bob = await response.json()

    async def assign(self, kind='package', **extra):
        response = await self.http.post('/api/platform/hub/access',headers=self.operator,json={
            'kind':kind,'reference':self.component if kind=='package' else self.dataset,
            'workspace_id':self.bob['workspace_id'],**extra})
        self.assertEqual(response.status,200,await response.text())

    async def test_public_catalog_private_versions_and_before_read_permission(self):
        await self.assign()
        await self.assign('data')
        for path, body in (('/api/packages/resolve',self.component),('/api/datasets/resolve',self.dataset),
                ('/api/packages/source',self.component),('/api/datasets/samples',{'dataset':self.dataset})):
            response = await self.http.post(path,headers=self.headers,json=body)
            self.assertEqual(response.status,404,await response.text())
        self.hub.samples.assert_not_called(); self.hub.package_sources.assert_not_called()
        await self.assign(visibility='public')
        await self.assign('data',visibility='public')
        response = await self.http.get('/api/datasets/catalog?view=public&limit=1',headers=self.headers)
        self.assertEqual(response.status,200)
        self.assertEqual(self.hub.dataset_directory.call_args.kwargs['scope'],
            {'versions':[{'id':'data/test','version':'fixed'}]})
        response = await self.http.post('/api/datasets/samples',headers=self.headers,json={'dataset':self.dataset})
        self.assertEqual(response.status,404)
        await self.assign('data',visibility='public',public_inputs=True)
        response = await self.http.post('/api/datasets/samples',headers=self.headers,json={'dataset':self.dataset})
        self.assertEqual(response.status,200,await response.text())
        self.assertEqual(await response.json(),[{'task':{'sample_id':'one'}}])
        await self.http.close(); self.http = await self.open()
        response = await self.http.get('/api/packages/catalog?view=mine',headers=self.headers)
        self.assertEqual(response.status,200)
        self.assertEqual(self.hub.package_catalog.call_args.kwargs['scope'],{'versions':[]})
        response = await self.http.get('/api/packages/catalog?scope=anything',headers=self.headers)
        self.assertEqual(response.status,400)
        response = await self.http.post('/api/platform/hub/access',headers=self.headers,json={})
        self.assertEqual(response.status,403)

    async def test_cli_data_list_reuses_sdk_validation_via_web_only(self):
        import asyncio, json, io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from uenv.bridge.commands import main
        await self.assign(visibility='public')
        await self.assign('data',visibility='public')
        self.hub.list_datasets.return_value = {'datasets':[{'dataset':self.dataset,'sample_count':1}]}
        profile = self.root/'client.yaml'; token = self.root/'personal.token'
        token.write_text(self.token); token.chmod(0o600)
        profile.write_text(json.dumps({'platform':str(self.http.make_url('/')).rstrip('/'),'token_file':str(token)}))
        with patch('uenv.sdk.hub.HubClient._open',side_effect=AssertionError('direct Hub forbidden')), redirect_stdout(io.StringIO()) as out:
            await asyncio.to_thread(main,['--config',str(profile),'data','list','--view','public','--json'])
        self.assertEqual(json.loads(out.getvalue())['datasets'][0]['dataset'],self.dataset)
        self.assertEqual(self.hub.list_datasets.call_args.kwargs['scope'],{'versions':[{'id':'data/test','version':'fixed'}]})

    async def test_old_hub_and_invalid_view_fail_closed(self):
        self.hub.dataset_directory.side_effect = ValueError('HUB_SCOPE_NOT_SUPPORTED')
        response = await self.http.get('/api/datasets/catalog',headers=self.headers)
        self.assertEqual(response.status,502)
        response = await self.http.get('/api/datasets/catalog?view=foreign',headers=self.headers)
        self.assertEqual(response.status,400)
        response = await self.http.get('/api/datasets/catalog',headers={})
        self.assertEqual(response.status,401)

    async def test_cli_preview_uses_web_projection_and_public_input_permission(self):
        import asyncio, json, io
        from contextlib import redirect_stdout, redirect_stderr
        from unittest.mock import patch
        from uenv.bridge.commands import main
        from uenv.bridge.management_gateway import GatewayError
        await self.assign(visibility='public')
        await self.assign('data', visibility='public')
        profile = self.root/'preview-client.yaml'; token = self.root/'preview.token'
        token.write_text(self.token); token.chmod(0o600)
        profile.write_text(json.dumps({'platform':str(self.http.make_url('/')).rstrip('/'),'token_file':str(token)}))
        args = ['--config', str(profile), 'data', 'preview', self.dataset['id'],
                '--revision', self.dataset['revision'], '--split', 'test', '--limit', '1', '--json']
        with patch('uenv.sdk.hub.HubClient._open', side_effect=AssertionError('direct Hub forbidden')):
            with self.assertRaises(GatewayError) as denied:
                await asyncio.to_thread(main, args)
            self.assertEqual(denied.exception.status, 404)
            self.hub.samples.assert_not_called()
            await self.assign('data', visibility='public', public_inputs=True)
            with redirect_stdout(io.StringIO()) as out:
                await asyncio.to_thread(main, args)
            self.assertEqual(json.loads(out.getvalue()), {'task':{'sample_id':'one'}})
            self.assertNotIn('hidden', out.getvalue())
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as invalid:
                await asyncio.to_thread(main, args + ['--include-private'])
            self.assertEqual(invalid.exception.code, 2)
            self.assertEqual(self.hub.samples.call_count, 1)
