import subprocess

from swe_smith.repository import _ignore_editable_metadata


def test_setup_metadata_is_not_staged_but_source_edits_are(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True)

    git('init', '-q')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'test')
    (tmp_path/'source.py').write_text('value = 1\n')
    # Ignore rules must not hide metadata that the repository already tracks.
    (tmp_path/'tracked.egg-info').mkdir()
    (tmp_path/'tracked.egg-info/PKG-INFO').write_text('tracked original\n')
    git('add', '.')
    git('commit', '-qm', 'baseline')
    exclude = tmp_path/'.git/info/exclude'
    exclude.write_text('existing-rule')
    _ignore_editable_metadata(tmp_path)
    first = exclude.read_text()
    _ignore_editable_metadata(tmp_path)
    assert exclude.read_text() == first == 'existing-rule\n*.egg-info\n'
    assert not (tmp_path/'.gitignore').exists()
    (tmp_path/'generated.egg-info').mkdir()
    (tmp_path/'generated.egg-info/PKG-INFO').write_text('setup metadata\n')
    (tmp_path/'source.py').write_text('value = 2\n')
    (tmp_path/'tracked.egg-info/PKG-INFO').write_text('tracked change\n')
    git('add', '-A')
    paths = set(git('diff', '--cached', '--name-only').splitlines())
    assert paths == {'source.py', 'tracked.egg-info/PKG-INFO'}
    patch = git('diff', '--binary', 'HEAD')
    assert '+value = 2' in patch
    assert 'generated.egg-info' not in patch
