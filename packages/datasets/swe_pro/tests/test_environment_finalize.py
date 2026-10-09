import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uenv.worker.session import SandboxSession, environment_operation
from swe_pro.environment import SweProEnvironment
from swe_pro.scorer import _answer

def test_actual_git_export_replaces_summary_and_preserves_binary_untracked(tmp_path):
    repo=tmp_path/"repo";repo.mkdir()
    def git(*args):return subprocess.check_output(["git","-C",str(repo),*args])
    git("init","-q");git("config","user.name","Fixture");git("config","user.email","fixture@example.invalid")
    (repo/"tracked.txt").write_bytes(b"old\n");git("add",".");git("commit","-qm","base")
    base=git("rev-parse","HEAD").decode().strip()
    (repo/"tracked.txt").write_bytes(b"new\n");(repo/"new.bin").write_bytes(bytes(range(256)))
    saved={}
    class Files:
        def put_bytes(self,data,media):
            digest="sha256:"+hashlib.sha256(data).hexdigest();saved[digest]=data
            return {"uri":"fixture/"+digest,"digest":digest,"size_bytes":len(data),"media_type":media}
    env=object.__new__(SweProEnvironment);env.workspace=SandboxSession({},tmp_path,Files())
    task=SimpleNamespace(input=SimpleNamespace(workspace_path=str(repo),base_commit=base))
    with environment_operation(10000):answer=env.finalize(task,[{"kind":"text","text":"Finished the repair."}])
    assert answer[0]["kind"]=="artifact"
    patch=_answer(SimpleNamespace(final_answer=answer),SimpleNamespace(read_artifact=lambda ref:saved[ref["digest"]]))
    assert b"GIT binary patch"in patch and b"a/tracked.txt"in patch
    git("reset","--hard",base);git("clean","-fd")
    path=tmp_path/"patch";path.write_bytes(patch);git("apply",str(path))
    assert(repo/"tracked.txt").read_bytes()==b"new\n" and(repo/"new.bin").read_bytes()==bytes(range(256))
    assert not list(tmp_path.glob(".uenv-patch-*"))

def test_explicit_artifact_retained_without_export():
    env=object.__new__(SweProEnvironment);env.workspace=None
    answer=[{"kind":"artifact","artifact":{"uri":"a","digest":"b","size_bytes":0}}]
    assert env.finalize(None,answer)is answer
