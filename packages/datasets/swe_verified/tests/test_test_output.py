"""Full test output uses Workspace files; command/resource limits stay intact."""
from pathlib import Path
import subprocess,sys,tempfile,unittest
from swe_verified.scorer import _run_test

class Workspace:
    def __init__(self, root, file_limit=64*1024*1024):
        self.root=Path(root); self.file_limit=file_limit; self.last_timeout=None
    def path(self,p):
        assert p.startswith('/workspace/'); return self.root/p[len('/workspace/'):]
    def write_file(self,p,b): self.path(p).write_bytes(b)
    def read_file(self,p):
        data=self.path(p).read_bytes()
        if len(data)>self.file_limit: raise ValueError('WORKSPACE_FILE_LIMIT')
        return data
    def run(self,argv,timeout_ms,cwd):
        assert cwd=='/workspace/repo'; self.last_timeout=timeout_ms
        argv=[str(self.path(x)) if x.startswith('/workspace/') else x for x in argv]
        result=subprocess.run(argv,cwd=self.root,capture_output=True,timeout=timeout_ms/1000)
        if len(result.stdout)>1024*1024 or len(result.stderr)>1024*1024:
            raise RuntimeError('PROCESS_OUTPUT_LIMIT')
        return dict(exit_code=result.returncode,stdout=result.stdout,stderr=result.stderr)

class FullTestOutputTests(unittest.TestCase):
    def test_large_streams_literal_arguments_and_original_nonzero_exit_survive(self):
        with tempfile.TemporaryDirectory()as root:
            workspace=Workspace(root); literal='$(touch should-not-exist); quoted " value'
            script='import sys;sys.stdout.buffer.write(b"x"*1200000+sys.argv[1].encode());sys.stderr.buffer.write(b"test_a::test_x FAILED\\n");sys.exit(7)'
            result=_run_test(workspace,[sys.executable,'-c',script,literal],10000,'/workspace/repo')
            self.assertEqual(result['exit_code'],7)
            self.assertEqual(result['stdout'],b'x'*1200000+literal.encode())
            self.assertEqual(result['stderr'],b'test_a::test_x FAILED\n')
            self.assertFalse((Path(root)/'should-not-exist').exists())
            self.assertEqual(workspace.last_timeout,10000)
    def test_existing_file_limit_is_not_silenced_or_converted_to_reward_zero(self):
        with tempfile.TemporaryDirectory()as root:
            with self.assertRaisesRegex(ValueError,'WORKSPACE_FILE_LIMIT'):
                _run_test(Workspace(root,file_limit=32),[sys.executable,'-c','print("x"*100)'],10000,'/workspace/repo')
    def test_command_timeout_still_propagates(self):
        with tempfile.TemporaryDirectory()as root:
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_test(Workspace(root),[sys.executable,'-c','import time;time.sleep(5)'],25,'/workspace/repo')

if __name__=='__main__': unittest.main()
