"""Exercise the actual task-host process readiness RPC used by Worker."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace


class TaskHostReadinessTests(unittest.TestCase):
    def test_initialized_host_acknowledges_readiness_and_rejects_unknown_methods(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'readiness_fixture.py').write_text(
                'class Component:\n'
                '    def bind(self, peer): return {}\n'
                '    def close(self): pass\n'
                'def build(): return Component()\n', encoding='utf-8')
            env = dict(os.environ)
            env['PYTHONPATH'] = os.pathsep.join([
                str(root), str(Path(__file__).resolve().parents[1] / 'src'),
                env.get('PYTHONPATH', '')])
            child = subprocess.Popen(
                [sys.executable, '-m', 'uenv.worker.task_host', 'readiness_fixture:build'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env)
            replies = queue.Queue()
            reader = threading.Thread(target=lambda: [replies.put(line) for line in child.stdout], daemon=True)
            reader.start()
            try:
                def request(identifier, method):
                    child.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': identifier,
                                                  'method': method, 'params': {}}) + '\n')
                    child.stdin.flush()
                    reply = json.loads(replies.get(timeout=10))
                    self.assertEqual(reply['id'], identifier)
                    return reply
                self.assertEqual(request('ready', 'host.ready')['result'], {})
                self.assertEqual(request('unknown', 'host.nonexistent')['error']['data']['code'],
                                 'RPC_METHOD_NOT_ALLOWED')
            finally:
                child.stdin.close()
                try:child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill();child.wait(timeout=10)
                reader.join(timeout=10)
                error = child.stderr.read()
                child.stdout.close();child.stderr.close()
            self.assertEqual(child.returncode, 0, error)


class CheckpointCapabilityTests(unittest.TestCase):
    def host(self):
        from uenv.worker.task_host import TaskHost
        host = TaskHost.__new__(TaskHost)
        host.agent = SimpleNamespace(checkpoint_replay_safe=True)
        host.environment_host = SimpleNamespace(environment=SimpleNamespace(checkpoint_replay_safe=True))
        host.definitions = {'tool': SimpleNamespace(checkpoint_replay_safe=True)}
        host.host = SimpleNamespace(_background_tasks=[], _background_threads=[])
        return host

    def test_declared_components_without_background_work_allow_replay(self):
        self.assertEqual(self.host().checkpoint_capability({}), {'replay_safe': True})

    def test_legacy_or_undeclared_components_refuse_replay(self):
        for component in ['agent', 'environment', 'tool']:
            with self.subTest(component=component):
                host = self.host()
                if component == 'agent': host.agent = SimpleNamespace()
                elif component == 'environment': host.environment_host.environment = SimpleNamespace()
                else: host.definitions['tool'] = SimpleNamespace()
                self.assertEqual(host.checkpoint_capability({}), {'replay_safe': False})

    def test_active_background_work_refuses_replay(self):
        host = self.host()
        host.host._background_tasks = [SimpleNamespace(done=lambda: False)]
        self.assertEqual(host.checkpoint_capability({}), {'replay_safe': False})
        host.host._background_tasks = [SimpleNamespace(done=lambda: True)]
        host.host._background_threads = [SimpleNamespace(is_alive=lambda: True)]
        self.assertEqual(host.checkpoint_capability({}), {'replay_safe': False})
        host.host._background_threads = [SimpleNamespace(is_alive=lambda: False)]
        self.assertEqual(host.checkpoint_capability({}), {'replay_safe': True})


if __name__ == '__main__':
    unittest.main()
