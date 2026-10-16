"""Persistent identity, real HTTP authentication and installed CLI connection tests."""
import asyncio
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from uenv.bridge.platform_identity import IdentityStore, IdentityError
from uenv.bridge.web import create_app, load_console_settings
from uenv.bridge.commands import main
from uenv.bridge.client_settings import load_client_settings
from uenv.bridge import client_identity

OPERATOR = "operator-" + "x" * 40


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = IdentityStore(self.root)
        self.addCleanup(lambda: self.db.close())
        self.user = self.db.create_user("alice")

    def issue(self, **kwargs):
        return self.db.issue_token(self.user["user_id"], self.user["workspace_id"], **kwargs)

    def test_persists_only_hash_and_reloads_after_restart(self):
        credential = self.issue()
        self.assertNotIn(credential["token"].encode(), (self.root / "platform.sqlite3").read_bytes())
        self.db.close()
        self.db = IdentityStore(self.root)
        self.assertEqual(self.db.identity(self.db.authenticate(credential["token"]))["user_name"], "alice")
        self.assertEqual((self.root / "platform.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_expiry_disable_and_reenable_never_revive_token(self):
        token = self.issue(ttl_seconds=60)["token"]
        with patch("uenv.bridge.platform_identity.time.time", return_value=time.time() + 61):
            with self.assertRaises(IdentityError): self.db.authenticate(token)
        self.db.set_active(self.user["user_id"], False)
        self.db.set_active(self.user["user_id"], True)
        with self.assertRaises(IdentityError): self.db.authenticate(token)
        self.db.authenticate(self.issue()["token"])

    def test_membership_change_is_immediate_removal_revokes(self):
        workspace = self.db.create_workspace("research")["workspace_id"]
        user = self.user["user_id"]
        with self.assertRaises(IdentityError): self.db.issue_token(user, workspace)
        self.db.set_member(workspace, user, "member")
        token = self.db.issue_token(user, workspace)["token"]
        self.db.set_member(workspace, user, "reader")
        self.assertEqual(self.db.authenticate(token).role, "reader")
        self.db.set_member(workspace, user, None)
        self.db.set_member(workspace, user, "admin")
        with self.assertRaises(IdentityError): self.db.authenticate(token)

    def test_personal_space_and_token_ownership(self):
        other = self.db.create_user("bob")
        with self.assertRaises(IdentityError):
            self.db.set_member(self.user["workspace_id"], other["user_id"], "admin")
        token = self.issue()
        with self.assertRaises(IdentityError):
            self.db.revoke_token(token["token_id"], user_id=other["user_id"])
        self.db.authenticate(token["token"])
        self.db.revoke_token(token["token_id"], user_id=self.user["user_id"])
        with self.assertRaises(IdentityError): self.db.authenticate(token["token"])

    def test_input_and_page_bounds(self):
        for name in ("A", "../alice", "alice another", "a" * 65, {}, None):
            with self.assertRaises(IdentityError): self.db.create_user(name)
        with self.assertRaises(IdentityError): self.db.create_user("alice")
        for lifetime in (0, True, 86400 * 91, 1.5):
            with self.assertRaises(IdentityError): self.issue(ttl_seconds=lifetime)
        for token in ("", "uenv_" + "x" * 64, "x" * 10000, None):
            with self.assertRaises(IdentityError): self.db.authenticate(token)
        for limit in (0, 101, True):
            with self.assertRaises(IdentityError): self.db.list_accounts("users", limit=limit)
        self.db.create_user("bob")
        self.assertEqual(self.db.list_accounts("users", offset=1, limit=1)["items"][0]["name"], "bob")


class PlatformHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        token = self.root / "operator"
        token.write_text(OPERATOR)
        token.chmod(0o600)
        self.settings = {"authentication": "platform", "token_file": str(token)}
        self.factory = Mock(side_effect=AssertionError("No customer may reach the unscoped Server"))
        self.operator = {"Authorization": "Bearer " + OPERATOR}
        self.http = await self.open()
        self.addAsyncCleanup(self.close_http)
        response = await self.http.post("/api/platform/users", json={"name": "alice"}, headers=self.operator)
        self.assertEqual(response.status, 201)
        self.alice = await response.json()
        response = await self.http.post("/api/platform/tokens", json={key:self.alice[key] for key in ("user_id", "workspace_id")}, headers=self.operator)
        self.token = (await response.json())["token"]
        self.headers = {"Authorization": "Bearer " + self.token}

    async def close_http(self):
        await self.http.close()

    async def open(self):
        client = TestClient(TestServer(create_app("http://server", state_dir=self.root / "state",
            console_settings=self.settings, client_factory=self.factory)))
        await client.start_server()
        return client

    async def test_every_global_api_is_closed_to_personal_tokens(self):
        paths = [("get", "/api/runs"), 
                 ("get", "/api/workers"), ("post", "/api/platform/users"), ("post", "/api/managed-runs"),
                 ("get", "/api/trainings/another/export"), ("post", "/api/credentials"), ("post", "/api/uploads")]
        for method, path in paths:
            for headers, status in (({}, 401), (self.headers, 403)):
                response = await getattr(self.http, method)(path, headers=headers)
                self.assertEqual(response.status, status, path)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.factory.assert_not_called()

    async def test_identity_capabilities_restart_and_logout(self):
        public = await self.http.get("/api/capabilities")
        self.assertEqual(public.status, 200)
        self.assertFalse((await public.json())["submissions"])
        response = await self.http.get("/api/identity", headers=self.headers)
        identity = await response.json()
        self.assertEqual(identity["workspace_id"], self.alice["workspace_id"])
        self.assertNotIn("token", identity)
        response = await self.http.get("/api/capabilities", headers=self.headers)
        capabilities = await response.json()
        self.assertTrue(capabilities["platform"])
        self.assertFalse(capabilities["submissions"])
        self.assertFalse(capabilities["local_training"])
        await self.http.close()
        self.http = await self.open()
        self.assertEqual((await self.http.get("/api/identity", headers=self.headers)).status, 200)
        self.assertEqual((await self.http.post("/api/session/revoke", json={}, headers=self.headers)).status, 200)
        self.assertEqual((await self.http.get("/api/identity", headers=self.headers)).status, 401)

    async def test_duplicate_auth_origin_and_unknown_fields_rejected(self):
        response = await self.http.get("/api/identity", headers=[("Authorization", "Bearer " + self.token)] * 2)
        self.assertEqual(response.status, 401)
        response = await self.http.get("/api/identity", headers={**self.headers, "Origin": "https://attacker.example"})
        self.assertEqual(response.status, 403)
        response = await self.http.post("/api/platform/tokens", headers=self.operator,
            json={"user_id":self.alice["user_id"], "workspace_id": self.alice["workspace_id"], "admin": True})
        self.assertEqual(response.status, 400)

    async def test_real_cli_login_whoami_and_logout(self):
        profile = self.root / "client" / "client.yaml"
        with patch("uenv.bridge.client_identity.profile_path", return_value=profile), \
             patch("getpass.getpass", return_value=self.token):
            output = io.StringIO()
            with redirect_stdout(output):
                await asyncio.to_thread(main, ["login", "--url", str(self.http.make_url("/")).rstrip("/")])
                await asyncio.to_thread(main, ["whoami"])
            self.assertNotIn(self.token, output.getvalue())
            self.assertIn("alice", output.getvalue())
            connection = load_client_settings(allow_platform=True)
            self.assertTrue(connection.platform)
            self.assertIsNone(connection.server)
            with self.assertRaisesRegex(ValueError, "PLATFORM_COMMAND_NOT_ENABLED"):
                load_client_settings()
            token_file = Path(connection.management_token_file)
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            with redirect_stdout(io.StringIO()):
                await asyncio.to_thread(main, ["logout"])
            self.assertFalse(token_file.exists())
            with self.assertRaisesRegex(ValueError, "PLATFORM_LOGIN_REQUIRED"):
                load_client_settings()
            self.assertEqual((await self.http.get("/api/identity", headers=self.headers)).status, 401)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.profile = Path(self.temp.name) / "client.yaml"
        patcher = patch("uenv.bridge.client_identity.profile_path", return_value=self.profile)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_fallback_when_logged_out_or_invalid_or_revoked(self):
        self.profile.write_text('{"platform":"https://web.example","logged_out":true}')
        with self.assertRaisesRegex(ValueError, "PLATFORM_LOGIN_REQUIRED"): load_client_settings()
        explicit = self.profile.parent / "installed.yaml"
        explicit.write_text("server: http://internal-server\nhub: http://internal-hub\n")
        self.assertEqual(load_client_settings(explicit).server, "http://internal-server")
        self.profile.write_text("platform: https://web.example\nserver: http://internal-server\n")
        with self.assertRaises(ValueError): load_client_settings(allow_platform=True)
        self.profile.write_text("[")
        with self.assertRaises(ValueError): load_client_settings(allow_platform=True)

    def test_failed_login_preserves_previous_profile(self):
        self.profile.write_text("previous")
        with patch.object(client_identity.ManagementGatewayClient, "request", side_effect=ValueError("MANAGEMENT_HTTP_401")):
            with self.assertRaises(ValueError): client_identity.login("https://web.example", "uenv_" + "x" * 64)
        self.assertEqual(self.profile.read_text(), "previous")
        self.assertEqual(list(self.profile.parent.iterdir()), [self.profile])

    def test_remote_logout_failure_still_removes_local_secret_and_blocks_fallback(self):
        token = self.profile.parent / "token-test"
        token.write_text("secret")
        self.profile.write_text(json.dumps({"platform":"https://web.example", "token_file":str(token)}))
        with patch.object(client_identity.ManagementGatewayClient, "request", side_effect=OSError("network down")):
            with self.assertRaisesRegex(ValueError, "REVOCATION_UNCONFIRMED"): client_identity.logout()
        self.assertFalse(token.exists())
        with self.assertRaisesRegex(ValueError, "PLATFORM_LOGIN_REQUIRED"): load_client_settings()

    def test_reject_insecure_remote_origins(self):
        for origin in ("http://example.com", "https://name:password@example.com", "https://example.com/path", "https://example.com?token=abc", "https://example.com:0"):
            with self.assertRaises(ValueError): client_identity.platform_origin(origin)
