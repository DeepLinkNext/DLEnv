"""Hub JSON transport through Web; validation stays in the existing SDK client.

No internal Hub origin or service token is sent to the customer. The original SDK
builds and validates publications; Web enforces ownership before Hub side effects.
"""
import json
from urllib.parse import urlencode
from contextlib import contextmanager
from uenv.sdk.hub import _refs
from uenv.sdk.package_release import verify_release
from uenv.sdk.hub import HubClient


class GatewayHubClient(HubClient):
    def publication_id(self, identity):
        """Resolve author shorthand using the logged-in workspace, before sealing bytes."""
        namespace = self.gateway.request('/hub/namespace')['namespace']
        if identity.startswith(namespace):
            return identity
        # Explicit workspace IDs are never rebound to the current account.
        if identity.startswith(namespace.split('/', 1)[0] + '/'):
            raise ValueError('HUB_NAMESPACE_REQUIRED: ID belongs to another workspace')
        return namespace + identity

    def __init__(self, gateway, *, view='all'):
        if view not in {'all', 'public', 'mine'}:
            raise ValueError('INVALID_HUB_VIEW')
        super().__init__(gateway.origin)
        self.gateway, self.view = gateway, view

    def preview_samples(self, dataset, *, offset=0, limit=20):
        """Read Web's task-only projection, not private execution samples."""
        query = {'dataset': dataset, 'offset': offset, 'limit': limit}
        self._registry.validate('HubSampleQuery', query)
        return self.gateway.request('/datasets/samples', query)

    def _open(self, method, path, body=None, headers=None, *, timeout=None):
        if (method == 'PUT' and path.startswith('/files/')) or (method == 'POST' and path == '/files/read'):
            response = self.gateway._open('/hub' + path, body, raw=True, method=method,
                                          headers=headers, timeout=timeout)
            return response, response
        raise ValueError('PLATFORM_HUB_OPERATION_NOT_ENABLED')

    @contextmanager
    def _cached_file(self, query):
        self.gateway.request('/hub/files/check', query)
        with super()._cached_file(query) as path:
            yield path

    def install_package(self, component, cache):
        manifest, resolved = self.package(component)
        for ref in _refs(manifest):
            self.gateway.request('/hub/files/check', {'package':resolved, 'artifact':ref})
        return super().install_package(component, cache)

    def publish_package(self, directory, component):
        manifest, _, _, _ = verify_release(directory, component)
        self.gateway.request('/hub/reserve', {'kind':'package', 'id':manifest['id']})
        return super().publish_package(directory, component)


    def _json(self, path, body, **kwargs):
        routes = {'/data/list':'/datasets', '/data/catalog':'/datasets/catalog',
                  '/data/versions':'/datasets/catalog', '/packages/catalog':'/packages/catalog',
                  '/packages/list':'/packages', '/releases/list':'/releases'}
        if path == '/packages/resolve':
            return self.gateway.request('/packages/resolve', body['implementation'])['manifest']
        if path == '/data/resolve':
            return self.gateway.request('/datasets/resolve', body)
        publications = {'/packages/publish':'package', '/data/publish':'data', '/data/publications':'declaration'}
        if path == '/images/import':
            return self.gateway.request('/hub/images/import',body,**kwargs)
        if path in publications:
            return self.gateway.request('/hub/publications/' + publications[path], body, **kwargs)
        if path not in routes or 'scope' in body:
            raise ValueError('PLATFORM_HUB_OPERATION_NOT_ENABLED')
        return self.gateway.request(routes[path] + '?' + urlencode({**body, 'view':self.view}))
