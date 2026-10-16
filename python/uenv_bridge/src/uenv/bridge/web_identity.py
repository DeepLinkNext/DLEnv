"""Identity HTTP boundary for Web; no task execution or Hub publication here."""
from aiohttp import web
from .platform_identity import IdentityError

SESSION_COOKIE = '__Host-uenv_session'
IDENTITY_PATHS = frozenset({'/api/identity', '/api/session/revoke', '/api/session/token', '/api/session/tokens', '/api/session/tokens/revoke'})


def bearer(request):
    values = request.headers.getall("Authorization", [])
    if not values and request.cookies.get(SESSION_COOKIE):
        return request.cookies[SESSION_COOKIE]
    if len(values) != 1 or not values[0].startswith("Bearer "):
        raise IdentityError("PLATFORM_AUTH_REQUIRED", 401)
    return values[0][7:]


def install_identity_routes(app, get_store, require_operator):
    def store():
        value = get_store()
        if value is None:
            raise IdentityError("PLATFORM_IDENTITY_NOT_ENABLED", 503)
        return value

    async def body(request, required, optional=()):
        if request.query:
            raise IdentityError("INVALID_IDENTITY_REQUEST")
        value = await request.json()
        if not isinstance(value, dict) or not set(required) <= set(value) or set(value) - set(required) - set(optional):
            raise IdentityError("INVALID_IDENTITY_REQUEST")
        return value

    async def identity(request):
        if request.query:
            raise IdentityError("INVALID_IDENTITY_REQUEST")
        current = store()
        return web.json_response(current.identity(current.authenticate(bearer(request))))

    async def revoke_session(request):
        await body(request, ())
        current = store()
        principal = current.authenticate(bearer(request))
        response = web.json_response(current.revoke_token(principal.token_id, user_id=principal.user_id))
        response.del_cookie(SESSION_COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
        return response

    async def personal_token(request):
        value = await body(request, (), ('name',))
        current = store()
        principal = current.authenticate(bearer(request))
        return web.json_response(current.issue_token(principal.user_id, principal.workspace_id, 30 * 86400, name=value.get("name", "CLI")), status=201)

    async def personal_tokens(request):
        if set(request.query) - {'offset', 'limit'} or len(request.query) != len(set(request.query)):
            raise IdentityError('INVALID_PAGE')
        current = store()
        principal = current.authenticate(bearer(request))
        return web.json_response(current.personal_tokens(principal,
            offset=int(request.query.get('offset', 0)), limit=int(request.query.get('limit', 20))))

    async def revoke_personal_token(request):
        value = await body(request, ('token_id',))
        current = store()
        principal = current.authenticate(bearer(request))
        return web.json_response(current.revoke_personal_token(principal, value['token_id']))

    async def users(request):
        require_operator(request)
        value = await body(request, ("name",))
        return web.json_response(store().create_user(value["name"]), status=201)

    async def workspaces(request):
        require_operator(request)
        value = await body(request, ("name",))
        return web.json_response(store().create_workspace(value["name"]), status=201)

    async def members(request):
        require_operator(request)
        value = await body(request, ("workspace_id", "user_id", "role"))
        return web.json_response(store().set_member(**value))

    async def account_state(request):
        require_operator(request)
        value = await body(request, ("user_id", "active"))
        return web.json_response(store().set_active(**value))

    async def tokens(request):
        require_operator(request)
        value = await body(request, ("user_id", "workspace_id"), ("ttl_seconds",))
        return web.json_response(store().issue_token(**value), status=201)

    async def revoke(request):
        require_operator(request)
        value = await body(request, ("token_id",))
        return web.json_response(store().revoke_token(value["token_id"]))

    async def accounts(request):
        require_operator(request)
        if set(request.query) - {"offset", "limit"} or len(request.query) != len(set(request.query)):
            raise IdentityError("INVALID_PAGE")
        return web.json_response(store().list_accounts(request.match_info["kind"],
            offset=int(request.query.get("offset", 0)), limit=int(request.query.get("limit", 50))))

    app.router.add_get("/api/identity", identity)
    app.router.add_post("/api/session/revoke", revoke_session)
    app.router.add_post("/api/session/token", personal_token)
    app.router.add_get("/api/session/tokens", personal_tokens)
    app.router.add_post("/api/session/tokens/revoke", revoke_personal_token)
    app.router.add_post("/api/platform/users", users)
    app.router.add_post("/api/platform/workspaces", workspaces)
    app.router.add_post("/api/platform/members", members)
    app.router.add_post("/api/platform/account-state", account_state)
    app.router.add_post("/api/platform/tokens", tokens)
    app.router.add_post("/api/platform/tokens/revoke", revoke)
    app.router.add_get("/api/platform/{kind:users|workspaces}", accounts)
