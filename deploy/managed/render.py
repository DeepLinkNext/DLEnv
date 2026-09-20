"""Convert administrator-verified Server/Worker files to one managed deployment.

Does not contact a host, generate credentials, start services or change RunSpec.
Final type and deployment validation belongs to uenv-server --check-config.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path


def render(server, worker, deployment, control_resources, autoscaling):
    server, worker, deployment = deepcopy(server), deepcopy(worker), deepcopy(deployment)
    if server.get('deployment') is not None or server.get('autoscaling', {}).get('enabled'):
        raise ValueError('Use a base Server configuration without an existing managed deployment')
    if deployment.get('type') not in {'systemd', 'kubernetes'} or 'worker' in deployment:
        raise ValueError('Provider settings require systemd/kubernetes and must not contain another worker template')
    for field in ('worker_id', 'listen', 'endpoint', 'database', 'files', 'token_file'):
        worker.pop(field, None)
    runtime = worker['runtime']
    runtime.pop('session_directory', None)
    for profile in runtime.get('process_profiles', {}).values():
        profile.pop('cgroup_parent', None)
    for engine in ('docker', 'podman'):
        if runtime.get(engine):
            runtime[engine].pop('cgroup_parent', None)
    deployment['worker'] = {'config': worker, 'control_resources': deepcopy(control_resources)}
    server['deployment'] = deployment
    server['autoscaling'] = deepcopy(autoscaling)
    if not server['autoscaling']['enabled']:
        raise ValueError('Managed deployment requires explicitly enabled autoscaling')
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('server', 'worker', 'provider', 'control-resources', 'autoscaling', 'output'):
        parser.add_argument('--'+name, required=True, type=Path)
    args = parser.parse_args()
    load = lambda p: json.loads(p.read_text(encoding='utf-8'))
    result = render(load(args.server), load(args.worker), load(args.provider),
                    load(args.control_resources), load(args.autoscaling))
    # Output contains the caller's private configuration. Never overwrite or print it.
    import os
    fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write('\n')


if __name__ == '__main__':
    main()
