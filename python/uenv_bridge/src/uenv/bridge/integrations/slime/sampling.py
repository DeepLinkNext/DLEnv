"""Actual single-turn token sampling through slime's existing SGLang router."""
import asyncio
from copy import deepcopy
import math
from uuid import uuid4

from uenv.sdk.training_records import parameter_version_bounds


class SlimeSampler:
    def __init__(self, args, tokenizer, identity, sampling_params, *, post=None, get=None):
        self.args, self.tokenizer, self.identity = args, tokenizer, deepcopy(identity)
        self.params = deepcopy(sampling_params)
        self.url = f'http://{args.sglang_router_ip}:{args.sglang_router_port}'
        if post is None:
            from slime.utils.http_utils import post
        self.post = post
        self.get = get
        self.active = set()

    async def generate(self, request):
        if request['model'] != self.args.hf_checkpoint:
            raise ValueError('TRAINING_MODEL_MISMATCH')
        if request.get('tools') or any(not isinstance(m.get('content'), str) for m in request['messages']):
            raise ValueError('SLIME_SINGLE_TURN_TEXT_REQUIRED')
        for key in ('temperature', 'top_p'):
            if request[key] != self.params[key]:
                raise ValueError('TRAINING_SAMPLING_PARAMETER_MISMATCH')
        tokens = self.tokenizer.apply_chat_template(request['messages'], tokenize=True,
                    add_generation_prompt=True, return_dict=False)
        if (not isinstance(tokens, list) or not tokens or any(type(t) is not int or t < 0 for t in tokens)
                or len(tokens) > self.args.uenv['prompt_length']
                or request['max_tokens'] > self.args.rollout_max_response_len):
            raise ValueError('TRAINING_TOKEN_BUDGET_EXCEEDED')
        params = deepcopy(self.params)
        params.update(max_new_tokens=request['max_tokens'], sampling_seed=request['seed'], stop=request.get('stop', []))
        rid = 'uenv-' + uuid4().hex
        self.active.add(rid)
        try:
            # Native helper's max_retries is the number of attempts, not retries.
            output = await self.post(self.url + '/generate', {'rid': rid, 'input_ids': tokens,
                        'sampling_params': params, 'return_logprob': True}, max_retries=1)
        except BaseException:
            # Include uncertain delivery in cleanup: the engine may have accepted it.
            raise
        else:
            self.active.discard(rid)
        meta = output['meta_info']
        version = meta.get('weight_version')
        if not isinstance(version, str) or not version.isdecimal():
            raise ValueError('MODEL_PARAMETER_VERSION_MISSING_OR_INVALID')
        versions = {'parameter_version': int(version)}
        parameter_version_bounds(versions)
        pairs = meta.get('output_token_logprobs', [])
        ids, logs = [p[1] for p in pairs], [p[0] for p in pairs]
        reason = meta.get('finish_reason', {}).get('type')
        if (reason not in ('stop', 'length') or not ids or len(ids) > request['max_tokens']
                or any(type(t) is not int or t < 0 for t in ids)
                or not all(type(p) in (int, float) and math.isfinite(p) for p in logs)
                or meta.get('completion_tokens') != len(ids)):
            raise ValueError('SLIME_INVALID_GENERATION')
        return {'model': request['model'],
                'choices': [{'message': {'role': 'assistant', 'content': self.tokenizer.decode(ids, skip_special_tokens=True)},
                             'finish_reason': reason}],
                'usage': {'prompt_tokens': len(tokens), 'completion_tokens': len(ids), 'total_tokens': len(tokens) + len(ids)},
                **versions, 'tokenizer': self.identity, 'input_token_ids': tokens, 'output_token_ids': ids,
                'output_logprobs': logs, 'loss_mask': [1] * len(ids)}

    async def close(self):
        if not self.active:
            return
        get = self.get
        if get is None:
            from slime.utils.http_utils import get
        try:
            # The native router exposes discovery, but does not proxy abort.
            # Address each registered engine with only our globally unique rid.
            workers = await get(self.url + '/workers', timeout=5)
            urls = {worker['url'].rstrip('/') for worker in workers['workers']}
            if not urls or any(not url.startswith(('http://', 'https://')) for url in urls):
                raise ValueError('SLIME_INVALID_ROUTER_WORKERS')
        except Exception as error:
            raise RuntimeError('SLIME_REQUEST_CANCELLATION_UNCONFIRMED') from error
        errors = []
        for rid in tuple(self.active):
            results = await asyncio.gather(*(self.post(url + '/abort_request', {'rid': rid},
                max_retries=1, timeout=5) for url in urls), return_exceptions=True)
            failures = [result for result in results if isinstance(result, BaseException)]
            if not failures:
                self.active.discard(rid)
            errors.extend(failures)
        if errors:
            raise RuntimeError('SLIME_REQUEST_CANCELLATION_UNCONFIRMED') from errors[0]
