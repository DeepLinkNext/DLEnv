"""Real platform HTTP flow; only GitHub's remote exchange is substituted."""
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.web import create_app
from uenv.bridge.web_github_login import GitHubLogin, STATE_COOKIE
from uenv.bridge.web_identity import SESSION_COOKIE
from uenv.bridge.platform_identity import IdentityStore, IdentityError


class GitHubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ('operator', 'github'):
            (self.root/name).write_text(name+'x'*40); (self.root/name).chmod(0o600)
        self.settings = {'authentication':'platform','token_file':str(self.root/'operator'),
            'github_login':{'origin':'https://platform.test','client_id':'client12345','client_secret_file':str(self.root/'github')}}
        self.factory=Mock(side_effect=AssertionError('Authentication must not access the unscoped Server'))
        self.client=TestClient(TestServer(create_app('http://server',state_dir=self.root/'state',console_settings=self.settings,client_factory=self.factory)))
        await self.client.start_server();self.addAsyncCleanup(self.client.close)
        self.headers={'Host':'platform.test'}

    async def start(self):
        r=await self.client.get('/api/auth/github/start',headers=self.headers,allow_redirects=False)
        self.assertEqual(r.status,302)
        params=parse_qs(urlsplit(r.headers['Location']).query)
        self.assertEqual(params['code_challenge_method'],['S256'])
        self.assertEqual(params['redirect_uri'],['https://platform.test/api/auth/github/callback'])
        self.assertTrue(r.cookies[STATE_COOKIE]['secure']);self.assertTrue(r.cookies[STATE_COOKIE]['httponly'])
        return params['state'][0]

    async def finish(self, state):
        return await self.client.get('/api/auth/github/callback?code=example&state='+state,
            headers={**self.headers,'Cookie':STATE_COOKIE+'='+state},allow_redirects=False)

    async def test_login_cookie_reload_cli_token_and_revocation_reuse_identity(self):
        with patch.object(GitHubLogin,'exchange',new=AsyncMock(return_value={'id':123,'login':'Alice','type':'User'})) as exchange:
            state=await self.start();r=await self.finish(state)
            self.assertEqual(r.status,302);self.assertEqual(r.headers['Location'],'/')
            self.assertNotIn('uenv_',r.headers['Location'])
            self.assertEqual(len(exchange.call_args.args[1]),64)
            cookie=r.cookies[SESSION_COOKIE]
            self.assertTrue(cookie['secure']);self.assertTrue(cookie['httponly']);self.assertEqual(cookie['samesite'],'Lax')
            h={**self.headers,'Cookie':SESSION_COOKIE+'='+cookie.value}
            first=await (await self.client.get('/api/identity',headers=h)).json()
            caps=await (await self.client.get('/api/capabilities',headers=h)).json()
            self.assertTrue(caps['session_authenticated']);self.assertFalse(caps['management'])
            self.assertEqual((await self.client.get('/api/workers',headers=h)).status,403)
            self.assertEqual((await self.client.post('/api/session/token',headers=h,json={})).status,403)
            allowed={**h,'Origin':'https://platform.test'}
            issued=await self.client.post('/api/session/token',headers=allowed,json={})
            self.assertEqual(issued.status,201);cli=(await issued.json())['token']
            self.assertEqual((await self.client.post('/api/session/revoke',headers=allowed,json={})).status,200)
            self.assertEqual((await self.client.get('/api/identity',headers=h)).status,401)
            # Expired cookies still render the login page; a CLI token is independent.
            self.assertFalse((await (await self.client.get('/api/capabilities',headers=h)).json())['session_authenticated'])
            self.assertEqual((await self.client.get('/api/identity',headers={**self.headers,'Authorization':'Bearer '+cli})).status,200)
            state2=await self.start();r2=await self.finish(state2)
            again=await (await self.client.get('/api/identity',headers={**self.headers,'Cookie':SESSION_COOKIE+'='+r2.cookies[SESSION_COOKIE].value})).json()
            self.assertEqual(first['user_id'],again['user_id']);self.assertEqual(first['workspace_id'],again['workspace_id'])
            self.assertEqual((await self.finish(state2)).status,403)
        self.factory.assert_not_called()

    async def test_state_binding_expiry_and_provider_failure(self):
        state=await self.start()
        r=await self.client.get('/api/auth/github/callback?code=x&state='+state,headers=self.headers,allow_redirects=False)
        self.assertEqual(r.status,403)
        with patch.object(GitHubLogin,'exchange',new=AsyncMock(side_effect=IdentityError('provider failure'))):
            r=await self.finish(state);self.assertEqual(r.headers['Location'],'/?login_error=failed')
        self.assertNotIn(SESSION_COOKIE,r.cookies)
        self.assertEqual((await self.finish(state)).status,403)
        self.assertEqual((await self.client.get('/api/auth/github/start?next=https://evil.test',headers=self.headers)).status,400)

    async def test_binding_uses_id_not_login_or_existing_account_name(self):
        folder=self.root/'db';folder.mkdir(mode=0o700)
        store=IdentityStore(folder)
        try:
            manual=store.create_user('alice');a=store.github_account(123,'alice')
            self.assertNotEqual(manual['user_id'],a['user_id'])
            self.assertEqual(a,store.github_account(123,'renamed'))
            self.assertNotEqual(a['user_id'],store.github_account(124,'alice')['user_id'])
            store.set_active(a['user_id'],False)
            with self.assertRaises(IdentityError):store.github_account(123,'alice')
        finally:store.close()


if __name__=='__main__':unittest.main()
