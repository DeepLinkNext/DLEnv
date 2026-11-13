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


if __name__ == '__main__':
    unittest.main()
