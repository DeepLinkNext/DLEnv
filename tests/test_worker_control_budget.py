"""Preflight consumes the candidate Worker binary's budget on its target host."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
from deploy.installer.node import control_resources
from deploy.installer.cluster import check_hosts,worker_control_budgets
class WorkerControlBudgetTests(unittest.TestCase):
    def test_control_query_uses_the_exact_target_binary_and_fails_closed(self):
        client=Mock();client.run.return_value=json.dumps({'cpu_cores':4,'memory_bytes':7*2**29,'process_limit':1152})
        settings={'worker_capacity':32,'resource_capacity':{'disk_bytes':2**30}}
        self.assertEqual(control_resources('/target/candidate',settings,remote=client)['memory_bytes'],7*2**29)
        client.run.assert_called_once_with(['/target/candidate/bin/uenv-worker','--control-resources','32',str(2**30)],timeout=10)
        for output in ['{}','{"cpu_cores": 1, "memory_bytes": true, "process_limit": 1}']:
            client.run.return_value=output
            with self.assertRaises(ValueError):control_resources('/target/candidate',settings,remote=client)
        client.run.side_effect=RuntimeError('binary cannot execute')
        with self.assertRaises(RuntimeError):control_resources('/target/candidate',settings,remote=client)
    def test_same_host_reserves_actual_task_plus_control_memory_and_cpu(self):
        nodes=[SimpleNamespace(name=n,roles=['worker'],configs={'worker':{'resource_capacity':{'cpu_cores':1,'memory_bytes':6*2**30}}}) for n in ['a','b']]
        cluster=SimpleNamespace(nodes=nodes)
        inventory={n.name:('one-boot','/nodes/'+n.name,16,16*2**30) for n in nodes}
        budgets={n.name:{'cpu_cores':4,'memory_bytes':7*2**29} for n in nodes}
        with patch('deploy.installer.cluster.check_host_layout'):
            with self.assertRaisesRegex(ValueError,'memory'):check_hosts(cluster,inventory,budgets)
            inventory['b']=('other-boot','/nodes/b',16,16*2**30)
            check_hosts(cluster,inventory,budgets)
            inventory={n.name:('one-boot','/nodes/'+n.name,8,64*2**30) for n in nodes}
            with self.assertRaisesRegex(ValueError,'CPU'):check_hosts(cluster,inventory,budgets)
    def test_remote_binary_hash_mismatch_stops_query_and_cleans_stage(self):
        node=SimpleNamespace(name='w',roles=['worker']);cluster=SimpleNamespace(nodes=[node]);client=Mock()
        client.run.return_value='wrong-hash /owned/control-query/bin/uenv-worker'
        with patch('deploy.installer.cluster.effective_configs',return_value={'worker':{'capacity':32,'resource_capacity':{'disk_bytes':1024}}}),patch('deploy.installer.cluster.stage_path',return_value='/owned'),patch('deploy.installer.cluster.file_digest',return_value='right-hash'),patch('deploy.installer.cluster.control_resources') as query:
            with self.assertRaisesRegex(ValueError,'checksum'):worker_control_budgets(cluster,Path('/release'),{'w':client})
            query.assert_not_called()
            self.assertIn(unittest.mock.call(['rm','-f','--','/owned/control-query/bin/uenv-worker']),client.run.call_args_list)
    def test_rollback_queries_the_recorded_previous_release_without_uploading_candidate(self):
        node=SimpleNamespace(name='w',roles=['worker'],install_dir='/owned')
        client=Mock()
        with patch('deploy.installer.cluster.effective_configs',return_value={'worker':{'capacity':1,'resource_capacity':{'disk_bytes':1024}}}),patch('deploy.installer.cluster.control_resources',return_value={'memory_bytes':123}) as query:
            budgets=worker_control_budgets(SimpleNamespace(nodes=[node]),Path('/candidate'),{'w':client},{'w'},{'w':'/owned/releases/previous'})
            self.assertEqual(budgets['w']['memory_bytes'],123)
            self.assertEqual(query.call_args.args[0],'/owned/releases/previous')
            client.upload.assert_not_called()
if __name__=='__main__':unittest.main()
