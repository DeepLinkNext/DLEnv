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


class PreparedTrainingInput:
    """Indexed canonical input shared by framework datasets and projections."""

    def __init__(self, paths, *, max_samples=-1):
        import hashlib
        self.records = []
        self.digests = {}
        self.file_states = {}
        paths = [paths] if isinstance(paths, (str, Path)) else paths
        for filename in paths:
            path = Path(filename).resolve()
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while True:
                    offset = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    digest.update(line)
                    if line.strip() and (max_samples <= 0 or len(self.records) < max_samples):
                        self.records.append((str(path), offset))
            self.digests[str(path)] = "sha256:" + digest.hexdigest()
            stat = path.stat()
            self.file_states[str(path)] = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if max_samples > 0 and len(self.records) >= max_samples:
                break
        if not self.records:
            raise ValueError("Nonempty prepared UEnv training samples required")

    def __len__(self):
        return len(self.records)

    def __getitem__(self, index):
        filename, offset = self.records[index]
        stat = Path(filename).stat()
        if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != self.file_states[filename]:
            raise ValueError("UENV_PREPARED_INPUT_CHANGED")
        with open(filename, "rb") as stream:
            stream.seek(offset)
            row = json.loads(stream.readline())
        if not isinstance(row, dict) or "task" not in row or row.keys() - {"task", "private_data"}:
            raise ValueError("Expected a prepared UEnv task/private_data record")
        return row
