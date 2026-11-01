"""Convert validated UEnv single-turn records to a native slime Sample."""
from copy import deepcopy


def to_sample(sample, result, generations, tokenizer):
    if len(generations) != 1:
        raise ValueError('SLIME_SINGLE_TURN_TEXT_REQUIRED')
    generation = generations[0]
    if 'parameter_version_range' in generation:
        raise ValueError('SLIME_SYNC_WEIGHT_VERSION_REQUIRED')
    sample.tokens = list(generation['input_token_ids']) + list(generation['output_token_ids'])
    sample.response_length = len(generation['output_token_ids'])
    sample.loss_mask = list(generation['loss_mask'])
    sample.rollout_log_probs = list(generation['output_logprobs'])
    sample.weight_versions = [str(generation['parameter_version'])]
    sample.response = tokenizer.decode(generation['output_token_ids'], skip_special_tokens=True)
    sample.reward = result['score']['reward']
    sample.status = sample.Status.TRUNCATED if generation['finish_reason'] == 'length' else sample.Status.COMPLETED
    sample.metadata['uenv_result'] = {key: deepcopy(result[key]) for key in
                    ('run_id', 'episode_id', 'attempt_id', 'dataset', 'sample_id', 'score', 'trajectory_ref')}
    sample.metadata['uenv_result']['generations'] = [
        {key: deepcopy(generation[key]) for key in ('generation_id', 'tokenizer', 'parameter_version')}]
    return sample
