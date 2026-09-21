"""Convert administrator-verified Server/Worker files to one managed deployment.

Does not contact a host, generate credentials, start services or change RunSpec.
Final type and deployment validation belongs to uenv-server --check-config.
"""
import argparse
from copy import deepcopy
import json
import yaml
from pathlib import Path


def host_paths(config, fields, installation_root):
    """Export host file references, leaving URLs and sandbox paths untouched."""
    for field in fields:
        if config.get(field) is None:
            continue
        path = Path(config[field])
        if not path.is_absolute():
            if installation_root is None or not Path(installation_root).is_absolute():
                raise ValueError(f"Relative {field} requires an absolute --installation-root")
            # Resolve existing generation/current symlinks before removing '..'.
            path = (Path(installation_root) / path).resolve()
        config[field] = str(path)


def worker_template(worker, control_resources, installation_root=None):
    """Produce the same portable template for standalone and full exports."""
    worker = deepcopy(worker)
    for field in ('worker_id', 'listen', 'endpoint', 'database', 'files'):
        worker.pop(field, None)
    if worker.get('tls'):
        host_paths(worker['tls'], ('certificate', 'private_key'), installation_root)
    runtime = worker['runtime']
    if 'catalog' in worker or any(k in runtime for k in ('component_packages', 'component_packages_file', 'hub')):
        raise ValueError('Use worker.components and installed package manifests')
    if not isinstance(worker.get('components'), dict):
        raise ValueError('Worker components declaration is required')
    runtime.pop('session_directory', None)
    host_paths(runtime, ('python', 'platform_rootfs', 'model_credentials_file'), installation_root)
    for profile in runtime.get('process_profiles', {}).values():
        profile.pop('cgroup_parent', None)
        host_paths(profile, ('rootfs', 'bubblewrap'), installation_root)
    for engine in ('docker', 'podman'):
        if runtime.get(engine):
            runtime[engine].pop('cgroup_parent', None)
            host_paths(runtime[engine], ('executable', 'socket', 'bubblewrap'), installation_root)
    for image in runtime.get('prepared_images', []):
        if image.get('archive'):
            host_paths(image['archive'], ('path',), installation_root)
    return {'config': worker, 'control_resources': deepcopy(control_resources)}


def render(server, worker, deployment, control_resources, autoscaling, installation_root=None):
    server, worker, deployment = deepcopy(server), deepcopy(worker), deepcopy(deployment)
    if server.get('deployment') is not None or server.get('autoscaling', {}).get('enabled'):
        raise ValueError('Use a base Server configuration without an existing managed deployment')
    if deployment.get('type') not in {'systemd', 'kubernetes'} or 'worker' in deployment:
        raise ValueError('Provider settings require systemd/kubernetes and must not contain another worker template')
    host_paths(server, ('database', 'files'), installation_root)
    host_paths(server['metadata'], ('python', 'worker_program'), installation_root)
    host_paths(server['metadata']['hub'], ('cache',), installation_root)
    if server.get('tls'):
        host_paths(server['tls'], ('certificate', 'private_key'), installation_root)
    # Provider fields belong to the explicitly selected target machines/cluster.
    # Do not interpret remote program/helper paths against the source prefix.
    deployment['worker'] = worker_template(worker, control_resources, installation_root)
    server['deployment'] = deployment
    server['autoscaling'] = deepcopy(autoscaling)
    if not server['autoscaling']['enabled']:
        raise ValueError('Managed deployment requires explicitly enabled autoscaling')
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('worker', 'control-resources', 'output'):
        parser.add_argument('--'+name, required=True, type=Path)
    for name in ('server', 'provider', 'autoscaling'):
        parser.add_argument('--'+name, type=Path)
    parser.add_argument('--installation-root', type=Path, help='Source installation prefix for relative host paths')
    parser.add_argument('--template-only', action='store_true', help='Export only the Worker template')
    args = parser.parse_args()
    full_inputs = (args.server, args.provider, args.autoscaling)
    if args.template_only and any(full_inputs):
        parser.error('--template-only does not take Server/provider/autoscaling inputs')
    if not args.template_only and not all(full_inputs):
        parser.error('Full export requires --server, --provider and --autoscaling')
    load = lambda p: yaml.safe_load(p.read_text(encoding='utf-8'))
    worker, control = load(args.worker), load(args.control_resources)
    result = worker_template(worker, control, args.installation_root) if args.template_only else render(
        load(args.server), worker, load(args.provider), control, load(args.autoscaling), args.installation_root)
    # Output contains the caller's private configuration. Never overwrite or print it.
    import os
    fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        yaml.safe_dump(result, output, allow_unicode=True, sort_keys=False)
        output.write('\n')


if __name__ == '__main__':
    main()
