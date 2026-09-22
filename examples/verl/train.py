"""Small single-device VeRL PPO integration over real UEnv episodes.

Uses VeRL's policy loss, not a second PPO implementation. This deliberately
bounded entrypoint supports a text-only, one-generation PlainAgent. Distributed
Ray/FSDP and continuous asynchronous training use the AgentLoop/iter_batch APIs.
"""
import argparse
import asyncio
from copy import deepcopy
import hashlib
from importlib.metadata import version
from itertools import chain
import json
import os
from pathlib import Path
import ssl
import threading
from urllib.parse import urlparse
from uuid import uuid4

from uenv.bridge.model_gateway import ModelGateway
from uenv.sdk.package_loader import load_yaml
from uenv.sdk.run_config import prepare_run


def validate_example(run):
    """Fail before loading a model or submitting unsupported sampling modes."""
    if run['purpose'] != 'training' or run['model']['source'] != 'real':
        raise ValueError('A real-model training RunSpec is required')
    if run['training']['parallel_mode'] != 'sync' or run['training']['version_policy'] != 'fixed_episode':
        raise ValueError('This single-device example requires sync/fixed_episode')
    if not run['training']['require_token_trace']:
        raise ValueError('Training requires real token traces')
    if run['agent']['implementation']['id'] != 'agents/plain' or run['tools'] or run['limits']['max_generations'] != 1:
        raise ValueError('This example supports PlainAgent, no tools and max_generations=1')
    generation = run['model']['generation']
    if generation['temperature'] <= 0 or generation['top_p'] != 1 or generation['stop']:
        raise ValueError('This example requires temperature>0, top_p=1 and no stop strings')
    if not run['scoring']['enabled']:
        raise ValueError('Training requires the selected dataset scorer')


def sample_batches(path, batch_size, *, steps=None, epochs=None):
    """Stream full JSONL epochs with O(batch_size) rows in memory; retain the tail."""
    if batch_size < 1 or (steps is not None and epochs is not None):
        raise ValueError('Positive batch size and one duration required')

    def rows():
        count = 0
        with Path(path).open(encoding='utf-8') as stream:
            for line in stream:
                if line.strip():
                    count += 1
                    yield json.loads(line)
        if not count:
            raise ValueError('Nonempty training samples required')

    if steps is not None:
        if steps < 1:
            raise ValueError('steps must be positive')
        def repeated_rows():
            while True:
                yield from rows()
        source = repeated_rows()
        try:
            for _ in range(steps):
                yield [next(source) for _ in range(batch_size)]
        finally:
            source.close()
    else:
        epochs = 1 if epochs is None else epochs
        if epochs < 1:
            raise ValueError('epochs must be positive')
        for _ in range(epochs):
            batch = []
            source = rows()
            try:
                for sample in source:
                    batch.append(sample)
                    if len(batch) == batch_size:
                        yield batch
                        batch = []
            finally:
                source.close()
            if batch:
                yield batch


class LocalPolicy:
    """Own the actual model and its version under the same generation/update lock."""
    def __init__(self, model, tokenizer, model_id, identity, learning_rate):
        import torch
        self.model, self.tokenizer = model, tokenizer
        self.model_id, self.identity = model_id, identity
        self.version = 0
        self.lock = threading.Lock()
        self.optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate)

    def current_version(self):
        with self.lock:
            return self.version

    def generate(self, request):
        import torch
        from transformers import GenerationConfig
        with self.lock, torch.inference_mode():
            if request['model'] != self.model_id or request.get('tools') or request.get('stop'):
                raise ValueError('Unsupported model, tools or stop configuration')
            if request['top_p'] != 1 or request['temperature'] <= 0:
                raise ValueError('Unsupported sampling configuration')
            policy = f'policy-{self.version}'
            if request['training']['requested_policy_version'] != policy:
                raise ValueError('Requested weights are no longer loaded')
            if any(not isinstance(m.get('content'), str) for m in request['messages']):
                raise ValueError('Only text messages are supported')
            self.model.eval()
            prompt = self.tokenizer.apply_chat_template(request['messages'], tokenize=True, add_generation_prompt=True)
            ids = torch.tensor([prompt], device=self.model.device)
            # Serialized generation owns the RNG and the weights for its whole duration.
            torch.manual_seed(request['seed'])
            if ids.is_cuda:
                torch.cuda.manual_seed_all(request['seed'])
            generated = self.model.generate(
                ids, attention_mask=torch.ones_like(ids), generation_config=GenerationConfig(
                    do_sample=True, temperature=request['temperature'], top_p=1.0, top_k=0,
                    repetition_penalty=1.0, max_new_tokens=request['max_tokens'],
                    eos_token_id=self.tokenizer.eos_token_id, pad_token_id=self.tokenizer.pad_token_id,
                    return_dict_in_generate=True, output_scores=True,
                ),
            )
            output = generated.sequences[0, len(prompt):].tolist()
            logs = [float(score[0].log_softmax(-1)[token])
                    for score, token in zip(generated.scores, output, strict=True)]
            if not output:
                raise ValueError('Model returned no tokens')
            return {
                'model': self.model_id,
                'choices': [{'finish_reason': 'stop' if output[-1] == self.tokenizer.eos_token_id else 'length',
                             'message': {'role': 'assistant', 'content': self.tokenizer.decode(output, skip_special_tokens=True)}}],
                'usage': {'prompt_tokens': len(prompt), 'completion_tokens': len(output), 'total_tokens': len(prompt)+len(output)},
                'policy_version': policy, 'parameter_version': self.version,
                'tokenizer': self.identity, 'input_token_ids': prompt,
                'output_token_ids': output, 'output_logprobs': logs, 'loss_mask': [1]*len(output),
            }

    async def generate_async(self, request):
        # Cancellation cannot interrupt torch kernels; drain before releasing ownership.
        pending = asyncio.create_task(asyncio.to_thread(self.generate, request))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            await asyncio.shield(pending)
            raise

    def update(self, outputs, temperature):
        import torch
        from verl.trainer.ppo.core_algos import compute_policy_loss_vanilla
        from verl.workers.config import ActorConfig
        if not outputs:
            raise ValueError('Empty training batch')
        with self.lock:
            # Keeping dropout disabled preserves the sampling policy; gradients still flow.
            self.model.eval()
            self.optimizer.zero_grad(set_to_none=True)
            losses = []
            config = ActorConfig(strategy='fsdp', rollout_n=1, ppo_mini_batch_size=len(outputs),
                                 ppo_micro_batch_size_per_gpu=1)
            for output in outputs:
                if any(g['parameter_version'] != self.version for g in output.extra_fields['generations']):
                    raise ValueError('Example update requires the current sampled weights')
                ids = torch.tensor([output.prompt_ids + output.response_ids], device=self.model.device)
                start = len(output.prompt_ids) - 1
                logits = self.model(ids, attention_mask=torch.ones_like(ids), use_cache=False).logits[:, start:-1, :].float() / temperature
                response = torch.tensor([output.response_ids], device=ids.device)
                log_probs = logits.log_softmax(-1).gather(-1, response.unsqueeze(-1)).squeeze(-1)
                old = torch.tensor([output.response_logprobs], device=ids.device)
                mask = torch.tensor([output.response_mask], device=ids.device)
                # Explicit zero-baseline Monte Carlo advantage for this minimal example.
                advantages = torch.full_like(old, float(output.reward_score))
                loss, _ = compute_policy_loss_vanilla(old, log_probs, advantages, mask, config=config)
                if not torch.isfinite(loss):
                    raise ValueError('Nonfinite policy loss')
                (loss / len(outputs)).backward()
                losses.append(float(loss.detach()))
            norm = torch.nn.utils.clip_grad_norm_(self.model.parameters(), 1.0, error_if_nonfinite=True)
            self.optimizer.step()
            self.version += 1
            return {'parameter_version': self.version, 'loss': sum(losses)/len(losses), 'gradient_norm': float(norm)}


async def train(args):
    from transformers import AutoModelForCausalLM, AutoTokenizer
    import torch
    if version('verl') != '0.7.1':
        raise ValueError('This example targets verl==0.7.1')
    from omegaconf import OmegaConf
    from verl.experimental.agent_loop.agent_loop import DictConfigWrap
    from verl.utils.dataset.rl_dataset import RLHFDataset
    from uenv.bridge.verl_agent_loop import UEnvAgentLoop
    from uenv.bridge.client import resolve_hub_run
    from uenv.sdk.hub import HubClient
    from uenv.bridge.client_settings import load_client_settings
    connection = load_client_settings(getattr(args, 'config', None), server=args.endpoint, hub=getattr(args, 'hub', None))
    args.endpoint = connection.server
    run, index = resolve_hub_run(load_yaml(args.run), HubClient(connection.hub))
    validate_example(run)
    if args.learning_rate <= 0:
        raise ValueError('Positive learning rate required')
    batches = sample_batches(args.samples, args.batch_size, steps=args.steps, epochs=args.epochs)
    first_batch = next(batches)  # Validate the first batch before loading model weights.
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True, trust_remote_code=False)
    if tokenizer.eos_token_id is None or not tokenizer.chat_template or not tokenizer.is_fast:
        raise ValueError('A local fast tokenizer with an EOS token and chat template is required')
    tokenizer.pad_token = tokenizer.eos_token
    identity_bytes = json.dumps({'tokenizer': tokenizer.backend_tokenizer.to_str(), 'special_tokens': tokenizer.special_tokens_map,
                                 'chat_template': tokenizer.chat_template}, sort_keys=True).encode()
    identity = {'id': 'tokenizers/verl-example', 'version': '1.0.0',
                'digest': 'sha256:'+hashlib.sha256(identity_bytes).hexdigest()}
    model = AutoModelForCausalLM.from_pretrained(args.model, local_files_only=True, trust_remote_code=False,
                                               torch_dtype=torch.float32, attn_implementation='eager').to(args.device)
    policy = LocalPolicy(model, tokenizer, run['model']['model_id'], identity, args.learning_rate)
    gateway = ModelGateway(policy.generate_async,  max_concurrent=args.batch_size)
    tls = None
    if bool(args.tls_certificate) != bool(args.tls_key):
        raise ValueError('Provide both TLS certificate and key')
    if args.tls_certificate:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.tls_certificate, args.tls_key)
    endpoint = urlparse(run['model']['endpoint'])
    if endpoint.path != '/v1' or not endpoint.port or (endpoint.scheme == 'https') != bool(tls):
        raise ValueError('RunSpec model endpoint must use /v1, an explicit port, and matching TLS')
    args.output.mkdir(parents=True, exist_ok=False)
    try:
        await gateway.start(host=args.bind, port=endpoint.port, ssl_context=tls)
        with (args.output/'steps.jsonl').open('x') as log:
            for step, selected in enumerate(chain([first_batch], batches)):
                current = deepcopy(run)
                current['run_id'] = str(uuid4())
                current['training']['requested_policy_version'] = f'policy-{policy.current_version()}'
                batch = deepcopy(selected)
                run_file = args.output/f'run-{step:06d}.json'
                run_file.write_text(json.dumps(current))
                loop = UEnvAgentLoop(
                    trainer_config=DictConfigWrap(OmegaConf.create({
                        'actor_rollout_ref': {'model': {'path': str(args.model)}, 'rollout': {}}})),
                    # This entrypoint owns its local sampling service via ModelGateway.
                    # UEnvAgentLoop dispatches model calls through RunSpec, not server_manager.
                    server_manager=None, tokenizer=tokenizer, processor=None,
                    dataset_cls=RLHFDataset, data_config=DictConfigWrap(OmegaConf.create({})),
                    endpoint=args.endpoint, run_spec_path=run_file, tokenizer_identity=identity,
                    current_parameter_version=policy.current_version, timeout=args.timeout,
                     index=index,
                )
                sampling = {'temperature': current['model']['generation']['temperature'],
                            'top_p': 1, 'top_k': -1, 'repetition_penalty': 1.0, 'logprobs': True}
                tasks = [asyncio.create_task(loop.run(sampling, task=row['task'], private_data=row.get('private_data')))
                         for row in batch]
                try:
                    outputs = await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                update = await asyncio.to_thread(policy.update, outputs, current['model']['generation']['temperature'])
                log.write(json.dumps({'step': step, 'run_id': current['run_id'], 'sample_ids': [row['task']['sample_id'] for row in batch], 'sampled_versions':
                    [g['parameter_version'] for o in outputs for g in o.extra_fields['generations']],
                    'rewards': [o.reward_score for o in outputs], **update})+'\n')
                log.flush()
        model.save_pretrained(args.output/'model')
        tokenizer.save_pretrained(args.output/'model')
        (args.output/'tokenizer-identity.json').write_text(json.dumps(identity, indent=2))
    finally:
        batches.close()
        await gateway.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('run', 'samples', 'model', 'output'):
        parser.add_argument('--'+name, required=True, type=Path)
    parser.add_argument('--config', type=Path, help='Client connection YAML')
    parser.add_argument('--endpoint', help='UEnv Server origin; requires --hub')
    parser.add_argument('--hub', help='Hub origin; requires --endpoint')
    parser.add_argument('--bind', default='127.0.0.1', help='Gateway listen address reachable from Worker')
    parser.add_argument('--tls-certificate')
    parser.add_argument('--tls-key')
    parser.add_argument('--device', default='cuda')
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument('--steps', type=int, help='Explicit bounded smoke run')
    duration.add_argument('--epochs', type=int, help='Full passes over all training samples; default: 1')
    parser.add_argument('--batch-size', type=int, default=2)
    parser.add_argument('--learning-rate', type=float, default=1e-6)
    parser.add_argument('--timeout', type=float, default=600)
    args = parser.parse_args()
    if (args.steps is not None and args.steps < 1) or (args.epochs is not None and args.epochs < 1) or args.batch_size < 1 or args.learning_rate <= 0:
        parser.error('steps, epochs, batch-size and learning-rate must be positive')
    asyncio.run(train(args))


if __name__ == '__main__':
    main()
