"""Selected node maintenance uses the coordinator and existing node lifecycle."""
from pathlib import Path
from copy import deepcopy
from contextlib import nullcontext
from unittest.mock import Mock,patch
import unittest
import test_cluster_deployment as fixtures
from deploy.installer import cluster as owner
from deploy.installer.topology import effective_configs

class MaintenanceTests(unittest.TestCase):
    setUp=fixtures.ClusterTests.setUp
    load=fixtures.ClusterTests.load

    def test_target_is_explicit_single_non_hub(self):
        cluster=self.load()
        for names in [None,[],['server','worker-1'],['hub'],['missing']]:
            with self.assertRaises(ValueError):owner.selected_maintenance_node(cluster,names)
        self.assertEqual(owner.selected_maintenance_node(cluster,['server']).name,'server')
        self.assertEqual(owner.selected_maintenance_node(cluster,['worker-1']).name,'worker-1')

    def fixture(self):
        cluster=self.load();source=self.folder/'candidate';source.mkdir();(source/'SHA256SUMS').write_text('candidate')
        state=self.folder/'state';(state/'certificates').mkdir(parents=True)
        for n in cluster.nodes:
            for role in n.roles:
                directory=state/'certificates'/n.name/role;directory.mkdir(parents=True)
                for name in ('ca.crt','certificate.pem'):(directory/name).write_text('public fixture')
        clients={n.name:Mock() for n in cluster.nodes}
        observed={n.name:{'step':'complete','release':'old','publish_client_command':n.publish_client_command,'systemd_slice':n.systemd_slice,'registry_auth':n.registry_auth,'service_auth':n.service_auth,'configs':effective_configs(cluster,n)} for n in cluster.nodes}
        return cluster,source,state,clients,observed

    def invoke(self,cluster,source,state,clients,observed,**kwargs):
        from contextlib import ExitStack
        result_release=kwargs.pop('result_release',None);previous_release=kwargs.pop('previous_release','previous')
        with ExitStack() as stack:
            for name,value in [('connection',lambda n,*a,**k:nullcontext(clients[n.name])),('installed_configuration',lambda c,n:deepcopy(observed[n.name])),('host_inventory',lambda *a:{}),('installed_maintenance_identity',lambda c,n:{'roles':sorted(n.roles),'previous_release':previous_release,'previous_release_path':n.install_dir+'/releases/previous' if previous_release else None,'tls':{r:{name:owner.file_digest(state/'certificates'/n.name/r/name) for name in ('ca.crt','certificate.pem')} for r in n.roles}}),('worker_control_budgets',lambda *a:{}),('check_hosts',lambda *a:None),('stage_path',lambda *a:'/owned/stage'),('pack_release',lambda *a:None),('upload_node',lambda *a:None),('prepared_program_access',lambda *a,**k:{'apply':k['apply'],'phase':k.get('phase')}),('prepared_maintenance_phases',lambda *a:['worker','complete']),('maintenance_auth_check',lambda *a:{'verified':True}),('report_workers',lambda *a:{'ready':['worker-1']}),('installed_node',lambda *a:{'step':'complete','release':(result_release or owner.file_digest(source/'SHA256SUMS')),'configs':effective_configs(cluster,owner.selected_maintenance_node(cluster,['worker-1'])),'report':{'verified_worker':{'worker_id':effective_configs(cluster,owner.selected_maintenance_node(cluster,['worker-1']))['worker']['worker_id'],'endpoint':effective_configs(cluster,owner.selected_maintenance_node(cluster,['worker-1']))['worker']['endpoint']}}})]:
                stack.enter_context(patch.object(owner,name,side_effect=value))
            return owner.maintain_cluster_node(cluster,source,state,action=kwargs.pop('action','upgrade'),nodes=['worker-1'],**kwargs)

    def test_prepared_resume_reuses_stage_and_skips_prepare(self):
        import json
        c,s,d,clients,observed=self.fixture()
        candidate=owner.file_digest(s/'SHA256SUMS')
        observed['worker-1'].update(step='prepared',release=candidate)
        (d/'maintenance.json').write_text(json.dumps({'state':'planned','action':'upgrade','target':'worker-1','candidate_release':candidate,'previous_release':'previous'}))
        with patch.object(owner,'pack_release',side_effect=AssertionError('must not repack')),patch.object(owner,'upload_node',side_effect=AssertionError('must not upload')):
            result=self.invoke(c,s,d,clients,observed)
        self.assertTrue(result['resuming'])
        self.assertFalse(result['program_access_check']['apply'])
        self.assertTrue(result['program_access']['apply'])
        commands=[x.args[0] for x in clients['worker-1'].run.call_args_list]
        self.assertEqual(commands,[])
        self.assertEqual(result['pending_phases'],['worker','complete'])
        self.assertEqual(result['previous_release'],'previous')

    def test_management_phase_transports_current_owner_and_calls_node_execute(self):
        import json
        c,s,d,clients,observed=self.fixture()
        target=owner.selected_maintenance_node(c,['worker-1'])
        client=Mock();client.run.return_value='{}'
        owner.prepared_program_access(client,target,'a'*64,apply=True,phase='worker')
        call=client.run.call_args
        request=json.loads(call.kwargs['input'])
        self.assertEqual(request['phase'],'worker')
        self.assertTrue(request['apply'])
        for name,value in request['owners'].items():
            self.assertEqual(value['source'],(owner.ROOT/'deploy/installer'/ (name+'.py')).read_text())
        script=call.args[0][4]
        self.assertIn('node.execute(args)',script)
        self.assertIn("action='install'",script)
        self.assertTrue(call.kwargs['root'])
        with self.assertRaises(ValueError):owner.prepared_program_access(client,target,'a'*64,phase='worker')

    def test_complete_transport_emits_one_receipt_and_preserves_node_report(self):
        import json,hashlib,subprocess,sys
        from types import SimpleNamespace
        home=self.folder/'transport-home';release=home/'releases'/'candidate'
        release.mkdir(parents=True);(home/'current').symlink_to(release,target_is_directory=True)
        state={'home':str(home),'format':1,'current_step':'prepared','active':{'release':str(release)},'settings':{'name':'test','roles':['server']}}
        (home/'deployment-state.json').write_text(json.dumps(state))
        client=Mock();client.run.return_value='{}'
        target=SimpleNamespace(install_dir=str(home))
        owner.prepared_program_access(client,target,'a'*64,apply=True,phase='complete')
        call=client.run.call_args;request=json.loads(call.kwargs['input'])
        sources={
            'release':"def file_digest(path):return 'a'*64\n",
            'node':"from pathlib import Path\nimport json\ndef safe_home(path):return path\ndef read(path):return json.loads(path.read_text())\ndef check_units(state):pass\ndef check_configuration(state):pass\ndef roles_for(settings):return settings['roles']\ndef execute(args):\n assert args.phase=='complete' and args.cluster_node\n print(json.dumps({'services':'passed','roles':['server']}))\n",
        }
        request['owners']={name:{'source':source,'sha256':hashlib.sha256(source.encode()).hexdigest()} for name,source in sources.items()}
        result=subprocess.run([sys.executable,'-c',call.args[0][4],str(home)],input=json.dumps(request),text=True,capture_output=True,check=True)
        receipt=json.loads(result.stdout)
        self.assertEqual(receipt['report'],{'services':'passed','roles':['server']})
        self.assertEqual(receipt['phase'],'complete')
        self.assertEqual(receipt['owner_sha256'],{name:value['sha256'] for name,value in request['owners'].items()})
        self.assertEqual(len(result.stdout.splitlines()),1)

    def test_prepared_resume_plan_does_not_apply_program_access(self):
        import json
        c,s,d,clients,observed=self.fixture()
        candidate=owner.file_digest(s/'SHA256SUMS')
        observed['worker-1'].update(step='prepared',release=candidate)
        (d/'maintenance.json').write_text(json.dumps({'state':'planned','action':'upgrade','target':'worker-1','candidate_release':candidate,'previous_release':'previous'}))
        result=self.invoke(c,s,d,clients,observed,plan_only=True)
        self.assertFalse(result['program_access_check']['apply'])
        self.assertNotIn('program_access',result)
        self.assertFalse(clients['worker-1'].run.called)

    def test_prepared_resume_rejects_candidate_or_previous_identity_change(self):
        import json
        for changed in ['candidate_release','previous_release']:
            c,s,d,clients,observed=self.fixture()
            candidate=owner.file_digest(s/'SHA256SUMS')
            observed['worker-1'].update(step='prepared',release=candidate)
            receipt={'state':'planned','action':'upgrade','target':'worker-1','candidate_release':candidate,'previous_release':'previous'}
            receipt[changed]='different'
            (d/'maintenance.json').write_text(json.dumps(receipt))
            with self.assertRaises(ValueError):self.invoke(c,s,d,clients,observed)
            self.assertFalse(clients['worker-1'].run.called)
            import shutil
            shutil.rmtree(s);shutil.rmtree(d)

    def test_upgrade_preflights_then_uses_existing_node_phases(self):
        c,s,d,clients,observed=self.fixture();result=self.invoke(c,s,d,clients,observed)
        self.assertEqual(result['state'],'ready')
        calls=clients['worker-1'].run.call_args_list
        commands=[x.args[0] for x in calls]
        self.assertIn('--plan',commands[0]);self.assertEqual(commands[0][-1],'--plan')
        self.assertEqual(commands[0][commands[0].index('--action')+1],'upgrade')
        self.assertNotIn('--plan',commands[1]);self.assertEqual(commands[1][commands[1].index('--action')+1],'upgrade')
        self.assertEqual([x[x.index('--phase')+1] for x in commands[2:]],['worker','complete'])
        self.assertTrue(all(not clients[n.name].run.called for n in c.nodes if n.name!='worker-1'))

    def test_plan_does_not_activate(self):
        c,s,d,clients,observed=self.fixture();result=self.invoke(c,s,d,clients,observed,plan_only=True)
        self.assertEqual(result['state'],'planned');self.assertEqual(clients['worker-1'].run.call_count,1)
        self.assertIn('--plan',clients['worker-1'].run.call_args.args[0])

    def test_untouched_dependency_change_rejected_before_stage(self):
        c,s,d,clients,observed=self.fixture();observed['hub']['configs']['hub']['server']['port']+=1
        with self.assertRaises(ValueError):self.invoke(c,s,d,clients,observed)
        self.assertFalse(any(client.run.called for client in clients.values()))

    def test_failed_node_preflight_never_activates(self):
        c,s,d,clients,observed=self.fixture();clients['worker-1'].run.side_effect=RuntimeError('preflight')
        with self.assertRaises(RuntimeError):self.invoke(c,s,d,clients,observed)
        self.assertEqual(clients['worker-1'].run.call_count,1)
        self.assertIn('--plan',clients['worker-1'].run.call_args.args[0])

    def test_rollback_uses_recorded_previous_release_without_upgrade_phases(self):
        c,s,d,clients,observed=self.fixture()
        result=self.invoke(c,s,d,clients,observed,action='rollback',result_release='previous')
        self.assertEqual(result['release'],'previous')
        calls=clients['worker-1'].run.call_args_list
        self.assertEqual(len(calls),2)
        self.assertTrue(all(x.args[0][x.args[0].index('--action')+1]=='rollback' for x in calls))
        self.assertTrue(all('--phase' not in x.args[0] for x in calls))

    def test_rollback_without_previous_release_never_stages_or_activates(self):
        c,s,d,clients,observed=self.fixture()
        with self.assertRaises(ValueError):self.invoke(c,s,d,clients,observed,action='rollback',previous_release=None)
        self.assertFalse(any(client.run.called for client in clients.values()))

    def test_candidate_auth_owner_checks_scope_and_exact_destinations(self):
        import json,os,zipfile,subprocess
        cluster=self.load();node=owner.selected_maintenance_node(cluster,['worker-1'])
        stage=self.folder/'authstage';wheels=stage/'release/wheels';wheels.mkdir(parents=True)
        source=Path(owner.__file__).resolve().parents[2]/'python/uenv_sdk/src/uenv/sdk/service_auth.py'
        with zipfile.ZipFile(wheels/'uenv_sdk-0.1.0-py3-none-any.whl','w') as z:z.write(source,'uenv/sdk/service_auth.py')
        path=self.folder/'worker-auth.json';node.service_auth['worker']=str(path)
        origins={cluster.endpoint('hub'),cluster.endpoint('server'),effective_configs(cluster,node)['worker']['endpoint']}
        token='a'*32
        value={'incoming':[{'token':token,'scopes':['worker.dispatch'],'worker_id':effective_configs(cluster,node)['worker']['worker_id']}],'outgoing':{origin:token for origin in origins}}
        path.write_text(json.dumps(value));path.chmod(0o600)
        client=Mock()
        def run(argv,**kw):
            result=subprocess.run(argv,input=kw['input'],capture_output=True,text=True)
            if result.returncode:raise ValueError('candidate credential check failed')
            return result.stdout
        client.run.side_effect=run
        self.assertTrue(owner.maintenance_auth_check(client,node,str(stage),cluster)['worker']['destinations_verified'])
        value['incoming'][0]['scopes'].append('hub.write');path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):owner.maintenance_auth_check(client,node,str(stage),cluster)
        value['incoming'][0]['scopes']=['worker.dispatch'];value['outgoing'].pop(cluster.endpoint('hub'));path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):owner.maintenance_auth_check(client,node,str(stage),cluster)

class NodePhaseContract(unittest.TestCase):
    def test_upgrade_prepare_journal_accepts_later_install_worker_and_complete_phases(self):
        import tempfile,json
        from types import SimpleNamespace
        from contextlib import ExitStack
        from deploy.installer import node
        with tempfile.TemporaryDirectory() as temporary,ExitStack() as stack:
            import hashlib
            root=Path(temporary);source=root/'source';home=root/'home';units=root/'units'
            for d in (source,home,units):d.mkdir()
            (source/'SHA256SUMS').write_text('new bundle');identity=node.file_digest(source/'SHA256SUMS')
            settings={'name':'test','mode':'worker','hub_endpoint':'https://hub.invalid','ports':{}}
            extra=hashlib.sha256(json.dumps({'config_hashes':{}},sort_keys=True).encode()).hexdigest()[:12]
            release=home/'releases'/identity[:20];generation=home/'generations'/(identity[:20]+'-'+extra)
            old_release=home/'releases/old';old_generation=home/'generations/old'
            for d in (release,old_release):
                d.mkdir(parents=True);(d/'deployment.json').write_text(json.dumps({'data_schema':1,'compatible_data_schemas':[1]}))
            (release/'INSTALLATION_COMPLETE').touch();(release/'.INSTALL_SOURCE').write_text(identity)
            for d in (generation,old_generation):
                (d/'config').mkdir(parents=True);(d/'config/worker.json').write_text('{}');(d/'rootfs').mkdir()
            node.switch_link(home/'current',old_release);node.switch_link(home/'config',old_generation/'config')
            (units/'uenv-test-worker.service').write_text('old service')
            state={'settings':deepcopy(settings),'active':{'release':str(old_release),'generation':str(old_generation),'settings':deepcopy(settings)},'current_step':'complete','units':{'worker':'uenv-test-worker.service'},'unit_hashes':{'uenv-test-worker.service':node.file_digest(units/'uenv-test-worker.service')},'completed':{}}
            state.update(format=1,home=str(home));old=deepcopy(state['active'])
            settings.update(cluster=True,roles=['worker'],service_auth={'worker':str(home/'worker-auth.json')})
            runtime={'cpu_cores':0.125,'memory_bytes':2147483648,'disk_bytes':2147483648,'process_limit':32}
            worker={'worker_id':'worker-contract','endpoint':'https://worker.invalid','components':{},'runtime':{'preparation':{'total_timeout_ms':123000},'resource_budget':runtime}}
            seen=[]
            def content(release,operation,request,**kw):
                if operation=='configurations':return {'worker':worker}
                if operation=='platform':return {'components':[]}
                if operation=='components':return {'components':[]}
                if operation=='hub':
                    seen.append(('hub',kw.get('env',{}).get('UENV_SERVICE_AUTH_FILE')));return {}
                raise AssertionError(operation)
            def backend_probe(h,r,g,actual):
                seen.append(('backend_probe',deepcopy(actual)))
                node.write_json(g/'probe.json',{'backend_isolation':'passed'})
                return {'backend_isolation':'passed'}
            def external_run(argv,*a,**kw):
                return SimpleNamespace(stdout='active\n' if argv[:2]==['systemctl','is-active'] else '{}',returncode=0)
            for name,value in [('UNIT_DIRECTORY',units),('check_unit_origin',lambda *a:None),('quiesce',lambda *a:None),('backup_state',lambda *a:'retained-db-backup'),('ensure_identity',lambda *a:{}),('build_configuration',lambda *a:None),('load_configurations',lambda *a:({'worker':worker},{})),('render_units',lambda *a:{'uenv-test-worker.service':'new owned service'}),('run',external_run),('prepare_worker',backend_probe),('content',content),('wait_for',lambda check,**kw:check())]:
                stack.enter_context(patch.object(node,name,value))
            stack.enter_context(patch.object(node.subprocess,'run',external_run))
            node.deploy(source,home,settings,state,'upgrade',prepare_only=True)
            prepared=node.read(home/'deployment-state.json')
            self.assertEqual(prepared['current_step'],'prepared');self.assertEqual(prepared['active']['release'],str(release));self.assertEqual(prepared['previous']['release'],old['release'])
            self.assertEqual(prepared['settings']['service_auth'],settings['service_auth']);self.assertFalse(prepared['worker_prepared'])
            args=dict(mode=None,bundle=source,prefix=home,name='test',roles='worker',cluster_node=True,config_dir=None,tls_config=None,action='install',plan=False,yes=True,hub_endpoint='',json=False)
            with patch.object(node,'prepare_worker',side_effect=ValueError('simulated owned probe failure')):
                with self.assertRaises(ValueError):node.execute(SimpleNamespace(**args,phase='worker'))
            failed=node.read(home/'deployment-state.json')
            self.assertEqual(failed['current_step'],'prepared')
            self.assertFalse(failed['worker_prepared'])
            self.assertEqual(failed['active'],prepared['active'])
            node.execute(SimpleNamespace(**args,phase='worker'))
            middle=node.read(home/'deployment-state.json');self.assertTrue(middle['worker_prepared']);self.assertEqual(middle['current_step'],'prepared')
            node.execute(SimpleNamespace(**args,phase='complete'))
            completed=node.read(home/'deployment-state.json');self.assertEqual(completed['current_step'],'complete');self.assertEqual(completed['active']['release'],str(release));self.assertEqual(completed['settings']['service_auth'],settings['service_auth'])
            self.assertEqual(seen[0][0],'backend_probe');self.assertEqual(seen[0][1]['service_auth'],settings['service_auth']);self.assertEqual(seen[1],('hub',settings['service_auth']['worker']))
            self.assertEqual(worker['runtime']['resource_budget'],runtime)


class FreshMaintenanceStageTests(unittest.TestCase):
    def test_release_uploads_are_isolated_and_preserve_previous_stage(self):
        import tempfile, subprocess, shutil, tarfile
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            class LocalClient:
                def run(self, argv, **kwargs):
                    return subprocess.run(argv,check=True,capture_output=True,text=True).stdout
                def upload(self, source, target):
                    shutil.copyfile(source,target)
            client=LocalClient()
            cluster=SimpleNamespace(name='test')
            node=SimpleNamespace(name='local',staging_directory=str(root/'cache'),roles=[],publish_client_command=False,systemd_slice=None,registry_auth=None,service_auth={})
            cluster.tls={'mode':'disabled'}
            cluster.endpoint=lambda role:'https://localhost:1'
            old_stage=owner.stage_path(client,cluster,node)
            (Path(old_stage)/'release').mkdir()
            (Path(old_stage)/'release'/'old-wheel.whl').write_text('old')
            (Path(old_stage)/'sentinel').write_text('preserve')
            stages=[]
            for identity,name in [('a'*64,'first.whl'),('b'*64,'second.whl')]:
                source=root/identity;source.mkdir()
                (source/name).write_text(identity)
                (source/'SHA256SUMS').write_text('manifest')
                archive=root/(identity+'.tar.gz')
                with tarfile.open(archive,'w:gz') as bundle:
                    bundle.add(source,arcname='release')
                stage=owner.stage_path(client,cluster,node,identity)
                folder=root/('config-'+identity);folder.mkdir()
                with patch.object(owner,'effective_configs',return_value={}):
                    owner.upload_node(client,node,stage,cluster,archive,folder)
                self.assertEqual(set(p.name for p in (Path(stage)/'release').iterdir()),{name,'SHA256SUMS'})
                stages.append(stage)
            self.assertNotEqual(*stages)
            self.assertEqual(owner.stage_path(client,cluster,node,'a'*64),stages[0])
            self.assertEqual((Path(old_stage)/'sentinel').read_text(),'preserve')
            self.assertEqual((Path(old_stage)/'release'/'old-wheel.whl').read_text(),'old')
            self.assertTrue((Path(stages[0])/'release'/'first.whl').is_file())

if __name__=='__main__':unittest.main()
