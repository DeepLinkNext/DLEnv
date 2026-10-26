"""Real HTTP/WebSocket and local preparation; explicit Server/VeRL CPU doubles."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit
from unittest.mock import Mock,patch
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from uenv.bridge.web import create_app
from uenv.bridge.web_state import SubmissionJournal
from uenv.bridge.management_gateway import ManagementGatewayClient,GatewayError
from uenv.bridge.model_sessions import OutboundModelSession
from uenv.bridge.platform_identity import IdentityStore
from uenv.bridge.integrations.verl.configuration import load_template
from uenv.bridge.integrations.verl.local import prepare as prepare_local
from tests import test_training_consumer as training_fixtures


class CustomerModelTrainingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = training_fixtures.TrainingConsumerTests(); self.fixture.setUp()
        self.client = Mock(registry=self.fixture.registry, index={
            'schemas':list(self.fixture.registry.extensions.values())})
        self.client.__enter__ = Mock(return_value=self.client); self.client.__exit__ = Mock(return_value=False)
        self.records = {}
        self.batches = {}
        def register(kind,value):
            identifier = value[kind+'_id']
            record = {'target':{'kind':kind,'id':identifier},kind:deepcopy(value),'stop_requested':False}
            self.records.setdefault(identifier,record)
            return self.records[identifier]
        self.client.management.register_run.side_effect = lambda v:register('run',v)
        self.client.management.register_training.side_effect = lambda v:register('training',v)
        self.client.management.get.side_effect = lambda kind,id:deepcopy(self.records[id])
        self.client.management.claim.side_effect = lambda kind,id,owner,**kwargs:{'target':{'kind':kind,'id':id},'owner':owner,'epoch':1,'expires_at_ms':9999999999999}
        self.client.management.observe.side_effect = lambda v:self.records[v['lease']['target']['id']].update(observation=v)
        def attempt(value):
            record=self.records[value['training_id']]
            record['current_attempt_id']=value['attempt_id']
            return record
        self.client.management.begin_training_attempt.side_effect=attempt
        from uenv.bridge.platform_quota import DEFAULT
        self.client.management.workspace_quota.side_effect=lambda space,policy=None:{'workspace_id':space,'policy':policy or DEFAULT,'pending_runs':0,'queued_episodes':0,'running_episodes':0,'result_charged_bytes':7}
        self.client.results.return_value = []
        def prepare(run,**kwargs):
            batch = deepcopy(self.fixture.batch)
            batch['run_spec'] = {k:deepcopy(v) for k,v in run.items() if k!='dataset'}
            batch['run_spec'].setdefault('run_id','projected-input')
            for e in batch['episodes']:
                e['task']['dataset'] = {k:v for k,v in run.get('dataset',e['task']['dataset']).items() if k!='sample_ids'}
            self.batches[batch['run_spec']['run_id']] = batch
            return batch
        self.client.prepare_hub.side_effect = prepare
        self.client.run_spec.side_effect = lambda id:deepcopy(self.batches[id]['run_spec'])
        self.client.run_status.side_effect = lambda id: {
            'run_id':id,'cancellation_requested':False,'counts':[]}
        self.operator_token='operator_'+'x'*40; self.worker_token='worker_'+'w'*40
        for name,value in [('operator',self.operator_token),('worker',self.worker_token)]:
            path=self.root/name; path.write_text(value); path.chmod(0o600)
        state=self.root/'state'
        with_journal=SubmissionJournal(state,'http://server')
        with_journal.begin_operation('session-credential','credential_register','a'*64,{})
        with_journal.update_operation('session-credential',state='succeeded',result={'credential_ref':'console_session-credential','workers':[]})
        with_journal.close()
        self.model_settings={'origin':'http://127.0.0.1','token_file':str(self.root/'worker'),'credential_ref':'console_session-credential'}
        metrics=web.Application(); metrics.router.add_get('/workers',lambda r:web.json_response([]))
        self.metrics=TestServer(metrics); await self.metrics.start_server(); self.addAsyncCleanup(self.metrics.close)
        self.hub=Mock(origin=urlsplit('http://hub'))
        self.hub.image_storage.side_effect=lambda space:{'workspace_id':space,'charged_bytes':11,'images':1,'reserved_images':0,'expired_images':0}
        self.http=TestClient(TestServer(create_app('http://server',hub=self.hub,state_dir=state,
            metrics_endpoint=str(self.metrics.make_url('/')).rstrip('/'),client_factory=Mock(return_value=self.client),
            console_settings={'authentication':'platform','token_file':str(self.root/'operator'),'model_sessions':self.model_settings})))
        await self.http.start_server(); self.addAsyncCleanup(self.http.close)
        self.model_settings['origin']=str(self.http.make_url('/')).rstrip('/')
        operator={'Authorization':'Bearer '+self.operator_token}
        response=await self.http.post('/api/platform/users',headers=operator,json={'name':'alice'})
        self.alice=await response.json()
        response=await self.http.post('/api/platform/tokens',headers=operator,json={k:self.alice[k] for k in ('user_id','workspace_id')})
        self.token=(await response.json())['token']; self.headers={'Authorization':'Bearer '+self.token}
        self.manager=ManagementGatewayClient(self.model_settings['origin'],token=self.token,registry=self.fixture.registry)
        self.run=deepcopy(self.fixture.run); self.run.pop('run_id',None)
        self.run['model']['credential_ref']=''; self.run['model'].pop('tokenization',None)
        self.run['dataset']=deepcopy(self.fixture.identity['dataset'])
        def resolve(run,*args):
            result=deepcopy(run); result.pop('dataset',None)
            result.setdefault('run_id','resolved-placeholder')
            return result,{}
        for module in ('uenv.bridge.web','uenv.bridge.client'):
            patcher=patch(module+'.resolve_hub_run',side_effect=resolve); patcher.start(); self.addCleanup(patcher.stop)
        self.calls=[]
        async def model(request):
            self.calls.append((await request.json(),request.headers.get('X-UEnv-Generation-ID')))
            response=web.StreamResponse(headers={'Content-Type':'application/json'})
            await response.prepare(request)
            await response.write(b'{"choices":'); await asyncio.sleep(.01)
            await response.write(b'[],"usage":{}}'); await response.write_eof()
            return response
        app=web.Application(); app.router.add_post('/v1/chat/completions',model)
        self.model=TestServer(app); await self.model.start_server(); self.addAsyncCleanup(self.model.close)

    async def submit(self,session,*,training_id=None,training_attempt_id=None):
        run=deepcopy(self.run)
        if training_id is None: run['purpose']='evaluation'; run.pop('training',None)
        operation=await asyncio.to_thread(self.manager.submit_run,run,identifier='customer-request-0001',
            model_session_id=session.descriptor['session_id'],training_id=training_id,training_attempt_id=self.records[training_id]["current_attempt_id"] if training_id else None)
        await asyncio.to_thread(self.manager.wait_submission,operation)
        return operation

    async def test_slime_personal_registration_uses_same_public_projection_and_identity(self):
        from uenv.bridge.integrations.slime.configuration import load_template as slime_template
        self.run['model']['model_id']='/models/qwen'
        cfg=slime_template('sync')
        cfg['slime']['hf_checkpoint']=self.run['model']['model_id']
        cfg['slime']['rollout_max_response_len']=max(self.run['model']['generation']['max_output_tokens'],self.run['limits']['max_total_output_tokens'])
        validation=deepcopy(self.run); validation['dataset']['split']='validation'
        cfg['uenv']['validation_run']=validation
        response=await self.http.post('/api/local-trainings',headers={
            'Authorization':'Bearer '+self.token,'Idempotency-Key':'slime-local-public'},
            json={'run':self.run,'trainer':cfg,'mode':'sync','framework':'slime','launch_id':'slime-attempt-001'})
        self.assertEqual(response.status,201,await response.text())
        registered=await response.json()
        record=self.records[registered['training_id']]
        self.assertEqual(record['training']['framework'],'slime')
        projection=await self.http.get('/api/local-trainings/'+registered['training_id']+'/inputs/train',
            headers={'Authorization':'Bearer '+self.token})
        self.assertEqual(projection.status,200,await projection.text())
        self.assertTrue(all(set(row)=={'task'} for row in (await projection.json())['samples']))

    async def test_self_submission_outbound_chunked_result_and_no_replay(self):
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            operation=await self.submit(session)
            self.assertEqual(self.records[operation['run_id']]['run']['workspace_id'],self.alice['workspace_id'])
            payload={'model':self.run['model']['model_id'],'messages':[],
                'temperature':self.run['model']['generation']['temperature'],
                'top_p':self.run['model']['generation']['top_p'],'max_tokens':1}
            endpoint=urlsplit(session.descriptor['endpoint']).path+'/chat/completions'
            response=await self.http.post(endpoint,json=payload,headers={'Authorization':'Bearer '+self.worker_token})
            self.assertEqual(response.status,200,await response.text())
            self.assertEqual(await response.json(),{'choices':[],'usage':{}})
            self.assertEqual(len(self.calls),1)
            response=await self.http.post(endpoint,json={**payload,'model':'other'},headers={'Authorization':'Bearer '+self.worker_token})
            self.assertEqual(response.status,403); self.assertEqual(len(self.calls),1)
            response=await self.http.post(endpoint,json=payload,headers=self.headers)
            self.assertEqual(response.status,401)
            await self.http.post('/api/session/revoke',json={},headers=self.headers)
            response=await self.http.post(endpoint,json=payload,headers={'Authorization':'Bearer '+self.worker_token})
            self.assertEqual(response.status,401); self.assertEqual(len(self.calls),1)
        response=await self.http.post(endpoint,json=payload,headers={'Authorization':'Bearer '+self.worker_token})
        self.assertEqual(response.status,404)

    async def test_broken_idle_transport_resumes_same_run_and_fences_old_generation(self):
        from aiohttp import WSServerHandshakeError
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            operation=await self.submit(session)
            original=dict(session.descriptor)
            original_socket=session.socket
            original_socket._response.connection.transport.abort()
            async with asyncio.timeout(5):
                while session.descriptor['generation']==original['generation']:
                    if session.reader.done(): await session.reader
                    await asyncio.sleep(.01)
            self.assertEqual(session.descriptor['session_id'],original['session_id'])
            self.assertEqual(session.descriptor['endpoint'],original['endpoint'])
            self.assertEqual(session.descriptor['generation'],original['generation']+1)
            with self.assertRaises(WSServerHandshakeError) as caught:
                await self.http.ws_connect('/api/model-sessions',headers={**self.headers,
                    'X-UEnv-Model-Session':original['session_id'],'X-UEnv-Model-Generation':str(original['generation'])})
            self.assertEqual(caught.exception.status,409)
            operator={'Authorization':'Bearer '+self.operator_token}
            response=await self.http.post('/api/platform/users',headers=operator,json={'name':'other-user'})
            other=await response.json()
            response=await self.http.post('/api/platform/tokens',headers=operator,json={k:other[k] for k in ('user_id','workspace_id')})
            other_token=(await response.json())['token']
            with self.assertRaises(WSServerHandshakeError) as forbidden:
                await self.http.ws_connect('/api/model-sessions',headers={'Authorization':'Bearer '+other_token,
                    'X-UEnv-Model-Session':original['session_id'],
                    'X-UEnv-Model-Generation':str(session.descriptor['generation'])})
            self.assertEqual(forbidden.exception.status,404)
            payload={'model':self.run['model']['model_id'],'messages':[],
                'temperature':self.run['model']['generation']['temperature'],
                'top_p':self.run['model']['generation']['top_p'],'max_tokens':1}
            response=await self.http.post(urlsplit(original['endpoint']).path+'/chat/completions',
                json=payload,headers={'Authorization':'Bearer '+self.worker_token})
            self.assertEqual(response.status,200,await response.text())
            self.assertEqual(len(self.calls),1)
            self.assertEqual(self.records[operation['run_id']]['run']['workspace_id'],self.alice['workspace_id'])

    async def test_broken_transport_with_unconfirmed_request_is_not_replayed(self):
        received=asyncio.Event()
        async def stalled(frame):
            received.set()
            await asyncio.Future()
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            await self.submit(session)
            session._respond=stalled
            payload={'model':self.run['model']['model_id'],'messages':[],
                'temperature':self.run['model']['generation']['temperature'],
                'top_p':self.run['model']['generation']['top_p'],'max_tokens':1}
            response_task=asyncio.create_task(self.http.post(urlsplit(session.descriptor['endpoint']).path+'/chat/completions',
                json=payload,headers={'Authorization':'Bearer '+self.worker_token}))
            await asyncio.wait_for(received.wait(),3)
            waiting=asyncio.create_task(session.wait(asyncio.sleep(60)))
            session.socket._response.connection.transport.abort()
            with self.assertRaisesRegex(ConnectionError,'MODEL_SESSION_DISCONNECTED'):
                await asyncio.wait_for(waiting,3)
            response=await asyncio.wait_for(response_task,3)
            self.assertEqual(response.status,502,await response.text())
            self.assertEqual(session.descriptor['generation'],1)
            self.assertEqual(self.calls,[])

    async def test_disconnected_session_cancels_ongoing_wait_without_reconnect(self):
        cancelled=asyncio.Event()
        async def ongoing():
            try: await asyncio.Future()
            finally: cancelled.set()
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            waiting=asyncio.create_task(session.wait(ongoing()))
            await asyncio.sleep(0)
            await session.socket.close()
            with self.assertRaisesRegex(ConnectionError,'MODEL_SESSION_DISCONNECTED'):
                await asyncio.wait_for(waiting,2)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(self.calls,[])

    async def test_local_held_out_samples_in_same_partition_keep_selection_and_config_checks(self):
        trainer = load_template('sync')
        trainer['actor_rollout_ref']['model']['path'] = self.run['model']['model_id']
        train = deepcopy(self.run)
        train['dataset']['sample_ids'] = ['training-only']
        validation = deepcopy(self.run)
        validation['dataset']['sample_ids'] = [self.fixture.identity['sample_id']]
        trainer['uenv']['validation_run'] = validation
        response = await self.http.post('/api/local-trainings', headers={
            **self.headers, 'Idempotency-Key': 'same-partition-validation'}, json={
                'run': train, 'trainer': trainer, 'mode': 'sync', 'launch_id': 'native-attempt'})
        self.assertEqual(response.status, 201, await response.text())
        identifier = (await response.json())['training_id']
        async with OutboundModelSession(self.manager, str(self.model.make_url('/v1'))) as session:
            self.run = validation
            operation = await self.submit(session, training_id=identifier)
            self.assertEqual(self.records[operation['run_id']]['run']['training_id'], identifier)
        for mutate, reason in (
            (lambda run: run['dataset'].update(sample_ids=['unselected']), 'TRAINING_SAMPLE_NOT_SELECTED'),
            (lambda run: run['limits'].update(max_tool_calls=100), 'TRAINING_ROLLOUT_CONFIG_CHANGED'),
        ):
            async with OutboundModelSession(self.manager, str(self.model.make_url('/v1'))) as session:
                run = deepcopy(validation)
                mutate(run)
                response = await self.http.post('/api/runs', headers={
                    **self.headers, 'Idempotency-Key': reason.lower()}, json={
                        'run': run, 'model_session_id': session.descriptor['session_id'],
                        'training_id': identifier, 'training_attempt_id': 'native-attempt'})
                self.assertEqual(response.status, 403, await response.text())
                self.assertEqual((await response.json())['error'], reason)

    async def test_local_two_yaml_projection_registration_and_rollout_binding(self):
        trainer=load_template('sync'); trainer['actor_rollout_ref']['model']['path']=self.run['model']['model_id']
        validation=deepcopy(self.run); validation['dataset']['split']='test'
        trainer['uenv']['validation_run']=validation
        profile=self.root/'client.yaml'; token=self.root/'personal'; token.write_text(self.token); token.chmod(0o600)
        profile.write_text(json.dumps({'platform':self.manager.origin,'token_file':str(token)}))
        root,identifier=await asyncio.to_thread(prepare_local,self.manager,'local-training-0001',self.run,trainer,
            mode='sync',name='local test',directory=self.root/'training',config=profile)
        text=(root/'train/samples.jsonl').read_text()
        self.assertNotIn('private_data',text); self.assertNotIn('#### 5',text)
        self.assertEqual(self.records[identifier]['training']['workspace_id'],self.alice['workspace_id'])
        response=await self.http.post('/api/local-trainings/'+identifier+'/observe',headers=self.headers,json={'state':'running','training_attempt_id':self.records[identifier]['current_attempt_id']})
        self.assertEqual(response.status,200,await response.text())
        self.run['dataset']['sample_ids']=[self.fixture.identity['sample_id']]
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            operation=await self.submit(session,training_id=identifier,training_attempt_id=self.records[identifier]["current_attempt_id"])
            self.assertEqual(self.records[operation['run_id']]['run']['training_id'],identifier)
            payload={'model':self.run['model']['model_id'],'messages':[],
                'temperature':self.run['model']['generation']['temperature'],
                'top_p':self.run['model']['generation']['top_p'],'max_tokens':1,'training':self.run['training']}
            headers={'Authorization':'Bearer '+self.worker_token,'X-UEnv-Generation-ID':'native-generation-1'}
            endpoint=urlsplit(session.descriptor['endpoint']).path+'/chat/completions'
            response=await self.http.post(endpoint,headers=headers,json=payload)
            self.assertEqual(response.status,200,await response.text())
            response=await self.http.post(endpoint,headers=headers,json=payload)
            self.assertEqual(response.status,409)
            self.assertEqual(self.calls[-1][1],'native-generation-1')
        # The original TrainingSampleBuilder validates the stored token trace;
        # this fixture is explicitly CPU data, not a generated GPU sample.
        from uenv.bridge.gateway_training import GatewayTrainingClient
        from uenv.bridge.client_settings import load_client_settings
        def results(id,**options):
            if options.get('after_sequence',0): return []
            result=deepcopy(self.fixture.result); result['run_id']=id
            return [{'sequence':1,'result':result}]
        def trajectory(result):
            manifest=deepcopy(self.fixture.manifest); manifest['run_id']=result['run_id']
            events=deepcopy(self.fixture.events)
            for event in events: event['run_id']=result['run_id']
            return manifest,events
        self.client.results.side_effect=results
        self.client.load_trajectory.side_effect=trajectory
        from tests.test_gateway_results import MissingRun
        status_reads = []
        def initial_status(identifier):
            status_reads.append(identifier)
            if len(status_reads) == 1:
                raise MissingRun()
            return {'run_id':identifier,'cancellation_requested':False,'counts':[]}
        def ready_configuration(identifier):
            self.assertGreater(len(status_reads), 1)
            return deepcopy(self.batches[identifier]['run_spec'])
        self.client.run_status.side_effect = initial_status
        self.client.run_spec.side_effect = ready_configuration
        async with OutboundModelSession(self.manager,str(self.model.make_url('/v1'))) as session:
            transport=GatewayTrainingClient(load_client_settings(profile,allow_platform=True),
                session_id=session.descriptor['session_id'],training_id=identifier,training_attempt_id=self.records[identifier]["current_attempt_id"])
            plan=await asyncio.to_thread(transport.submit_training,self.run,[{'task':self.fixture.batch['episodes'][0]['task']}],seed=271828)
            self.assertEqual(self.client.prepare_hub.call_args.kwargs['seed'],271828)
            values=await asyncio.to_thread(lambda:list(transport.training_results(plan,tokenizer=self.fixture.component,timeout=2)))
            self.assertEqual(len(values),1)
            self.assertEqual(values[0][1][0]['output_token_ids'],self.fixture.events[0]['payload']['output_token_ids'])
            self.assertEqual(len(status_reads), 2)
        response=await self.http.get('/api/trainings/'+identifier,headers=self.headers)
        self.assertEqual(response.status,200,await response.text())
        self.assertTrue((await response.json())['local_execution'])
        response=await self.http.post('/api/local-trainings/'+identifier+'/observe',headers=self.headers,json={'state':'completed','training_attempt_id':self.records[identifier]['current_attempt_id']})
        self.assertEqual(response.status,200,await response.text())
        response=await self.http.post('/api/local-trainings/'+identifier+'/observe',headers=self.headers,json={'state':'running','training_attempt_id':self.records[identifier]['current_attempt_id']})
        self.assertEqual(response.status,409)
        with self.assertRaises(FileExistsError):
            await asyncio.to_thread(prepare_local,self.manager,'local-training-0001',self.run,trainer,
                mode='sync',name='',directory=root,config=profile)


    async def test_http_recovery_rejects_changed_config_and_fences_old_observations(self):
        trainer=load_template('sync');trainer['actor_rollout_ref']['model']['path']=self.run['model']['model_id']
        validation=deepcopy(self.run);validation['dataset']['split']='test'
        trainer['uenv']['validation_run']=validation
        root,identifier=await asyncio.to_thread(prepare_local,self.manager,'recovery-test',self.run,trainer,
            mode='sync',name='recoverable',directory=self.root/'recoverable',config=None)
        saved=json.loads((root/'registration-intent.json').read_text())['request']
        previous=self.records[identifier]['current_attempt_id']
        request={'attempt_id':'resume-2','previous_attempt_id':previous,'checkpoint_path':'/local/global_step_10',
            'checkpoint_step':10,'configuration':{k:v for k,v in saved.items() if k!='launch_id'}}
        changed=deepcopy(request);changed['configuration']['name']='different experiment'
        response=await self.http.post('/api/local-trainings/'+identifier+'/resume',headers=self.headers,json=changed)
        self.assertEqual(response.status,409)
        response=await self.http.post('/api/local-trainings/'+identifier+'/resume',headers=self.headers,json=request)
        self.assertEqual(response.status,200,await response.text())
        self.assertEqual((await response.json())['training_attempt_id'],'resume-2')
        response=await self.http.post('/api/local-trainings/'+identifier+'/observe',headers=self.headers,
            json={'state':'running','training_attempt_id':previous})
        self.assertEqual(response.status,409)
        # Server serialization/terminal checks are covered by real service tests.
        response=await self.http.get('/api/quota',headers=self.headers)
        self.assertEqual((await response.json())['workspace_id'],self.alice['workspace_id'])
        from uenv.bridge.platform_quota import DEFAULT
        response=await self.http.put('/api/platform/quotas/'+self.alice['workspace_id'],headers=self.headers,json=DEFAULT)
        self.assertEqual(response.status,403)


    async def test_quota_aggregates_owner_usage_and_rejects_personal_policy_changes(self):
        response=await self.http.get('/api/quota',headers=self.headers)
        self.assertEqual(response.status,200)
        value=await response.json()
        self.assertEqual(value['result_charged_bytes'],7)
        self.assertEqual(value['image_storage']['charged_bytes'],11)
        self.hub.image_storage.assert_called_once_with(self.alice['workspace_id'])
        response=await self.http.get('/api/quota?workspace_id=other',headers=self.headers)
        self.assertNotEqual(response.status,200)
        response=await self.http.put('/api/platform/quotas/'+self.alice['workspace_id'],headers=self.headers,json=value['policy'])
        self.assertEqual(response.status,403)
        self.hub.image_storage.side_effect=ValueError('registry unavailable')
        response=await self.http.get('/api/quota',headers=self.headers)
        self.assertNotEqual(response.status,200) # never report failed reads as zero usage


class LocalLauncherTests(unittest.TestCase):
    def test_failed_native_process_disposes_actors_before_owned_runtime_closes(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from uenv.bridge import training_local as local
        from uenv.bridge.platform_quota import DEFAULT
        events = []

        @contextmanager
        def runtime(root):
            events.append('runtime-start')
            try:
                yield {'RAY_ADDRESS': '127.0.0.1:12345'}
            finally:
                events.append('runtime-stop')

        def cleanup(root):
            self.assertEqual(events, ['runtime-start'])
            events.append('actor-disposal')

        adapter = SimpleNamespace(preflight=lambda: None, local_runtime=runtime, cleanup_local=cleanup)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'registration.json').write_text(json.dumps({'training_attempt_id': 'attempt'}))
            manager = Mock()
            manager.request.side_effect = lambda path,*a,**k: (
                {'pending_runs':0,'queued_episodes':0,'policy':DEFAULT}
                if path=='/quota' else {'stop_requested':False})
            process = Mock(pid=1234, returncode=1)
            process.poll.return_value = 1
            with patch.object(local, 'get_framework', return_value=adapter), \
                 patch.object(local, 'prepare', return_value=(root, 'registered-training')), \
                 patch.object(local.subprocess, 'Popen', return_value=process) as launch:
                with self.assertRaisesRegex(RuntimeError, 'LOCAL_TRAINING_FAILED'):
                    local.start(manager, 'request', {}, {}, directory=root, framework='slime')
            self.assertEqual(launch.call_args.kwargs['env']['RAY_ADDRESS'], '127.0.0.1:12345')
            self.assertEqual(events, ['runtime-start', 'actor-disposal', 'runtime-stop'])
            self.assertEqual(json.loads((root/'local-outcome.json').read_text()),
                             {'state':'failed','reporting_confirmed':True})
            observation = manager.request.call_args.args[1]
            self.assertEqual(observation['state'], 'failed')
            self.assertTrue(observation['resources_released'])

    def test_outbound_session_settings_do_not_replace_management_targets(self):
        from uenv.bridge.web import management_identity
        before={'training':{'ray_address':'http://ray'},'publication_enabled':True}
        after={**before,'model_sessions':{'origin':'https://platform','token_file':'/private/relay','credential_ref':'console_delivered'}}
        self.assertEqual(management_identity(before,'http://hub'),management_identity(after,'http://hub'))
        self.assertNotEqual(management_identity(after,'http://hub'),management_identity(after,'http://other-hub'))

    def test_native_driver_lifecycle_preserves_latest_metric(self):
        from uenv.bridge import training_local as local
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'metrics.jsonl').write_text(json.dumps({'step':7,'data':{'critic/rewards/mean':0.75}})+'\n')
            (root/'registration.json').write_text(json.dumps({'training_id':'registered-training','training_attempt_id':'attempt-1'}))
            from uenv.bridge.platform_quota import DEFAULT
            manager=Mock(); manager.request.side_effect=lambda path,*args,**kwargs: {'pending_runs':0,'queued_episodes':0,'policy':DEFAULT} if path=='/quota' else {'stop_requested':False}
            process=Mock(pid=1234); process.poll.side_effect=[None,None,0,0]; process.returncode=0
            with patch.object(local,'prepare',return_value=(root,'registered-training')), \
                 patch.object(local.subprocess,'run') as preflight, \
                 patch.object(local.subprocess,'Popen',return_value=process) as launch, \
                 patch.object(local.time,'sleep'):
                result=local.start(manager,'request',{}, {},directory=root)
            self.assertEqual(result['state'],'completed')
            self.assertIn('import torch, verl, vllm, ray',preflight.call_args.args[0][-1])
            self.assertEqual(launch.call_args.args[0][1:4],['-m','uenv.bridge.training_jobs','driver'])
            observations=[call.args[1] for call in manager.request.call_args_list if call.args[0].endswith('/observe')]
            self.assertEqual([row['state'] for row in observations],['running','running','completed'])
            self.assertTrue(all(row['metrics']=={'step':7,'mean_reward':0.75} for row in observations))

    def test_input_failure_reports_registered_launch_without_starting_driver(self):
        from uenv.bridge import training_local as local
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'new-output'
            manager=Mock()
            def request(path,*args,**kwargs):
                if path=='/local-trainings': return {'training_id':'registered-training','training_attempt_id':'attempt-1'}
                if '/inputs/' in path: raise ValueError('PREPARATION_FAILED')
                return {}
            manager.request.side_effect=request
            with patch.object(local,'launch_request',return_value={}),patch.object(local.jobs,'validate_config',return_value={}):
                with self.assertRaisesRegex(ValueError,'PREPARATION_FAILED'):
                    local.prepare(manager,'key',{}, {},mode='sync',name='',directory=root,config=None)
            self.assertEqual(json.loads((root/'local-outcome.json').read_text()),
                             {'state':'failed','stage':'preparation','reporting_confirmed':True})
            manager.request.assert_any_call('/local-trainings/registered-training/stop',{'training_attempt_id':'attempt-1'})
            manager.request.assert_any_call('/local-trainings/registered-training/observe',{'state':'failed','training_attempt_id':'attempt-1'})

