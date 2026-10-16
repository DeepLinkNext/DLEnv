"""Workspace policy at existing Web Hub routes; no content or execution store."""
from aiohttp import web
from .platform_identity import IdentityError
from .web_access import PRINCIPAL


def scope_query(request, identities, query, kind):
    view = request.query.get('view', 'all')
    if view not in {'all', 'public', 'mine'}:
        raise IdentityError('INVALID_HUB_VIEW')
    principal = request.get(PRINCIPAL)
    if principal is not None:
        query['scope'] = identities.resources.scope(principal, kind, view=view)
    elif view != 'all':
        raise IdentityError('WORKSPACE_IDENTITY_REQUIRED', 403)


def require_resource(request, identities, kind, reference, *, permission='discover'):
    principal = request.get(PRINCIPAL)
    if principal is not None:
        identities.resources.require(principal, kind, reference['id'],
            reference['revision' if kind == 'data' else 'version'], permission=permission)


def install_resource_routes(app, get_store, require_operator, invoke_hub, registry):
    async def assign(request):
        require_operator(request)
        identities = get_store()
        if identities is None:
            raise IdentityError('PLATFORM_IDENTITY_NOT_ENABLED', 503)
        body = await request.json()
        if request.query or not isinstance(body, dict) or set(body) - {
                'kind','reference','workspace_id','visibility','public_inputs','public_source','public_execute'} or not {
                'kind','reference','workspace_id'} <= set(body):
            raise IdentityError('INVALID_HUB_ACCESS_REQUEST')
        kind, reference = body['kind'], body['reference']
        if kind not in {'package', 'data'}:
            raise IdentityError('INVALID_HUB_RESOURCE')
        registry.validate('ComponentRef' if kind == 'package' else 'DatasetRef', reference)
        if kind == 'package':
            manifest, resolved = await invoke_hub(lambda hub: hub.package(reference))
            version, dependencies = resolved['version'], ()
        else:
            manifest = await invoke_hub(lambda hub: hub.data(reference))
            version = manifest['dataset']['revision']
            package = manifest['dataset_package']
            dependencies = ((package['id'], package['version']),)
        result = identities.resources.assign(kind=kind, id=reference['id'], version=version,
            workspace_id=body['workspace_id'], visibility=body.get('visibility','private'),
            public_execute=body.get('public_execute',False), public_inputs=body.get('public_inputs',False), public_source=body.get('public_source',False),
            dependencies=dependencies)
        return web.json_response(result)

    app.router.add_post('/api/platform/hub/access', assign)
