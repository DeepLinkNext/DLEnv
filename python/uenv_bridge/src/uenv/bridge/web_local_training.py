"""Local trainer registration/projection using the existing journal and Server.

Web never launches the customer's process. One immutable registration represents
one launch; a lost launch is inspected, never silently resumed with fresh weights.
"""
import asyncio
from copy import deepcopy
import hashlib
import json
from uuid import uuid4
from aiohttp import web
from .authorized_hub import AuthorizedHub
from .platform_identity import IdentityError
from .web_access import PRINCIPAL
from .training_management import fingerprint


class LocalTraining:
    def __init__(self, get_store, get_journal, hub, invoke, enabled):
        self.store, self.journal, self.hub, self.invoke, self.enabled = get_store, get_journal, hub, invoke, enabled
        self.owner = 'local-training-web-' + uuid4().hex
        self.active = set()

    def context(self, request):
        principal = request.get(PRINCIPAL)
        if principal is None or principal.role not in {'member', 'admin'}:
            raise IdentityError('WORKSPACE_WRITE_REQUIRED',403)
        if not self.enabled():
            raise IdentityError('MODEL_SESSIONS_NOT_CONFIGURED',503)
        return principal

    def saved(self, principal, identifier):
        kind, body = self.journal().operation_request(identifier)
        if kind != 'local_training' or body['owner'] != {'workspace_id':principal.workspace_id,'submitted_by':principal.user_id}:
            raise IdentityError('TRAINING_NOT_FOUND',404)
        return body

    async def create(self, request):
        principal = self.context(request)
        body = await request.json()
        if request.query or not isinstance(body,dict) or set(body)-{'run','trainer','mode','name','validation_run','launch_id','framework'}:
            raise ValueError('INVALID_LOCAL_TRAINING')
        framework = body.get('framework','verl')
        from .integrations import get_framework
        get_framework(framework)
        launch_id = body['launch_id']
        self.journal().validate_id(launch_id)
        from .training_configuration import launch_request
        from .training_jobs import validate_config
        body = {**launch_request(body['run'],body['trainer'],mode=body.get('mode','sync'),
                                validation_run=body.get('validation_run')), 'name':body.get('name',''),
                **({'framework':framework} if 'framework' in body else {})}
        # Installed recipes contain machine-specific agent-loop paths. Web never
        # executes that path; validate against its own identical installed recipe.
        validation_body = deepcopy(body)
        validation_body.pop('name',None)
        validate_config({},validation_body)
        if body['run'].get('purpose') != 'training' or 'validation_run' not in body:
            raise ValueError('TRAINING_AND_HELD_OUT_INPUT_REQUIRED')
        if body['run']['model'].get('credential_ref') or body['run']['model'].get('tokenization'):
            raise ValueError('LOCAL_MODEL_MUST_OWN_TOKENIZATION')
        key = request.headers.get('Idempotency-Key','')
        self.journal().validate_id(key)
        identifier = 'local_' + hashlib.sha256(json.dumps([principal.workspace_id,key]).encode()).hexdigest()
        body['owner'] = {'workspace_id':principal.workspace_id,'submitted_by':principal.user_id}
        body['launch_id'] = launch_id
        policy=self.store().quotas.get(principal.workspace_id)
        await self.invoke(request,lambda c:c.management.workspace_quota(principal.workspace_id,policy))
        if identifier in self.active or len(self.active)>=4:
            raise IdentityError('TRAINING_PREPARATION_CAPACITY',429)
        self.active.add(identifier)
        try:
            current, created = self.journal().begin_operation(identifier,'local_training',fingerprint(body),body)
            if not created and current['state']=='succeeded':
                return web.json_response(current['result'])
            selected = AuthorizedHub(self.hub,self.store().resources,principal)
            def register(client):
                from .client import resolve_hub_run
                resolved,_ = resolve_hub_run(body['run'],selected,client.registry)
                registration = {'training_id':identifier,'name':body['name'],'mode':body['mode'],'framework':framework,
                    'dataset_package':resolved['dataset_package'],
                    'datasets':list({json.dumps({k:v for k,v in source['dataset'].items() if k!='sample_ids'},sort_keys=True):{k:v for k,v in source['dataset'].items() if k!='sample_ids'} for source in (body['run'],body['validation_run'])}.values()),
                    'fingerprint':fingerprint(body),'backend_id':identifier,'execution':'local',**body['owner']}
                client.registry.validate('TrainingRegistration',registration)
                client.management.register_training(registration)
                client.management.begin_training_attempt({'training_id':identifier,'attempt_id':launch_id,'fingerprint':fingerprint(body)})
                return {'training_id':identifier,'training_attempt_id':launch_id}
            result = await self.invoke(request,register)
            self.journal().update_operation(identifier,state='succeeded',result=result)
            return web.json_response(result,status=201)
        finally:
            self.active.discard(identifier)

    async def inputs(self, request):
        principal = self.context(request)
        body = self.saved(principal,request.match_info['training_id'])
        partition = request.match_info['partition']
        authored = body[{'train':'run','validation':'validation_run'}[partition]]
        paged = bool(request.query)
        if paged:
            if set(request.query) != {'offset','limit'}:
                raise ValueError('INVALID_CURSOR')
            offset, limit = int(request.query['offset']), int(request.query['limit'])
            if offset < 0 or not 1 <= limit <= 1000:
                raise ValueError('INVALID_CURSOR')
        selected = AuthorizedHub(self.hub,self.store().resources,principal)
        def prepare(client):
            if paged:
                source = deepcopy(authored)
                dataset = source.pop('dataset')
                ids = dataset.pop('sample_ids',None)
                total = len(ids) if ids is not None else len(selected.dataset_release(dataset)['execution_index']['samples'])
                if offset >= total:
                    raise ValueError('INVALID_CURSOR')
                selection = ({'sample_ids':ids[offset:offset+limit]} if ids is not None
                             else {'offset':offset})
                prepared = client.prepare_hub(source,hub=selected,dataset=dataset,
                    limit=limit,seed=0,**selection)
            else:
                # Released clients request a single projection. Preserve their
                # bounded response; new clients use this same preparation in pages.
                prepared = client.prepare_hub(authored,hub=selected,seed=0)
            if not paged and len(prepared['episodes'])>10000:
                raise ValueError('LOCAL_TRAINING_INPUT_LIMIT')
            run = deepcopy(prepared['run_spec']); run.pop('run_id',None)
            # Public task projection only. Scoring artifacts/answers stay in Web.
            result = {'run':run,'samples':[{'task':e['task']} for e in prepared['episodes']]}
            if paged:
                count = len(result['samples'])
                if count != min(limit,total-offset):
                    raise ValueError('TRAINING_INPUT_COUNT_MISMATCH')
                more = offset+count < total
                result.update(offset=offset,next_offset=offset+count if more else None)
                # Keep the transport bound even when a valid sample is large.
                # Omitted rows are fetched at the next cursor, never skipped.
                while len(json.dumps(result).encode())>15*1024*1024 and len(result['samples'])>1:
                    result['samples'].pop()
                    result['next_offset'] = offset+len(result['samples'])
            if len(json.dumps(result).encode())>15*1024*1024:
                raise ValueError('LOCAL_TRAINING_INPUT_LIMIT')
            return result
        return web.json_response(await self.invoke(request,prepare))

    async def authorize_rollout(self, request, identifier, run, attempt):
        principal = self.context(request)
        saved = self.saved(principal,identifier)
        selected = AuthorizedHub(self.hub,self.store().resources,principal)
        def check(client):
            record = client.management.get('training',identifier)
            if not attempt or record.get('current_attempt_id')!=attempt: raise IdentityError('STALE_TRAINING_ATTEMPT',409)
            if record['stop_requested'] or record.get('observation',{}).get('state') in {'completed','failed','cancelled'}:
                raise IdentityError('TRAINING_NOT_RUNNING',409)
            from .client import resolve_hub_run
            candidate = deepcopy(run)
            dataset = candidate.pop('dataset')
            ids = dataset.pop('sample_ids',None)
            if not isinstance(ids,list) or len(ids)!=1:
                raise ValueError('ONE_NATIVE_TRAINING_SAMPLE_REQUIRED')
            dataset_selected = sample_selected = False
            for source in (saved['run'],saved['validation_run']):
                if {k:v for k,v in source['dataset'].items() if k!='sample_ids'} != dataset:
                    continue
                dataset_selected = True
                if 'sample_ids' in source['dataset'] and ids[0] not in source['dataset']['sample_ids']:
                    continue
                sample_selected = True
                expected,_ = resolve_hub_run(source,selected,client.registry)
                for value in (candidate,expected):
                    value.pop('run_id',None)
                    value['model'].pop('endpoint',None)
                    for key in ('temperature','top_p'):
                        value['model'].get('generation',{}).pop(key,None)
                if candidate == expected:
                    return
            if not dataset_selected:
                raise IdentityError('TRAINING_DATASET_NOT_SELECTED',403)
            if not sample_selected:
                raise IdentityError('TRAINING_SAMPLE_NOT_SELECTED',403)
            raise IdentityError('TRAINING_ROLLOUT_CONFIG_CHANGED',403)
        await self.invoke(request,check)

    async def observe(self, request):
        principal = self.context(request)
        identifier = request.match_info['training_id']
        self.saved(principal,identifier)
        body = await request.json()
        if not isinstance(body,dict) or set(body)-{'state','metrics','training_attempt_id','resources_released','error'} or body.get('state') not in {'running','completed','failed','cancelled'}:
            raise ValueError('INVALID_LOCAL_TRAINING_OBSERVATION')
        if ('resources_released' in body and type(body['resources_released']) is not bool) or body.get('error') not in {None,'TRAINING_RESOURCE_CLEANUP_FAILED'}:
            raise ValueError('INVALID_LOCAL_TRAINING_OBSERVATION')
        # Claim and observe are serialized for this Web process. The original
        # Server lease epoch prevents an old Web process from writing after restart.
        if identifier in self.active:
            raise IdentityError('TRAINING_OBSERVATION_BUSY',409)
        self.active.add(identifier)
        try:
            def update(client):
                record = client.management.get('training',identifier)
                if not body.get('training_attempt_id') or record.get('current_attempt_id')!=body['training_attempt_id']: raise IdentityError('STALE_TRAINING_ATTEMPT',409)
                previous = record.get('observation',{})
                if previous.get('state') in {'completed','failed','cancelled'}:
                    if previous['state'] != body['state']:
                        raise IdentityError('TRAINING_ALREADY_TERMINAL',409)
                    return {'stop_requested':record['stop_requested']}
                lease = client.management.claim('training',identifier,self.owner,training_attempt_id=body['training_attempt_id'])
                observation = {'lease':lease,'sequence':previous.get('sequence',0)+1,'source':'bridge',**body}
                client.registry.validate('ManagementObservation',observation)
                client.management.observe(observation)
                return {'stop_requested':record['stop_requested']}
            return web.json_response(await self.invoke(request,update))
        finally:
            self.active.discard(identifier)

    async def resume(self, request):
        principal=self.context(request)
        identifier=request.match_info['training_id']
        saved=self.saved(principal,identifier)
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'attempt_id','previous_attempt_id','checkpoint_path','checkpoint_step','configuration'}:
            raise ValueError('INVALID_TRAINING_RECOVERY')
        configuration={k:v for k,v in saved.items() if k not in {'owner','launch_id'}}
        if body.pop('configuration')!=configuration: raise IdentityError('TRAINING_RECOVERY_CONFIG_CONFLICT',409)
        # Reuse the unchanged registration; native resume overrides belong only
        # to the attempt. The Server serializes competing recovery requests.
        policy=self.store().quotas.get(principal.workspace_id)
        def begin(client):
            client.management.workspace_quota(principal.workspace_id,policy)
            record=client.management.begin_training_attempt({**body,'training_id':identifier,'fingerprint':fingerprint(saved)})
            if record['current_attempt_id']!=body['attempt_id']: raise IdentityError('STALE_TRAINING_ATTEMPT',409)
            return {'training_id':identifier,'training_attempt_id':body['attempt_id']}
        return web.json_response(await self.invoke(request,begin))

    async def status(self, request):
        principal = self.context(request)
        identifier = request.match_info['training_id']
        self.saved(principal,identifier)
        return web.json_response(await self.invoke(request,lambda c:c.management.get('training',identifier)))

    async def stop(self, request, from_console=False):
        principal = self.context(request)
        identifier = request.match_info['training_id']
        self.saved(principal,identifier)
        options = await request.json()
        attempt=options.get('training_attempt_id')
        if options != ({'cancel_sampling':True} if from_console else ({'training_attempt_id':attempt} if attempt else {})):
            raise ValueError('LOCAL_TRAINING_STOP_INCLUDES_SAMPLING')
        def cancel(client):
            client.management.stop('training',identifier,training_attempt_id=attempt)
            from .training_management import training_snapshot
            record=client.management.get('training',identifier)
            job=training_snapshot(record).get('job',{'submission_id':identifier,'state':'PENDING',
                'start_time_ms':None,'end_time_ms':None})
            return {**job,'stop_requested':True}
        return web.json_response(await self.invoke(request,cancel))

    async def detail(self,request):
        principal = self.context(request)
        identifier = request.match_info['training_id']
        body = self.saved(principal,identifier)
        operation = self.journal().get_operation(identifier)
        # Preserve the existing UI's training operation view; the internal local
        # registration receipt is not a Ray JobSubmission receipt.
        operation = {k:v for k,v in operation.items() if k!='result'}
        operation['kind']='training'
        from .training_management import training_snapshot
        record = await self.invoke(request,lambda c:c.management.get('training',identifier))
        return web.json_response({'operation':operation,'local_execution':True,'framework':body.get('framework','verl'),
            **{k:body[k] for k in ('name','run','trainer','mode')},'attempts':record.get('attempts',[]),'current_attempt_id':record.get('current_attempt_id'),**training_snapshot(record)})

    async def output(self,request):
        principal = self.context(request)
        identifier = request.match_info['training_id']
        self.saved(principal,identifier)
        action=request.match_info['output']
        if set(request.query)-{'offset','limit'}: raise ValueError('INVALID_CURSOR')
        offset=int(request.query.get('offset',0)); limit=int(request.query.get('limit',100))
        if offset<0 or not 1<=limit<=100: raise ValueError('INVALID_CURSOR')
        if action=='metrics':
            record=await self.invoke(request,lambda c:c.management.get('training',identifier))
            summary=record.get('observation',{}).get('metrics')
            rows=[]
            if summary:
                rows=[{'training_attempt_id':record.get('current_attempt_id'),'step':summary['step'],'data':{target:summary[source] for source,target in
                    ([('mean_reward','rollout/raw_reward'),('loss','train/pg_loss')] if self.saved(principal,identifier).get('framework')=='slime' else [('mean_reward','critic/rewards/mean'),('loss','actor/pg_loss')]) if source in summary}}]
            return web.json_response({'records':rows,'next_offset':0,'reset':True,'has_more':False})
        if action=='runs':
            def read(client):
                page=client.management.catalog(training_id=identifier,workspace_id=principal.workspace_id,offset=offset,limit=limit)
                if page.get('workspace_id')!=principal.workspace_id: raise ValueError('WORKSPACE_QUERY_NOT_SUPPORTED')
                return page
            return web.json_response(await self.invoke(request,read))
        raise IdentityError('OUTPUT_REMAINS_ON_LOCAL_MACHINE',404)

    def install(self, app):
        app.router.add_post('/api/local-trainings',self.create)
        app.router.add_post('/api/local-trainings/{training_id}/resume',self.resume)
        app.router.add_get('/api/local-trainings/{training_id}',self.status)
        app.router.add_post('/api/local-trainings/{training_id}/stop',self.stop)
        app.router.add_post('/api/local-trainings/{training_id}/observe',self.observe)
        app.router.add_get('/api/local-trainings/{training_id}/inputs/{partition:train|validation}',self.inputs)
