"""Fixed slime recipes and native argument translation; no alternate trainer."""
import argparse
from copy import deepcopy
from importlib.resources import files
import json
from pathlib import Path
import sys

import yaml


def load_template(mode):
    if mode != 'sync':
        raise ValueError('UNSUPPORTED_SLIME_TRAINING_MODE')
    return yaml.safe_load(files(__package__).joinpath('recipes/slime_sync.yaml').read_text())


def validate_config(settings, body):
    if set(body) - {'run', 'trainer', 'mode', 'framework', 'validation_run'} or not {'run', 'trainer', 'mode'} <= set(body):
        raise ValueError('EXPECTED_RUN_TRAINER_MODE')
    from ...training_configuration import merge_recipe
    from ...training_configuration import launch_request
    body = {**body, **launch_request(body['run'], body['trainer'], mode=body['mode'], validation_run=body.get('validation_run'))}
    cfg = merge_recipe(load_template(body['mode']), body['trainer'])
    from ...training_configuration import _validation_run
    if _validation_run(body) is None:
        raise ValueError('HELD_OUT_VALIDATION_INPUT_REQUIRED')
    run, native = body['run'], cfg['slime']
    if cfg['model_recipe'] != 'qwen2.5-0.5B':
        raise ValueError('UNSUPPORTED_SLIME_MODEL_RECIPE')
    if not isinstance(native['hf_checkpoint'], str) or not native['hf_checkpoint'].strip() or native['hf_checkpoint'] == '???':
        raise ValueError('TRAINING_MODEL_REQUIRED')
    if not Path(native['hf_checkpoint']).is_absolute():
        raise ValueError('TRAINING_MODEL_ABSOLUTE_PATH_REQUIRED')
    if run.get('model', {}).get('model_id') != native['hf_checkpoint']:
        raise ValueError('TRAINING_MODEL_MISMATCH')
    validate_run(run)
    if native['global_batch_size'] != native['rollout_batch_size'] * native['n_samples_per_prompt']:
        raise ValueError('TRAINING_BATCH_SIZE_MISMATCH')
    for key, value in native.items():
        if type(load_template('sync')['slime'][key]) is int and (type(value) is not int or value <= 0):
            raise ValueError('INVALID_TRAINING_RESOURCES')
    if (native['advantage_estimator'] != 'grpo' or native['optimizer'] != 'adam'
            or native['attention_backend'] != 'flash' or native['lr'] <= 0
            or not 0 < native['rollout_top_p'] <= 1 or native['rollout_temperature'] <= 0
            or not 0 < native['sglang_mem_fraction_static'] < 1):
        raise ValueError('INVALID_TRAINING_SETTING')
    if (run['model']['generation']['max_output_tokens'] > native['rollout_max_response_len']
            or run['limits']['max_total_output_tokens'] > native['rollout_max_response_len']):
        raise ValueError('TRAINING_OUTPUT_BUDGET_MISMATCH')
    if cfg['uenv']['timeout'] * 1000 <= run['limits']['total_timeout_ms']:
        raise ValueError('TRAINING_TIMEOUT_TOO_SHORT')
    if cfg['uenv']['listen_host'] not in ('127.0.0.1', '::1', 'localhost') and cfg['uenv']['tls'] is None:
        raise ValueError('TRAINING_GATEWAY_TLS_REQUIRED')
    return cfg


def validate_run(run):
    if (run.get('purpose') != 'training' or run.get('model', {}).get('source') != 'real'
            or not run.get('scoring', {}).get('enabled') or not run.get('training', {}).get('require_token_trace')):
        raise ValueError('REAL_SCORED_TRAINING_REQUIRED')
    if (run['agent']['implementation']['id'] != 'agents/plain'
            or run['limits']['max_generations'] != 1 or run.get('tools') or run['limits']['max_tool_calls'] != 0):
        raise ValueError('SLIME_SINGLE_TURN_TEXT_REQUIRED')


def export_templates(destination):
    destination = Path(destination).absolute()
    destination.mkdir(parents=True, exist_ok=False)
    (destination / 'slime_sync.yaml').write_text(yaml.safe_dump(load_template('sync'), sort_keys=False))
    return destination


def native_repository():
    from importlib.util import find_spec
    import subprocess
    spec = find_spec("slime.utils.arguments")
    if spec is None or spec.origin is None:
        raise ValueError("SLIME_SOURCE_REQUIRED")
    repo = Path(spec.origin).resolve().parents[2]
    revision = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    if revision != "0b0c277d5b4cc66efc3b6db269e2e5184e8f3b1e":
        raise ValueError("SLIME_VERSION_MISMATCH")
    from .setup import configure
    configure(repo, check=True)
    return repo


def native_command(root, cfg):
    repo = native_repository()
    profile = repo / 'scripts/models/qwen2.5-0.5B.sh'
    model = Path(cfg['slime']['hf_checkpoint'])
    info = json.loads((model / 'config.json').read_text())
    expected = {'model_type': 'qwen2', 'num_hidden_layers': 24, 'hidden_size': 896,
                'intermediate_size': 4864, 'num_attention_heads': 14, 'num_key_value_heads': 2, 'vocab_size': 151936}
    if any(info.get(key) != value for key, value in expected.items()):
        raise ValueError('SLIME_MODEL_RECIPE_MISMATCH')
    options = dict(cfg['slime'])
    options.update(bf16=True, ref_load=options['hf_checkpoint'], prompt_data=cfg['uenv']['train_projection'],
                   custom_generate_function_path='uenv.bridge.integrations.slime.rollout.generate',
                   # A backend may accept generation before its connection fails.
                   # Disable the router's separate retry layer as well as the
                   # sampler's HTTP retries; uncertain model work is not replayable.
                   router_disable_retries=True,
                   custom_config_path=str(root / 'uenv-native.yaml'), save=str(root / 'checkpoints'),
                   rollout_session_id=cfg['uenv']['training_id'], rollout_data_transport='object-store',
                   input_key='text', metadata_key='metadata', rollout_top_k=-1, rollout_seed=1,
                   rollout_function_path='slime.rollout.sglang_rollout.generate_rollout',
                   eval_prompt_data=['uenv-validation', cfg['uenv']['validation_projection']],
                   n_samples_per_eval_prompt=1,
                   use_dynamic_batch_size=True, max_tokens_per_gpu=4096, attention_dropout=0.0,
                   hidden_dropout=0.0, accumulate_allreduce_grads_in_fp32=True, attention_softmax_in_fp32=True,
                   use_tensorboard=True, save_debug_rollout_data=str(root / 'rollout_{rollout_id}.pt'))
    # The projection is not a prompt. Enforce the true prompt limit in SlimeSampler.
    options.pop('rollout_max_prompt_len')
    args = []
    for key, value in options.items():
        if value is True:
            args.append('--' + key.replace('_', '-'))
        elif isinstance(value, list):
            args.extend(['--' + key.replace('_', '-'), *map(str, value)])
        elif value is not False and value is not None:
            args.extend(['--' + key.replace('_', '-'), str(value)])
    return ['bash', '-c', 'source "$1" && exec "$2" "$3" "${MODEL_ARGS[@]}" "${@:4}"',
            'uenv-slime', str(profile), sys.executable, str(repo / 'train.py'), *args]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    print(export_templates(parser.parse_args().output))


if __name__ == '__main__':
    main()
