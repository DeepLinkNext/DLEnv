"""CPU-only preparation and fenced reuse of the public local-training inputs."""
from contextlib import ExitStack
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uenv.bridge import training_local as local
from uenv.bridge.platform_quota import DEFAULT


class LocalStagingTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))/'training'
        self.status = {'current_attempt_id':'attempt','stop_requested':False,'observation':None}
        self.manager = Mock()
        self.manager.request.side_effect = self.request
        self.stack.enter_context(patch.object(local,'launch_request',side_effect=lambda run,trainer,**kw:
            {'run':deepcopy(run),'trainer':deepcopy(trainer),'mode':kw['mode']}))
        self.stack.enter_context(patch.object(local.jobs,'validate_config',side_effect=lambda *a:
            {'uenv':{},'data':{},'trainer':{}}))
        self.preflight = self.stack.enter_context(patch.object(local.subprocess,'run'))
        self.process = Mock(pid=1234,returncode=0)
        self.process.poll.return_value = 0
        self.launch = self.stack.enter_context(patch.object(local.subprocess,'Popen',return_value=self.process))
        self.stack.enter_context(patch('sys.stdout',new_callable=io.StringIO))

    def request(self,path,*args,**kwargs):
        if path=='/quota':return {'pending_runs':0,'queued_episodes':0,'policy':DEFAULT}
        if path=='/local-trainings':return {'training_id':'training','training_attempt_id':'attempt'}
        if path=='/local-trainings/training':return deepcopy(self.status)
        if '/inputs/' in path:
            split=path.split('/inputs/')[1].split('?')[0]
            offset=int(path.split('offset=')[1].split('&')[0])
            # Two train pages prove that the receipt represents the full export.
            return {'offset':offset,'next_offset':1 if split=='train' and offset==0 else None,
                    'run':{'dataset':split},'samples':[{'task':{
                        'dataset':{'id':'data','revision':'fixed','split':split},'sample_id':str(offset)}}]}
        return {'stop_requested':False}

    def start(self,**kw):
        return local.start(self.manager,kw.pop('identifier','key'),kw.pop('run',{}),{},
                           directory=self.root,config='/private/client.yaml',**kw)

    def prepare(self):
        result=self.start(prepare_only=True)
        self.assertEqual(result['state'],'prepared')
        self.preflight.assert_not_called()
        self.launch.assert_not_called()
        self.assertFalse((self.root/'launch-intent.json').exists())
        return result

    def test_full_public_preparation_then_one_native_launch_without_reexport(self):
        self.prepare()
        self.assertEqual(len((self.root/'train/samples.jsonl').read_text().splitlines()),2)
        self.assertEqual(len((self.root/'validation/samples.jsonl').read_text().splitlines()),1)
        calls=list(self.manager.request.call_args_list)
        result=self.start(prepared=True)
        self.assertEqual(result['state'],'completed')
        self.launch.assert_called_once()
        self.preflight.assert_called_once()
        self.assertFalse(any('/inputs/' in c.args[0] or c.args[0]=='/local-trainings'
                             for c in self.manager.request.call_args_list[len(calls):]))
        with self.assertRaisesRegex(ValueError,'ALREADY_LAUNCHED'):
            self.start(prepared=True)
        self.launch.assert_called_once()

    def test_stop_stale_or_terminal_after_prepare_never_touches_cuda(self):
        self.prepare()
        for value,error in [({'stop_requested':True},'CANCELLED'),
                            ({'current_attempt_id':'new'},'STALE'),
                            ({'observation':{'state':'failed'}},'TERMINAL')]:
            with self.subTest(value=value):
                before=deepcopy(self.status);self.status.update(value)
                with self.assertRaisesRegex((ValueError,RuntimeError),error):self.start(prepared=True)
                self.status=before
        self.preflight.assert_not_called();self.launch.assert_not_called()

    def test_every_prepared_input_is_hash_bound(self):
        self.prepare()
        for name in local._PREPARED_FILES:
            with self.subTest(file=name):
                path=self.root/name;original=path.read_bytes()
                path.write_bytes(original+b' ')
                with self.assertRaisesRegex(ValueError,'FILES_CHANGED'):self.start(prepared=True)
                path.write_bytes(original)
        self.preflight.assert_not_called();self.launch.assert_not_called()

    def test_identifier_configuration_and_client_context_cannot_change(self):
        self.prepare()
        for changed in [{'identifier':'other'},{'run':{'other':True}},{'mode':'async'},{'name':'other'}]:
            with self.subTest(changed=changed),self.assertRaisesRegex(ValueError,'CONFIGURATION_CHANGED'):
                self.start(prepared=True,**changed)
        with self.assertRaisesRegex(ValueError,'CONTEXT_CHANGED'):
            local.start(self.manager,'key',{}, {},prepared=True,directory=self.root,config='/other/client.yaml')
        self.preflight.assert_not_called();self.launch.assert_not_called()

    def test_missing_receipt_and_insecure_or_symlink_files_reject(self):
        self.prepare()
        marker=self.root/'prepared.json';original=marker.read_bytes();marker.unlink()
        with self.assertRaises(FileNotFoundError):self.start(prepared=True)
        local.jobs._write(marker,json.loads(original))
        path=self.root/'train/samples.jsonl';path.chmod(0o644)
        with self.assertRaisesRegex(ValueError,'PRIVATE'):self.start(prepared=True)
        path.chmod(0o600)
        backup=path.with_suffix('.saved');path.rename(backup);path.symlink_to(backup)
        with self.assertRaisesRegex(ValueError,'SYMLINK'):self.start(prepared=True)
        self.preflight.assert_not_called();self.launch.assert_not_called()

    def test_locked_directory_and_uncertain_launch_reject_before_cuda(self):
        import fcntl
        self.prepare()
        with (self.root/'process.lock').open('a') as lease:
            fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):self.start(prepared=True)
        (self.root/'launch-intent.json').symlink_to(self.root/'missing')
        with self.assertRaisesRegex(ValueError,'ALREADY_LAUNCHED'):self.start(prepared=True)
        self.preflight.assert_not_called();self.launch.assert_not_called()

    def test_failed_public_export_cannot_create_prepared_receipt(self):
        original=self.request
        def request(path,*args,**kw):
            result=original(path,*args,**kw)
            if '/inputs/' in path:result['samples'][0]['private_data']={}
            return result
        self.manager.request.side_effect=request
        with self.assertRaisesRegex(ValueError,'PUBLIC_TRAINING_PROJECTION_REQUIRED'):
            self.start(prepare_only=True)
        self.assertFalse((self.root/'prepared.json').exists())
        self.assertEqual(json.loads((self.root/'local-outcome.json').read_text())['state'],'failed')
        self.launch.assert_not_called();self.preflight.assert_not_called()


class StagedCommandTests(unittest.TestCase):
    def test_platform_routes_flags_and_rejects_both(self):
        from uenv.bridge import commands
        args=['training','start','--id','key','--run','run.yaml','--trainer','trainer.yaml']
        for flag,key in [('--prepare-only','prepare_only'),('--prepared','prepared')]:
            with patch.object(commands,'load_client_settings',return_value=Mock(platform=True)), \
                 patch('uenv.bridge.management_gateway.ManagementGatewayClient'), \
                 patch('uenv.bridge.training_configuration.load_training_files',return_value=({},{})), \
                 patch.object(local,'start',return_value={}) as start,patch('sys.stdout',new_callable=io.StringIO):
                self.assertEqual(commands.main(args+[flag]),0)
                self.assertTrue(start.call_args.kwargs[key])
        with patch('sys.stderr',new_callable=io.StringIO),self.assertRaises(SystemExit):
            commands.main(args+['--prepare-only','--prepared'])

    def test_internal_managed_path_rejects_staged_flags(self):
        from uenv.bridge import commands
        with patch.object(commands,'load_client_settings',return_value=Mock(platform=False)), \
             patch('uenv.bridge.training_configuration.load_training_files',return_value=({},{})), \
             patch('uenv.bridge.management_gateway.ManagementGatewayClient') as manager, \
             patch('sys.stderr',new_callable=io.StringIO),self.assertRaises(SystemExit):
            commands.main(['training','start','--id','key','--run','run.yaml','--trainer','trainer.yaml','--prepared'])
        manager.return_value.create_training.assert_not_called()


class LegacyVerlStagingTests(LocalStagingTests):
    def test_pre_framework_receipt_keeps_existing_verl_preparation(self):
        self.prepare()
        intent = json.loads((self.root/'registration-intent.json').read_text())
        intent['request'].pop('framework')
        local.jobs._write(self.root/'registration-intent.json', intent)
        marker = json.loads((self.root/'prepared.json').read_text())
        marker['sha256'] = local._prepared_hashes(self.root)
        local.jobs._write(self.root/'prepared.json', marker)
        calls = len(self.manager.request.call_args_list)
        self.assertEqual(self.start(prepared=True)['state'], 'completed')
        self.assertFalse(any('/inputs/' in c.args[0] or c.args[0]=='/local-trainings'
                             for c in self.manager.request.call_args_list[calls:]))


class SlimeStagingTests(LocalStagingTests):
    """Exercise the same staging lifecycle with the real Slime recipe writer."""
    def setUp(self):
        super().setUp()
        self.adapter = local.get_framework('slime')
        self.stack.enter_context(patch.object(local.jobs, 'validate_config', side_effect=lambda *a:
            {'uenv': {}, 'data': {}, 'trainer': {}, 'slime': {'rollout_max_prompt_len': 1024}}))
        self.preflight = self.stack.enter_context(patch.object(self.adapter, 'preflight'))
        self.runtime = self.stack.enter_context(patch.object(self.adapter, 'local_runtime', return_value=ExitStack()))
        self.stack.enter_context(patch.object(self.adapter, 'cleanup_local'))
        self.stack.enter_context(patch.object(self.adapter, 'refresh_metrics'))
        # Runtime ownership is separately covered by the native lifecycle tests.
        from contextlib import nullcontext
        self.runtime.return_value = nullcontext({})

    def start(self, **kw):
        kw.setdefault('framework', 'slime')
        return super().start(**kw)

    def test_stop_after_preflight_does_not_open_or_clean_a_runtime(self):
        self.prepare()
        self.preflight.side_effect = lambda: self.status.update(stop_requested=True)
        self.assertEqual(self.start(prepared=True)['state'], 'cancelled')
        self.runtime.assert_not_called()
        self.adapter.cleanup_local.assert_not_called()
        self.launch.assert_not_called()

    def test_framework_recipe_and_projection_hashes_are_bound(self):
        self.prepare()
        for name in self.adapter.prepared_files:
            with self.subTest(file=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b' ')
                with self.assertRaisesRegex(ValueError, 'FILES_CHANGED'):
                    self.start(prepared=True)
                path.write_bytes(original)
        self.preflight.assert_not_called()
        self.runtime.assert_not_called()
        self.launch.assert_not_called()

    def test_prepared_launch_selects_original_framework_and_shared_driver(self):
        self.prepare()
        self.start(prepared=True)
        argv = self.launch.call_args.args[0]
        self.assertIn('uenv.bridge.training_jobs', argv)
        self.assertEqual(argv[argv.index('--framework') + 1], 'slime')
        self.adapter.cleanup_local.assert_called_once_with(self.root)


if __name__=='__main__':unittest.main()
