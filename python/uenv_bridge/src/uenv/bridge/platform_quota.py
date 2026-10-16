"""Platform policy in IdentityStore; live execution usage stays in Server."""
import json
from aiohttp import web
from .platform_identity import IdentityError, _identifier
from .web_access import PRINCIPAL

DEFAULT = dict(max_pending_runs=32, max_queued_episodes=256,
    max_running_episodes=8, max_preparing_episodes=2,
    max_upload_bytes=256*1024*1024, max_stored_bytes=1024*1024*1024, max_transfers=2,
    max_result_bytes=10*1024**3, max_image_bytes=50*1024**3,
    result_retention_days=30, image_retention_days=7)


class QuotaPolicy:
    def __init__(self, store):
        self.store = store
        with store._lock, store._db:
            store._db.execute('CREATE TABLE IF NOT EXISTS quota_policies(workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id),policy TEXT NOT NULL)')

    def get(self, workspace_id):
        _identifier(workspace_id)
        with self.store._lock, self.store._db:
            if self.store._db.execute('SELECT 1 FROM workspaces WHERE id=?',(workspace_id,)).fetchone() is None:
                raise IdentityError('WORKSPACE_NOT_FOUND',404)
            self.store._db.execute('INSERT OR IGNORE INTO quota_policies VALUES(?,?)',(workspace_id,json.dumps(DEFAULT)))
            saved = json.loads(self.store._db.execute('SELECT policy FROM quota_policies WHERE workspace_id=?',(workspace_id,)).fetchone()[0])
            policy = {**DEFAULT, **saved}
            if policy != saved:
                self.store._db.execute('UPDATE quota_policies SET policy=? WHERE workspace_id=?',(json.dumps(policy),workspace_id))
            return policy

    def set(self, workspace_id, policy):
        if not isinstance(policy,dict) or set(policy)!=set(DEFAULT) or any(type(v) is not int or not 1<=v<=2**53-1 for v in policy.values()):
            raise IdentityError('INVALID_QUOTA_POLICY')
        if policy['max_preparing_episodes']>policy['max_running_episodes'] or policy['max_upload_bytes']>policy['max_stored_bytes']:
            raise IdentityError('INVALID_QUOTA_POLICY')
        self.get(workspace_id)
        with self.store._lock, self.store._db:
            self.store._db.execute('UPDATE quota_policies SET policy=? WHERE workspace_id=?',(json.dumps(policy),workspace_id))
        return policy


def install_quota_routes(app, get_store, invoke, require_operator, invoke_hub):
    async def snapshot(request,space,policy):
        result=await invoke(request,lambda c:c.management.workspace_quota(space,policy))
        result["image_storage"]=await invoke_hub(lambda hub:hub.image_storage(space))
        return web.json_response(result)
    async def read(request):
        if request.query: raise ValueError('UNEXPECTED_QUERY')
        space=request[PRINCIPAL].workspace_id
        policy=get_store().quotas.get(space)
        return await snapshot(request,space,policy)
    async def update(request):
        require_operator(request)
        space=request.match_info['workspace_id']
        policy=get_store().quotas.set(space,await request.json())
        return await snapshot(request,space,policy)
    app.router.add_get('/api/quota',read)
    app.router.add_put('/api/platform/quotas/{workspace_id}',update)
