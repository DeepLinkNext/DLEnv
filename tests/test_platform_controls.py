"""Actual Hub/Server transports; native GPU execution is not simulated as success."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import grpc
from uenv.bridge.client import UEnvClient
from uenv.sdk.service_auth import authorization
from tests.dataset_fixtures import publication_hub

ROOT=Path(__file__).resolve().parents[1]


class PlatformControlTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.file=self.root/'service-auth.json'
        self.token='web_'+'x'*40
        self.worker='worker_'+'y'*40
        self.value={'incoming':[{'token':self.token,'scopes':['hub.read','hub.write','server.episode','server.management']},
            {'token':self.worker,'scopes':['server.control'],'worker_id':'worker-a'}], 'outgoing':{}}
        self.save()
        self.env=patch.dict(os.environ,{'UENV_SERVICE_AUTH_FILE':str(self.file)})
        self.env.start();self.addCleanup(self.env.stop)

    def save(self):
        self.file.write_text(json.dumps(self.value));self.file.chmod(0o600)

    def binary(self,name):
        path=Path(os.environ.get('UENV_SERVICE_BIN_DIR',ROOT/'target/debug'))/name
        if not path.is_file(): self.fail('Actual service binary required: '+str(path))
        return path

    def test_hub_auth_read_write_rotation_and_no_scope_forgery(self):
        import http.client
        with publication_hub(self.root,self.binary('uenv-hub')) as hub:
            origin=hub.origin.geturl()
            self.value['outgoing'][origin]=self.token;self.save()
            conn=http.client.HTTPConnection(hub.origin.hostname,hub.origin.port)
            for headers in ({},{'Authorization':'Bearer '+self.worker,'X-UEnv-Scope':'hub.write'}):
                conn.request('POST','/api/v1/packages/list',body=b'{}',headers={'Content-Type':'application/json',**headers})
                response=conn.getresponse();self.assertIn(response.status,(401,403));response.read()
            hub.list_packages(role='dataset')
            self.assertEqual(hub.image_storage('alice')['charged_bytes'],0)
            blob=self.root/'blob';blob.write_bytes(b'authenticated service upload')
            hub.upload(blob)
            self.value['incoming'][0]['scopes']=['hub.read'];self.save()
            with self.assertRaisesRegex(ValueError,'HUB_HTTP_403'): hub.upload(blob)
            with self.assertRaisesRegex(ValueError,'HUB_HTTP_403'): hub.image_storage('alice')
            self.value['incoming'][0]['token']='rotated_'+'z'*40;self.save()
            with self.assertRaisesRegex(ValueError,'HUB_HTTP_401'): hub.list_packages(role='dataset')
            self.value['outgoing'][origin]=self.value['incoming'][0]['token'];self.save()
            hub.list_packages(role='dataset')
            conn.close()

    def test_principal_bound_credentials_preserve_strict_sdk_parsing(self):
        self.value['incoming'][0]['principal_id']='resource-profiler'
        self.value['outgoing']['https://hub.example']=self.token
        self.save()
        self.assertEqual(authorization('https://hub.example'), {'authorization':'Bearer '+self.token})
        self.value['incoming'][0]['principal_id']=7
        self.save()
        with self.assertRaisesRegex(ValueError,'INVALID_SERVICE_AUTH_FILE'):
            authorization('https://hub.example')
        self.value['incoming'][0]['principal_id']='resource-profiler'
        self.value['incoming'][0]['unknown_principal_setting']=True
        self.save()
        with self.assertRaisesRegex(ValueError,'INVALID_SERVICE_AUTH_FILE'):
            authorization('https://hub.example')

    def test_exact_origin_and_private_file_fail_closed(self):
        self.value['outgoing']['https://hub.example']=self.token;self.save()
        self.assertIn('authorization',authorization('https://hub.example/'))
        with self.assertRaisesRegex(ValueError,'DESTINATION_NOT_CONFIGURED'): authorization('https://other.example')
        with self.assertRaisesRegex(ValueError,'REQUIRES_TLS'): authorization('http://hub.example')
        self.file.chmod(0o644)
        with self.assertRaisesRegex(ValueError,'INVALID_SERVICE_AUTH_FILE'): authorization('https://hub.example')

    def test_real_server_management_auth_quota_and_training_recovery(self):
        from uenv.v1 import management_pb2 as pb, management_pb2_grpc, execution_pb2, services_pb2_grpc
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        origin=f'http://127.0.0.1:{port}'
        self.value['outgoing'][origin]=self.token;self.save()
        config={'listen':f'127.0.0.1:{port}','database':str(self.root/'server.db'),'files':str(self.root/'files'),
            'metadata':{'python':sys.executable,'hub':{'endpoint':'http://127.0.0.1:9','cache':str(self.root/'cache')}},
            'epoch':1,'queue_capacity':100,'tls':None}
        path=self.root/'server.yaml';path.write_text(json.dumps(config))
        with (self.root/'server.log').open('w+') as log:
            server=subprocess.Popen([str(self.binary('uenv-server')),'--config',str(path)],stdout=log,stderr=log)
            try:
                with grpc.insecure_channel(f'127.0.0.1:{port}') as bare:
                    grpc.channel_ready_future(bare).result(timeout=15)
                    from deploy.installer.content import health
                    with patch('uenv.sdk.hub.HubClient'):
                        self.assertEqual(health('server', {**config, 'health_endpoint': origin}), {'health': 'passed'})
                    with self.assertRaises(grpc.RpcError) as denied:
                        management_pb2_grpc.RunManagementServiceStub(bare).GetRecord(pb.ManagedQuery(kind='training',id='one'))
                    self.assertEqual(denied.exception.code(),grpc.StatusCode.UNAUTHENTICATED)
                    with self.assertRaises(grpc.RpcError) as forged:
                        services_pb2_grpc.ControlPlaneServiceStub(bare).RegisterWorker(execution_pb2.WorkerRegistration(),
                            metadata=(('authorization','Bearer '+self.worker),('x-uenv-worker-id-bin',b'worker-b')))
                    self.assertEqual(forged.exception.code(),grpc.StatusCode.PERMISSION_DENIED)
                    from uenv.bridge.wire import encode
                    from uenv.sdk import SchemaRegistry
                    registration={'worker_id':'worker-a','endpoint':'http://127.0.0.1:19110','capacity':1,
                        'capabilities':[],'datasets':[],'components':[],
                        'resource_capacity':{'cpu_cores':1,'memory_bytes':1048576,'disk_bytes':1048576,'process_limit':32}}
                    services_pb2_grpc.ControlPlaneServiceStub(bare).RegisterWorker(
                        encode(registration,execution_pb2.WorkerRegistration,SchemaRegistry.bundled()),
                        metadata=(('authorization','Bearer '+self.worker),('x-uenv-worker-id-bin',b'worker-a')))
                with UEnvClient(origin) as client:
                    from uenv.bridge.platform_quota import DEFAULT
                    snapshot=client.management.workspace_quota('space',DEFAULT)
                    self.assertEqual(snapshot['running_episodes'],0)
                    registration={'training_id':'one','name':'','mode':'sync','execution':'local','backend_id':'one',
                        'fingerprint':'a'*64,'workspace_id':'space','submitted_by':'user',
                        'dataset_package':{'id':'datasets/gsm8k','version':'1.0.0'},
                        'datasets':[{'id':'gsm8k','revision':'r1','split':'train','subset':''}]}
                    client.management.register_training(registration)
                    client.management.begin_training_attempt({'training_id':'one','attempt_id':'first','fingerprint':'a'*64})
                    lease=client.management.claim('training','one','web',training_attempt_id='first')
                    observation={'lease':lease,'sequence':1,'source':'bridge','state':'failed',
                                 'training_attempt_id':'first','metrics':{'step':20}}
                    client.management.observe(observation)
                    recovery={'training_id':'one','attempt_id':'second','previous_attempt_id':'first',
                              'fingerprint':'a'*64,'checkpoint_path':'/local/global_step_10','checkpoint_step':10}
                    record=client.management.begin_training_attempt(recovery)
                    self.assertEqual(record['attempts'][0]['observation']['metrics']['step'],20)
                    with self.assertRaises(grpc.RpcError) as stale:
                        client.management.observe({**observation,'sequence':2})
                    self.assertIn('STALE_TRAINING_ATTEMPT',stale.exception.details())
                    lease=client.management.claim('training','one','web',training_attempt_id='second')
                    client.management.observe({**observation,'lease':lease,'training_attempt_id':'second','state':'running','metrics':{'step':10}})
                    self.assertEqual(client.management.get('training','one')['observation']['metrics']['step'],10)
            finally:
                server.terminate()
                try:server.wait(timeout=10)
                except subprocess.TimeoutExpired:server.kill();server.wait()
