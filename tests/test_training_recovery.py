"""Exercise recovery orchestration; no claim of GPU optimizer recovery is made."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from uenv.bridge import training_local as local
from uenv.bridge.management_gateway import GatewayError


class TrainingRecoveryTests(unittest.TestCase):
    def test_native_cleanup_failure_is_reported_without_claiming_resource_release(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'registration.json').write_text(json.dumps({'training_attempt_id':'attempt-one'}))
            manager = Mock()
            manager.request.side_effect = lambda path, *args, **kwargs: (
                {'pending_runs':0,'queued_episodes':0,'policy':{'max_pending_runs':4,'max_queued_episodes':8}}
                if path=='/quota' else {'current_attempt_id':'attempt-one','stop_requested':False})
            adapter = SimpleNamespace(preflight=Mock(), cleanup_local=Mock(side_effect=RuntimeError('private detail')))
            process = Mock(returncode=0); process.poll.return_value = 0
            with patch.object(local,'get_framework',return_value=adapter), \
                 patch.object(local,'prepare',return_value=(root,'training-one')), \
                 patch.object(local.subprocess,'Popen',return_value=process):
                with self.assertRaisesRegex(RuntimeError,'TRAINING_RESOURCE_CLEANUP_FAILED'):
                    local.start(manager,'training-one',{}, {},framework='slime')
            observation = next(c.args[1] for c in manager.request.call_args_list if c.args[0].endswith('/observe'))
            self.assertEqual(observation['state'],'failed')
            self.assertFalse(observation['resources_released'])
            self.assertEqual(observation['error'],'TRAINING_RESOURCE_CLEANUP_FAILED')
            self.assertNotIn('private',json.dumps(observation))

    def test_transient_observation_retry_preserves_attempt_and_never_retries_auth(self):
        manager=Mock()
        manager.request.side_effect=[TimeoutError(),{'stop_requested':False}]
        with patch.object(local.time,'sleep'):
            self.assertFalse(local.report(manager,'/training',{'state':'running'},'a',10,None)['stop_requested'])
        self.assertEqual(manager.request.call_args_list[0].args,manager.request.call_args_list[1].args)
        self.assertEqual(manager.request.call_args.args[1]['training_attempt_id'],'a')
        manager.reset_mock();manager.request.side_effect=GatewayError(403,'FORBIDDEN')
        with self.assertRaises(GatewayError):local.report(manager,'/training',{},'a',10,None)
        self.assertEqual(manager.request.call_count,1)

    def test_unanswered_observation_leaves_time_for_reconnection(self):
        now=[0.0]
        manager=Mock()
        def request(*args,**kwargs):
            if manager.request.call_count==1:
                now[0]+=kwargs['timeout']
                raise TimeoutError('response was lost during a short outage')
            return {'stop_requested':False}
        manager.request.side_effect=request
        with patch.object(local.time,'monotonic',side_effect=lambda:now[0]), \
                patch.object(local.time,'sleep',side_effect=lambda delay:now.__setitem__(0,now[0]+delay)):
            result=local.report(manager,'/training',{'state':'running'},'same-attempt',30,None)
        self.assertFalse(result['stop_requested'])
        self.assertEqual(manager.request.call_count,2)
        first,second=manager.request.call_args_list
        self.assertLess(first.kwargs['timeout'],30)
        self.assertEqual(first.args,second.args)
        self.assertLess(now[0],30)

    def test_unreachable_web_has_bounded_retry(self):
        manager=Mock();manager.request.side_effect=TimeoutError()
        with patch.object(local.time,'monotonic',side_effect=[0,0,11]):
            with self.assertRaisesRegex(RuntimeError,'TRAINING_RECONNECT_TIMEOUT'):
                local.report(manager,'/training',{},'a',10,None)

    def test_recovery_uses_same_training_configuration_and_committed_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);previous=root/'previous';previous.mkdir()
            checkpoints=previous/'checkpoints';checkpoints.mkdir()
            good=checkpoints/'global_step_10';good.mkdir()
            incomplete=checkpoints/'global_step_20';incomplete.mkdir()
            (checkpoints/'latest_checkpointed_iteration.txt').write_text('10')
            (previous/'process.json').write_text(json.dumps({'pid':123456}))
            (previous/'registration.json').write_text(json.dumps({'training_id':'stable','training_attempt_id':'old'}))
            request={'launch_id':'old','run':{'model':'original'},'trainer':{'lr':.001},'validation_run':{'dataset':'heldout'},'mode':'async','name':'experiment'}
            (previous/'registration-intent.json').write_text(json.dumps({'request':request}))
            manager=Mock();manager.request.return_value={'current_attempt_id':'old','observation':{'state':'failed'}}
            with patch.object(local.os,'killpg',side_effect=ProcessLookupError()),patch.object(local,'start',return_value={'state':'completed'}) as start:
                local.resume(manager,previous,good,directory=root/'new')
                self.assertEqual(start.call_args.args,(manager,'stable',request['run'],request['trainer']))
                recovery=start.call_args.kwargs['recovery']
                self.assertEqual(recovery['checkpoint_step'],10)
                self.assertEqual(recovery['configuration'],{k:v for k,v in request.items() if k!='launch_id'})
                self.assertEqual(start.call_args.kwargs['mode'],'async')
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_NOT_COMMITTED'):
                    local.resume(manager,previous,incomplete,directory=root/'new')
                manager.request.return_value={'current_attempt_id':'new'}
                with self.assertRaisesRegex(ValueError,'STALE_TRAINING_ATTEMPT'):
                    local.resume(manager,previous,good,directory=root/'new')
            with self.assertRaisesRegex(ValueError,'CHECKPOINT_OUTSIDE_TRAINING_DIRECTORY'):
                local.resume(manager,previous,root,directory=root/'new')

    def test_native_recipe_gets_attempt_and_resume_path_without_changing_saved_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)/'new'
            body={'run':{},'trainer':{},'validation_run':{},'mode':'sync','name':'original'}
            recovery={'previous_attempt_id':'old','checkpoint_path':'/local/global_step_10','checkpoint_step':10,'configuration':body}
            manager=Mock()
            dataset={'id':'data','revision':'fixed','split':'train','subset':''}
            manager.request.side_effect=[{'training_id':'stable','training_attempt_id':'new'},
                {'current_attempt_id':'new','stop_requested':False},
                {'run':{},'samples':[{'task':{'dataset':dataset,'sample_id':'train'}}],'offset':0,'next_offset':None},
                {'current_attempt_id':'new','stop_requested':False},
                {'run':{},'samples':[{'task':{'dataset':dataset,'sample_id':'heldout'}}],'offset':0,'next_offset':None}]
            cfg={'uenv':{},'trainer':{}}
            with patch.object(local,'launch_request',return_value=body),patch.object(local.jobs,'validate_config',return_value=cfg),\
                 patch.object(local.jobs,'_sample_identities',side_effect=[{'train'},{'heldout'}]),patch.object(local.get_framework('verl'),'configure_recipe') as configure:
                local.prepare(manager,'stable',{}, {},mode='sync',name='original',directory=root,config=None,recovery=recovery)
            self.assertEqual(configure.call_args.args[0]['uenv']['training_attempt_id'],'new')
            self.assertEqual(cfg['trainer'],{'resume_mode':'resume_path','resume_from_path':'/local/global_step_10','del_local_ckpt_after_load':False})
            self.assertEqual(body['trainer'],{})
            self.assertEqual(manager.request.call_args_list[0].args[0],'/local-trainings/stable/resume')


    def test_preparation_failure_can_reuse_only_its_committed_recovery_point(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);owner=root/'owner';previous=root/'preparing'
            owner.mkdir();previous.mkdir()
            checkpoint=owner/'checkpoints/global_step_2';checkpoint.mkdir(parents=True)
            (owner/'checkpoints/latest_checkpointed_iteration.txt').write_text('2')
            request={'launch_id':'owner','run':{'model':'original'},'trainer':{'lr':.001},'validation_run':{},'mode':'sync'}
            configuration={k:v for k,v in request.items() if k!='launch_id'}
            (owner/'registration.json').write_text(json.dumps({'training_id':'stable','training_attempt_id':'owner'}))
            (owner/'registration-intent.json').write_text(json.dumps({'request':request}))
            (owner/'process.json').write_text(json.dumps({'pid':123456}))
            (previous/'registration.json').write_text(json.dumps({'training_id':'stable','training_attempt_id':'preparing'}))
            recovery={'checkpoint_path':str(checkpoint),'checkpoint_step':2,'configuration':configuration,'previous_attempt_id':'owner'}
            intent={'request':{**request,'launch_id':'preparing'},'recovery':recovery}
            (previous/'registration-intent.json').write_text(json.dumps(intent))
            outcome={'state':'failed','stage':'preparation','reporting_confirmed':True}
            (previous/'local-outcome.json').write_text(json.dumps(outcome))
            manager=Mock();manager.request.return_value={'current_attempt_id':'preparing','observation':{'state':'failed'}}
            with patch.object(local.os,'killpg',side_effect=ProcessLookupError()),patch.object(local,'start') as start:
                local.resume(manager,previous,checkpoint,directory=root/'new')
                self.assertEqual(start.call_args.kwargs['recovery']['previous_attempt_id'],'preparing')
                self.assertEqual(start.call_args.kwargs['recovery']['checkpoint_path'],str(checkpoint))
                self.assertEqual(start.call_args.kwargs['recovery']['configuration'],configuration)
                outcome['state']='cancelled'
                (previous/'local-outcome.json').write_text(json.dumps(outcome))
                local.resume(manager,previous,checkpoint,directory=root/'cancelled-retry')
                self.assertEqual(start.call_args.kwargs['recovery']['checkpoint_path'],str(checkpoint))
                outcome['state']='failed'
                (previous/'local-outcome.json').write_text(json.dumps(outcome))
                manager.request.return_value={'current_attempt_id':'someone-else'}
                with self.assertRaisesRegex(ValueError,'STALE_TRAINING_ATTEMPT'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                manager.request.return_value={'current_attempt_id':'preparing','observation':{'state':'failed'}}
                (owner/'registration.json').write_text(json.dumps({'training_id':'foreign','training_attempt_id':'owner'}))
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_RECOVERY_IDENTITY_MISMATCH'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                (owner/'registration.json').write_text(json.dumps({'training_id':'stable','training_attempt_id':'owner'}))
                recovery['checkpoint_step']=3
                (previous/'registration-intent.json').write_text(json.dumps(intent))
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_RECOVERY_STEP_MISMATCH'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                recovery['checkpoint_step']=2
                recovery['configuration']={**configuration,'mode':'async'}
                (previous/'registration-intent.json').write_text(json.dumps(intent))
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_RECOVERY_IDENTITY_MISMATCH'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                recovery['configuration']=configuration
                (previous/'registration-intent.json').write_text(json.dumps(intent))
                (previous/'launch-intent.json').write_text('{}')
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_OUTSIDE_TRAINING_DIRECTORY'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                (previous/'launch-intent.json').unlink()
                outcome['reporting_confirmed']=False
                (previous/'local-outcome.json').write_text(json.dumps(outcome))
                with self.assertRaisesRegex(ValueError,'CHECKPOINT_OUTSIDE_TRAINING_DIRECTORY'):
                    local.resume(manager,previous,checkpoint,directory=root/'new')
                outcome['reporting_confirmed']=True
                (previous/'local-outcome.json').write_text(json.dumps(outcome))
                with patch.object(local.os,'killpg',return_value=None):
                    with self.assertRaisesRegex(ValueError,'PREVIOUS_TRAINING_PROCESS_STILL_PRESENT'):
                        local.resume(manager,previous,checkpoint,directory=root/'new')


class ServiceInstallationTests(unittest.TestCase):
    def test_installer_drain_carries_credentials_over_the_real_rpc(self):
        import concurrent.futures
        import grpc
        from deploy.installer.content import drain
        from uenv.v1 import common_pb2 as pb, services_pb2_grpc as rpc
        token = 'maintenance_' + 'x' * 40
        class Worker(rpc.WorkerServiceServicer):
            def DrainWorker(self, request, context):
                if dict(context.invocation_metadata()).get('authorization') != 'Bearer ' + token:
                    context.abort(grpc.StatusCode.UNAUTHENTICATED, 'SERVICE_AUTH_REQUIRED')
                return pb.Ack(accepted=True, code='DRAINED')
        server = grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=1))
        rpc.add_WorkerServiceServicer_to_server(Worker(), server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                auth = Path(directory) / 'services.json'
                origin = f'http://127.0.0.1:{port}'
                auth.write_text(json.dumps({'incoming': [], 'outgoing': {origin: token}}))
                auth.chmod(0o600)
                config = {'endpoint': origin, 'worker_id': 'worker-a'}
                with patch.dict(local.os.environ, {'UENV_SERVICE_AUTH_FILE': str(auth)}):
                    self.assertEqual(drain(config, 5), {'drain': 'passed'})
                    auth.write_text(json.dumps({'incoming': [], 'outgoing': {origin: 'wrong_' + 'y' * 40}}))
                    with self.assertRaises(grpc.RpcError) as denied:
                        drain(config, 5)
                    self.assertEqual(denied.exception.code(), grpc.StatusCode.UNAUTHENTICATED)
        finally:
            server.stop(0).wait()

    def test_only_trusted_training_process_receives_service_file(self):
        from uenv.bridge.web import _process_environment
        with patch.dict(local.os.environ, {'UENV_SERVICE_AUTH_FILE': '/private/services.json',
                                          'MODEL_API_KEY': 'must-not-leak'}):
            self.assertNotIn('UENV_SERVICE_AUTH_FILE', _process_environment())
            trusted = _process_environment(service_credentials=True)
            self.assertEqual(trusted['UENV_SERVICE_AUTH_FILE'], '/private/services.json')
            self.assertNotIn('MODEL_API_KEY', trusted)

    def test_role_environment_selects_only_the_declared_private_file(self):
        from deploy.installer import node,topology
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            settings={'service_auth':{'server':'/private/server.json','worker':'/private/worker.json'}}
            with patch.dict(local.os.environ,{'UENV_SERVICE_AUTH_FILE':'/wrong/inherited'}):
                server=node.role_environment(root,{'settings':settings,'active':{'generation':str(root)}},'server')
                worker=node.role_environment(root,{'settings':settings,'active':{'generation':str(root)}},'worker')
                hub=node.role_environment(root,{'settings':settings,'active':{'generation':str(root)}},'hub')
            self.assertEqual(server['UENV_SERVICE_AUTH_FILE'],'/private/server.json')
            self.assertEqual(worker['UENV_SERVICE_AUTH_FILE'],'/private/worker.json')
            self.assertNotIn('UENV_SERVICE_AUTH_FILE',hub)
            for value in ({'server':'relative'},{'server':'/private/../secret'},{'unknown':'/private/key'}):
                with self.assertRaises(ValueError):topology.service_auth(value)


class ReadReconnectTests(unittest.TestCase):
    def test_read_retries_original_cursor_but_mutation_does_not_retry(self):
        import io
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager=ManagementGatewayClient('http://127.0.0.1')
        with patch.object(manager,'_open',side_effect=[URLError('offline'),io.BytesIO(b'[]')]) as call:
            self.assertEqual(manager.request('/runs/one/results?after_sequence=7'),[])
            self.assertEqual(call.call_count,2)
            self.assertEqual(call.call_args_list[0].args,call.call_args_list[1].args)
        with patch.object(manager,'_open',side_effect=URLError('offline')) as call:
            with self.assertRaises(URLError): manager.request('/runs',{})
            self.assertEqual(call.call_count,1)

    def test_authorization_error_is_not_retried(self):
        from uenv.bridge.management_gateway import ManagementGatewayClient,GatewayError
        manager=ManagementGatewayClient('http://127.0.0.1')
        with patch.object(manager,'_open',side_effect=GatewayError(401)) as call:
            with self.assertRaises(GatewayError): manager.request('/runs')
            self.assertEqual(call.call_count,1)

    def test_connect_timeout_preserves_time_to_retry_the_same_read(self):
        import io
        import time
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager = ManagementGatewayClient('http://127.0.0.1', token='test_' + 'x' * 40)
        now = [0.0]
        seen = []
        def open_request(request, *, timeout):
            seen.append((request.full_url, request.get_header('Authorization'), timeout))
            if len(seen) == 1:
                now[0] += timeout
                raise URLError(TimeoutError('connect timed out'))
            return io.BytesIO(b'[]')
        with patch.object(manager.opener, 'open', side_effect=open_request), \
             patch.object(time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0]+delay)):
            self.assertEqual(manager.request('/runs/one/results?after_sequence=7', timeout=30, attempt_timeout=10), [])
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][:2], seen[1][:2])
        self.assertLess(now[0], 30)

    def test_read_retry_cannot_extend_the_original_deadline(self):
        import time
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager = ManagementGatewayClient('http://127.0.0.1')
        now = [0.0]
        timeouts = []
        def open_request(request, *, timeout):
            timeouts.append(timeout)
            now[0] += timeout
            raise URLError(TimeoutError('still unreachable'))
        with patch.object(manager.opener, 'open', side_effect=open_request), \
             patch.object(time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0]+delay)):
            with self.assertRaises(URLError):
                manager.request('/runs/one/results?after_sequence=7', timeout=25, attempt_timeout=10)
        self.assertGreater(len(timeouts), 1)
        self.assertAlmostEqual(now[0], 25)
        self.assertLess(timeouts[-1], timeouts[0])


    def test_slow_preparation_keeps_original_read_budget(self):
        import io
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager = ManagementGatewayClient('http://127.0.0.1')
        def open_request(request, *, timeout):
            if timeout < 12:
                raise TimeoutError('preparation response needs twelve seconds')
            return io.BytesIO(b'{"offset":0,"next_offset":128}')
        with patch.object(manager.opener, 'open', side_effect=open_request) as call:
            self.assertEqual(manager.request('/local-trainings/one/inputs/train?offset=0&limit=128')['next_offset'],128)
        self.assertEqual(call.call_count,1)
        self.assertGreater(call.call_args.kwargs['timeout'],100)

    def test_result_poll_selects_bounded_attempts_without_changing_cursor(self):
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager = ManagementGatewayClient('http://127.0.0.1',registry=Mock())
        with patch.object(manager,'request',return_value=[]) as request:
            self.assertEqual(manager.results('run-one',after_sequence=7,timeout=30),[])
        self.assertIn('after_sequence=7',request.call_args.args[0])
        self.assertEqual(request.call_args.kwargs,{'timeout':30,'attempt_timeout':10})

    def test_attempt_budget_rejects_invalid_values_and_mutations(self):
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager=ManagementGatewayClient('http://127.0.0.1')
        with patch.object(manager,'_open') as call:
            for value in [0,-1,True,float('nan'),float('inf'),'10']:
                with self.assertRaises(ValueError): manager.request('/runs',attempt_timeout=value)
            with self.assertRaises(ValueError): manager.request('/runs',{},attempt_timeout=10)
            call.assert_not_called()


    def test_metadata_post_reconnects_without_resubmitting_or_changing_identity(self):
        import io, time
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient
        for route in ['/packages/resolve', '/datasets/resolve']:
            with self.subTest(route=route):
                manager=ManagementGatewayClient('http://127.0.0.1', token='test_'+'x'*40)
                now=[0.0]; seen=[]
                body={'id':'immutable', 'digest':'sha256:'+'a'*64}
                def open_request(request, *, timeout):
                    seen.append((request.full_url, request.data, request.get_header('Authorization'), timeout))
                    if len(seen)==1:
                        now[0]+=timeout
                        raise URLError(TimeoutError('metadata connection lost'))
                    return io.BytesIO(b'{"manifest":{}}')
                with patch.object(manager.opener,'open',side_effect=open_request), \
                     patch.object(time,'monotonic',side_effect=lambda:now[0]), \
                     patch.object(time,'sleep',side_effect=lambda delay:now.__setitem__(0,now[0]+delay)):
                    self.assertEqual(manager.request(route,body,timeout=30),{'manifest':{}})
                self.assertEqual(len(seen),2)
                self.assertEqual(seen[0][:3],seen[1][:3])
                self.assertLess(now[0],30)

    def test_metadata_retry_has_total_deadline_and_does_not_retry_denials(self):
        import time
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient, GatewayError
        manager=ManagementGatewayClient('http://127.0.0.1')
        now=[0.0]; attempts=[]
        def unavailable(request, *, timeout):
            attempts.append(timeout);now[0]+=timeout
            raise URLError(TimeoutError('offline'))
        with patch.object(manager.opener,'open',side_effect=unavailable), \
             patch.object(time,'monotonic',side_effect=lambda:now[0]), \
             patch.object(time,'sleep',side_effect=lambda delay:now.__setitem__(0,now[0]+delay)):
            with self.assertRaises(URLError):manager.request('/packages/resolve',{'id':'same'},timeout=25)
        self.assertGreater(len(attempts),1)
        self.assertAlmostEqual(now[0],25)
        for status in [400,401,403,404,409]:
            with self.subTest(status=status), patch.object(manager,'_open',side_effect=GatewayError(status)) as call:
                with self.assertRaises(GatewayError):manager.request('/packages/resolve',{'id':'same'})
                self.assertEqual(call.call_count,1)

    def test_metadata_retry_never_replays_mutating_post_routes(self):
        from urllib.error import URLError
        from uenv.bridge.management_gateway import ManagementGatewayClient
        manager=ManagementGatewayClient('http://127.0.0.1')
        for route in ['/runs','/hub/publications/package','/hub/reserve','/local-trainings/one/resume','/submissions/one/retry']:
            with self.subTest(route=route), patch.object(manager,'_open',side_effect=URLError('offline')) as call:
                with self.assertRaises(URLError):manager.request(route,{},identifier='stable')
                self.assertEqual(call.call_count,1)


class ModelReconnectExpiryTests(unittest.IsolatedAsyncioTestCase):
    async def test_expiry_uses_original_stop_and_cannot_stop_new_transport(self):
        import asyncio
        from unittest.mock import AsyncMock,Mock
        from uenv.bridge.web_model_sessions import ModelSessions
        stop=AsyncMock()
        sessions=ModelSessions(None,None,None,None,stop)
        sessions.reconnect_timeout=.001
        entry={'socket':Mock(closed=True),'generation':2,'ready':asyncio.Event(),'run_id':'run-1'}
        sessions.entries['session']=entry
        await sessions._expire('session',entry,1)
        stop.assert_not_awaited()
        await sessions._expire('session',entry,2)
        stop.assert_awaited_once_with('run-1')
        self.assertNotIn('session',sessions.entries)
