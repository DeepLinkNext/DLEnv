"""Exercise the emitted editable installer against an offline image fixture."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import venv

from swe_smith.official import installation_argv


def test_monai_editable_install_reuses_image_build_dependencies_offline(tmp_path):
    runtime = tmp_path / 'runtime'
    venv.EnvBuilder(with_pip=True).create(runtime)
    python = runtime / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    image = tmp_path / 'image'; image.mkdir()
    versions = {'torch': '2.5.1', 'wheel': '0.45.1', 'ninja': '1.11.1.1', 'packaging': '25.0'}
    for name, version in versions.items():
        metadata = image / f'{name}-{version}.dist-info'; metadata.mkdir()
        (metadata / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')
    checkout = tmp_path / 'copied-checkout'; checkout.mkdir()
    (checkout / 'pyproject.toml').write_text('''[build-system]
requires = ["setuptools", "wheel", "torch>=1.13.1", "ninja", "packaging"]
build-backend = "image_build_backend"
backend-path = ["."]
''')
    (checkout / 'uenv_monai_build_probe.py').write_text('ORIGIN = "copied-checkout"\n')
    (checkout / 'image_build_backend.py').write_text('''from pathlib import Path
import importlib.metadata as metadata
import json,zipfile

def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    actual = {name: metadata.version(name) for name in ['torch','wheel','ninja','packaging']}
    assert actual == {'torch':'2.5.1','wheel':'0.45.1','ninja':'1.11.1.1','packaging':'25.0'}
    root = Path(__file__).parent
    (root/'observed-build-dependencies.json').write_text(json.dumps(actual))
    name = 'uenv_monai_build_probe-0.0.1-py3-none-any.whl'
    info = 'uenv_monai_build_probe-0.0.1.dist-info/'
    files = {'uenv_monai_build_probe.pth': str(root)+'\\n',
             info+'METADATA': 'Metadata-Version: 2.1\\nName: uenv-monai-build-probe\\nVersion: 0.0.1\\n',
             info+'WHEEL': 'Wheel-Version: 1.0\\nGenerator: regression-fixture\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n'}
    files[info+'RECORD'] = ''.join(path+',,\\n' for path in [*files,info+'RECORD'])
    with zipfile.ZipFile(Path(wheel_directory)/name,'w') as output:
        for path, content in files.items(): output.writestr(path,content)
    return name
''')
    script = installation_argv('swesmith/Project-MONAI__MONAI.a09c1f08')[0][2]
    command = next(shlex.split(line) for line in script.splitlines()
                   if line.startswith('python -m pip install ') and '-e' in shlex.split(line))
    command[0] = str(python)
    env = dict(os.environ, PYTHONPATH=str(image), PIP_NO_INDEX='1',
               PIP_CACHE_DIR=str(tmp_path/'empty-cache'),
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK='1')
    for key in ['PYTHONHOME', 'PIP_FIND_LINKS', 'PIP_TARGET', 'PIP_PREFIX',
                'PIP_USER', 'PIP_CONSTRAINT', 'PIP_BUILD_CONSTRAINT']:
        env.pop(key, None)
    result = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((checkout/'observed-build-dependencies.json').read_text()) == versions
    observed = subprocess.check_output([str(python), '-c',
        'import uenv_monai_build_probe as p; print(p.ORIGIN); print(p.__file__)'],
        env=env, cwd=tmp_path, text=True)
    assert observed.splitlines() == ['copied-checkout', str(checkout/'uenv_monai_build_probe.py')]
