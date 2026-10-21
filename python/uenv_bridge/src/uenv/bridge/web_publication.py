"""Customer publication transport. Builds/Adapters remain in the author's SDK.

Hub owns immutable validation and publication. The existing Web journal records
intent and byte receipts; ResourcePolicy owns namespace and visibility only.
"""
import asyncio
import hashlib
import json
from pathlib import Path
from uuid import uuid4
from aiohttp import web
from uenv.sdk.hub import _refs, ImageStorageQuotaExceeded
from uenv.sdk.schema_registry import canonical_bytes
from .platform_identity import IdentityError
from .web_access import PRINCIPAL


def upload_identity(principal, reference):
    return hashlib.sha256(canonical_bytes([principal.workspace_id, reference['digest'],
        reference['size_bytes'], reference['media_type']])).hexdigest()


def install_publication_routes(app, get_store, get_journal, invoke_hub, registry, enabled, image_prefixes=None):
    # Serialize the same version in this single-journal process, including retries.
    # Different operations use the existing bounded Hub executor.
    committing = set()
    uploading = {}
    importing = set()
    image_prefixes = image_prefixes or {}
    if not isinstance(image_prefixes,dict): raise ValueError('INVALID_IMAGE_PUBLICATION_POLICY')
    import re
    for workspace,prefixes in image_prefixes.items():
        if (not isinstance(workspace,str) or not isinstance(prefixes,list) or len(prefixes)>32
                or any(not isinstance(p,str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]+(?::[0-9]+)?/(?:[a-z0-9._-]+/)+',p) for p in prefixes)):
            raise ValueError('INVALID_IMAGE_PUBLICATION_POLICY')

    def image_identity(principal,image):
        return 'image_' + hashlib.sha256(canonical_bytes([principal.workspace_id,image])).hexdigest()

    async def import_image(request):
        principal,_,journal=context(request)
        if request.query: raise ValueError('UNEXPECTED_QUERY')
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'image'}: raise ValueError('EXPECTED_IMAGE_REFERENCE')
        registry.validate('HubImageImport',body)
        image=body['image']
        if not any(image.startswith(prefix) for prefix in image_prefixes.get(principal.workspace_id,[])):
            raise IdentityError('IMAGE_SOURCE_NOT_AUTHORIZED',403)
        identifier=image_identity(principal,image)
        if identifier in importing or len(importing)>=4:
            raise IdentityError('IMAGE_IMPORT_CAPACITY',429)
        importing.add(identifier)
        try:
            saved={'owner':principal.workspace_id,**body}
            operation,_=journal.begin_operation(identifier,'image_import',hashlib.sha256(canonical_bytes(saved)).hexdigest(),saved)
            quota=get_store().quotas.get(principal.workspace_id)
            storage={'workspace_id':principal.workspace_id,'max_bytes':quota['max_image_bytes'],
                     'retention_days':quota['image_retention_days']}
            # Revalidate at Hub even after success: an unpublished import may
            # have expired and been reclaimed since the saved receipt.
            result=await invoke_hub(lambda hub:hub.import_image(image,storage=storage))
            registry.validate('DatasetImage',result)
            if result['image']!=image: raise ValueError('IMAGE_IDENTITY_MISMATCH')
            journal.update_operation(identifier,state='succeeded',result=result)
            return web.json_response(result)
        except ImageStorageQuotaExceeded:
            journal.update_operation(identifier,state='failed',error='WORKSPACE_IMAGE_STORAGE_QUOTA')
            raise IdentityError('WORKSPACE_IMAGE_STORAGE_QUOTA',429) from None
        except Exception:
            journal.update_operation(identifier,state='unknown',error='IMAGE_IMPORT_UNCONFIRMED')
            raise
        finally:
            importing.discard(identifier)

    def context(request):
        principal = request.get(PRINCIPAL)
        if principal is None:
            raise IdentityError('WORKSPACE_IDENTITY_REQUIRED', 403)
        if principal.role not in {'admin', 'member'}:
            raise IdentityError('WORKSPACE_WRITE_REQUIRED', 403)
        if not enabled():
            raise IdentityError('PUBLICATION_NOT_ENABLED', 503)
        return principal, get_store().resources, get_journal()

    async def namespace(request):
        principal, policy, _ = context(request)
        return web.json_response({'namespace': policy.namespace(principal)})

    async def reserve(request):
        principal, policy, _ = context(request)
        body = await request.json()
        if request.query or not isinstance(body, dict) or set(body) != {'kind', 'id'}:
            raise ValueError('EXPECTED_RESOURCE_ID')
        policy.reserve(principal, body['kind'], body['id'])
        return web.json_response(body)

    async def upload(request):
        principal, _, journal = context(request)
        quota=get_store().quotas.get(principal.workspace_id)
        if request.query or request.content_length is None or not 0 <= request.content_length <= min(quota['max_upload_bytes'],256*1024*1024):
            raise ValueError('BOUNDED_CONTENT_LENGTH_REQUIRED')
        digest = request.match_info['digest']
        reference = {'uri': 'blob', 'digest': digest, 'size_bytes': request.content_length,
                     'media_type': request.headers.get('Content-Type', 'application/octet-stream')}
        registry.validate('ArtifactRef', reference)
        if (len(uploading)>=8 or sum(size for _,size in uploading.values())+request.content_length>512*1024*1024
                or sum(owner==principal.workspace_id for owner,_ in uploading.values())>=quota["max_transfers"]):
            raise IdentityError('UPLOAD_CAPACITY',429)
        upload_slot = uuid4().hex
        uploading[upload_slot] = (principal.workspace_id,request.content_length)
        # Never skip receiving/verifying bytes based on a global content-address hit.
        try:
            root = journal.owned_directory('uploads', uuid4().hex)
        except BaseException:
            uploading.pop(upload_slot,None)
            raise
        path = root / 'blob'
        size, hasher = 0, hashlib.sha256()
        try:
            with path.open('xb') as output:
                path.chmod(0o600)
                async for chunk in request.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > reference['size_bytes']:
                        raise ValueError('UPLOAD_SIZE_MISMATCH')
                    hasher.update(chunk)
                    output.write(chunk)
            if size != reference['size_bytes'] or 'sha256:' + hasher.hexdigest() != digest:
                raise ValueError('UPLOAD_IDENTITY_MISMATCH')
            identifier = upload_identity(principal, reference)
            try:
                journal.verified_upload(identifier, reference)
            except KeyError:
                journal.register_upload(identifier, reference['media_type'], size, digest,workspace_id=principal.workspace_id,max_stored_bytes=quota['max_stored_bytes'])
            actual = await invoke_hub(lambda hub: hub.upload(path, media_type=reference['media_type']))
            if any(actual[k] != reference[k] for k in ('digest', 'size_bytes', 'media_type')):
                raise ValueError('UPLOAD_IDENTITY_MISMATCH')
            return web.json_response(actual)
        finally:
            uploading.pop(upload_slot,None)
            path.unlink(missing_ok=True)
            root.rmdir()

    async def publish(request):
        principal, policy, journal = context(request)
        kind = request.match_info['kind']
        body = await request.json()
        registry.validate({'package':'PackageManifest', 'data':'HubDataManifest',
                           'declaration':'HubDataPublication'}[kind], body)
        if request.query:
            raise ValueError('UNEXPECTED_QUERY')
        if kind == 'package':
            identities = [('package', body['id'], body['version'])]
            refs, dependency = _refs(body), None
        else:
            dependency = body['dataset_package']
            policy.require(principal, 'package', dependency['id'], dependency['version'], permission='source')
            datasets = body['partitions'] if kind == 'declaration' else [body['dataset']]
            identities = [('data', d['id'], d['revision']) for d in datasets]
            refs = [] if kind == 'declaration' else body['files'] + body['schemas'] + body['artifacts'] + [body['execution_index']]
            if kind == 'data':
                for image in body.get('images',[]):
                    try:
                        receipt=journal.get_operation(image_identity(principal,image['image']))
                    except KeyError:
                        raise IdentityError('WORKSPACE_IMAGE_IMPORT_REQUIRED',403) from None
                    if receipt['state']!='succeeded' or receipt.get('result')!=image:
                        raise IdentityError('WORKSPACE_IMAGE_IMPORT_REQUIRED',403)
        for resource_kind, id, version in identities:
            policy.reserve(principal, resource_kind, id)
        for reference in refs:
            journal.verified_upload(upload_identity(principal, reference), reference)
        # The first intent fixes the manifest, not merely a client-chosen retry key.
        key = hashlib.sha256(canonical_bytes([principal.workspace_id, kind, [list(identity) for identity in identities],
            body.get('dataset', body.get('partitions'))])).hexdigest()
        fingerprint = hashlib.sha256(canonical_bytes(body)).hexdigest()
        operation_kind = 'package_publish' if kind == 'package' else 'dataset_publish'
        current, created = journal.begin_operation(key, operation_kind, fingerprint,
            {'owner': {'workspace_id':principal.workspace_id, 'submitted_by':principal.user_id},
             'publication_kind':kind, 'manifest':body})
        if current['state'] == 'succeeded':
            return web.json_response(current['result'])
        if key in committing:
            raise IdentityError('PUBLICATION_IN_PROGRESS', 409)
        committing.add(key)
        try:
            if not created:
                journal.retry_operation(key)
            # Hub endpoints validate immutable manifests and uploaded bytes. No build runs here.
            result = await invoke_hub(lambda hub: hub._json(
                {'package':'/packages/publish', 'data':'/data/publish', 'declaration':'/data/publications'}[kind],
                body, timeout=hub.publication_timeout))
            if kind == 'package':
                expected = {'id':body['id'], 'version':body['version'],
                            'digest':'sha256:' + hashlib.sha256(canonical_bytes(body)).hexdigest()}
            else:
                expected = body
            if result != expected:
                raise ValueError('HUB_PUBLICATION_IDENTITY_MISMATCH')
            if kind != 'declaration':
                for resource_kind, id, version in identities:
                    policy.published(principal, resource_kind, id, version,
                        dependencies=() if dependency is None else [(dependency['id'], dependency['version'])])
            journal.update_operation(key, state='succeeded', stage='published', result=result)
            return web.json_response(result)
        except BaseException:
            journal.update_operation(key, state='unknown', error='PUBLICATION_UNCONFIRMED')
            raise
        finally:
            committing.discard(key)

    async def read_file(request):
        principal = request.get(PRINCIPAL)
        if principal is None:
            raise IdentityError('WORKSPACE_IDENTITY_REQUIRED', 403)
        query = await request.json()
        registry.validate('HubFileQuery', query)
        if request.query or 'package' not in query:
            # Raw data shards contain scoring material; task previews use /datasets/samples.
            raise IdentityError('SCORING_DOWNLOAD_NOT_ENABLED', 403)
        component, reference = query['package'], query['artifact']
        get_store().resources.require(principal, 'package', component['id'], component['version'], permission='source')
        def read(hub):
            manifest, actual = hub.package(component)
            if reference not in _refs(manifest):
                raise ValueError('FILE_NOT_IN_MANIFEST')
            with hub._cached_file({'package':actual, 'artifact':reference}) as path:
                # Copy to a private response file: the SDK's temporary cache can expire.
                root = get_journal().owned_directory('uploads', uuid4().hex)
                target = root / 'response'
                import shutil
                try:
                    shutil.copyfile(path, target)
                    target.chmod(0o600)
                except BaseException:
                    target.unlink(missing_ok=True); root.rmdir()
                    raise
                return target
        if request.path.endswith('/check'):
            def check(hub):
                manifest, _ = hub.package(component)
                if reference not in _refs(manifest):
                    raise ValueError('FILE_NOT_IN_MANIFEST')
            await invoke_hub(check)
            return web.json_response({'authorized':True})
        path = await invoke_hub(read)
        response = web.StreamResponse(headers={'Content-Type':reference['media_type'],
            'Content-Length':str(reference['size_bytes']), 'Cache-Control':'no-store'})
        try:
            await response.prepare(request)
            with path.open('rb') as source:
                while chunk := await asyncio.to_thread(source.read, 65536):
                    await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            path.unlink(missing_ok=True)
            path.parent.rmdir()

    async def visibility(request):
        principal, policy, _ = context(request)
        body = await request.json()
        if request.query or not isinstance(body, dict) or set(body) - {'kind','id','version','visibility','public_inputs','public_source','public_execute'}:
            raise ValueError('INVALID_HUB_VISIBILITY')
        kind, id, version = body['kind'], body['id'], body['version']
        policy.require_owner(principal, kind, id)
        result = policy.set_visibility(principal, **body)
        return web.json_response(result)

    app.router.add_get('/api/hub/namespace', namespace)
    app.router.add_post('/api/hub/reserve', reserve)
    app.router.add_put('/api/hub/files/{digest}', upload)
    app.router.add_post('/api/hub/files/read', read_file)
    app.router.add_post('/api/hub/files/check', read_file)
    app.router.add_post('/api/hub/publications/{kind:package|data|declaration}', publish)
    app.router.add_post('/api/hub/visibility', visibility)
    app.router.add_post('/api/hub/images/import', import_image)
