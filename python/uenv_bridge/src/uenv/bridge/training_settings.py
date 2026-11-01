"""Operator-owned control and execution targets, with explicit legacy conversion."""
import os
from pathlib import Path
from urllib.parse import urlsplit


def validate_target(target):
    if not isinstance(target, dict) or set(target) != {'python', 'ray_endpoint', 'shared_directory'}:
        raise ValueError('INVALID_TRAINING_SETTINGS')
    if any(not isinstance(value, str) or not value.strip() for value in target.values()):
        raise ValueError('INVALID_TRAINING_SETTINGS')
    parsed = urlsplit(target['ray_endpoint'])
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('INVALID_TRAINING_RAY_ENDPOINT')


def load_training_settings(training, directory):
    directory = Path(directory)
    if isinstance(training, dict) and set(training) == {'python', 'ray_endpoint', 'shared_directory'}:
        validate_target(training)
        target = {**training, 'python': os.path.abspath(directory / training['python']),
                  'shared_directory': str((directory / training['shared_directory']).resolve())}
        return migrated_configuration(target)
    if (not isinstance(training, dict) or set(training) != {'control_python', 'environments'}
            or not isinstance(training['control_python'], str)
            or not isinstance(training['environments'], dict) or not training['environments']
            or training['environments'].keys() - {'verl', 'slime'}):
        raise ValueError('INVALID_TRAINING_SETTINGS')
    result = {'control_python': os.path.abspath(directory / training['control_python']), 'environments': {}}
    for framework, target in training['environments'].items():
        validate_target(target)
        if not Path(target['python']).is_absolute() or not Path(target['shared_directory']).is_absolute():
            raise ValueError('TRAINING_EXECUTION_PATH_MUST_BE_ABSOLUTE')
        result['environments'][framework] = dict(target)
    return result


def select_environment(training, framework):
    if framework not in ('verl', 'slime'):
        raise ValueError('UNSUPPORTED_TRAINING_FRAMEWORK')
    if 'environments' not in training:
        if framework != 'verl':
            raise ValueError('TRAINING_FRAMEWORK_NOT_CONFIGURED')
        return training['python'], dict(training)
    if framework not in training['environments']:
        raise ValueError('TRAINING_FRAMEWORK_NOT_CONFIGURED')
    return training['control_python'], dict(training['environments'][framework])


def migrated_configuration(training):
    """Pure conversion used by the explicit operator config migration command."""
    validate_target(training)
    return {'control_python': training['python'], 'environments': {'verl': dict(training)}}


def main():
    import argparse
    import yaml
    from .web import load_console_settings
    parser = argparse.ArgumentParser(description="Convert legacy console training settings without changing services")
    parser.add_argument('--console', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    config = load_console_settings(args.console)
    # Loading performs the single legacy conversion; output uses only the new shape.
    with args.output.open('x', encoding='utf-8') as stream:
        os.chmod(args.output, 0o600)
        yaml.safe_dump(config, stream, sort_keys=False)
    print(args.output)


if __name__ == '__main__':
    main()
