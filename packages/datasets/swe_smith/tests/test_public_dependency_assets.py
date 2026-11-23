import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

from swe_smith.dataset_adapter import SweSmithAdapter
from swe_smith.repository import (
    WHEELHOUSE_DIRECTORY, WHEELHOUSE_FILENAME, WHEELHOUSE_MEDIA_TYPE,
    _extract_dependency_wheels, _prepare,
)


def wheel_archive(path, name='public.whl', *, symlink=False):
    with tarfile.open(path, 'w') as archive:
        member=tarfile.TarInfo(name)
        if symlink:
            member.type=tarfile.SYMTYPE;member.linkname='../outside'
            archive.addfile(member)
        else:
            content=b'public dependency bytes';member.size=len(content)
            archive.addfile(member,io.BytesIO(content))


@pytest.mark.parametrize('repo, archive_name', [
    ('swesmith/stanfordnlp__dspy.651a4c71', WHEELHOUSE_FILENAME),
    ('swesmith/Project-MONAI__MONAI.a09c1f08', WHEELHOUSE_FILENAME),
    ('swesmith/amueller__word_cloud.ec24191c', 'uenv-word-cloud-build-wheels-cp310-linux-x86_64.tar'),
])
def test_normalization_uses_official_file_capability_and_preserves_source_materials(tmp_path, repo, archive_name):
    original={'uri':'test:original','digest':'sha256:'+'a'*64,'size_bytes':1,'media_type':'application/x-tar'}
    row={'instance_id':repo.removeprefix('swesmith/')+'.case','repo':repo,
         'problem_statement':'Repair the original task.','base_commit':'1'*40,'runtime_assets':[original],
         'FAIL_TO_PASS':['tests/test_one.py::test_original'],'PASS_TO_PASS':[]}
    source=tmp_path/'samples.jsonl';source.write_text(json.dumps(row)+'\n');before=source.read_bytes()
    bundle=tmp_path/archive_name;wheel_archive(bundle);uploads=[]
    def upload(path,*,media_type):
        data=Path(path).read_bytes();uploads.append((Path(path),media_type))
        return {'uri':'test:dependency','digest':'sha256:'+hashlib.sha256(data).hexdigest(),
                'size_bytes':len(data),'media_type':media_type}
    adapter=SweSmithAdapter().bind_preparation(upload_file=upload)
    prepared=adapter.normalize(next(adapter.read_rows(source)))
    assert uploads==[(bundle,WHEELHOUSE_MEDIA_TYPE)]
    assert prepared.input.runtime_assets[0]==original
    assert prepared.input.runtime_assets[1]['media_type']==WHEELHOUSE_MEDIA_TYPE
    assert prepared.input.instruction==row['problem_statement']
    assert prepared.private_data.fail_to_pass==row['FAIL_TO_PASS']
    assert source.read_bytes()==before


@pytest.mark.parametrize('repo', ['swesmith/stanfordnlp__dspy.651a4c71', 'swesmith/Project-MONAI__MONAI.a09c1f08'])
def test_missing_public_dependency_fails_during_preparation(tmp_path, repo):
    source=tmp_path/'samples.jsonl';source.write_text(json.dumps({
        'repo':repo,'problem_statement':'Repair task.',
        'base_commit':'1'*40})+'\n')
    with pytest.raises(ValueError,match='PUBLIC_DEPENDENCY_ASSET_REQUIRED'):
        list(SweSmithAdapter.read_rows(source))


def test_dependency_archive_keeps_source_checkout_and_original_commit(tmp_path,monkeypatch):
    source=tmp_path/'source';source.mkdir()
    def git(*args):return subprocess.check_output(['git',*args],cwd=source,text=True).strip()
    git('init','-q');git('config','user.name','UEnv test');git('config','user.email','test@invalid')
    (source/'original.py').write_text('unchanged source\n');git('add','.');git('commit','-qm','Original source')
    commit=git('rev-parse','HEAD');repository=tmp_path/'source.tar'
    with tarfile.open(repository,'w') as archive:archive.add(source,arcname='.')
    dependencies=tmp_path/'wheels.tar';wheel_archive(dependencies)
    root=tmp_path/'workspace';root.mkdir();home=root/'.uenv-home';home.mkdir();monkeypatch.chdir(root);monkeypatch.setenv('HOME',str(home))
    _prepare({'input':{'repo':'example/repo','workspace_path':'repo','base_commit':commit,'setup_argv':[]},
              'archives':[str(repository)],'dependency_archives':[str(dependencies)]})
    assert (root/'repo/original.py').read_text()=='unchanged source\n'
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=root/'repo',text=True).strip()==commit
    assert (home/WHEELHOUSE_DIRECTORY/'public.whl').read_bytes()==b'public dependency bytes'
    assert not (root/'repo/public.whl').exists()


@pytest.mark.parametrize('name,symlink',[('../escape.whl',False),('nested/test.whl',False),('link.whl',True)])
def test_dependency_archive_rejects_traversal_and_links(tmp_path,monkeypatch,name,symlink):
    home=tmp_path/'.uenv-home';home.mkdir();monkeypatch.setenv('HOME',str(home));bundle=tmp_path/'wheels.tar';wheel_archive(bundle,name,symlink=symlink)
    with pytest.raises(ValueError,match='INVALID_WHEELHOUSE_ENTRY'):
        _extract_dependency_wheels([bundle],tmp_path)


def test_dependency_archive_rejects_dangling_destination_link(tmp_path,monkeypatch):
    home=tmp_path/'.uenv-home';cache=home/WHEELHOUSE_DIRECTORY;cache.mkdir(parents=True);monkeypatch.setenv('HOME',str(home));bundle=tmp_path/'wheels.tar';wheel_archive(bundle)
    escaped=tmp_path/'must-not-write';(cache/'public.whl').symlink_to(escaped)
    with pytest.raises(ValueError,match='WHEELHOUSE_LINK_NOT_ALLOWED'):
        _extract_dependency_wheels([bundle],tmp_path)
    assert not escaped.exists()
