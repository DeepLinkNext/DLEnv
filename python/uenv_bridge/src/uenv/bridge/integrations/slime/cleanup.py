"""Explicit-stop cleanup through the native slime session owners."""
import argparse
from pathlib import Path
from types import SimpleNamespace
import yaml


def dispose(directory):
    import ray
    from slime.ray.training_recovery import RECOVERY_NAMESPACE, training_session_name
    root = Path(directory).absolute()
    cfg = yaml.safe_load((root / 'train.yaml').read_text())
    args = SimpleNamespace(rollout_session_id=cfg['uenv']['training_id'])
    name = training_session_name(args)
    ray.init(address='auto', ignore_reinit_error=True)
    try:
        for actor_name in (name, name + ':serving'):
            try:
                actor = ray.get_actor(actor_name, namespace=RECOVERY_NAMESPACE)
            except ValueError:
                continue
            ray.get(actor.dispose.remote(60), timeout=70)
            ray.kill(actor, no_restart=True)
    finally:
        ray.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    dispose(parser.parse_args().directory)


if __name__ == '__main__':
    main()
