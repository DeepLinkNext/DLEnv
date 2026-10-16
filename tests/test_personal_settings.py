"""Personal settings use the existing identity store and authenticated HTTP routes."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import test_github_login as login_fixture
from uenv.bridge.platform_identity import IdentityStore, IdentityError
from uenv.bridge.web_github_login import GitHubLogin
from uenv.bridge.web_identity import SESSION_COOKIE


class PersonalSettingsHTTP(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = login_fixture.GitHubTests.asyncSetUp
    start = login_fixture.GitHubTests.start
    finish = login_fixture.GitHubTests.finish

    async def login(self, subject, name):
        with patch.object(GitHubLogin, 'exchange', new=AsyncMock(return_value={'id': subject, 'login': name, 'type': 'User'})):
            response = await self.finish(await self.start())
        return {**self.headers, 'Cookie': SESSION_COOKIE + '=' + response.cookies[SESSION_COOKIE].value,
                'Origin': 'https://platform.test'}

    async def test_token_management_owner_boundaries_and_independent_logout(self):
        alice = await self.login(123, 'Alice')
        bob = await self.login(456, 'Bob')
        identity = await (await self.client.get('/api/identity', headers=alice)).json()
        self.assertEqual(identity['github']['login'], 'Alice')
        self.assertEqual(identity['github']['avatar_url'], 'https://avatars.githubusercontent.com/u/123?s=96')
        response = await self.client.post('/api/session/token', headers=alice, json={'name': 'GPU machine'})
        self.assertEqual(response.status, 201)
        issued = await response.json()
        cli = {**self.headers, 'Authorization': 'Bearer ' + issued['token']}
        listing = await (await self.client.get('/api/session/tokens', headers=alice)).json()
        self.assertEqual(listing['total'], 1)
        self.assertEqual(listing['items'][0]['name'], 'GPU machine')
        self.assertNotIn('token', listing['items'][0]); self.assertNotIn('digest', listing['items'][0])
        self.assertEqual((await (await self.client.get('/api/session/tokens', headers=bob)).json())['total'], 0)
        for headers, token_id in ((bob, issued['token_id']), (alice, identity['token_id'])):
            response = await self.client.post('/api/session/tokens/revoke', headers=headers, json={'token_id': token_id})
            self.assertEqual(response.status, 404)
        # Mutations still require same-origin cookie authentication.
        response = await self.client.post('/api/session/tokens/revoke', headers={k:v for k,v in alice.items() if k != 'Origin'}, json={'token_id': issued['token_id']})
        self.assertEqual(response.status, 403)
        self.assertEqual((await self.client.get('/api/identity', headers=cli)).status, 200)
        self.assertEqual((await self.client.post('/api/session/revoke', headers=alice, json={})).status, 200)
        self.assertEqual((await self.client.get('/api/identity', headers=cli)).status, 200)
        again = await self.login(123, 'Alice-renamed')
        updated = await (await self.client.get('/api/identity', headers=again)).json()
        self.assertEqual(identity['user_id'], updated['user_id'])
        self.assertEqual(updated['github']['login'], 'Alice-renamed')
        self.assertEqual((await self.client.post('/api/session/tokens/revoke', headers=again, json={'token_id': issued['token_id']})).status, 200)
        self.assertEqual((await self.client.get('/api/identity', headers=cli)).status, 401)
        self.assertEqual((await self.client.get('/api/identity', headers=again)).status, 200)
        self.factory.assert_not_called()

    async def test_paging_validation_and_current_credential_exclusion(self):
        headers = await self.login(123, 'Alice')
        for name in ('first', 'second', 'third'):
            issued = await (await self.client.post('/api/session/token', headers=headers, json={'name':name})).json()
        page = await (await self.client.get('/api/session/tokens?offset=1&limit=1', headers=headers)).json()
        self.assertEqual(page['total'], 3); self.assertEqual(len(page['items']), 1)
        cli = {**self.headers, 'Authorization':'Bearer '+issued['token']}
        self.assertEqual((await (await self.client.get('/api/session/tokens', headers=cli)).json())['total'], 2)
        for query in ('limit=0', 'offset=-1', 'user_id=someone', 'limit=1&limit=2'):
            self.assertEqual((await self.client.get('/api/session/tokens?'+query, headers=headers)).status, 400)
        for value in ({'name':'x'*65}, {'name':'bad\nname'}, {'name':None}, {'user_id':'another'}):
            self.assertEqual((await self.client.post('/api/session/token', headers=headers, json=value)).status, 400)
        self.assertEqual((await self.client.get('/api/session/tokens', headers=self.headers)).status, 401)


class SettingsStoreTests(unittest.TestCase):
    def test_migration_retains_credentials_and_old_github_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); root.chmod(0o700)
            store = IdentityStore(root)
            account = store.github_account(123, 'Alice')
            old = store.issue_token(account['user_id'], account['workspace_id'])
            store.close()
            # Recreate the pre-metadata layout, then exercise the real migration.
            with sqlite3.connect(root/'platform.sqlite3') as db:
                db.execute('ALTER TABLE tokens DROP COLUMN name')
                db.execute('ALTER TABLE tokens DROP COLUMN purpose')
                db.execute('ALTER TABLE external_identities DROP COLUMN login')
            store = IdentityStore(root)
            try:
                principal = store.authenticate(old['token'])
                self.assertEqual(store.identity(principal)['github']['login'], 'alice')
                api = store.issue_token(principal.user_id, principal.workspace_id, name='GPU')
                browser = store.issue_token(principal.user_id, principal.workspace_id, purpose='browser')
                self.assertEqual(store.personal_tokens(principal)['total'], 1)
                other_space = store.create_workspace('team-space')['workspace_id']
                store.set_member(other_space, principal.user_id, 'admin')
                elsewhere = store.issue_token(principal.user_id, other_space)
                with self.assertRaises(IdentityError): store.revoke_personal_token(principal, elsewhere['token_id'])
                with self.assertRaises(IdentityError): store.revoke_personal_token(principal, browser['token_id'])
                store.revoke_personal_token(principal, api['token_id'])
                self.assertEqual(store.authenticate(old['token']), principal)
            finally: store.close()
