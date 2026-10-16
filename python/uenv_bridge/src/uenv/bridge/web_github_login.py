"""GitHub identity verification feeding the existing platform account/token store."""
import base64
import hashlib
import hmac
import logging
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientSession, ClientTimeout, ClientError, web
from .platform_identity import IdentityError
from .web_identity import SESSION_COOKIE

AUTH_PATHS = frozenset({'/api/auth/github/start', '/api/auth/github/callback'})
STATE_COOKIE = '__Host-uenv_oauth'


class GitHubLogin:
    def __init__(self, settings, get_store):
        self.settings, self.get_store, self.pending = settings, get_store, {}
        self.proxy_url = None
        if settings is None:
            return
        required = {'origin', 'client_id', 'client_secret_file'}
        if (not isinstance(settings, dict) or not required <= set(settings)
                or set(settings) - required - {'proxy_url'}):
            raise ValueError('INVALID_GITHUB_LOGIN_SETTINGS')
        if 'proxy_url' in settings:
            value = settings['proxy_url']
            if not isinstance(value, str):
                raise ValueError('INVALID_GITHUB_PROXY_URL')
            proxy = urlsplit(value)
            if (proxy.scheme not in {'http', 'https'} or not proxy.hostname
                    or proxy.username is not None or proxy.password is not None
                    or proxy.path not in {'', '/'} or proxy.query or proxy.fragment
                    or proxy.port == 0 or any(c.isspace() for c in value)):
                raise ValueError('INVALID_GITHUB_PROXY_URL')
            self.proxy_url = value
        origin = urlsplit(settings['origin'])
        if (origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
                or origin.path not in {'', '/'} or origin.query or origin.fragment):
            raise ValueError('GITHUB_LOGIN_REQUIRES_HTTPS_ORIGIN')
        if not isinstance(settings['client_id'], str) or not re.fullmatch(r'[A-Za-z0-9_.-]{8,128}', settings['client_id']):
            raise ValueError('INVALID_GITHUB_CLIENT_ID')
        self.origin = settings['origin'].rstrip('/')
        self.callback = self.origin + '/api/auth/github/callback'
        path = Path(settings['client_secret_file'])
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 4096:
            raise ValueError('GITHUB_SECRET_FILE_MUST_BE_PRIVATE')
        self.secret = path.read_text().strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,256}', self.secret):
            raise ValueError('INVALID_GITHUB_CLIENT_SECRET')

    def _check(self, request):
        if self.settings is None:
            raise IdentityError('GITHUB_LOGIN_NOT_CONFIGURED', 503)
        if request.host != urlsplit(self.origin).netloc:
            raise IdentityError('GITHUB_LOGIN_ORIGIN_MISMATCH', 403)

    async def start(self, request):
        self._check(request)
        if request.query:
            raise IdentityError('INVALID_LOGIN_REQUEST')
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        if len(self.pending) >= 1024:
            raise IdentityError('LOGIN_BUSY', 429)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        self.pending[state] = (now + 600, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        response = web.HTTPFound('https://github.com/login/oauth/authorize?' + urlencode({
            'client_id': self.settings['client_id'], 'redirect_uri': self.callback,
            'state': state, 'scope': '', 'code_challenge': challenge, 'code_challenge_method': 'S256'}))
        response.set_cookie(STATE_COOKIE, state, max_age=600, secure=True, httponly=True, samesite='Lax', path='/')
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    async def exchange(self, code, verifier):
        # Only an explicit operator-selected proxy; never inherit ambient proxies.
        # HTTPS still verifies GitHub end-to-end, including through CONNECT.
        async with ClientSession(timeout=ClientTimeout(total=20), trust_env=False) as session:
            async with session.post('https://github.com/login/oauth/access_token',
                    headers={'Accept': 'application/json'}, allow_redirects=False, proxy=self.proxy_url,
                    data={'client_id': self.settings['client_id'], 'client_secret': self.secret,
                          'code': code, 'code_verifier': verifier, 'redirect_uri': self.callback}) as r:
                if r.status != 200:
                    raise IdentityError('GITHUB_LOGIN_FAILED', 502)
                payload = await r.json()
            if not isinstance(payload, dict):
                raise IdentityError('GITHUB_LOGIN_FAILED', 502)
            token = payload.get('access_token')
            if not isinstance(token, str) or not 1 <= len(token) <= 1024 or str(payload.get('token_type', '')).lower() != 'bearer':
                raise IdentityError('GITHUB_LOGIN_FAILED', 502)
            async with session.get('https://api.github.com/user', allow_redirects=False, proxy=self.proxy_url,
                    headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                             'User-Agent': 'UEnv-Login'}) as r:
                if r.status != 200:
                    raise IdentityError('GITHUB_LOGIN_FAILED', 502)
                return await r.json()

    async def callback_route(self, request):
        self._check(request)
        states = request.query.getall('state', [])
        cookie = request.cookies.get(STATE_COOKIE, '')
        if len(states) != 1 or not cookie or not hmac.compare_digest(states[0], cookie):
            raise IdentityError('INVALID_LOGIN_STATE', 403)
        pending = self.pending.pop(cookie, None)
        if pending is None or pending[0] <= time.monotonic():
            raise IdentityError('LOGIN_EXPIRED', 403)
        response = web.HTTPFound('/')
        response.del_cookie(STATE_COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
        response.headers['Referrer-Policy'] = 'no-referrer'
        if request.query.get('error'):
            response.headers['Location'] = '/?login_error=cancelled'
            return response
        codes = request.query.getall('code', [])
        if len(codes) != 1 or not 1 <= len(codes[0]) <= 512:
            raise IdentityError('INVALID_LOGIN_CODE')
        stage = 'provider_exchange'
        try:
            profile = await self.exchange(codes[0], pending[1])
            stage = 'platform_identity'
            if not isinstance(profile, dict) or profile.get('type') != 'User':
                raise IdentityError('INVALID_GITHUB_IDENTITY')
            store = self.get_store()
            account = store.github_account(profile.get('id'), profile.get('login'))
            issued = store.issue_token(account['user_id'], account['workspace_id'], purpose='browser')
        except (IdentityError, ClientError, TimeoutError, ValueError, KeyError) as error:
            # Exception messages/provider bodies may contain credentials or codes.
            logging.getLogger(__name__).warning('GitHub login failed: stage=%s category=%s', stage, type(error).__name__)
            response.headers['Location'] = '/?login_error=failed'
            return response
        # GitHub credentials are never persisted or sent to the browser. The
        # cookie holds an ordinary revocable UEnv token, hashed by IdentityStore.
        response.set_cookie(SESSION_COOKIE, issued['token'], max_age=86400, secure=True, httponly=True, samesite='Lax', path='/')
        return response

    def install(self, app):
        app.router.add_get('/api/auth/github/start', self.start)
        app.router.add_get('/api/auth/github/callback', self.callback_route)
