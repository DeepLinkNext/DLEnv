"""Prepare canonical training input through the same Bridge/Hub APIs as tasks."""
import json
import os
from pathlib import Path
import yaml

from uenv.sdk.hub import HubClient
from uenv.sdk.package_loader import load_yaml
from .client import UEnvClient
from .client_settings import load_client_settings


def prepare_training(run, output, *, config=None):
    """Export selected Hub samples and their resolved run; no model is called.

    The output directory must be new. Its private scoring material remains
    accessible only to its owner on platforms supporting POSIX permissions.
    """
    source = load_yaml(Path(run))
    if source.get("purpose") != "training":
        raise ValueError("Training preparation requires purpose: training")
    destination = Path(output)
    if destination.exists():
        raise FileExistsError(f"保留已有数据，请更换输出目录：{destination}")
    connection = load_client_settings(config)
    with UEnvClient(connection.server) as client:
        prepared = client.prepare_hub(source, hub=HubClient(connection.hub), seed=0)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    with (destination/'train.yaml').open('x', encoding='utf-8') as stream:
        os.chmod(destination/'train.yaml', 0o600)
        yaml.safe_dump(prepared['run_spec'], stream, allow_unicode=True, sort_keys=False)
    with (destination/'samples.jsonl').open('x', encoding='utf-8') as stream:
        os.chmod(destination/'samples.jsonl', 0o600)
        for episode in prepared['episodes']:
            record = {'task': episode['task']}
            if 'private_data' in episode:
                record['private_data'] = episode['private_data']
            stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False)+'\n')
    return {'samples':len(prepared['episodes']), 'output':str(destination)}
