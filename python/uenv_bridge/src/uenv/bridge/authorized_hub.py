"""Authorize existing Hub reads before the trusted preparation pipeline uses them."""
from uenv.sdk.hub import HubClient


class AuthorizedHub(HubClient):
    def __init__(self, hub, policy, principal, *, permission='execute'):
        super().__init__(hub.origin.geturl())
        self.hub, self.policy, self.principal, self.permission = hub, policy, principal, permission
        self.origin, self.cache = hub.origin, None

    def require(self, kind, ref):
        return self.policy.require(self.principal, kind, ref['id'],
            ref['revision' if kind == 'data' else 'version'], permission=self.permission)

    def package(self, ref):
        self.require('package',ref)
        return self.hub.package(ref)

    def data(self, ref):
        self.require('data',ref)
        result = self.hub.data(ref)
        self.require('package',result['dataset_package'])
        return result

    def dataset_release(self, ref):
        self.data(ref)
        return self.hub.dataset_release(ref)

    def samples(self, dataset, **kwargs):
        self.data(dataset)
        return self.hub.samples(dataset, **kwargs)

    def iter_samples(self, dataset, **kwargs):
        self.data(dataset)
        return self.hub.iter_samples(dataset, **kwargs)

    def _cached_file(self, query):
        self.require('package' if 'package' in query else 'data', query.get('package',query.get('dataset')))
        return self.hub._cached_file(query)

    def cached_data_file(self, manifest, ref):
        self.data(manifest['dataset'])
        return self.hub.cached_data_file(manifest,ref)
