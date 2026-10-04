"""Real Git round-trip, including changes lost by terminal text normalization."""
import tempfile, unittest, subprocess
from pathlib import Path
from uenv.sdk.workspace import export_git_patch
from uenv.worker.session import SandboxSession

class GitSubmissionTests(unittest.TestCase):
    def test_exact_large_patch_new_file_commit_and_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); repo=root/"repo"; repo.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args], cwd=repo)
            git("init", "-q"); (repo/"a.txt").write_bytes(b"before\n \nend\n")
            git("add", ".");git("commit", "-qm", "base");base=git("rev-parse", "HEAD").decode().strip()
            (repo/"a.txt").write_bytes(b"after\n \nend\n")
            git("commit", "-qam", "agent commit")
            (repo/"new.txt").write_bytes((b"new line with trailing space \n"*50000))
            (repo/"b.bin").write_bytes(bytes(range(256))*20)
            class Session(SandboxSession):
                def export_file(self,path,*,media_type):
                    self.exported=self.read_file(path)
                    return {"media_type":media_type}
            session=Session({"session_id":"git-test"},root)
            session.freeze_tools()
            with session.finalization_operation(10000):
                ref=export_git_patch(session,cwd="repo",base=base,include_untracked=True)
            self.assertEqual(ref["media_type"],"text/x-diff")
            patch=session.exported
            self.assertGreater(len(patch),1024*1024)
            self.assertIn(b" \n",patch)
            git("reset","--hard",base)
            git("clean","-fd")
            subprocess.run(["git","apply","--binary","-"],input=patch,cwd=repo,check=True)
            self.assertEqual((repo/"a.txt").read_bytes(),b"after\n \nend\n")
            self.assertEqual((repo/"new.txt").read_bytes(),b"new line with trailing space \n"*50000)
            self.assertEqual((repo/"b.bin").read_bytes(),bytes(range(256))*20)
            self.assertFalse(list(root.glob(".uenv-patch-*")))
            session.freeze_tools()

if __name__=="__main__":unittest.main()
